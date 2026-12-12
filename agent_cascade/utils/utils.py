# Copyright 2023 The Qwen team, Alibaba Group. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import base64
import copy
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
from collections import OrderedDict
from io import BytesIO
from typing import Any, List, Literal, Optional, Tuple, Union

import json5
import numpy as np
import requests
import soundfile as sf
from pydantic import BaseModel

from agent_cascade.llm.schema import (ASSISTANT, DEFAULT_SYSTEM_MESSAGE, FUNCTION, ROLE, SYSTEM, USER, ContentItem,
                                      Message)
from agent_cascade.log import _AppLoggerProxy
from agent_cascade.settings import (CHAT_TEMPLATE_TOKEN_OVERHEAD, IMAGE_MAX_SHORT_SIDE, IMAGE_TOKEN_ESTIMATE,
                                    IMAGE_TOKEN_MIN, IMAGE_TOKEN_PATCH_SIZE)
from agent_cascade.utils.ssrf_guard import assert_public_url_egress, guarded_get

# Late-bound delegate to the live app logger (see agent_cascade.log._AppLoggerProxy). Replaces the
# former eager `from agent_cascade.log import logger` so every module-level logger.* call resolves the
# current log.logger (works before/after init_logging, with or without a per-instance id).
logger = _AppLoggerProxy()

# Max length for function/tool call arguments before truncation (shared across utils and agent_invoker)
MAX_FC_ARGS_LEN = 2048

# Keywords a ContentItem accepts — derived from the model itself so the two cannot drift.
_CONTENT_ITEM_FIELDS = frozenset(ContentItem.model_fields)

# Maximum size for base64 data URL decoded content (50MB) to prevent resource exhaustion
MAX_DATA_URL_SIZE = 50 * 1024 * 1024

# Model types that support multimodal input (vision/audio/video).
# Single source of truth — use instead of inline tuples/strings scattered across layers.
VISION_MODEL_TYPES = frozenset({
    'qwenvl_oai',
    'qwenvl_dashscope',
    'qwenaudio_dashscope',
})

# Browser-like headers used for outbound HTTP fetches (web_extractor, view_image URL
# downloads). A current User-Agent avoids 403/bot-blocking on modern sites.
_HTTP_FETCH_HEADERS = {
    'User-Agent':
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.3',
    'Accept':
        'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language':
        'en-US,en;q=0.9',
}
_HTTP_FETCH_TIMEOUT = (10, 30)  # (connect, read) seconds


def is_multimodal_content(content) -> bool:
    """Check if content contains image/video/audio ContentItems.

    Centralized multimodal check — replaces inline checks scattered across
    compression/handler.py, llm/base.py, and other modules.

    Args:
        content: Message content — None, str, or list of ContentItem(s).

    Returns:
        True if any item has image/video/audio field set.
    """
    if not isinstance(content, list):
        return False
    for item in content:
        if isinstance(item, ContentItem):
            if item.image or item.video or item.audio:
                return True
    return False


# ── Message Field Accessor Helpers (consolidated from execution_engine, handler, api_server) ──


def msg_field(msg, field_name: str, default=None):
    """Get a field from a message, handling both dict and Message objects.

    Replaces duplicated _msg_field / _msg_role / _msg_content / _get_msg_role patterns
    that existed across execution_engine.py, compression/handler.py, and api_server.py.

    Args:
        msg: Message object or dict with message fields
        field_name: Field name to access ('role', 'content', 'extra', etc.)
        default: Default value if field not found

    Returns:
        Field value or default
    """
    return msg.get(field_name, default) if isinstance(msg, dict) else getattr(msg, field_name, default)


def msg_set(msg, field_name: str, value) -> None:
    """Set a field on a message, handling both dict and Message objects.

    Args:
        msg: Message object or dict with message fields
        field_name: Field name to set ('role', 'content', etc.)
        value: Value to assign
    """
    if isinstance(msg, dict):
        msg[field_name] = value
    else:
        setattr(msg, field_name, value)


def msg_has_field(msg, field_name: str) -> bool:
    """Check if a message has a field, handling both dict and Message objects.

    Args:
        msg: Message object or dict with message fields
        field_name: Field name to check for

    Returns:
        True if the field exists on the message
    """
    return field_name in msg if isinstance(msg, dict) else hasattr(msg, field_name)


def append_signal_handler(sig, handler):
    """
    Installs a new signal handler while preserving any existing handler.
    If an existing handler is present, it will be called _after_ the new handler.
    """

    old_handler = signal.getsignal(sig)
    if not callable(old_handler):
        old_handler = None
        if sig == signal.SIGINT:

            def old_handler(*args, **kwargs):
                raise KeyboardInterrupt
        elif sig == signal.SIGTERM:

            def old_handler(*args, **kwargs):
                raise SystemExit

    def new_handler(*args, **kwargs):
        handler(*args, **kwargs)
        if old_handler is not None:
            old_handler(*args, **kwargs)

    signal.signal(sig, new_handler)


def get_local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # doesn't even have to be reachable
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip


def hash_sha256(text: str) -> str:
    hash_object = hashlib.sha256(text.encode())
    key = hash_object.hexdigest()
    return key


def print_traceback(is_error: bool = True):
    tb = ''.join(traceback.format_exception(*sys.exc_info(), limit=3))
    if is_error:
        logger.error(tb)
    else:
        logger.warning(tb)


from agent_cascade.utils.thinking_block import _IMAGE_DATA_RE as IMAGE_REGEX
from agent_cascade.utils.thinking_block import (_MARKDOWN_CODE_RE, _THINK_BLOCK_BRACKET_RE, _THINK_BLOCK_RE,
                                                CHINESE_CHAR_RE)


def has_chinese_chars(data: Any) -> bool:
    text = f'{data}'
    return bool(CHINESE_CHAR_RE.search(text))


def has_chinese_messages(
    messages: List[Union[Message, dict, list, bool, None]], check_roles: Tuple[str] = (SYSTEM, USER)) -> bool:
    """Check if any message in the list contains Chinese characters.

    Skips non-dict/non-Message items (booleans, None, lists) that can leak via JSON parsing or logger recovery.
    Follows the same defensive pattern as get_history_stats().
    """
    for m in messages:
        # Defensive type checking: skip unexpected types that can leak into messages list
        if m is None:
            logger.debug('has_chinese_messages: skipping None value in messages list')
            continue
        elif isinstance(m, bool):
            # Check bool BEFORE int since bool is a subclass of int in Python
            logger.debug(f"has_chinese_messages: skipping unexpected bool value in messages list: {m}")
            continue
        elif isinstance(m, list):
            logger.debug('has_chinese_messages: skipping unexpected list item in messages list')
            continue
        elif not isinstance(m, (dict, Message)):
            logger.debug(f"has_chinese_messages: skipping unexpected type {type(m).__name__} in messages list")
            continue

        # Extract role safely based on type
        if isinstance(m, dict):
            role = m.get('role')
            content = m.get('content', '')
        else:  # Message object
            role = getattr(m, 'role', None)
            content = getattr(m, 'content', '')

        if role in check_roles:
            if has_chinese_chars(content):
                return True
    return False


# Mapping for common MIME types that don't follow simple "type/subtype" -> ".subtype" convention
_DATA_URL_MIME_TO_EXT = {
    'image/jpeg': 'jpg',
    'image/svg+xml': 'svg',
    'application/octet-stream': 'bin',
}


def get_basename_from_url(path_or_url: str) -> str:
    # Handle base64 data URLs - generate a safe filename from MIME type
    if path_or_url.lower().startswith('data:'):
        try:
            mime_part = path_or_url.split(',')[0]
            mime_type = mime_part.split(';')[0].split(':')[1].lower()
            if not mime_type or '/' not in mime_type:
                return 'data_image.bin'
            ext = _DATA_URL_MIME_TO_EXT.get(mime_type, mime_type.split('/')[-1])
            return f"data_image.{ext}"
        except (IndexError, ValueError):
            return 'data_image.bin'

    if re.match(r'^[A-Za-z]:\\', path_or_url):
        # "C:\\a\\b\\c" -> "C:/a/b/c"
        path_or_url = path_or_url.replace('\\', '/')

    # "/mnt/a/b/c" -> "c"
    # "https://github.com/here?k=v" -> "here"
    # "https://github.com/" -> ""
    basename = urllib.parse.urlparse(path_or_url).path
    basename = os.path.basename(basename)
    basename = urllib.parse.unquote(basename)
    basename = basename.strip()

    # "https://github.com/" -> "" -> "github.com"
    if not basename:
        basename = [x.strip() for x in path_or_url.split('/') if x.strip()][-1]

    return basename


def is_http_url(path_or_url: str) -> bool:
    if path_or_url.startswith('https://') or path_or_url.startswith('http://'):
        return True
    return False


