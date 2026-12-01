"""Cursor agent headless transport (official cursor-agent CLI, stream-json).

Login state stays in the Cursor CLI; Workspace never reads tokens or writes Cursor
configuration. Prompts travel as direct argv (no shell). Headless `-p` grants the
agent full tool access, so this transport exposes no per-window approval bridge;
the optional plan/ask mode is the in-panel safety lever.
"""
from __future__ import annotations

import glob
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

from ._proc import popen_hidden, run_hidden
from .base import Adapter, Capabilities
from ..security import sanitize


SESSION = re.compile(r'cursor-[0-9a-f]{32}')
NATIVE_SESSION = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
DETAIL = ('Cursor CLI（headless -p）· 工具存取由 Cursor 管理，本視窗無法逐次核准；'
          '「規劃／問答」模式可在設定中限制工具。模型清單來自 --list-models。')
MAX_LINE = 1024 * 1024
MAX_PROMPT = 20000  # Windows command line cap; prompts beyond this must use files.


def find_cursor():
    """Locate the official CLI installed under %LOCALAPPDATA%\\cursor-agent\\versions."""
    local = os.environ.get('LOCALAPPDATA')
    root = Path(local) / 'cursor-agent/versions' if local else None
    candidates = []
    if root and root.is_dir():
        for entry in root.iterdir():
            entry_js, node = entry / 'index.js', entry / 'node.exe'
            if entry.is_dir() and entry_js.is_file() and node.is_file():
                candidates.append((entry.stat().st_mtime, entry))
    if candidates:
        entry = max(candidates)[1]
        return str(entry / 'node.exe'), str(entry / 'index.js')
    exe = shutil.which('cursor-agent.exe')
    if exe:
        return exe, ''
    return '', ''


def resolve_cursor_command(executable):
    """Settings may point at index.js (bundled node) or a native cursor CLI exe."""
    executable = str(executable or '').strip()
    if executable:
        path = Path(executable)
        if path.suffix.lower() == '.js':
            node = path.parent / 'node.exe'
            if not node.is_file():
                raise ValueError('Cursor index.js 旁邊找不到 node.exe；請選擇正確的 CLI 目錄')
            return str(node), str(path)
        if path.suffix.lower() in ('.cmd', '.bat', '.ps1'):
            raise ValueError('請選擇 Cursor 原生 executable 或 index.js，不支援 shell wrapper')
        if not path.is_file():
            raise FileNotFoundError('找不到 Cursor CLI 執行檔')
        return str(path), ''
    node, entry = find_cursor()
    if not node:
        raise FileNotFoundError('找不到 Cursor CLI；請在設定選擇 cursor-agent 的 index.js 或 exe')
    return node, entry


def parse_models(text):
    """`--list-models` renders 'id - Display name' lines."""
    models = []
    for line in (text or '').splitlines():
        match = re.fullmatch(r'([A-Za-z0-9][\w.\[\]=,+-]*) - (.+)', line.strip())
        if match:
            models.append({'id': match.group(1), 'name': match.group(2).strip()})
    return models


