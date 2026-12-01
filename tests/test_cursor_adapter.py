"""Cursor adapter contracts with fixture streams and no live inference."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acw.adapters.cursor import CursorAdapter, parse_models


NATIVE_ID = '4d57b91e-c7e6-4082-a805-36566bb2fb4f'
HELP_TEXT = ' '.join(('--print', '--output-format', '--resume', '--model', '--list-models', '--workspace'))
MODEL_TEXT = ('Available models\n\nauto - Auto (default)\n'
              'claude-opus-5-thinking-high - Claude Opus 5 1M Thinking\n'
              'cursor-grok-4.5-high - Grok 4.5\n')


class Completed:
    def __init__(self, stdout='', returncode=0):
        self.stdout, self.returncode = stdout, returncode
        self.stderr = ''


class FixtureProcess:
    def __init__(self, packets=(), exit_code=0):
        self.stdout = io.StringIO(''.join(json.dumps(packet) + '\n' for packet in packets))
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


def packets(text='OK', is_error=False):
    return [
        {'type': 'system', 'subtype': 'init', 'session_id': NATIVE_ID, 'model': 'Composer 2.5'},
        {'type': 'thinking', 'subtype': 'delta', 'text': 'hidden reasoning must not surface'},
        {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': 't1', 'name': 'Task',
             'input': {'description': 'scan tests', 'subagent_type': 'explore'}}]}},
        {'type': 'user', 'message': {'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': 't1', 'content': 'found 3'}]}},
        {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': text}]}},
        {'type': 'result', 'subtype': 'success', 'is_error': is_error, 'result': text,
         'session_id': NATIVE_ID},
    ]


class CursorAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cwd = str(Path(self.temporary.name).resolve())
        self.events = []
        self.adapter = CursorAdapter(lambda kind, **data: self.events.append((kind, data)),
                                     run_budget=60)
        self.adapter._node, self.adapter._entry = 'node.exe', 'index.js'

    def kinds(self):
        return [kind for kind, _ in self.events]

    def connected(self):
        with patch('acw.adapters.cursor.run_hidden', return_value=Completed(MODEL_TEXT)), \
             patch('acw.adapters.cursor.resolve_cursor_command', return_value=('node.exe', 'index.js')):
            self.adapter.probe = lambda: {'executable': 'index.js'}
            caps = self.adapter.connect()
        return caps

    def test_parse_models_skips_header_lines(self):
        models = parse_models(MODEL_TEXT)
        self.assertEqual([m['id'] for m in models], ['auto', 'claude-opus-5-thinking-high', 'cursor-grok-4.5-high'])

    def test_probe_requires_protocol_flags(self):
        with patch('acw.adapters.cursor.resolve_cursor_command', return_value=('node.exe', 'index.js')), \
             patch('acw.adapters.cursor.run_hidden', return_value=Completed('nothing useful')) as hidden:
            with self.assertRaises(RuntimeError):
                self.adapter.probe()

    def test_connect_publishes_models(self):
        calls = []
        def fake_run(argv, **kwargs):
            calls.append(argv)
            if '--help' in argv:
                return Completed(HELP_TEXT)
            if '--version' in argv:
                return Completed('2026.11.22-test\n')
            return Completed(MODEL_TEXT)
        with patch('acw.adapters.cursor.resolve_cursor_command', return_value=('node.exe', 'index.js')), \
             patch('acw.adapters.cursor.run_hidden', side_effect=fake_run):
            caps = self.adapter.connect()
        self.assertEqual(self.adapter.state, 'Connected')
        self.assertEqual(len(caps.models), 3)
        self.assertEqual(self.adapter.version, '2026.11.22-test')

    def test_send_maps_stream_and_hides_thinking(self):
        self.connected()
        self.adapter.set_project(self.cwd)
        self.adapter.create_session()
        process = FixtureProcess(packets())
        with patch('acw.adapters.cursor.popen_hidden', return_value=process) as popen:
            self.adapter.send_message('do the thing')
            self.adapter._thread.join(timeout=10)
        self.assertEqual(self.adapter.state, 'Connected')
        kinds = self.kinds()
        self.assertIn('message_start', kinds)
        text = ''.join(data.get('content', '') for kind, data in self.events if kind == 'message_delta')
        self.assertEqual(text, 'OK')
        self.assertNotIn('hidden reasoning must not surface', str(self.events))
        start = next(data for kind, data in self.events if kind == 'tool_start')
        self.assertEqual((start['name'], start['tool_id']), ('Task', 't1'))
        result = next(data for kind, data in self.events if kind == 'tool_result')
        self.assertEqual((result['tool_id'], result['content']), ('t1', 'found 3'))
        end = next(data for kind, data in self.events if kind == 'message_end')
        self.assertEqual(end['status'], 'complete')
        self.assertEqual(self.adapter._native_session_id, NATIVE_ID)
        argv = popen.call_args.args[0]
        self.assertIn('--output-format', argv)
        self.assertEqual(argv[-1], 'do the thing')

    def test_resume_flag_and_model_selection(self):
        self.connected()
        self.adapter.set_project(self.cwd)
        self.adapter.create_session()
        self.adapter._native_session_id = NATIVE_ID
        self.adapter.settings['mode'] = 'plan'
        captured = {}
        def fake_popen(argv, *args, **kwargs):
            captured['argv'] = argv
            return FixtureProcess(packets())
        with patch('acw.adapters.cursor.popen_hidden', side_effect=fake_popen):
            self.adapter.send_message('next', model='gpt-5.6-sol-high')
            self.adapter._thread.join(timeout=10)
        argv = captured['argv']
        self.assertEqual(argv[argv.index('--resume') + 1], NATIVE_ID)
        self.assertEqual(argv[argv.index('--model') + 1], 'gpt-5.6-sol-high')
        self.assertEqual(argv[argv.index('--mode') + 1], 'plan')

    def test_error_result_sets_error_state(self):
        self.connected()
        self.adapter.set_project(self.cwd)
        self.adapter.create_session()
        with patch('acw.adapters.cursor.popen_hidden', return_value=FixtureProcess(packets('boom', is_error=True))):
            self.adapter.send_message('fail please')
            self.adapter._thread.join(timeout=10)
        self.assertEqual(self.adapter.state, 'Error')
        self.assertIn('boom', self.adapter.last_error)

    def test_prompt_length_guard(self):
        self.connected()
        self.adapter.set_project(self.cwd)
        with self.assertRaises(ValueError):
            self.adapter.send_message('x' * 30000)


if __name__ == '__main__':
    unittest.main()