def is_image(path_or_url: str) -> bool:
    filename = get_basename_from_url(path_or_url).lower()
    for ext in ['jpg', 'jpeg', 'png', 'webp']:
        if filename.endswith(ext):
            return True
    return False


def sanitize_chrome_file_path(file_path: str) -> str:
    if os.path.exists(file_path):
        return file_path

    # Dealing with "file:///...":
    new_path = urllib.parse.urlparse(file_path)
    new_path = urllib.parse.unquote(new_path.path)
    new_path = sanitize_windows_file_path(new_path)
    if os.path.exists(new_path):
        return new_path

    return sanitize_windows_file_path(file_path)


def sanitize_windows_file_path(file_path: str) -> str:
    # For Linux and macOS.
    if os.path.exists(file_path):
        return file_path

    # For native Windows, drop the leading '/' in '/C:/'
    win_path = file_path
    if win_path.startswith('/'):
        win_path = win_path[1:]
    if os.path.exists(win_path):
        return win_path

    # For Windows + WSL.
    if re.match(r'^[A-Za-z]:/', win_path):
        wsl_path = f'/mnt/{win_path[0].lower()}/{win_path[3:]}'
        if os.path.exists(wsl_path):
            return wsl_path

    # For native Windows, replace / with \.
    win_path = win_path.replace('/', '\\')
    if os.path.exists(win_path):
        return win_path

    return file_path


def save_url_to_local_work_dir(url: str, save_dir: str, save_filename: str = '') -> str:
    if not save_filename:
        save_filename = get_basename_from_url(url)
    new_path = os.path.join(save_dir, save_filename)
    if os.path.exists(new_path):
        os.remove(new_path)
    url_display = url[:100] + '...' if len(url) > 100 else url
    logger.info(f'Downloading {url_display} to {new_path}...')
    start_time = time.time()

    # Handle base64 data URLs (e.g., "data:image/jpeg;base64,/9j/4AAQ...")
    if url.lower().startswith('data:'):
        try:
            if ',' not in url:
                raise ValueError('Invalid data URL format: missing comma separator')

            header, b64_data = url.split(',', 1)

            if ';base64' not in header.lower():
                raise ValueError(f'Data URL encoding not supported. Expected base64, got header: {header}')

            # Estimate decoded size before decoding to prevent memory exhaustion
            estimated_size = (len(b64_data) * 3) // 4
            if estimated_size > MAX_DATA_URL_SIZE:
                raise ValueError(f'Data URL exceeds maximum allowed size of {MAX_DATA_URL_SIZE / (1024*1024):.0f}MB '
                                 f'(estimated decoded size: {estimated_size / (1024*1024):.1f}MB)')

            decoded = base64.b64decode(b64_data)
            if len(decoded) > MAX_DATA_URL_SIZE:
                raise ValueError(
                    f'Decoded data exceeds maximum allowed size of {MAX_DATA_URL_SIZE / (1024*1024):.0f}MB '
                    f'(got {len(decoded) / (1024*1024):.1f}MB)')

            with open(new_path, 'wb') as file:
                file.write(decoded)
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f'Failed to decode base64 data URL: {e}') from e
    elif not is_http_url(url):
        url = sanitize_chrome_file_path(url)
        shutil.copy(url, new_path)
    else:
        # SEC-09: refuse egress to loopback / private / link-local / cloud-metadata before any
        # network I/O (SSRF guard); guarded_get re-validates on every redirect hop, so a public
        # host cannot 302 the fetch into a reserved range. Raises a clean ValueError on a block.
        assert_public_url_egress(url)
        try:
            response = guarded_get(url, headers=_HTTP_FETCH_HEADERS, timeout=_HTTP_FETCH_TIMEOUT)
            response.raise_for_status()
            with open(new_path, 'wb') as file:
                file.write(response.content)
        except requests.RequestException as e:
            raise ValueError(f'Can not download this file. Please check your network or the file link. (Error: {e})')
    end_time = time.time()
    logger.info(f'Finished downloading {url} to {new_path}. Time spent: {end_time - start_time} seconds.')
    return new_path


def save_text_to_file(path: str, text: str) -> None:
    with open(path, 'w', encoding='utf-8') as fp:
        fp.write(text)


def read_text_from_file(path: str) -> str:
    try:
        with open(path, 'r', encoding='utf-8') as file:
            file_content = file.read()
    except UnicodeDecodeError:
        print_traceback(is_error=False)
        from charset_normalizer import from_path
        results = from_path(path)
        file_content = str(results.best())
    return file_content


def contains_html_tags(text: str) -> bool:
    pattern = r'<(p|span|div|li|html|script)[^>]*?'
    return bool(re.search(pattern, text))


def get_content_type_by_head_request(path: str) -> str:
    # SEC-09: refuse egress to non-public addresses before the HEAD request (SSRF guard).
    if is_http_url(path):
        assert_public_url_egress(path)
    try:
        response = requests.head(path, headers=_HTTP_FETCH_HEADERS, timeout=5)
        content_type = response.headers.get('Content-Type', '')
        return content_type
    except requests.RequestException:
        return 'unk'


def get_file_type(path: str) -> Literal['pdf', 'docx', 'pptx', 'txt', 'html', 'csv', 'tsv', 'xlsx', 'xls', 'unk']:
    f_type = get_basename_from_url(path).split('.')[-1].lower()
    if f_type in ['pdf', 'docx', 'pptx', 'csv', 'tsv', 'xlsx', 'xls', 'md']:
        # Specially supported file types
        return f_type

    if is_http_url(path):
        # The HTTP header information for the response is obtained by making a HEAD request to the target URL,
        # where the Content-type field usually indicates the Type of Content to be returned
        content_type = get_content_type_by_head_request(path)
        if 'application/pdf' in content_type:
            return 'pdf'
        elif 'application/msword' in content_type:
            return 'docx'

        # Assuming that the URL is HTML by default,
        # because the file downloaded by the request may contain html tags
        return 'html'
    else:
        # Determine by reading local HTML file
        try:
            content = read_text_from_file(path)
        except Exception:
            print_traceback()
            return 'unk'

        if contains_html_tags(content):
            return 'html'
        else:
            return 'txt'


def extract_urls(text: str) -> List[str]:
    pattern = re.compile(r'https?://\S+')
    urls = re.findall(pattern, text)
    return urls


def extract_markdown_urls(md_text: str) -> List[str]:
    pattern = r'!?\[[^\]]*\]\(([^\)]+)\)'
    urls = re.findall(pattern, md_text)
    return urls


def extract_code(text: Union[str, dict]) -> str:
    if isinstance(text, dict):
        return text.get('code', '')

    # Match triple backtick blocks first
    triple_match = re.search(r'```[^\n]*\n(.+?)```', text, re.DOTALL)
    if triple_match:
        text = triple_match.group(1)
    else:
        try:
            text = json5.loads(text)['code']
        except Exception:
            pass
    # If no code blocks found, return original text
    return text


def repair_invalid_json(text: str) -> str:
    """
    Attempt to repair common LLM JSON mistakes before parsing.
    Specifically handles triple-quoted strings and unescaped newlines in values.
    """
    import re

    # 1. Handle triple quotes in values: """content""" -> "content" (with escaped newlines)
    repaired = re.sub(r'(":\s*)"""(.*?)"""(?=[,}\s])',
                      lambda m: m.group(1) + json.dumps(m.group(2).replace('\\n', '\n')).replace('\\\\n', '\\n'),
                      text,
                      flags=re.DOTALL)

    # 2. Handle literal newlines in double-quoted values (very common failure mode)
    def escape_newlines(match):
        prefix = match.group(1)
        content = match.group(2)
        # Escape any literal newlines that shouldn't be there
        return prefix + '"' + content.replace('\n', '\\n') + '"'

    # This regex matches:
    # (:\s*)           -> The colon and optional whitespace before the value
    # "                -> The opening quote
    # ((?:[^"\\]|\\.)*?) -> The content: any char except " or \, OR any escaped char (\.)
    # "                -> The closing quote
    # (?=\s*[,}\]])     -> Lookahead for a delimiter to ensure it's a value end
    repaired = re.sub(r'(:\s*)"((?:[^"\\]|\\.)*?)"(?=\s*[,}\]])', escape_newlines, repaired, flags=re.DOTALL)

    return repaired


