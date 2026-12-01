"""Sub-agent dispatch recognition used by transcript cards and the dashboard."""
import unittest

from acw.presentation import subagent_event


class SubagentEventTests(unittest.TestCase):
    def test_claude_task_dispatch(self):
        info = subagent_event('tool_start', {'name': 'Task', 'arguments': {
            'description': 'audit auth flow', 'subagent_type': 'explore',
            'prompt': 'read the login code and list issues'}})
        self.assertEqual(info['label'], '⚡ 派工 · 子代理')
        self.assertIn('explore', info['summary'])
        self.assertIn('audit auth flow', info['summary'])

    def test_hermes_delegate_task_multi(self):
        info = subagent_event('tool_start', {'name': 'delegate_task', 'input': {
            'tasks': [{'goal': 'scan tests'}, {'goal': 'scan docs', 'model': 'gpt-x'}]}})
        self.assertIn('×2', info['summary'])
        self.assertIn('scan tests', info['summary'])
        self.assertIn('模型：gpt-x', info['summary'])

    def test_tool_result_label(self):
        info = subagent_event('tool_result', {'name': 'Task', 'result': 'done'})
        self.assertEqual(info['label'], '⚡ 子代理結果')

    def test_ordinary_tools_are_not_dispatches(self):
        self.assertIsNone(subagent_event('tool_start', {'name': 'Read', 'arguments': {}}))
        self.assertIsNone(subagent_event('tool_start', {'name': 'Bash', 'arguments': {'command': 'ls'}}))
        self.assertIsNone(subagent_event('command', {'name': 'Task'}))

    def test_missing_payload_still_labels(self):
        info = subagent_event('tool_start', {'name': 'delegate_task'})
        self.assertIn('子代理', info['summary'])


if __name__ == '__main__':
    unittest.main()
