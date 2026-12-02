"""Decision bridge to a local OpenAI-compatible LLM server (llama.cpp).

Only structured scene JSON is sent to the model — never raw camera frames. The
model must answer with a single JSON object matching the action contract; anything
else is rejected with an explicit failure class instead of being guessed into shape.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from .contract import ActionError

class LLMClient:
    """Minimal stdlib client. base_url points at llama-server's OpenAI-compatible API."""

    def __init__(self, base_url='http://127.0.0.1:8321', timeout=60., model=None):
        self.base_url = base_url.rstrip('/')
        self.timeout = float(timeout)
        self.model = model

    def available(self, timeout=2.):
        try:
            with urllib.request.urlopen(self.base_url + '/v1/models', timeout=timeout) as response:
                return response.status == 200
        except (urllib.error.URLError, OSError):
            return False

    def _post(self, payload):
        request = urllib.request.Request(
            self.base_url + '/v1/chat/completions',
            data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read().decode('utf-8'))

    def plan_template(self, scene, templates, feedback, retry_allowed):
        actions = ['use_template', 'reobserve', 'finish', 'stop']
        if retry_allowed:
            actions = ['retry', 'reobserve', 'finish', 'stop']
        if not templates or not scene.get('objects'):
            actions = ['reobserve', 'finish', 'stop']
        schema = {'type': 'object', 'additionalProperties': False,
                  'properties': {'action': {'enum': actions}, 'template': {'enum': ['', *templates]},
                                 'reason': {'type':'string'}}, 'required':['action','template','reason']}
        payload = {'messages': [
            {'role':'system', 'content':'你协助台架抓取试验。只能建议提供的模板或复查、结束、停止。'
             '根据物体、手部观测和反馈判断。没有足够证据请重新观察。没有触觉时不可推断夹持力或抓稳。'
             'use_template 和 retry 须从输入选择一个模板，其余动作的 template 为空字符串。'},
            {'role':'user','content':json.dumps(dict(scene=scene, templates=templates, feedback=feedback),ensure_ascii=False)}],
            'response_format':{'type':'json_schema','json_schema':{'name':'hand_template','schema':schema}},
            'temperature':0.1,'max_tokens':180, **({'model': self.model} if self.model else {})}
        try:
            response = self._post(payload)
        except (OSError, TimeoutError) as exc:
            raise ActionError('本地模型服务不可用', 'llm_unavailable') from exc
        try:
            proposal = json.loads(response['choices'][0]['message']['content'])
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise ActionError('模型回复格式无效') from exc
        if (not isinstance(proposal, dict) or set(proposal) != {'action','template','reason'}
                or proposal['action'] not in actions or not isinstance(proposal['reason'],str)):
            raise ActionError('未通过模板建议校验')
        name = proposal['template']
        if proposal['action'] in ('use_template','retry'):
            if not isinstance(name,str) or name not in templates:
                raise ActionError('模型引用了不可用的姿态')
        elif name != '':
            raise ActionError('停止或复查建议不能携带执行模板')
        return dict(proposal, model=response.get('model'))