def json_loads(text: str) -> Union[dict, str]:
    import json5

    original_text = text.strip()

    # 0. Strip thinking blocks first to avoid them interfering with parsing
    # if they contain {} markers or quotes.
    # CRITICAL: We only strip from the START using anchored regexes.
    # We do this iteratively to handle multiple tags.
    changed = True
    while changed:
        changed = False
        lower_text = original_text.lower()
        if '<think' in lower_text or '<thought' in lower_text:
            new_text = _THINK_BLOCK_RE.sub('', original_text, count=1)
            if new_text != original_text:
                original_text = new_text
                changed = True

        if not changed and ('[think' in lower_text or '[thought' in lower_text):
            new_text = _THINK_BLOCK_BRACKET_RE.sub('', original_text, count=1)
            if new_text != original_text:
                original_text = new_text
                changed = True

    original_text = original_text.strip()
    # 1. Try parsing as-is (handles most cases including those with backticks inside)
    try:
        return json5.loads(original_text)
    except Exception:
        logger.debug('JSON parse attempt 1 failed (direct)')

    # 2. Try stripping markdown code blocks (handles cases where the whole response is wrapped)
    text = original_text
    if '```' in text:
        match = _MARKDOWN_CODE_RE.search(text)
        if match:
            text = match.group(1).strip()
        else:
            text = text.replace('```json', '').replace('```', '').strip()

    try:
        return json5.loads(text)
    except Exception:
        logger.debug('JSON parse attempt 2 failed (markdown strip)')

    # 3. Try repairing common mistakes (triple quotes, literal newlines)
    try:
        repaired = repair_invalid_json(original_text)
        return json5.loads(repaired)
    except Exception:
        logger.debug('JSON parse attempt 3 failed (repair)')

    # 4. Try extracting just the JSON object between the first { and last }
    try:
        start_idx = text.find('{')
        end_idx = text.rfind('}')
        if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
            json_str = text[start_idx:end_idx + 1]
            repaired = repair_invalid_json(json_str)
            # Use repaired string if extraction alone wasn't enough
            try:
                return json5.loads(json_str)
            except Exception:
                return json5.loads(repaired)
    except Exception:
        logger.debug('Failed to parse JSON from extracted block')

    # 5. Try repairing the STRIPPED text as a last resort
    try:
        repaired = repair_invalid_json(text)
        return json5.loads(repaired)
    except Exception:
        logger.debug('Failed to parse JSON after repair')

    # 6. Return stripped original text as string fallback (for non-JSON input)
    return text.strip()


class PydanticJSONEncoder(json.JSONEncoder):

    def default(self, obj):
        if isinstance(obj, BaseModel):
            return obj.model_dump()
        return super().default(obj)


def json_dumps_pretty(obj: dict, ensure_ascii=False, indent=2, **kwargs) -> str:
    return json.dumps(obj, ensure_ascii=ensure_ascii, indent=indent, cls=PydanticJSONEncoder, **kwargs)


def json_dumps_compact(obj: dict, ensure_ascii=False, indent=None, **kwargs) -> str:
    return json.dumps(obj, ensure_ascii=ensure_ascii, indent=indent, cls=PydanticJSONEncoder, **kwargs)


def coerce_content_item(item) -> ContentItem:
    """Return one content-list entry as a ``ContentItem``.

    ``Message.content`` is typed ``Union[str, List[ContentItem]]``, but a list can be
    mutated in place after validation (``msg.content.append(...)``), so a raw dict can
    sneak in without pydantic re-validating it. Every LLM adapter calls
    ``item.get_type_and_value()``, so such a dict would abort the whole LLM call with
    ``AttributeError`` and (worse) repeat on every retry. Coerce instead: a dict with a
    single content field becomes a real ``ContentItem``; anything unrecognizable degrades
    to a text item carrying its string form (recoverable, never fatal).

    Extra keys (the OpenAI-style ``type`` discriminator, provider metadata) are dropped
    because ``ContentItem`` only takes the content fields it declares.
    """
    if isinstance(item, ContentItem):
        return item
    if isinstance(item, str):
        return ContentItem(text=item)
    if isinstance(item, dict):
        payload = {k: v for k, v in item.items() if k in _CONTENT_ITEM_FIELDS}
        try:
            return ContentItem(**payload)
        except (TypeError, ValueError):
            logger.warning('coerce_content_item: unrecognized content dict %s — degrading to text',
                           str(item)[:160])
            return ContentItem(text=str(item))
    return ContentItem(text=getattr(item, 'text', None) or str(item))


def format_as_multimodal_message(
    msg: Message,
    add_upload_info: bool,
    add_multimodel_upload_info: bool,
    add_audio_upload_info: bool,
    lang: Literal['auto', 'en', 'zh'] = 'auto',
) -> Message:
    assert msg.role in (USER, ASSISTANT, SYSTEM, FUNCTION)
    content: List[ContentItem] = []
    if isinstance(msg.content, str):  # if text content
        content = [ContentItem(text=msg.content)]
    elif isinstance(msg.content, list):  # if multimodal content
        files = []
        for item in msg.content:
            item = coerce_content_item(item)
            k, v = item.get_type_and_value()
            if k in ('text', 'image', 'audio', 'video'):
                content.append(item)
            if k == 'file':
                # Move 'file' out of 'content' since it's not natively supported by models
                files.append((v, k))
            if add_multimodel_upload_info and k in ('image', 'video'):
                # Indicate the image name
                if isinstance(v, str):
                    files.append((v, k))
                elif isinstance(v, list):
                    for _v in v:
                        files.append((_v, k))
                else:
                    raise TypeError

            if add_audio_upload_info and k == 'audio':
                if isinstance(v, str):
                    files.append((v, k))
                elif isinstance(v, dict):
                    files.append((v['data'], k))
                else:
                    raise TypeError

        if add_upload_info and files and (msg.role in (SYSTEM, USER, ASSISTANT, FUNCTION)):
            if lang == 'auto':
                has_zh = has_chinese_chars(msg)
            else:
                has_zh = (lang == 'zh')
            upload = []
            for f, k in [(get_basename_from_url(f), k) for f, k in files]:
                if k == 'image':
                    if has_zh:
                        upload.append(f'![图片]({f})')
                    else:
                        upload.append(f'![image]({f})')
                elif k == 'video':
                    if has_zh:
                        upload.append(f'![视频]({f})')
                    else:
                        upload.append(f'![video]({f})')
                elif k == 'audio':
                    if has_zh:
                        upload.append(f'![音频]({f})')
                    else:
                        upload.append(f'![audio]({f})')
                else:
                    if has_zh:
                        upload.append(f'[文件]({f})')
                    else:
                        upload.append(f'[file]({f})')
            if upload:
                upload = ' '.join(upload)
                if msg.role in (SYSTEM, USER):
                    if has_zh:
                        upload = f'（上传了 {upload}）'
                    else:
                        upload = f'(Uploaded {upload}) '
                # Check and avoid adding duplicate upload info
                upload_info_already_added = False
                for item in content:
                    if item.text and (upload in item.text):
                        upload_info_already_added = True
                if not upload_info_already_added and upload:
                    # Preserve existing multimodal items; prepend upload info
                    content.insert(0, ContentItem(text=upload))
    else:
        raise TypeError
    msg = Message(role=msg.role,
                  content=content,
                  reasoning_content=msg.reasoning_content,
                  reasoning_blocks=msg.reasoning_blocks,
                  thought_signature=msg.thought_signature,
                  name=msg.name if msg.role == FUNCTION else None,
                  function_call=msg.function_call,
                  extra=msg.extra)
    return msg


def format_as_text_message(
    msg: Message,
    add_upload_info: bool,
    lang: Literal['auto', 'en', 'zh'] = 'auto',
) -> Message:
    msg = format_as_multimodal_message(msg,
                                       add_upload_info=add_upload_info,
                                       add_multimodel_upload_info=add_upload_info,
                                       add_audio_upload_info=add_upload_info,
                                       lang=lang)
    text = ''
    for item in msg.content:
        if item.type == 'text':
            text += item.value
        elif item.type == 'image':
            caption = getattr(item, 'caption', None) or (item.get('caption') if isinstance(item, dict) else None)
            if caption:
                text += f'[Image: {caption}]'
            else:
                text += '[Image]'
        elif item.type == 'audio':
            text += '[Audio]'
        elif item.type == 'video':
            text += '[Video]'
    msg.content = text
    return msg


def save_audio_to_file(base_64: str, file_name: str):
    wav_bytes = base64.b64decode(base_64)
    audio_np = np.frombuffer(wav_bytes, dtype=np.int16)
    sf.write(file_name, audio_np, samplerate=24000)


def _msg_field_or_extra(msg, field_name):
    """Extract a field from msg, checking direct attribute/dict key first, then the extra dict.

    Shared helper for accessing message fields that may live on the message directly
    or nested inside an 'extra' dict (common for non-schema fields like tool_calls).

    Args:
        msg: Message object or dict with message fields.
        field_name: Field name to look up.

    Returns:
        Field value, or None if not found.
    """
    if isinstance(msg, dict):
        val = msg.get(field_name)
        if val is None and 'extra' in msg and isinstance(msg['extra'], dict):
            val = msg['extra'].get(field_name)
        return val
    else:
        val = getattr(msg, field_name, None)
        # Also check extra dict on Message objects for non-schema fields like tool_calls
        if val is None:
            extra = getattr(msg, 'extra', None)
            if isinstance(extra, dict):
                val = extra.get(field_name)
        return val


