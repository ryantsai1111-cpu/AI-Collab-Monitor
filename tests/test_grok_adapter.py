"""Grok transport contracts against a fake xAI API (no network, no live key)."""
from __future__ import annotations
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from acw.adapters.grok import GrokAdapter


def sse(*contents, error=None):
    if error is not None:
        return [json.dumps(error).encode()]
    rows = []
    for content in contents:
        rows.append(('data: ' + json.dumps({'choices': [{'delta': {'content': content}}]})).encode() + b'\n')
    rows.append(b'data: [DONE]\n')
    return rows


class FakeResponse:
    def __init__(self, rows=(), payload=None):
        self.rows, self.payload = rows, payload
        self.closed = False

    def __iter__(self):
        return iter(self.rows)

    def read(self):
        return json.dumps(self.payload or {}).encode()

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class GrokAdapterTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.adapter = GrokAdapter(lambda kind, **data: self.events.append((kind, data)),
                                   api_key_env='ACW_TEST_GROK_ENV')
        import os
        os.environ['ACW_TEST_GROK_ENV'] = 'fixture-value'
        self.addCleanup(os.environ.pop, 'ACW_TEST_GROK_ENV', None)

    def connect(self):
        response = FakeResponse(payload={'data': [{'id': 'grok-4'}, {'id': 'grok-code-fast-1'}]})
        with patch('urllib.request.urlopen', return_value=response):
            caps = self.adapter.connect()
        return caps

    def test_missing_key_reports_env_name(self):
        import os
        os.environ.pop('ACW_TEST_GROK_ENV', None)
        with self.assertRaises(Exception) as caught:
            self.adapter.connect()
        self.assertIn('ACW_TEST_GROK_ENV', str(caught.exception))
        self.assertEqual(self.adapter.state, 'Error')

    def test_probe_lists_models_only(self):
        caps = self.connect()
        self.assertEqual(caps.models, ['grok-4', 'grok-code-fast-1'])
        self.assertEqual(self.adapter.state, 'Connected')

    def test_send_streams_and_records_history(self):
        self.connect()
        self.adapter.create_session()
        captured = {}
        def fake_urlopen(request, timeout=None):
            captured['body'] = json.loads(request.data.decode())
            captured['auth'] = request.get_header('Authorization')
            return FakeResponse(sse('Hel', 'lo'))
        with patch('urllib.request.urlopen', side_effect=fake_urlopen):
            self.adapter.send_message('hi there', model='grok-4')
            self.adapter._thread.join(timeout=10)
        text = ''.join(data.get('content', '') for kind, data in self.events if kind == 'message_delta')
        self.assertEqual(text, 'Hello')
        self.assertEqual(captured['body']['messages'], [{'role': 'user', 'content': 'hi there'}])
        self.assertTrue(captured['auth'].startswith('Bearer '))
        history = self.adapter.get_history()
        self.assertEqual([m['role'] for m in history], ['user', 'assistant'])
        self.assertEqual(history[1]['content'], 'Hello')
        end = next(data for kind, data in self.events if kind == 'message_end')
        self.assertEqual(end['status'], 'complete')

    def test_second_send_carries_history(self):
        self.connect()
        self.adapter.create_session()
        seen = []
        def fake_urlopen(request, timeout=None):
            seen.append(json.loads(request.data.decode())['messages'])
            return FakeResponse(sse('two'))
        with patch('urllib.request.urlopen', side_effect=fake_urlopen):
            self.adapter.send_message('one', model='grok-4')
            self.adapter._thread.join(timeout=10)
            self.adapter.send_message('again', model='grok-4')
            self.adapter._thread.join(timeout=10)
        self.assertEqual([m['role'] for m in seen[1]], ['user', 'assistant', 'user'])

    def test_http_error_drops_unaccepted_turn(self):
        self.connect()
        self.adapter.create_session()
        error = urllib.error.HTTPError('https://api.x.ai/v1/chat/completions', 401, 'Unauthorized',
                                       {}, io.BytesIO(b'{"error":"bad key"}'))
        def fake_urlopen(request, timeout=None):
            raise error
        with patch('urllib.request.urlopen', side_effect=fake_urlopen):
            self.adapter.send_message('hello', model='grok-4')
            self.adapter._thread.join(timeout=10)
        self.assertEqual(self.adapter.state, 'Error')
        self.assertEqual(self.adapter.get_history(), [])

    def test_key_never_appears_in_events(self):
        self.connect()
        self.adapter.create_session()
        with patch('urllib.request.urlopen', return_value=FakeResponse(sse('x'))):
            self.adapter.send_message('hi', model='grok-4')
            self.adapter._thread.join(timeout=10)
        self.assertNotIn('fixture-value', str(self.events))


if __name__ == '__main__':
    unittest.main()