class CursorAdapter(Adapter):
    agent = 'cursor'

    def __init__(self, emit, executable='', **settings):
        super().__init__(emit, executable, **settings)
        self._node, self._entry = '', ''
        self._process = None
        self._thread = None
        self._operation_lock = threading.RLock()
        self._operation = None
        self._cancelled = False
        self._timeout_error = ''
        self._closed = False
        self._native_session_id = ''
        self._sessions = {}
        self._stderr_tail = ''
        self._last_probe = None
        self.runtime_model = ''
        self.capabilities = Capabilities(
            supports_model_selection=True, supports_sessions=True, supports_create_session=True,
            supports_project=True, supports_cancel=True, supports_tools=True,
            supports_streaming=True, supports_history=True, supports_approval=False,
            detail=DETAIL)

    @property
    def configured(self):
        return True

    def active_operation_id(self):
        with self._operation_lock:
            return self._operation if self._process is not None else None

    def _event(self, kind, **data):
        if self._closed:
            return
        self.emit(kind, **(data if kind == 'message_delta' else sanitize(data)))

    def _error(self, error):
        self.last_error = sanitize(str(error))
        self._event('error', content=self.last_error)
        if not self._closed:
            self.set_state('Error')

    def _budget(self):
        value = self.settings.get('run_budget', 1800)
        if isinstance(value, bool) or not re.fullmatch(r'[0-9]+', str(value)) or not 30 <= int(value) <= 14400:
            raise ValueError('Cursor run_budget 必須介於 30 與 14400 秒')
        return int(value)

    def probe(self):
        """Check the installed CLI protocol with --help/--version only (no inference)."""
        self._budget()
        self._node, self._entry = resolve_cursor_command(self.executable)
        self.executable = self._entry or self._node
        argv = [self._node] + ([self._entry] if self._entry else [])
        completed = run_hidden(argv + ['--help'], stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, encoding='utf-8', errors='replace', timeout=30)
        required = ('--print', '--output-format', '--resume', '--model', '--list-models', '--workspace')
        if completed.returncode or any(flag not in completed.stdout for flag in required):
            raise RuntimeError('Cursor CLI 不支援必要的 stream-json 協定；請檢查 executable 與版本')
        version = run_hidden(argv + ['--version'], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, encoding='utf-8', errors='replace', timeout=30)
        self.version = (version.stdout or '').strip().splitlines()[-1] if version.returncode == 0 else ''
        self._last_probe = {'executable': self.executable, 'detail': DETAIL, 'protocol': 'stream-json'}
        return dict(self._last_probe)

    def fetch_models(self):
        """Live model catalog; requires the CLI's own login. Best-effort."""
        argv = [self._node] + ([self._entry] if self._entry else []) + ['--list-models']
        completed = run_hidden(argv, cwd=self.cwd or None, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=90)
        if completed.returncode:
            raise RuntimeError('Cursor 模型清單要求先登入 CLI：' + (completed.stderr or '')[-300:])
        return parse_models(completed.stdout)

    def connect(self):
        if self.state in ('Connected', 'Busy'):
            return self.capabilities
        self._closed = False
        self.set_state('Connecting')
        try:
            self.probe()
        except Exception as exc:
            self._error(exc)
            raise
        self.last_error = ''
        try:
            self.capabilities.models = self.fetch_models()
        except Exception as exc:
            self.capabilities.models = []
            self.capabilities.detail = DETAIL + ' 模型清單未取得：' + sanitize(str(exc))[:200]
        else:
            self.capabilities.detail = DETAIL
        self._event('capabilities', capabilities=self.capabilities.to_dict())
        self.set_state('Connected')
        return self.capabilities

    def _idle(self):
        if self._process is not None or self.state == 'Busy':
            raise RuntimeError('請先停止或等待 Cursor 工作完成')

    def set_project(self, path, metadata=None):
        self._idle()
        target = str(Path(path).resolve())
        if self.cwd and os.path.normcase(self.cwd) != os.path.normcase(target):
            self.session_id = self._native_session_id = ''
        self.cwd = target

    def _publish_session(self):
        self._sessions[self.session_id] = {
            'id': self.session_id, 'cwd': self.cwd,
            'native_session_id': self._native_session_id,
            'local_harness': 'cursor', 'title': self.session_id}
        self._event('session', session_id=self.session_id,
                    native_session_id=self._native_session_id, cwd=self.cwd,
                    local_harness='cursor')

    def create_session(self):
        self._idle()
        if self.state != 'Connected':
            raise RuntimeError('請先連線 Cursor')
        self.session_id = 'cursor-' + uuid.uuid4().hex
        self._native_session_id = ''
        self._publish_session()
        return self.session_id

    def restore_session_metadata(self, session_id, metadata):
        if not SESSION.fullmatch(str(session_id)):
            raise ValueError('對話 ID 不屬於 Cursor；請建立新對話')
        native = str(metadata.get('native_session_id') or '')
        if native and not NATIVE_SESSION.fullmatch(native):
            raise ValueError('Cursor native session ID 格式不正確')
        cwd = metadata.get('cwd') or self.cwd
        if os.path.normcase(str(Path(cwd).resolve())) != os.path.normcase(str(Path(self.cwd).resolve())):
            raise ValueError('Cursor 對話不屬於目前 Project')
        self._sessions[session_id] = dict(metadata, id=session_id, cwd=cwd, native_session_id=native)

    def resume_session(self, session_id):
        self._idle()
        if self.state != 'Connected':
            raise RuntimeError('請先連線 Cursor')
        row = self._sessions.get(session_id)
        if not row or not SESSION.fullmatch(str(session_id)):
            raise ValueError('找不到 Workspace 保存的 Cursor 對話')
        if os.path.normcase(str(Path(row['cwd']).resolve())) != os.path.normcase(str(Path(self.cwd).resolve())):
            raise ValueError('Cursor 對話不屬於目前 Project')
        self.session_id = session_id
        self._native_session_id = row.get('native_session_id', '')
        self._publish_session()
        return session_id

    def list_sessions(self):
        return [dict(row) for row in self._sessions.values() if row['cwd'] == self.cwd]

    def _argv(self, content, model=None):
        args = [self._node] + ([self._entry] if self._entry else []) + [
            '-p', '--output-format', 'stream-json', '--trust',
            '--workspace', self.cwd]
        mode = str(self.settings.get('mode') or '').strip()
        if mode in ('plan', 'ask'):
            args += ['--mode', mode]
        selected = str(model or self.settings.get('default_model') or '').strip()
        if selected:
            if len(selected) > 256 or any(ord(c) < 32 for c in selected):
                raise ValueError('Cursor 模型名稱格式不正確')
            args += ['--model', selected]
        if self._native_session_id:
            if not NATIVE_SESSION.fullmatch(self._native_session_id):
                raise ValueError('Cursor native session ID 格式不正確')
            args += ['--resume', self._native_session_id]
        return args + [content]

    def send_message(self, content, model=None, effort=None, attachments=None):
        with self._operation_lock:
            self._idle()
            if self.state != 'Connected':
                raise RuntimeError('請先連線 Cursor')
            if attachments:
                raise ValueError('Cursor 面板不支援附件；請在提示中指定專案內的檔案')
            if effort:
                raise ValueError('Cursor 推理強度由模型名稱選擇（--list-models）')
            if not isinstance(content, str) or not content.strip():
                raise ValueError('Message is empty')
            if len(content) > MAX_PROMPT:
                raise ValueError(f'Cursor headless 訊息上限 {MAX_PROMPT} 字元；請改用專案內檔案')
            if not self.cwd or not Path(self.cwd).is_dir():
                raise ValueError('請先選擇有效的 Project 資料夾')
            if not self.session_id:
                self.create_session()
            argv = self._argv(content, model)
            self._cancelled = False
            self._timeout_error = self._stderr_tail = ''
            self._operation = uuid.uuid4().hex
            process = popen_hidden(argv, os.environ.copy(), cwd=self.cwd,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, encoding='utf-8',
                                   errors='replace', shell=False,
                                   start_new_session=os.name != 'nt')
            self._process = process
            self.set_state('Busy')
            self._event('message_start', role='assistant')
            self._thread = threading.Thread(target=self._read_run,
                args=(process, self._operation), daemon=True, name='acw-cursor-stream')
            self._thread.start()
            return self._operation

    def _read_stderr(self, process):
        try:
            while chunk := process.stderr.read(2048):
                self._stderr_tail = (self._stderr_tail + chunk)[-8192:]
        except (OSError, ValueError):
            pass

    def _accept_native(self, value):
        if isinstance(value, str) and NATIVE_SESSION.fullmatch(value) and value != self._native_session_id:
            self._native_session_id = value
            self._publish_session()

    @staticmethod
    def _block_text(content):
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return '\n'.join(part.get('text', '') for part in content
                             if isinstance(part, dict) and part.get('type') == 'text')
        return ''

    def _read_run(self, process, operation):
        stderr = threading.Thread(target=self._read_stderr, args=(process,), daemon=True)
        timer = threading.Timer(self._budget() + 30, self._expire, args=(operation,))
        timer.daemon = True
        result = None
        text = ''
        failure = ''
        try:
            stderr.start()
            timer.start()
            while line := process.stdout.readline(MAX_LINE + 1):
                if len(line) > MAX_LINE:
                    raise RuntimeError('Cursor JSONL 事件超過 1 MiB 上限')
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    raise RuntimeError('Cursor stdout 未遵循 stream-json 協定') from None
                if not isinstance(event, dict):
                    raise RuntimeError('Cursor 回傳無效的 JSONL 事件')
                kind = event.get('type')
                if kind == 'system' and event.get('subtype') == 'init':
                    self._accept_native(event.get('session_id'))
                    self.runtime_model = str(event.get('model') or '')
                elif kind == 'assistant':
                    for block in (event.get('message') or {}).get('content') or []:
                        if not isinstance(block, dict):
                            continue
                        if block.get('type') == 'text':
                            delta = block.get('text')
                            if not isinstance(delta, str):
                                raise RuntimeError('Cursor 文字事件格式不正確')
                            if delta:
                                text += delta
                                self._event('message_delta', content=delta)
                        elif block.get('type') == 'tool_use':
                            self._event('tool_start', name=block.get('name', 'unknown'),
                                        tool_id=block.get('id', ''), input=block.get('input', {}))
                elif kind == 'user':
                    # tool_result blocks echo back inside user messages; the prompt echo is dropped.
                    for block in (event.get('message') or {}).get('content') or []:
                        if isinstance(block, dict) and block.get('type') == 'tool_result':
                            self._event('tool_result', name=block.get('tool', 'tool'),
                                        tool_id=block.get('tool_use_id', ''),
                                        content=self._block_text(block.get('content')),
                                        is_error=bool(block.get('is_error')))
                elif kind == 'result':
                    result = event
                # thinking and unknown events are never persisted (hidden reasoning policy).
            returncode = process.wait()
            stderr.join(timeout=1)
            if self._timeout_error:
                raise RuntimeError(self._timeout_error)
            if not self._cancelled:
                if not result:
                    raise RuntimeError(f'Cursor 未回傳完成事件（exit {returncode}）')
                if returncode or result.get('is_error'):
                    raise RuntimeError('Cursor 工作失敗：' + str(result.get('result') or self._stderr_tail[-1500:]))
                self._accept_native(result.get('session_id'))
        except Exception as exc:
            failure = sanitize(str(exc))
            self._terminate(process)
        finally:
            timer.cancel()
            if stderr.ident is not None:
                stderr.join(timeout=1)
            for pipe in (process.stdout, process.stderr):
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass
            if self._operation == operation:
                interrupted = self._cancelled or bool(failure)
                final_text = str(result.get('result') or '') if result else text
                self._event('message_end', content=final_text,
                            status='interrupted' if interrupted else 'complete')
                self._process = None
                if failure and not self._cancelled:
                    self._error(failure)
                elif not self._closed:
                    self.set_state('Connected')

    @staticmethod
    def _terminate(process):
        """Terminate only this invocation's owned process tree, never by name."""
        if process.poll() is not None:
            return
        try:
            if os.name == 'nt':
                run_hidden(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                    capture_output=True, timeout=5)
            else:
                os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    def _expire(self, operation):
        with self._operation_lock:
            if self._operation != operation or self._process is None:
                return
            self._timeout_error = 'Cursor 超過本次執行時間上限，已停止此工作'
            process = self._process
        self._terminate(process)

    def stop_if_owned(self, expected):
        with self._operation_lock:
            if expected != self._operation or self._process is None:
                return False
            self._cancelled = True
            process = self._process
        self._terminate(process)
        return True

    def stop(self):
        return self.stop_if_owned(self._operation)

    def disconnect(self):
        self.stop()
        if self._thread and self._thread.ident is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=8)
        self._closed = True
        self.set_state('Disconnected')

    def diagnostics(self):
        return dict(super().diagnostics(), harness='cursor',
                    native_session_id=self._native_session_id,
                    runtime_model=self.runtime_model,
                    stderr_tail=sanitize(self._stderr_tail), probe=self._last_probe,
                    approval_owner='Cursor CLI headless（no Workspace approval bridge）')