def _format_tool_calls_for_text(msg):
    """Format function_call and tool_calls from an assistant message into readable text.

    Shared helper used by both extract_text_from_message() and agent_invoker._format_messages_for_summary().
    Handles dict and Message objects, legacy function_call and modern tool_calls array formats.
    Arguments exceeding MAX_FC_ARGS_LEN are truncated to prevent context blowup.

    Args:
        msg: Message object or dict with message fields.

    Returns:
        Formatted text like "[TOOL CALL: name(args)]" or empty string if no tool calls found.
    """
    # Check legacy single function_call (takes highest priority)
    fc = _msg_field_or_extra(msg, 'function_call')

    if fc is not None:
        if isinstance(fc, dict):
            fc_name = fc.get('name', 'unknown')
            fc_args = fc.get('arguments', '')
        else:
            fc_name = getattr(fc, 'name', 'unknown')
            fc_args = getattr(fc, 'arguments', '')

        # Truncate large arguments to avoid context blowup
        if isinstance(fc_args, str) and len(fc_args) > MAX_FC_ARGS_LEN:
            fc_args = fc_args[:MAX_FC_ARGS_LEN] + '... [TRUNCATED]'

        return f"[TOOL CALL: {fc_name}({fc_args})]"

    # Check modern tool_calls array
    tc = _msg_field_or_extra(msg, 'tool_calls')

    if tc is not None and isinstance(tc, list) and len(tc) > 0:
        call_parts = []
        for tc_item in tc:
            # Extract function name and arguments from dict or object
            if isinstance(tc_item, dict):
                tc_func = tc_item.get('function', {})
                if isinstance(tc_func, dict):
                    tc_name = tc_func.get('name', 'unknown')
                    tc_args = tc_func.get('arguments', '')
                else:
                    tc_name = getattr(tc_func, 'name', 'unknown')
                    tc_args = getattr(tc_func, 'arguments', '')
            elif hasattr(tc_item, 'function'):
                tc_func = tc_item.function
                if hasattr(tc_func, 'name'):
                    tc_name = tc_func.name
                    tc_args = tc_func.arguments if hasattr(tc_func, 'arguments') else ''
                else:
                    tc_name = 'unknown'
                    tc_args = ''
            else:
                tc_name = 'unknown'
                tc_args = ''

            # Truncate large arguments to avoid context blowup
            if isinstance(tc_args, str) and len(tc_args) > MAX_FC_ARGS_LEN:
                tc_args = tc_args[:MAX_FC_ARGS_LEN] + '... [TRUNCATED]'

            call_parts.append(f"[TOOL CALL: {tc_name}({tc_args})]")

        return '\n'.join(call_parts)

    return ''


def _reasoning_to_text(rc, truncate=True) -> str:
    """Convert reasoning_content to a text string, handling both str and list (multi-modal) types.

    Args:
        rc: reasoning_content value — can be a string or a list of ContentItems.
        truncate: If True, truncate output at MAX_FC_ARGS_LEN to prevent context blowup.

    Returns:
        Plain text string (empty if no reasoning content found).
    """
    # Handle None/missing gracefully
    if not rc and rc != '':
        return ''

    if isinstance(rc, str):
        result = rc.strip()
    elif isinstance(rc, list):
        parts = []
        for item in rc:
            if isinstance(item, dict):
                text = item.get('text', '') or ''
            else:
                text = getattr(item, 'text', None) or ''
            if text:
                parts.append(str(text))
        result = ' '.join(parts).strip() if parts else ''
    else:
        result = rc

    # Truncate to prevent context blowup (same limit as function_call args)
    if truncate and isinstance(result, str) and len(result) > MAX_FC_ARGS_LEN:
        result = result[:MAX_FC_ARGS_LEN] + '... [TRUNCATED]'

    return result


def extract_text_from_message(
    msg: Union[Message, dict, list, bool, None],
    add_upload_info: bool,
    lang: Literal['auto', 'en', 'zh'] = 'auto',
) -> str:
    """Extract text content from a message with defensive type checking.

    BUG FIX: Handle unexpected types (especially booleans and lists) that may leak into
    conversation history via JSON parsing or logger recovery paths.

    Args:
        msg: Message object, dict, list, bool, or None (defensive handling).
        add_upload_info: Whether to include upload info in text.
        lang: Language for formatting ('auto', 'en', 'zh').

    Returns:
        Extracted text content, or empty string for unexpected types.
    """
    from agent_cascade.log import logger

    # Handle None gracefully (defensive check)
    if msg is None:
        logger.debug('extract_text_from_message received None (returning empty)')
        return ''

    # Handle list values gracefully (defensive check)
    if isinstance(msg, list):
        logger.debug(f"extract_text_from_message received a list (returning empty): {str(msg)[:50]}")
        return ''

    # Handle boolean values gracefully (defensive check - must come before generic isinstance checks since bool is a subclass of int)
    if isinstance(msg, bool):
        logger.debug(f"extract_text_from_message received a bool (returning empty): {msg}")
        return ''

    # Handle dict by converting to Message
    if isinstance(msg, dict):
        msg = Message(**msg)

    # Now msg should be a Message object - extract content safely
    if not msg_has_field(msg, 'content'):
        logger.debug(f"extract_text_from_message: message has no 'content' attribute: {type(msg)}")
        return ''

    if isinstance(msg.content, list):
        text = format_as_text_message(msg, add_upload_info=add_upload_info, lang=lang).content
    elif isinstance(msg.content, str):
        text = msg.content
    else:
        # Handle other unexpected content types gracefully instead of raising
        logger.debug(f"extract_text_from_message: unexpected content type {type(msg.content).__name__}")
        return ''

    # For assistant messages with empty/missing text, check reasoning first, then tool calls
    if not text.strip() and msg.role == 'assistant':
        # Check reasoning_content (OpenAI-style thinking/reasoning field)
        rc = _msg_field_or_extra(msg, 'reasoning_content')
        rc_text = _reasoning_to_text(rc)
        if rc_text:
            text = f"[THOUGHT: {rc_text}]"
        else:
            # Fall back to tool calls
            text = _format_tool_calls_for_text(msg)

    return text.strip()


def _get_msg_content(msg):
    """Extract content from a message, handling both Message objects and dicts.

    Returns the content attribute/value, or None if not present.
    """
    if isinstance(msg, dict):
        return msg.get('content')
    return getattr(msg, 'content', None)


def _get_item_attr(item, attr_name: str):
    """Extract an attribute from a ContentItem object or dict."""
    if isinstance(item, dict):
        return item.get(attr_name)
    return getattr(item, attr_name, None)


def _content_item_has_visible_text(item) -> bool:
    """Return True if a multimodal content item renders as visible text.

    Used by get_message_stats to decide whether extract_text_from_message will surface
    reasoning/tool_calls as display text (only when the visible content is empty). A text
    item counts only if its text is non-blank; media items (image/audio/video/file) always
    count because format_as_text_message renders them as placeholders like '[Image]'.
    Handles both ContentItem objects and plain dicts.
    """
    text = _get_item_attr(item, 'text')
    if isinstance(text, str) and text.strip():
        return True
    # Any non-text content type renders a placeholder → visible text is non-empty.
    for media in ('image', 'file', 'audio', 'video'):
        if _get_item_attr(item, media):
            return True
    return False


def extract_files_from_messages(messages: List[Union[dict, Message]], include_images: bool) -> List[str]:
    files = []
    for msg in messages:
        content = _get_msg_content(msg)
        if isinstance(content, list):
            for item in content:
                file_val = _get_item_attr(item, 'file')
                if file_val and file_val not in files:
                    files.append(file_val)
                if include_images:
                    image_val = _get_item_attr(item, 'image')
                    if image_val and image_val not in files:
                        files.append(image_val)
    return files


def extract_images_from_messages(messages: List[Union[dict, Message]]) -> List[str]:
    images = []
    for msg in messages:
        content = _get_msg_content(msg)
        if isinstance(content, list):
            for item in content:
                image_val = _get_item_attr(item, 'image')
                if image_val and image_val not in images:
                    images.append(image_val)
    return images


def merge_generate_cfgs(base_generate_cfg: Optional[dict], new_generate_cfg: Optional[dict]) -> dict:
    generate_cfg: dict = copy.deepcopy(base_generate_cfg or {})
    if new_generate_cfg:
        for k, v in new_generate_cfg.items():
            if k == 'stop':
                stop = generate_cfg.get('stop', [])
                stop = stop + [s for s in v if s not in stop]
                generate_cfg['stop'] = stop
            else:
                generate_cfg[k] = v
    return generate_cfg


