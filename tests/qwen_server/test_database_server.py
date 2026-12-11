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
import shutil

from agent_cascade.utils.utils import get_basename_from_url, hash_sha256
from agent_server.utils import read_meta_data_by_condition


def test_database_server():
    # Import the module (not just the functions) so we can point its module-level
    # `server_config` at a per-worker scratch root: cache_page/update_pop_url write to
    # `database_server.server_config.path.*` (read at call time), not to a config the
    # caller passes in. Mutating the module object's path attrs is what redirects them.
    import agent_server.database_server as db_server

    # Make the scratch workspace root unique per xdist worker AND per process so
    # concurrent workers (and even two simultaneous pytest sessions) don't contend on
    # the shared relative 'workspace/' dir (Windows PermissionError "in use by another
    # process" under -n 4). PYTEST_XDIST_WORKER is unique within a run; the PID makes it
    # unique across sessions too.
    suffix = os.environ.get('PYTEST_XDIST_WORKER') or 's'
    root = 'workspace_%s_%d' % (suffix, os.getpid())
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

    if os.path.exists(root):
        shutil.rmtree(root)
    os.makedirs(server_config.path.work_space_root)
    os.makedirs(server_config.path.download_root)
    os.makedirs(server_config.path.code_interpreter_ws)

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
