"""Antigravity adapter contracts with a fixture NDJSON stream and no live inference."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acw.adapters.agv import AgvAdapter, parse_models


NATIVE_ID = '2d80eb79-367f-4e1a-9e9c-12d4bb4c9c38'
HELP_TEXT = ' '.join(('--print', '--output-format', '--conversation', '--model', '--mode', '--print-timeout'))
MODEL_TEXT = 'Fetching available models...\ngemini-4-neon-high\tGemini 4 Neon (High)\ngemini-pro-orchestrator\tOrchestrator (Carbon)\n'


def step(index, state, step_type, **extra):
    payload = {'conversation_id': NATIVE_ID, 'step_index': index, 'state': state, 'step_type': step_type}
    payload.update(extra)
    return {'event': 'step_update', 'step_update': payload}


def packets(text='OK', status='SUCCESS', subagent=False):
    events = [
        {'event': 'init', 'conversation_id': NATIVE_ID,
         'init': {'cwd': 'C:/x', 'tools': ['run_command', 'write_to_file'], 'permission_mode': 'request-review', 'model': 'Gemini 4 Neon (High)'}},
        step(0, 'DONE', 'user_input'),
    ]
    if subagent:
        events.append(step(1, 'DONE', 'tool', tool_name='invoke_subagent', subagent_info={
            'subagents': [{'type_name': 'code-reviewer', 'role': 'audit auth', 'conversation_id': 'c1'}]}))
    else:
        events.append(step(1, 'ACTIVE', 'tool', tool_name='run_command',
                           tool_info={'name': 'run_command', 'parameters': {'CommandLine': 'echo hi'}}))
        events.append(step(1, 'DONE', 'tool', tool_name='run_command',
                           tool_info={'name': 'run_command', 'parameters': {}, 'output': 'hi'}))
    events += [
        step(2, 'ACTIVE', 'agent_response', text_delta=text[:2]),
        step(2, 'DONE', 'agent_response', text_delta=text[2:], duration_seconds=1.0),
        {'event': 'result', 'result': {'conversation_id': NATIVE_ID, 'status': status,
                                       'response': text, 'num_turns': 1, 'error': '' if status == 'SUCCESS' else 'boom'}},
    ]
    return events


class Completed:
    def __init__(self, stdout='', returncode=0):
        self.stdout, self.returncode = stdout, returncode
        self.stderr = ''


class FixtureProcess:
    def __init__(self, events=(), exit_code=0):
        self.stdout = io.StringIO(''.join(json.dumps(e) + '\n' for e in events))
        self.stderr = io.StringIO()
        self.pid = 999999
        self.returncode = None
        self.exit_code = exit_code

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = self.exit_code
        return self.returncode

    def kill(self):
        self.returncode = -9


class AgvAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cwd = str(Path(self.temporary.name).resolve())
        self.events = []
        self.adapter = AgvAdapter(lambda kind, **data: self.events.append((kind, data)), run_budget=60)
        self.adapter._exe = 'agy.exe'

    def kinds(self):
        return [kind for kind, _ in self.events]

    def connected(self):
        def fake_run(argv, **kwargs):
            if '--help' in argv:
                return Completed(HELP_TEXT)
            if '--version' in argv:
                return Completed('1.5.21\n')
            if 'models' in argv:
                return Completed(MODEL_TEXT)
            return Completed('')
        with patch('acw.adapters.agv.run_hidden', side_effect=fake_run), \
             patch('acw.adapters.agv.resolve_agy_command', return_value='agy.exe'):
            caps = self.adapter.connect()
        return caps

    def test_parse_models_skips_header(self):
        models = parse_models(MODEL_TEXT)
        self.assertEqual([m['id'] for m in models], ['gemini-4-neon-high', 'gemini-pro-orchestrator'])

    def test_probe_requires_protocol_flags(self):
        with patch('acw.adapters.agv.resolve_agy_command', return_value='agy.exe'), \
             patch('acw.adapters.agv.run_hidden', return_value=Completed('no flags here')):
            with self.assertRaises(RuntimeError):
                self.adapter.probe()

    def test_connect_publishes_models_and_version(self):
        caps = self.connected()
        self.assertEqual(self.adapter.state, 'Connected')
        self.assertEqual(len(caps.models), 2)
        self.assertEqual(self.adapter.version, '1.5.21')
        self.assertFalse(caps.supports_approval)

    def test_send_maps_stream(self):
        self.connected()
        self.adapter.set_project(self.cwd)
        self.adapter.create_session()
        with patch('acw.adapters.agv.popen_hidden', return_value=FixtureProcess(packets())) as popen:
            self.adapter.send_message('do it')
            self.adapter._thread.join(timeout=10)
        self.assertEqual(self.adapter.state, 'Connected')
        text = ''.join(d.get('content', '') for k, d in self.events if k == 'message_delta')
        self.assertEqual(text, 'OK')
        start = next(d for k, d in self.events if k == 'tool_start')
        self.assertEqual(start['name'], 'run_command')
        result = next(d for k, d in self.events if k == 'tool_result')
        self.assertEqual((result['content'], result['is_error']), ('hi', False))
        end = next(d for k, d in self.events if k == 'message_end')
        self.assertEqual(end['status'], 'complete')
        self.assertEqual(self.adapter._native_session_id, NATIVE_ID)
        self.assertEqual(self.adapter.runtime_model, 'Gemini 4 Neon (High)')
        argv = popen.call_args.args[0]
        self.assertIn('--output-format', argv)
        self.assertEqual(argv[-1], 'do it')

    def test_subagent_dispatch_recognized(self):
        self.connected()
        self.adapter.set_project(self.cwd)
        self.adapter.create_session()
        with patch('acw.adapters.agv.popen_hidden', return_value=FixtureProcess(packets(subagent=True))):
            self.adapter.send_message('fan out')
            self.adapter._thread.join(timeout=10)
        start = next(d for k, d in self.events if k == 'tool_start')
        self.assertEqual(start['name'], 'invoke_subagent')
        from acw.presentation import subagent_event
        info = subagent_event('tool_start', dict(name='invoke_subagent', input=start['input']))
        self.assertIsNotNone(info)
        self.assertIn('code-reviewer', info['summary'])

    def test_conversation_resume_and_mode(self):
        self.connected()
        self.adapter.set_project(self.cwd)
        self.adapter.create_session()
        self.adapter._native_session_id = NATIVE_ID
        self.adapter.settings['mode'] = 'plan'
        captured = {}
        def fake_popen(argv, *a, **k):
            captured['argv'] = argv
            return FixtureProcess(packets())
        with patch('acw.adapters.agv.popen_hidden', side_effect=fake_popen):
            self.adapter.send_message('next', model='gemini-4-neon-high')
            self.adapter._thread.join(timeout=10)
        argv = captured['argv']
        self.assertEqual(argv[argv.index('--conversation') + 1], NATIVE_ID)
        self.assertEqual(argv[argv.index('--model') + 1], 'gemini-4-neon-high')
        self.assertEqual(argv[argv.index('--mode') + 1], 'plan')

    def test_error_status_sets_error_state(self):
        self.connected()
        self.adapter.set_project(self.cwd)
        self.adapter.create_session()
        with patch('acw.adapters.agv.popen_hidden', return_value=FixtureProcess(packets('boom', status='ERROR'))):
            self.adapter.send_message('fail')
            self.adapter._thread.join(timeout=10)
        self.assertEqual(self.adapter.state, 'Error')
        self.assertIn('boom', self.adapter.last_error)

    def test_prompt_and_effort_guards(self):
        self.connected()
        self.adapter.set_project(self.cwd)
        with self.assertRaises(ValueError):
            self.adapter.send_message('x' * 30000)
        with self.assertRaises(ValueError):
            self.adapter.send_message('ok', effort='turbo')


if __name__ == '__main__':
    unittest.main()