def build_text_completion_prompt(
    messages: List[Message],
    allow_special: bool = False,
    default_system: str = DEFAULT_SYSTEM_MESSAGE,
) -> str:
    logger.warning('Support for `build_text_completion_prompt` is deprecated. '
                   'Please use `tokenizer.apply_chat_template(...)` instead to construct the prompt from messages.')

    im_start = '<|im_start|>'
    im_end = '<|im_end|>'

    if messages and messages[0].role == SYSTEM:
        sys = messages[0].content
        assert isinstance(sys, str)
        prompt = f'{im_start}{SYSTEM}\n{sys}{im_end}'
        messages = messages[1:]
    elif default_system:
        prompt = f'{im_start}{SYSTEM}\n{default_system}{im_end}'
    else:
        prompt = ''

    # Make sure we are completing the chat in the tone of the assistant
    if messages[-1].role != ASSISTANT:
        messages = messages + [Message(ASSISTANT, '')]

    for msg in messages:
        assert isinstance(msg.content, str)
        content = msg.content
        if allow_special:
            assert msg.role in (USER, ASSISTANT, SYSTEM, FUNCTION)
            if msg.function_call:
                assert msg.role == ASSISTANT
                tool_call = msg.function_call.arguments
                try:
                    tool_call = {'name': msg.function_call.name, 'arguments': json.loads(tool_call)}
                    tool_call = json.dumps(tool_call, ensure_ascii=False, indent=2)
                except json.decoder.JSONDecodeError:
                    tool_call = '{"name": "' + msg.function_call.name + '", "arguments": ' + tool_call + '}'
                if content:
                    content += '\n'
                content += f'<tool_call>\n{tool_call}\n</tool_call>'
        else:
            assert msg.role in (USER, ASSISTANT)
            assert msg.function_call is None
        if prompt:
            prompt += '\n'
        prompt += f'{im_start}{msg.role}\n{content}{im_end}'

    assert prompt.endswith(im_end)
    prompt = prompt[:-len(im_end)]
    return prompt


def encode_image_as_base64(path: str, max_short_side_length: int = -1) -> str:
    from PIL import Image
    image = Image.open(path)

    if (max_short_side_length > 0) and (min(image.size) > max_short_side_length):
        ori_size = image.size
        image = resize_image(image, short_side_length=max_short_side_length)
        logger.debug(f'Image "{path}" resized from {ori_size} to {image.size}.')

    image = image.convert(mode='RGB')
    buffered = BytesIO()
    image.save(buffered, format='JPEG')
    return 'data:image/jpeg;base64,' + base64.b64encode(buffered.getvalue()).decode('utf-8')


def encode_audio_as_base64(path: str) -> str:
    """Encode an audio file as PURE base64 (no data-URI prefix).

    The OpenAI-compatible ``input_audio`` part expects ``{'data': <pure b64>,
    'format': <ext>}``; the ``format`` is derived from the original path's
    extension by the caller (qwenvl_oai) before this rewrite drops the path.
    """
    with open(path, 'rb') as audio_file:
        return base64.b64encode(audio_file.read()).decode('utf-8')


# Containers llama.cpp's MiniAudio audio decoder supports in the omni build
# (wav/mp3/flac; Vorbis/ogg, M4A/AAC and OPUS are NOT decodable). The omni server
# IGNORES the input_audio 'format' field and sniffs the raw bytes, so audio we
# forward must actually BE one of these containers. Single source of truth for the
# accept/transcode decision and the byte-magic sniff below.
_DECODABLE_AUDIO_EXTS = frozenset({'wav', 'mp3', 'flac'})

# Decodable payloads at or below this size are forwarded verbatim; larger ones are
# re-encoded to 16 kHz mono MP3 because full-fidelity containers (e.g. acemusic WAVs,
# tens of MB) bloat the request body enough to stall the request forwarder.
_AUDIO_PASSTHROUGH_MAX_BYTES = 1024 * 1024


def _sniff_audio_container(raw: bytes) -> Optional[str]:
    """Sniff raw audio bytes for a MiniAudio-decodable container, or None.

    Only the pass-through (already-decodable) containers are recognised — a hit lets
    a file whose declared ``format`` is missing or wrong still be forwarded verbatim
    (the server sniffs the bytes). Non-decodable containers deliberately return None:
    they are normalised by :func:`normalize_audio_to_mp3` via ffmpeg, not sniffed.
    """
    if raw[:4] == b'RIFF' and raw[8:12] == b'WAVE':
        return 'wav'
    if raw[:3] == b'ID3':
        return 'mp3'
    # MPEG frame sync: 11 set bits (0xFF + top 3 bits of the next byte set).
    if len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0:
        return 'mp3'
    if raw[:4] == b'fLaC':
        return 'flac'
    return None


def normalize_audio_to_mp3(raw: bytes, fmt: Optional[str]) -> Tuple[str, str]:
    """Normalise an audio payload to a container the omni server can decode.

    The LFM3-Omni / llama.cpp omni server decodes audio via MiniAudio, which supports
    ONLY wav/mp3/flac in this build and IGNORES the ``input_audio`` ``format`` field —
    it sniffs the raw bytes. AC's accepted audio vocabulary also contains ogg/m4a/opus,
    whose bytes the server cannot decode, so the model silently receives no usable
    audio. Decodable containers (declared in :data:`_DECODABLE_AUDIO_EXTS`, or sniffed
    from the bytes) are returned unchanged as long as they fit within
    :data:`_AUDIO_PASSTHROUGH_MAX_BYTES`; larger ones are re-encoded to 16 kHz mono MP3
    so full-fidelity payloads cannot bloat the request body. Anything else
    that carries a *known* container name is transcoded to 16 kHz mono MP3 via system
    ``ffmpeg``. When no container can be identified at all (no format and no decodable
    byte magic) the bytes are forwarded unchanged — the best-effort shape today's
    untagged callers rely on; ffmpeg cannot safely transcode unidentified data.

    Args:
        raw: The decoded audio bytes.
        fmt: The declared container extension (from a path extension or MIME subtype),
             may be None/empty for an untagged data-URI or extensionless local path.

    Returns:
        ``(pure_base64, fmt_out)`` where ``pure_base64`` is the (possibly re-encoded)
        container's base64 with no ``data:`` prefix, and ``fmt_out`` is the resulting
        container extension ('mp3' after a transcode; may be None when unidentifiable).

    Raises:
        ModelServiceError: A transcode is required but ``ffmpeg`` is unavailable or the
            ffmpeg process fails / times out / produces no output, so the caller's
            existing except-branch degrades to a text error instead of forwarding
            undecodable bytes.
    """
    norm_fmt = (fmt or '').strip().lower().lstrip('.')
    sniffed = _sniff_audio_container(raw)
    if norm_fmt in _DECODABLE_AUDIO_EXTS or sniffed in _DECODABLE_AUDIO_EXTS:
        # Declared ext wins only when itself decodable; otherwise the sniffed container
        # labels the payload (matches the pre-merge two-branch semantics).
        decodable_fmt = norm_fmt if norm_fmt in _DECODABLE_AUDIO_EXTS else sniffed
        if len(raw) <= _AUDIO_PASSTHROUGH_MAX_BYTES:
            return base64.b64encode(raw).decode('utf-8'), decodable_fmt
        # Oversized decodable payload -> re-encode below instead of forwarding verbatim.
        norm_fmt = decodable_fmt
    if not norm_fmt:
        # No container identity at all -> forward verbatim (preserves the untagged /
        # extensionless shape; we cannot safely pick a transcode for unknown bytes).
        logger.debug('Audio payload has no container identity (no extension and no decodable '
                     'byte magic); forwarding verbatim — cannot transcode unidentified bytes.')
        return base64.b64encode(raw).decode('utf-8'), fmt or None

    # Imported lazily: utils.py is imported by the llm package, so a top-level import
    # of the exception would create a circular import.
    from agent_cascade.llm.base import ModelServiceError
    err_msg = (f"audio container '{fmt or 'unknown'}' cannot be normalized to a "
               'decodable format (ffmpeg unavailable or transcode failed)')
    if shutil.which('ffmpeg') is None:
        raise ModelServiceError(err_msg)

    tmp_dir = tempfile.mkdtemp(prefix='ac_audio_')
    in_path = os.path.join(tmp_dir, f'input.{norm_fmt or 'bin'}')
    out_path = os.path.join(tmp_dir, 'output.mp3')
    try:
        with open(in_path, 'wb') as in_file:
            in_file.write(raw)
        cmd = ['ffmpeg', '-y', '-i', in_path, '-ar', '16000', '-ac', '1', '-c:a', 'libmp3lame', out_path]
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=60)
        except subprocess.TimeoutExpired as e:
            raise ModelServiceError(err_msg) from e
        if (result.returncode != 0 or not os.path.exists(out_path) or not os.path.getsize(out_path)):
            raise ModelServiceError(err_msg)
        with open(out_path, 'rb') as out_file:
            mp3 = out_file.read()
        return base64.b64encode(mp3).decode('utf-8'), 'mp3'
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# Default MIME for an untagged or unknown video extension. Shared with
# qwenvl_oai._tag_video_data_uri so the untagged-data-URI fallback labels the
# same container as the local-encode path.
_DEFAULT_VIDEO_MIME = 'video/mp4'

