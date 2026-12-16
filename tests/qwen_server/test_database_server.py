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

import os

from agent_cascade.utils.utils import get_basename_from_url, hash_sha256
from agent_server.utils import read_meta_data_by_condition


def test_database_server(tmp_path):
    # Import the module (not just the functions) so we can point its module-level
    # `server_config` at a per-test scratch root (pytest tmp_path): cache_page/update_pop_url write to
    # `database_server.server_config.path.*` (read at call time), not to a config the
    # caller passes in. Mutating the module object's path attrs is what redirects them.
    import agent_server.database_server as db_server

    # BUG_0609: use pytest's tmp_path (unique per test AND per xdist worker, and
    # auto-cleaned) as the scratch root instead of a CWD-relative 'workspace_…' dir, so
    # no scratch dirs leak into the repo root. tmp_path is always fresh, so the old
    # pre-run shutil.rmtree is no longer needed.
    root = str(tmp_path)

    # Save the original module-level values so the finally-block can restore them — the
    # test mutates module state that sibling tests importing database_server may rely on.
    orig = {
        'work_space_root': db_server.server_config.path.work_space_root,
        'download_root': db_server.server_config.path.download_root,
        'code_interpreter_ws': db_server.server_config.path.code_interpreter_ws,
        'meta_file': db_server.meta_file,
        'cache_file_popup_url': db_server.cache_file_popup_url,
        'history_dir': db_server.history_dir,
    }
    try:
        db_server.server_config.path.work_space_root = root + '/'
        db_server.server_config.path.download_root = root + '/download/'
        db_server.server_config.path.code_interpreter_ws = root + '/tools/code_interpreter/'
        server_config = db_server.server_config
        # Rebind the module-level path constants too: they were computed at import time from
        # the ORIGINAL work_space_root, so mutating server_config.path.* alone does not
        # redirect cache_page/update_pop_url (they read these already-bound strings).
        db_server.meta_file = os.path.join(root, 'meta_data.jsonl')
        db_server.cache_file_popup_url = os.path.join(root, 'popup_url.jsonl')
        db_server.history_dir = os.path.join(root, 'history')

        os.makedirs(server_config.path.work_space_root, exist_ok=True)
        os.makedirs(server_config.path.download_root, exist_ok=True)
        os.makedirs(server_config.path.code_interpreter_ws, exist_ok=True)

        data = {
            'url':
                'https://github.com/QwenLM/AgentCascade',
            'content':
                '<p>AgentCascade is a framework for developing LLM applications based on the instruction following, tool usage, planning, and memory capabilities of Qwen. </p>'
        }
        db_server.cache_page(**data)

        new_url = os.path.join(server_config.path.download_root, hash_sha256(data['url']),
                               get_basename_from_url(data['url']))
        assert os.path.exists(new_url)

        meta_file = os.path.join(server_config.path.work_space_root, 'meta_data.jsonl')
        assert os.path.exists(meta_file)
        res = read_meta_data_by_condition(meta_file, url=new_url)
        assert isinstance(res, dict)
        assert res['url'] == new_url

        # pop up
        db_server.update_pop_url(new_url)
        cache_file_popup_url = os.path.join(server_config.path.work_space_root, 'popup_url.jsonl')
        assert os.path.exists(cache_file_popup_url)
    finally:
        # BUG_0609: restore the original module-level values (test isolation).
        db_server.server_config.path.work_space_root = orig['work_space_root']
        db_server.server_config.path.download_root = orig['download_root']
        db_server.server_config.path.code_interpreter_ws = orig['code_interpreter_ws']
        db_server.meta_file = orig['meta_file']
        db_server.cache_file_popup_url = orig['cache_file_popup_url']
        db_server.history_dir = orig['history_dir']
