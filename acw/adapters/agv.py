"""Antigravity headless transport (official agy CLI, stream-json NDJSON).

Login state stays in the agy CLI keyring (Google sign-in); Workspace never reads
credentials or writes agy configuration. Prompts travel as direct argv (no shell).
Headless `-p` grants the agent tool access with no per-window approval bridge, so
this transport exposes supports_approval=False; `--mode plan` (verified read-only)
is the in-panel safety lever. `--dangerously-skip-permissions` is never passed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import uuid

from ._proc import popen_hidden, run_hidden
from .base import Adapter, Capabilities
from ..security import sanitize


SESSION = re.compile(r'agv-[0-9a-f]{32}')
NATIVE_SESSION = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
DETAIL = ('Antigravity CLI（agy headless -p）· 工具存取與權限由 agy 管理，本視窗無法逐次核准；'
          '「規劃（plan）」模式為已驗證唯讀。模型清單來自 agy models。')
MAX_LINE = 1024 * 1024
MAX_PROMPT = 20000  # Windows command line cap; longer content must go through project files.


def find_agy():
    """Locate the official agy.exe installed by the Antigravity CLI installer."""
    local = os.environ.get('LOCALAPPDATA')
    if local:
        candidate = Path(local) / 'agy' / 'bin' / 'agy.exe'
        if candidate.is_file():
            return str(candidate)
    return shutil.which('agy.exe') or shutil.which('agy') or ''


def resolve_agy_command(executable):
    """Settings may override the auto-detected agy path; never accept a shell wrapper."""
    executable = str(executable or '').strip()
    if not executable:
        found = find_agy()
        if not found:
            raise FileNotFoundError('找不到 Antigravity CLI（agy）；請先安裝或於設定選擇 agy.exe')
        return found
    path = Path(executable)
    if path.suffix.lower() in ('.cmd', '.bat', '.ps1'):
        raise ValueError('請選擇 agy 原生 executable，不支援 shell wrapper')
    if not path.is_file():
        raise FileNotFoundError('找不到 Antigravity CLI 執行檔')
    return str(path)


def parse_models(text):
    """`agy models` prints 'Fetching available models...' then 'id\\tDisplay name' lines."""
    models = []
    for line in (text or '').splitlines():
        if '\t' not in line:
            continue
        identifier, name = line.split('\t', 1)
        identifier, name = identifier.strip(), name.strip()
        if identifier and name and not identifier.lower().startswith('fetching'):
            models.append({'id': identifier, 'name': name})
    return models


class AgvAdapter(Adapter):
    agent = 'agv'

    def __init__(self, emit, executable='', **settings):
        super().__init__(emit, executable, **settings)
        self._exe = ''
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
            supports_effort=False, supports_project=True, supports_cancel=True, supports_tools=True,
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
            raise ValueError('Antigravity run_budget 必須介於 30 與 14400 秒')
        return int(value)

    def probe(self):
        """Check the installed CLI protocol with --help/--version only (no inference)."""
        self._budget()
        self._exe = resolve_agy_command(self.executable)
        self.executable = self._exe
        completed = run_hidden([self._exe, '--help'], stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, encoding='utf-8', errors='replace', timeout=30)
        # agy renders help on stderr (Go flag convention); accept either stream.
        help_text = (completed.stdout or '') + (completed.stderr or '')
        required = ('--print', '--output-format', '--conversation', '--model', '--mode', '--print-timeout')
        if any(flag not in help_text for flag in required):
            raise RuntimeError('Antigravity CLI 不支援必要的 stream-json 協定；請檢查 executable 與版本')
        version = run_hidden([self._exe, '--version'], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, encoding='utf-8', errors='replace', timeout=30)
        version_text = (version.stdout or '') + (version.stderr or '')
        self.version = version_text.strip().splitlines()[-1] if version.returncode == 0 and version_text.strip() else ''
        self._last_probe = {'executable': self._exe, 'detail': DETAIL, 'protocol': 'stream-json'}
        return dict(self._last_probe)

    def fetch_models(self):
        """Live model catalog; requires the CLI's own login. Best-effort."""
        completed = run_hidden([self._exe, 'models'], cwd=self.cwd or None, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=90)
        catalog = parse_models((completed.stdout or '') + (completed.stderr or ''))
        if not catalog:
            raise RuntimeError('Antigravity 模型清單未取得（可能尚未在 agy 完成 Google 登入）：'
                               + (completed.stderr or '')[-300:])
        return catalog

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
            raise RuntimeError('請先停止或等待 Antigravity 工作完成')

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
            'local_harness': 'antigravity', 'title': self.session_id}
        self._event('session', session_id=self.session_id,
                    native_session_id=self._native_session_id, cwd=self.cwd,
                    local_harness='antigravity')

    def create_session(self):
        self._idle()
        if self.state != 'Connected':
            raise RuntimeError('請先連線 Antigravity')
        self.session_id = 'agv-' + uuid.uuid4().hex
        self._native_session_id = ''
        self._publish_session()
        return self.session_id

    def restore_session_metadata(self, session_id, metadata):
        if not SESSION.fullmatch(str(session_id)):
            raise ValueError('對話 ID 不屬於 Antigravity；請建立新對話')
        native = str(metadata.get('native_session_id') or '')
        if native and not NATIVE_SESSION.fullmatch(native):
            raise ValueError('Antigravity native session ID 格式不正確')
        cwd = metadata.get('cwd') or self.cwd
        if os.path.normcase(str(Path(cwd).resolve())) != os.path.normcase(str(Path(self.cwd).resolve())):
            raise ValueError('Antigravity 對話不屬於目前 Project')
        self._sessions[session_id] = dict(metadata, id=session_id, cwd=cwd, native_session_id=native)

    def resume_session(self, session_id):
        self._idle()
        if self.state != 'Connected':
            raise RuntimeError('請先連線 Antigravity')
        row = self._sessions.get(session_id)
        if not row or not SESSION.fullmatch(str(session_id)):
            raise ValueError('找不到 Workspace 保存的 Antigravity 對話')
        if os.path.normcase(str(Path(row['cwd']).resolve())) != os.path.normcase(str(Path(self.cwd).resolve())):
            raise ValueError('Antigravity 對話不屬於目前 Project')
        self.session_id = session_id
        self._native_session_id = row.get('native_session_id', '')
        self._publish_session()
        return session_id

    def list_sessions(self):
        return [dict(row) for row in self._sessions.values() if row['cwd'] == self.cwd]

    def _argv(self, content, model=None, effort=None):
        args = [self._exe, '--output-format', 'stream-json',
                '--print-timeout', f'{self._budget()}s']
        mode = str(self.settings.get('mode') or '').strip()
        if mode in ('plan', 'accept-edits', 'auto'):
            args += ['--mode', mode]
        selected = str(model or self.settings.get('default_model') or '').strip()
        if selected:
            if len(selected) > 256 or any(ord(c) < 32 for c in selected):
                raise ValueError('Antigravity 模型名稱格式不正確')
            args += ['--model', selected]
        chosen_effort = str(effort or '').strip()
        if chosen_effort:
            raise ValueError('Antigravity 推理強度由模型名稱選擇（agy models，例如 -high/-medium/-low）')
        if self._native_session_id:
            if not NATIVE_SESSION.fullmatch(self._native_session_id):
                raise ValueError('Antigravity native session ID 格式不正確')
            args += ['--conversation', self._native_session_id]
        return args + ['-p', content]

    def send_message(self, content, model=None, effort=None, attachments=None):
        with self._operation_lock:
            self._idle()
            if self.state != 'Connected':
                raise RuntimeError('請先連線 Antigravity')
            if attachments:
                raise ValueError('Antigravity 面板不支援附件；請在提示中指定專案內的檔案')
            if not isinstance(content, str) or not content.strip():
                raise ValueError('Message is empty')
            if len(content) > MAX_PROMPT:
                raise ValueError(f'Antigravity headless 訊息上限 {MAX_PROMPT} 字元；請改用專案內檔案')
            if not self.cwd or not Path(self.cwd).is_dir():
                raise ValueError('請先選擇有效的 Project 資料夾')
            if not self.session_id:
                self.create_session()
            argv = self._argv(content, model, effort)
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
                args=(process, self._operation), daemon=True, name='acw-agv-stream')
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
    def _subagent_input(step):
        """Normalize agy subagent_info / invoke_subagent into a recognizer-friendly payload."""
        info = step.get('subagent_info') or {}
        rows = info.get('subagents') if isinstance(info, dict) else None
        tasks = []
        for row in (rows or []):
            if isinstance(row, dict):
                tasks.append({'subagent_type': row.get('type_name') or row.get('role') or '',
                              'description': row.get('role') or row.get('type_name') or ''})
        tool_info = step.get('tool_info') or {}
        params = tool_info.get('parameters') if isinstance(tool_info, dict) else None
        if not tasks and isinstance(params, dict) and params:
            tasks.append({'subagent_type': str(params.get('type') or params.get('subagent_type') or ''),
                          'description': str(params.get('task') or params.get('prompt')
                                             or params.get('role') or params.get('description') or '')})
        return {'tasks': tasks} if tasks else {}

    def _read_run(self, process, operation):
        stderr = threading.Thread(target=self._read_stderr, args=(process,), daemon=True)
        timer = threading.Timer(self._budget() + 30, self._expire, args=(operation,))
        timer.daemon = True
        result = None
        text = ''
        failure = ''
        started_steps = set()
        subagent_steps = set()
        try:
            stderr.start()
            timer.start()
            while line := process.stdout.readline(MAX_LINE + 1):
                if len(line) > MAX_LINE:
                    raise RuntimeError('Antigravity JSONL 事件超過 1 MiB 上限')
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    raise RuntimeError('Antigravity stdout 未遵循 stream-json 協定') from None
                if not isinstance(event, dict):
                    raise RuntimeError('Antigravity 回傳無效的 JSONL 事件')
                kind = event.get('event')
                if kind == 'init':
                    self._accept_native(event.get('conversation_id'))
                    init = event.get('init') or {}
                    self.runtime_model = str(init.get('model') or self.settings.get('default_model') or '')
                elif kind == 'step_update':
                    step = event.get('step_update') or {}
                    state = step.get('state')
                    step_type = step.get('step_type')
                    if step_type == 'agent_response':
                        delta = step.get('text_delta')
                        if isinstance(delta, str) and delta:
                            text += delta
                            self._event('message_delta', content=delta)
                    elif step_type == 'tool':
                        index = step.get('step_index')
                        tool_info = step.get('tool_info') or {}
                        name = str(step.get('tool_name') or (tool_info.get('name') if isinstance(tool_info, dict) else '') or 'unknown')
                        is_subagent = bool(step.get('subagent_info')) or name in (
                            'invoke_subagent', 'define_subagent', 'browser_subagent', 'manage_subagents')
                        tool_id = f'step-{index}'
                        if is_subagent:
                            subagent_steps.add(index)
                            if state == 'ACTIVE' or index not in started_steps:
                                started_steps.add(index)
                                self._event('tool_start', name='invoke_subagent',
                                            tool_id=tool_id, input=self._subagent_input(step))
                            if state == 'DONE':
                                error = tool_info.get('error') if isinstance(tool_info, dict) else None
                                self._event('tool_result', name='invoke_subagent', tool_id=tool_id,
                                            content=str(tool_info.get('output') or '') if isinstance(tool_info, dict) else '',
                                            is_error=bool(error))
                        elif state == 'ACTIVE':
                            started_steps.add(index)
                            self._event('tool_start', name=name, tool_id=tool_id,
                                        input=tool_info.get('parameters') if isinstance(tool_info, dict) else {})
                        elif state == 'DONE':
                            if index not in started_steps:
                                started_steps.add(index)
                                self._event('tool_start', name=name, tool_id=tool_id,
                                            input=tool_info.get('parameters') if isinstance(tool_info, dict) else {})
                            error = tool_info.get('error') if isinstance(tool_info, dict) else None
                            self._event('tool_result', name=name, tool_id=tool_id,
                                        content=str(tool_info.get('output') or '') if isinstance(tool_info, dict) else '',
                                        is_error=bool(error))
                elif kind == 'result':
                    result = event.get('result')
                    if isinstance(result, dict):
                        self._accept_native(result.get('conversation_id'))
                    else:
                        result = None
            returncode = process.wait()
            stderr.join(timeout=1)
            if self._timeout_error:
                raise RuntimeError(self._timeout_error)
            if not self._cancelled:
                if not result:
                    raise RuntimeError(f'Antigravity 未回傳完成事件（exit {returncode}）')
                if returncode or str(result.get('status')) != 'SUCCESS':
                    raise RuntimeError('Antigravity 工作失敗：' + str(result.get('error') or self._stderr_tail[-1500:]))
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
                final_text = str(result.get('response') or '') if result else text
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
            self._timeout_error = 'Antigravity 超過本次執行時間上限，已停止此工作'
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
        return dict(super().diagnostics(), harness='antigravity',
                    native_session_id=self._native_session_id,
                    runtime_model=self.runtime_model,
                    stderr_tail=sanitize(self._stderr_tail), probe=self._last_probe,
                    approval_owner='Antigravity CLI headless（no Workspace approval bridge）')