# Video container extension -> MIME type for the data-URI prefix. Unknown or
# missing extensions fall back to _DEFAULT_VIDEO_MIME (the shape the probe
# confirmed). Keys track media_utils._MEDIA_EXTS_BY_MODALITY['video'].
_VIDEO_MIME_BY_EXT = {
    'mp4': 'video/mp4',
    'webm': 'video/webm',
    'mov': 'video/quicktime',
    'm4v': 'video/x-m4v',
    'mkv': 'video/x-matroska',
    'avi': 'video/x-msvideo',
}


def encode_video_as_base64(path: str) -> str:
    """Encode a video file as a MIME-tagged data-URI (``data:video/<mime>;base64,<b64>``).

    The ``video_url`` part expects a MIME-tagged data-URI; the MIME is derived
    from the file extension via :data:`_VIDEO_MIME_BY_EXT`.
    """
    ext = os.path.splitext(path)[1].lower().lstrip('.')
    mime = _VIDEO_MIME_BY_EXT.get(ext, _DEFAULT_VIDEO_MIME)
    with open(path, 'rb') as video_file:
        return f'data:{mime};base64,' + base64.b64encode(video_file.read()).decode('utf-8')


def load_image_from_base64(image_base64: Union[bytes, str]):
    from PIL import Image
    image = Image.open(BytesIO(base64.b64decode(image_base64)))
    image.load()
    return image


def _resized_dims(width: int, height: int, short_side_length: int) -> Tuple[int, int]:
    """Compute the dimensions actually sent after the short-side downscale rule.

    Single source of truth for the resize rule, used directly by `resize_image` and `save_image_to_media`
    (via a lazy import), and by `estimate_image_tokens` through `_tokens_from_size`; `encode_image_as_base64`
    shares it only indirectly, through `resize_image` — it keeps its own `min(image.size) > max_short_side_length`
    guard before delegating. Keeping one implementation prevents the token estimate from drifting from what is sent.
    The image is downscaled ONLY when min(width, height) is STRICTLY greater than short_side_length;
    the short side is set to short_side_length and the long side scaled proportionally with int()
    truncation via the same width<=height branch. Returns the original dimensions unchanged when no
    downscale is required (including short_side_length <= 0).
    """
    if short_side_length <= 0 or min(width, height) <= short_side_length:
        return width, height
    if width <= height:
        return short_side_length, int((short_side_length / width) * height)
    return int((short_side_length / height) * width), short_side_length


def resize_image(img, short_side_length: int = IMAGE_MAX_SHORT_SIDE):
    from PIL import Image
    assert isinstance(img, Image.Image)

    new_size = _resized_dims(img.size[0], img.size[1], short_side_length)
    if new_size == img.size:
        return img

    resized_img = img.resize(new_size, resample=Image.Resampling.BILINEAR)
    return resized_img


def _read_image_size(image_ref: str) -> Optional[Tuple[int, int]]:
    """Read an image's pixel dimensions without a full decode, for any source type.

    Returns the (width, height) tuple, or None when dimensions cannot be read so the caller
    falls back to the flat estimate. Handles:
      1. data:image/...;base64,... -> bounded base64 decode (guarded by MAX_DATA_URL_SIZE), then a
         PIL header read; the decode materializes the (<=50 MB) payload, so this is real bounded work
         per uncached image and runs only on message-cache misses — the get_message_stats LRU keeps
         it off the steady-state tick path;
       2. local path / file:// URL -> sanitize_chrome_file_path() + lazy PIL header read (no decode);
      3. http(s) URL -> None (never fetched from the token-estimation hot path);
      4. missing / unreadable / malformed -> None.
    """
    if not image_ref or not isinstance(image_ref, str):
        return None

    # Remote URL: fetching would block every state tick and is a security/perf risk.
    if is_http_url(image_ref):
        return None

    # data:image/...;base64,... — decode a bounded amount, then read only the header.
    if image_ref[:5].lower() == 'data:':
        try:
            header, b64_data = image_ref.split(',', 1)
            if ';base64' not in header.lower():
                return None
            # Bound the decoded size before touching it (same guard as save_url_to_local_work_dir).
            if (len(b64_data) * 3) // 4 > MAX_DATA_URL_SIZE:
                return None
            from PIL import Image
            with Image.open(BytesIO(base64.b64decode(b64_data))) as img:
                return img.size
        except Exception:
            return None

    # Local path / file:// URL.
    try:
        from PIL import Image
        with Image.open(sanitize_chrome_file_path(image_ref)) as img:
            return img.size
    except Exception:
        return None


