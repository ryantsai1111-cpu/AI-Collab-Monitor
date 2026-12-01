"""xAI Grok transport over the official OpenAI-compatible API.

The API key lives only in a user-provided environment variable; Workspace never
stores or transmits it. Chat state is kept per session in memory (the Workspace
message store still owns the persisted transcript). No tool calls, no files and
no approval bridge: this is a plain streaming chat backend, mirroring the
"external chat" role of the Grok desktop app inside the collaboration panel.
"""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
import uuid

from .base import Adapter, Capabilities
from ..security import sanitize


SESSION = re.compile(r'grok-[0-9a-f]{32}')
DEFAULT_BASE = 'https://api.x.ai/v1'
DETAIL = ('xAI 官方 API · 金鑰只讀取環境變數（預設 XAI_API_KEY），Workspace 不保存金鑰；'
          '無工具呼叫與附件，逐次核准不適用。')


class GrokAdapter(Adapter):
    agent = 'grok'

    def __init__(self, emit, executable='', **settings):
        super().__init__(emit, '', **settings)
        self.base_url = str(self.settings.get('base_url') or DEFAULT_BASE).rstrip('/')
        self.api_key_env = str(self.settings.get('api_key_env') or 'XAI_API_KEY').strip() or 'XAI_API_KEY'
        self._thread = None
        self._cancelled = False
        self._closed = False
        self._operation = None
        self._response = None
        self._lock = threading.RLock()
        self._sessions = {}
        self._histories = {}
        self.capabilities = Capabilities(
            supports_model_selection=True, supports_sessions=True, supports_create_session=True,
            supports_project=True, supports_cancel=True, supports_tools=False,
            supports_streaming=True, supports_history=True, supports_approval=False,
            detail=DETAIL)

    @property
    def configured(self):
        return bool(self._key())

    def _key(self):
        return os.environ.get(self.api_key_env, '').strip()

    def _request(self, method, path, payload=None, timeout=20):
        key = self._key()
        if not key:
            raise RuntimeError(f'請先設定環境變數 {self.api_key_env}（xAI 控制台可建立 API key）')
        data = json.dumps(payload).encode('utf-8') if payload is not None else None
        request = urllib.request.Request(self.base_url + path, data=data, method=method,
            headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
        return urllib.request.urlopen(request, timeout=timeout)

    def _error(self, error):
        self.last_error = sanitize(str(error))
        self._event('error', content=self.last_error)
        if not self._closed:
            self.set_state('Error')

    def _event(self, kind, **data):
        if self._closed:
            return
        self.emit(kind, **(data if kind == 'message_delta' else sanitize(data)))

    def probe(self):
        """GET /models — the cheapest authenticated call; never starts a conversation."""
        if not re.fullmatch(r'https://[^ \t\r\n]+', self.base_url):
            raise ValueError('Grok base_url 必須是 https URL')
        with self._request('GET', '/models') as response:
            body = json.loads(response.read().decode('utf-8', 'replace'))
        models = sorted({str(row.get('id')) for row in (body.get('data') or []) if row.get('id')})
        if not models:
            raise RuntimeError('Grok API 未回傳任何模型')
        self.capabilities.models = models
        self.version = ','.join(models[:4]) + ('…' if len(models) > 4 else '')
        return {'endpoint': self.base_url, 'models': len(models), 'detail': DETAIL}

    def connect(self):
        if self.state in ('Connected', 'Busy'):
            return self.capabilities
        self._closed = False
        self.set_state('Connecting')
        try:
            self.probe()
        except urllib.error.HTTPError as exc:
            self._error(self._http_error(exc))
            raise RuntimeError(self.last_error) from None
        except Exception as exc:
            self._error(exc)
            raise
        self.last_error = ''
        self._event('capabilities', capabilities=self.capabilities.to_dict())
        self.set_state('Connected')
        return self.capabilities

    @staticmethod
    def _http_error(exc):
        try:
            detail = exc.read().decode('utf-8', 'replace')[:300]
        except Exception:
            detail = ''
        return f'Grok API HTTP {exc.code}：{detail or exc.reason}'

    def _idle(self):
        if self._thread is not None or self.state == 'Busy':
            raise RuntimeError('請先停止或等待 Grok 回覆完成')

    def set_project(self, path, metadata=None):
        self._idle()
        self.cwd = str(path)

    def _publish_session(self):
        self._sessions[self.session_id] = {'id': self.session_id, 'cwd': self.cwd,
                                           'local_harness': 'grok', 'title': self.session_id}
        self._event('session', session_id=self.session_id, cwd=self.cwd, local_harness='grok')

    def create_session(self):
        self._idle()
        if self.state != 'Connected':
            raise RuntimeError('請先連線 Grok')
        self.session_id = 'grok-' + uuid.uuid4().hex
        self._histories.setdefault(self.session_id, [])
        self._publish_session()
        return self.session_id

    def restore_session_metadata(self, session_id, metadata):
        if not SESSION.fullmatch(str(session_id)):
            raise ValueError('對話 ID 不屬於 Grok；請建立新對話')
        self._sessions[session_id] = dict(metadata, id=session_id, cwd=metadata.get('cwd') or self.cwd,
                                          local_harness='grok')
        self._histories.setdefault(session_id, [])

    def resume_session(self, session_id):
        self._idle()
        if self.state != 'Connected':
            raise RuntimeError('請先連線 Grok')
        if not SESSION.fullmatch(str(session_id)) or session_id not in self._sessions:
            raise ValueError('找不到 Workspace 保存的 Grok 對話')
        self.session_id = session_id
        self._histories.setdefault(session_id, [])
        self._publish_session()
        return session_id

    def list_sessions(self):
        return [dict(row) for row in self._sessions.values()
                if not self.cwd or row.get('cwd') in (self.cwd, '')]

    def get_history(self, session_id=None):
        return [dict(row) for row in self._histories.get(session_id or self.session_id, [])]

    def send_message(self, content, model=None, effort=None, attachments=None):
        with self._lock:
            self._idle()
            if self.state != 'Connected':
                raise RuntimeError('請先連線 Grok')
            if attachments:
                raise ValueError('Grok 面板目前不支援附件')
            if effort:
                raise ValueError('Grok 未提供思考強度選項')
            if not isinstance(content, str) or not content.strip():
                raise ValueError('Message is empty')
            if not self._key():
                self._error(f'請先設定環境變數 {self.api_key_env}')
                raise RuntimeError(self.last_error)
            if not self.session_id:
                self.create_session()
            selected = str(model or self.settings.get('default_model') or '').strip()
            if not selected:
                selected = (self.capabilities.models or ['grok-4-latest'])[0]
            history = self._histories.setdefault(self.session_id, [])
            history.append({'role': 'user', 'content': content})
            messages = list(history)
            self._cancelled = False
            self._operation = uuid.uuid4().hex
            self.set_state('Busy')
            self._event('message_start', role='assistant')
            self._thread = threading.Thread(target=self._read_stream,
                args=(selected, messages, self._operation, history), daemon=True, name='acw-grok-stream')
            self._thread.start()
            return self._operation

    def _read_stream(self, model, messages, operation, history):
        text = ''
        failure = ''
        response = None
        try:
            response = self._request('POST', '/chat/completions',
                {'model': model, 'messages': messages, 'stream': True},
                timeout=int(self.settings.get('timeout', 120)) * 10)
            self._response = response
            for raw in response:
                if self._cancelled:
                    break
                line = raw.decode('utf-8', 'replace').strip()
                if not line or not line.startswith('data:'):
                    continue
                payload = line[5:].strip()
                if payload == '[DONE]':
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    raise RuntimeError('Grok API 串流事件不是有效 JSON') from None
                choices = chunk.get('choices') or []
                delta = (choices[0].get('delta') or {}).get('content') if choices else None
                if isinstance(delta, str) and delta:
                    text += delta
                    self._event('message_delta', content=delta)
        except urllib.error.HTTPError as exc:
            failure = self._http_error(exc)
        except Exception as exc:
            failure = str(exc)
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            with self._lock:
                self._response = None
                active = self._operation == operation
                self._thread = None
                if failure and not self._cancelled:
                    # The API never accepted this turn; drop it so a retry does not duplicate context.
                    if history and history[-1] == {'role': 'user', 'content': messages[-1]['content']}:
                        history.pop()
                elif not self._cancelled and not failure:
                    self._histories[self.session_id] = messages + [{'role': 'assistant', 'content': text}]
                interrupted = self._cancelled or bool(failure)
                if active:
                    self._event('message_end', content=text,
                                status='interrupted' if interrupted else 'complete')
                    if failure:
                        self._error(failure)
                    elif not self._closed:
                        self.set_state('Connected')

    def stop(self):
        with self._lock:
            self._cancelled = True
            response = self._response
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        return True

    def disconnect(self):
        self.stop()
        if self._thread and self._thread.ident is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=8)
        self._closed = True
        self.set_state('Disconnected')

    def diagnostics(self):
        return dict(super().diagnostics(), harness='xai-api', key_env=self.api_key_env,
                    key_present=bool(self._key()), base_url=self.base_url)
