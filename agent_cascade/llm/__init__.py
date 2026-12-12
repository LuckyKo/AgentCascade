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

import copy
from typing import Union

from .azure import TextChatAtAzure
from .base import LLM_REGISTRY, BaseChatModel, ModelServiceError
from .oai import TextChatAtOAI
from .openvino import OpenVINO
from .qwen_dashscope import QwenChatAtDS
from .qwenaudio_dashscope import QwenAudioChatAtDS
from .qwenomni_oai import QwenOmniChatAtOAI
from .qwenvl_dashscope import QwenVLChatAtDS
from .qwenvl_oai import QwenVLChatAtOAI
from .qwenvlo_dashscope import QwenVLoChatAtDS
from .transformers_llm import Transformers


def deduce_model_type(cfg: dict) -> str:
    """Deduce an LLM model_type from a model config, independent of instantiation.

    Reads the same keys ``get_chat_model`` reads when ``model_type`` is absent
    (``azure_endpoint``, ``model_server``, ``model``) and returns the concrete
    ``LLM_REGISTRY`` key it would select. Raises ``ValueError`` if nothing matches.
    Single source of truth for deduction: also used by the endpoint config to
    resolve its ``'auto'`` sentinel to a concrete backend before handing the cfg to
    downstream consumers (vision detection, capability routing).
    """
    if 'azure_endpoint' in cfg:
        return 'azure'

    if 'model_server' in cfg:
        if cfg['model_server'].strip().startswith('http'):
            model = cfg.get('model', '').lower()
            if '-vl' in model or 'qvq' in model or 'vision' in model:
                return 'qwenvl_oai'
            return 'oai'

    model = cfg.get('model', '')

    if '-vl' in model.lower():
        return 'qwenvl_dashscope'

    if '-audio' in model.lower():
        return 'qwenaudio_dashscope'

    if 'qwen' in model.lower():
        return 'qwen_dashscope'

    raise ValueError(f'Invalid model cfg: {cfg}')


def get_chat_model(cfg: Union[dict, str] = 'qwen-plus') -> BaseChatModel:
    """The interface of instantiating LLM objects.

    Args:
        cfg: The LLM configuration, one example is:
          cfg = {
              # Use the model service provided by DashScope:
              'model': 'qwen-max',
              'model_server': 'dashscope',

              # Use your own model service compatible with OpenAI API:
              # 'model': 'Qwen',
              # 'model_server': 'http://127.0.0.1:7905/v1',

              # (Optional) LLM hyper-parameters:
              'generate_cfg': {
                  'top_p': 0.8,
                  'max_input_tokens': 6500,
                  'max_retries': 10,
              }
          }

    Returns:
        LLM object.
    """
    if isinstance(cfg, str):
        cfg = {'model': cfg}

    if 'model_type' in cfg:
        model_type = cfg['model_type']
        if model_type in LLM_REGISTRY:
            if model_type in ('oai', 'qwenvl_oai'):
                if cfg.get('model_server', '').strip() == 'dashscope':
                    cfg = copy.deepcopy(cfg)
                    cfg['model_server'] = 'https://dashscope.aliyuncs.com/compatible-mode/v1'
            return LLM_REGISTRY[model_type](cfg)
        else:
            raise ValueError(f'Please set model_type from {str(LLM_REGISTRY.keys())}')

    # Deduce model_type from model and model_server if model_type is not provided:
    model_type = deduce_model_type(cfg)
    cfg['model_type'] = model_type
    return LLM_REGISTRY[model_type](cfg)


__all__ = [
    'BaseChatModel',
    'QwenChatAtDS',
    'TextChatAtOAI',
    'TextChatAtAzure',
    'QwenVLChatAtDS',
    'QwenVLChatAtOAI',
    'QwenAudioChatAtDS',
    'QwenVLoChatAtDS',
    'QwenOmniChatAtOAI',
    'OpenVINO',
    'Transformers',
    'get_chat_model',
    'deduce_model_type',
    'ModelServiceError',
]