def _tokens_from_size(width: int, height: int) -> int:
    """Qwen3-VL vision tokens for an image of the given pixel dimensions.

    Applies the same short-side downscale the wire path uses (via _resized_dims + IMAGE_MAX_SHORT_SIDE),
    then counts 32px vision cells. Rounding is HALF-UP via integer math — NOT math.ceil (which
    overcounts e.g. 1000 -> 32 cells instead of 31) and NOT Python round() (banker's rounding
    undercounts 1040 -> 32 instead of 33). The +2 is the vision start/end marker overhead; IMAGE_TOKEN_MIN
    is the observed floor for tiny images.
    """
    width, height = _resized_dims(width, height, IMAGE_MAX_SHORT_SIDE)
    patch = IMAGE_TOKEN_PATCH_SIZE
    grid_w = (width + patch // 2) // patch
    grid_h = (height + patch // 2) // patch
    return max(IMAGE_TOKEN_MIN, grid_w * grid_h + 2)


def estimate_image_tokens(image_ref: str) -> int:
    """Estimate the vision-token cost of one image from its pixel dimensions.

    Reads the image's dimensions for any source type (data URI, local path, file:// URL) via
    _read_image_size, applies the shared short-side resize rule, and returns the Qwen3-VL cell count
    via _tokens_from_size. Returns the flat IMAGE_TOKEN_ESTIMATE fallback whenever dimensions
    cannot be read (remote http(s) URL, missing file, malformed data URI, non-string ref) so behavior
    degrades gracefully. This runs on the get_message_stats hot path, so it uses only a lazy PIL
    header read (no full pixel decode) and never fetches remote URLs.
    """
    size = _read_image_size(image_ref)
    if size is None:
        return IMAGE_TOKEN_ESTIMATE
    return _tokens_from_size(size[0], size[1])


def _image_signature(image_refs: List[str]) -> str:
    """Cheap fingerprint of structured image references for the message cache key.

    Two messages with identical text and the same image COUNT but different images must not share
    a cached token count (BUG_0137 cache-key defect). Uses the path for local/file:// refs and
    (length + trailing 80 chars) for data URIs, so a multi-MB base64 payload is never re-hashed on
    every stream tick. This is a probabilistic fingerprint, not a collision-free key: two distinct
    data URIs sharing the same length AND identical trailing 80 chars would collide. That is an
    acceptable tradeoff for a token-estimate cache (not a correctness/security key) and is vanishingly
    unlikely for real images, but it is not guaranteed unique. A local path is likewise keyed on its
    string only, so if the SAME path is re-saved with different pixels between ticks the cached count
    can go stale; this is rare because media paths use unique generated filenames and are normally
    immutable.
    """
    parts = []
    for ref in image_refs:
        if isinstance(ref, str) and ref[:5].lower() == 'data:':
            parts.append(f'data:{len(ref)}:{ref[-80:]}')
        else:
            parts.append(str(ref))
    return hashlib.md5('\x00'.join(parts).encode('utf-8', errors='replace')).hexdigest()[:16]



def get_last_usr_msg_idx(messages: List[Union[dict, Message]]) -> int:
    i = len(messages) - 1
    while (i >= 0) and (messages[i]['role'] != 'user'):
        i -= 1
    assert i >= 0, messages
    assert messages[i]['role'] == 'user'
    return i


def rm_default_system(messages: List[Message]) -> List[Message]:
    if len(messages) > 1 and messages[0].role == SYSTEM:
        if isinstance(messages[0].content, str):
            if messages[0].content.strip() == DEFAULT_SYSTEM_MESSAGE:
                return messages[1:]
            else:
                return messages
        elif isinstance(messages[0].content, list):
            if len(messages[0].content) == 1 and messages[0].content[0].text.strip() == DEFAULT_SYSTEM_MESSAGE:
                return messages[1:]
            else:
                return messages
        else:
            raise TypeError
    else:
        return messages


def estimate_functions_tokens(functions) -> int:
    """Estimate tokens of the serialized tool-schema payload sent as `tools=`.

    Mirrors the wire format used by the OpenAI-compatible backends
    (``[{'type': 'function', 'function': f} for f in functions]``, see
    llm/function_calling.py / llm/base.py raw_chat) and counts the dumped JSON with the
    same tokenizer as get_message_stats. Counts each schema once — the per-schema wrapper
    envelope overhead is folded into the JSON text (noise relative to schema size; this is
    a margin estimate, and the server-reported n_prompt_tokens remains the authority in
    the A1/A2 gate whenever available).

    Returns 0 on empty/None input or any failure (fail-soft contract: callers must never
    crash an estimation path because of an undumpable schema).
    """
    if not functions:
        return 0
    try:
        from agent_cascade.utils.tokenization_qwen import count_tokens as qwen_count
        wire = [{'type': 'function', 'function': f} for f in functions]
        return int(qwen_count(json.dumps(wire, ensure_ascii=False)))
    except Exception:
        return 0


def _tool_calls_wire_json(msg) -> str:
    """Serialize an assistant message's tool calls to the JSON wire format actually
    sent to the API (mirrors BaseChatModel._conv_agent_cascade_messages_to_oai).

    Handles both the legacy single ``function_call`` field and the modern
    ``tool_calls`` array. Returns '' when there are no tool calls, or a JSON string
    of the form ``[{'id':..., 'type':'function', 'function':{'name':..., 'arguments':...}}]``.

    Used only for token estimation (never for display). Fail-soft: returns '' on any
    serialization error so an undumpable call can never crash the estimator.
    """
    try:
        # Legacy single function_call takes priority — this mirrors the wire converter
        # (base.py only reads function_call; a well-formed message has at most one of the
        # two fields, so falling through to tool_calls only happens when function_call is
        # absent). Using elif avoids double-counting a malformed message that carries both.
        fc = _msg_field_or_extra(msg, 'function_call')
        if fc is not None:
            if isinstance(fc, dict):
                fc_name = fc.get('name', '')
                fc_args = fc.get('arguments', '')
            else:
                fc_name = getattr(fc, 'name', '')
                fc_args = getattr(fc, 'arguments', '')
            extra = _msg_field_or_extra(msg, 'extra') or {}
            fid = (extra.get('function_id', '1') if isinstance(extra, dict) else '1')
            calls = [{'id': fid, 'type': 'function', 'function': {'name': fc_name, 'arguments': fc_args}}]
        else:
            # Modern tool_calls array
            tc = _msg_field_or_extra(msg, 'tool_calls')
            calls = []
            if isinstance(tc, list):
                for i, item in enumerate(tc):
                    if isinstance(item, dict):
                        cid = item.get('id', str(i + 1))
                        cfunc = item.get('function', {}) or {}
                        cname = cfunc.get('name', '')
                        cargs = cfunc.get('arguments', '')
                    else:
                        cid = getattr(item, 'id', None) or str(i + 1)
                        cfunc = getattr(item, 'function', None)
                        if cfunc is not None:
                            cname = getattr(cfunc, 'name', '')
                            cargs = getattr(cfunc, 'arguments', '')
                        else:
                            cname, cargs = '', ''
                    calls.append({'id': cid, 'type': 'function', 'function': {'name': cname, 'arguments': cargs}})

        if not calls:
            return ''
        return json.dumps(calls, ensure_ascii=False)
    except Exception:
        return ''


def _ensure_msg_stats_cache() -> 'OrderedDict':
    """Return the module-level LRU for message stats, initializing it on first use.

    Shared by every branch of get_message_stats (fc_wire early-return and main path)
    so the initialization lives in exactly one place.
    """
    if not hasattr(get_message_stats, '_msg_stats'):
        get_message_stats._msg_stats = OrderedDict()
        get_message_stats._cache_max_size = 512
    return get_message_stats._msg_stats


def get_message_stats(msg: Union[Message, dict, list, bool, None]) -> dict:
    """Return tokens and words for a message with consistency.
    Uses logic aligned with BaseChatModel._truncate_input_messages_roughly.

    BUG FIX: Handle unexpected list objects, boolean values, and None in messages list gracefully.
    When a raw list, bool, or None ends up in the conversation (instead of Message/dict),
    use defensive attribute access to prevent AttributeError.

    Args:
        msg: Can be a Message object, dict, list, bool, or None (for graceful handling).

    Returns:
        Dictionary with 'tokens' and 'words' counts. Returns zeros for unexpected types.
    """
    from agent_cascade.log import logger
    from agent_cascade.utils.tokenization_qwen import count_tokens as qwen_count

    # Handle None gracefully (defensive check)
    if msg is None:
        logger.debug('get_message_stats received None (skipping)')
        return {'tokens': 0, 'words': 0}

    if isinstance(msg, dict):
        if '_tokens' in msg and '_words' in msg:
            return {'tokens': msg['_tokens'], 'words': msg['_words']}
        role = msg.get(ROLE, '')
        function_call = msg.get('function_call')
        if role == ASSISTANT and function_call:
            # Count tool call in the JSON wire format actually sent to the API
            # (not Python repr), plus any reasoning_content which is always shipped.
            text = _tool_calls_wire_json(msg)
            rc_text = _reasoning_to_text(_msg_field_or_extra(msg, 'reasoning_content'), truncate=False)
            if rc_text:
                text = f'{text}\n{rc_text}'
            # Also count content if present (defensive: malformed messages may have both)
            fc_content = msg.get('content', '')
            if fc_content and str(fc_content).strip():
                text = f'{text}\n{fc_content}'
            stats = {'tokens': qwen_count(text) + CHAT_TEMPLATE_TOKEN_OVERHEAD, 'words': len(text.split())}
            msg['_tokens'] = stats['tokens']
            msg['_words'] = stats['words']
            return stats
        msg_obj = Message(**msg)
        is_dict = True
    elif isinstance(msg, list):
        # BUG FIX: Handle unexpected list objects gracefully
        # This can happen when streaming responses or multimodal content creates nested structures
        logger.debug(f"get_message_stats received a list instead of Message/dict (skipping): {str(msg)[:100]}")
        return {'tokens': 0, 'words': 0}
    elif isinstance(msg, bool):
        # BUG FIX: Handle unexpected boolean values gracefully
        # Booleans can leak into conversation history via JSON parsing or logger recovery
        logger.debug(f"get_message_stats received a bool instead of Message/dict (skipping): {msg}")
        return {'tokens': 0, 'words': 0}
    else:
        # Message object — use defensive attribute access
        role = getattr(msg, 'role', '')
        function_call = getattr(msg, 'function_call', None)
        if role == ASSISTANT and function_call:
            # Count tool call in the JSON wire format actually sent to the API
            # (not Python repr), plus any reasoning_content which is always shipped.
            text = _tool_calls_wire_json(msg)
            rc_text = _reasoning_to_text(_msg_field_or_extra(msg, 'reasoning_content'), truncate=False)
            if rc_text:
                text = f'{text}\n{rc_text}'
            # Also count content if present (defensive: malformed messages may have both)
            fc_content = getattr(msg, 'content', '')
            if fc_content and str(fc_content).strip():
                text = f'{text}\n{fc_content}'
            # LRU-cached: the wire-format text fully determines the stats, so key on its
            # MD5 (16 hex chars). Same eviction as the main path below. Without this the
            # early return skipped the LRU entirely and every assistant tool-call message
            # was re-tokenized on EVERY get_message_stats call (every stream tick).
            fc_cache: OrderedDict = _ensure_msg_stats_cache()
            fc_key = ('fc_wire', hashlib.md5(text.encode('utf-8', errors='replace')).hexdigest()[:16])
            if fc_key in fc_cache:
                stats = fc_cache[fc_key]
                fc_cache.move_to_end(fc_key)
            else:
                stats = {'tokens': qwen_count(text) + CHAT_TEMPLATE_TOKEN_OVERHEAD, 'words': len(text.split())}
                if len(fc_cache) >= get_message_stats._cache_max_size:
                    fc_cache.popitem(last=False)
                fc_cache[fc_key] = stats
            return stats
        msg_obj = msg
        is_dict = False

    # LRU Cache for Message object stats (survives across get_message_stats calls)
    msg_cache: OrderedDict = _ensure_msg_stats_cache()
    cache_max = get_message_stats._cache_max_size

    role = getattr(msg_obj, 'role', '')
    content = getattr(msg_obj, 'content', '')
    fc = getattr(msg_obj, 'function_call', None)

    # Build a hashable key from the message content using MD5 of the full text.
    # reasoning_content and tool_calls are always shipped to the API, so they must be
    # part of the cache key — otherwise two messages differing only in reasoning/tool
    # calls would collide on a stale cached token count (undercount).
    rc_for_key = _reasoning_to_text(_msg_field_or_extra(msg_obj, 'reasoning_content'), truncate=False)
    tc_json_for_key = _tool_calls_wire_json(msg_obj)

    if fc:
        content_key = ('fc', str(fc))
    elif isinstance(content, list):
        # Single pass: collect text AND count image items together. The count is folded into the
        # cache key because structured image items are NOT matched by the text-level IMAGE_REGEX
        # (they render as '[Image]' placeholders) — so two messages with identical text but
        # different image counts would otherwise collide on a stale entry. Counting here (in the
        # same pass that builds text_items) keeps the per-tick key computation at one O(items)
        # scan instead of two.
        _img_refs = []
        text_parts = []
        for item in content:
            if hasattr(item, 'text') and item.text:
                text_parts.append(item.text)
            _img_ref = _get_item_attr(item, 'image')
            if _img_ref:
                _img_refs.append(_img_ref)
        full_text = ''.join(text_parts)
        content_hash = hashlib.md5(full_text.encode('utf-8', errors='replace')).hexdigest()[:16]
        # Fold an image fingerprint into the key (BUG_0137): two messages with the same text and
        # image COUNT but different images must NOT share a cached token count. _img_refs is reused
        # below for the per-image estimate, so this stays a single O(items) scan.
        content_key = ('multi', content_hash, len(_img_refs), _image_signature(_img_refs))
    else:
        full_text = str(content)
        content_hash = hashlib.md5(full_text.encode('utf-8', errors='replace')).hexdigest()[:16]
        content_key = ('text', content_hash)

    # Whether extract_text_from_message will surface reasoning/tool_calls as display text
    # matters: it only does so when the visible content text is EMPTY (see its `if not
    # text.strip()` branch). When there IS visible text, they are added on top instead. Two
    # messages with the same rc/tc but differing content-presence must NOT share a cache entry,
    # so fold a presence flag into the key. For multimodal list content, str(list) is always
    # truthy even when every item has empty text — check the items directly. Media items
    # (image/audio/video/file) render as placeholders like '[Image]', which make the visible
    # text non-empty and therefore suppress the [THOUGHT:...]/[TOOL CALL:...] surfacing, so they
    # count as "present" here too (mirrors format_as_text_message).
    if isinstance(content, list):
        content_present = any(_content_item_has_visible_text(item) for item in content)
    else:
        content_present = bool(content is not None and str(content).strip())
    extra_hash = hashlib.md5((str(content_present) + '\x00' + rc_for_key + '\x00' + tc_json_for_key).encode(
        'utf-8', errors='replace')).hexdigest()[:16]
    cache_key = (role, str(content_key), extra_hash)

    # Check Message object LRU cache — move to end on hit (most recently used)
    if cache_key in msg_cache:
        stats = msg_cache[cache_key]
        msg_cache.move_to_end(cache_key)
    else:
        text = extract_text_from_message(msg_obj, add_upload_info=True)
        image_tokens = 0

        def repl(match):
            nonlocal image_tokens
            # Group 2 is the data URI (group 1 is the caption); estimate from the image's own
            # dimensions, falling back to the flat constant only when they cannot be read.
            image_tokens += estimate_image_tokens(match.group(2))
            return f"[Image: {match.group(1)}]"

        text_for_tokens = IMAGE_REGEX.sub(repl, text)

        # Count EVERY structured image content item (file-path AND base64 data-URI alike).
        # These render as '[Image]'/'[Image: caption]' placeholders in extract_text_from_message,
        # which the markdown IMAGE_REGEX above does NOT match → they would otherwise get 0 tokens.
        # No double counting: structured items never appear as markdown image syntax in `text`.
        # _img_refs was collected up-front for the cache key (always defined on this path), so no
        # re-scan of content is needed here; estimate each image from its own dimensions.
        if isinstance(content, list):
            image_tokens += sum(estimate_image_tokens(ref) for ref in _img_refs)

        tokens = qwen_count(text_for_tokens) + image_tokens + CHAT_TEMPLATE_TOKEN_OVERHEAD

        # reasoning_content / tool_calls are ALWAYS shipped to the API (base.py), so they
        # must be counted. But only when content carries actual text: when it does not,
        # extract_text_from_message() already surfaced them as display text ([THOUGHT:...] /
        # [TOOL CALL:...]) and qwen_count(text_for_tokens) above has already counted them —
        # adding the raw fields again would double-count. (The function_call early-return
        # paths handle the empty-content case separately.) Use the same content_present flag
        # as the cache key so image-only / empty-text multimodal lists are handled consistently.
        if content_present:
            if rc_for_key:
                tokens += qwen_count(rc_for_key)
            if tc_json_for_key:
                tokens += qwen_count(tc_json_for_key)

        words = len(text.split())
        stats = {'tokens': tokens, 'words': words}

        # Evict oldest entry if at capacity
        if len(msg_cache) >= cache_max:
            msg_cache.popitem(last=False)
        msg_cache[cache_key] = stats

    if is_dict and isinstance(msg, dict):
        msg['_tokens'] = stats['tokens']
        msg['_words'] = stats['words']

    return stats


def get_history_stats(messages: List[Union[Message, dict, list, bool, None]]) -> dict:
    """Calculate total tokens and words in a message list with caching.

    Caching strategy:
    - Delegates caching and statistics logic to get_message_stats which has
      a built-in LRU cache for Message objects and inline cache mutation for dicts.
    """
    if not messages:
        return {'tokens': 0, 'words': 0}

    total_tokens = 0
    total_words = 0
    for m in messages:
        # Skip None, list, and bool values gracefully
        if m is None or isinstance(m, (list, bool)):
            continue
        stats = get_message_stats(m)
        total_tokens += stats['tokens']
        total_words += stats['words']
    return {'tokens': total_tokens, 'words': total_words}


def format_tool_result_preview(tool_name: str, content: str, max_len: int = 120) -> str:
    """Format a tool result message for display in activity banners.

    Returns strings like 'Tool read_file: Found 3 matches...' or 'Tool read_file completed'.
    """
    name = tool_name or 'tool'
    stripped = str(content).strip() if content else ''
    if stripped:
        return f"Tool {name}: {stripped[:max_len]}"
    return f"Tool {name} completed"


def strip_base64_from_images(
    messages: List[Message],
    max_images: int,
) -> List[Message]:
    """Strip base64 data from all but the last N images in conversation.

    Standalone utility — works on Message objects without requiring an LLM instance.
    Returns original list unchanged when max_images < 0 (no copy needed). Otherwise returns a deep copy.

    Args:
        messages: Messages to process.
        max_images: Maximum images with base64 to keep. -1 or any negative = return original list unchanged,
                    0 = strip all base64 data, N > 0 = keep only last N images with base64 data.

    Returns:
        Original list if max_images < 0 (no mutation), otherwise new list of Message objects with
        base64 stripped from excess images.
    """
    if max_images < 0:
        return messages  # No copy needed when keeping all images

    result = copy.deepcopy(messages)

    # Collect all image ContentItems with base64 data, in order
    images_with_base64 = []  # list of (msg_idx, item_idx, content_item)
    for msg_idx, msg in enumerate(result):
        # Dict-style messages carry raw content (no ContentItem objects), so there is no
        # base64 to strip here — skip them. Object messages expose .content normally.
        if isinstance(msg, dict):
            continue
        content = msg.content
        if content is None or not isinstance(content, list):
            continue
        for item_idx, item in enumerate(content):
            if hasattr(item, 'image') and item.image:
                img_val = item.image
                # Only strip data URIs (base64), not file paths or URLs
                if isinstance(img_val, str) and img_val.startswith('data:'):
                    images_with_base64.append((msg_idx, item_idx, item))

    total_images = len(images_with_base64)
    if max_images >= 0 and total_images > max_images:
        # Strip base64 from all but the last N images
        to_strip = total_images - max_images
        for i in range(to_strip):
            msg_idx, item_idx, content_item = images_with_base64[i]
            caption = getattr(content_item, 'caption', None) or ''
            if caption:
                placeholder_text = f'[Image: {caption}]'
            else:
                placeholder_text = '[Image]'
            # Replace image ContentItem with text ContentItem preserving caption info
            result[msg_idx].content[item_idx] = ContentItem(text=placeholder_text)

    return result
