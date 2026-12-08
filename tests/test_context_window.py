import unittest
from types import SimpleNamespace
from unittest import mock

from core import config, context_window, db, llm


class TestContextWindow(unittest.TestCase):
    def test_snapshot_and_format(self):
        snap = context_window.context_snapshot(120_000, 4_000, limit=1_000_000)
        self.assertEqual(snap['used'], 124_000)
        self.assertAlmostEqual(snap['percent'], 0.124)
        self.assertEqual(context_window.format_snapshot(snap),
                         '124,000 / 1,000,000 (12.4%)')

    def test_hint_due_respects_threshold_and_repeat_step(self):
        with mock.patch.object(config, 'CONTEXT_COMPACT_THRESHOLD', 0.30), \
                mock.patch.object(config, 'CONTEXT_COMPACT_REPEAT_STEP', 0.10):
            hint = {'role': db.INSERT_USER_ROLE,
                    'content': context_window.build_hint(
                        context_window.context_snapshot(310_000, limit=1_000_000))}
            self.assertTrue(context_window.hint_due(
                [], context_window.context_snapshot(300_000, limit=1_000_000)))
            self.assertFalse(context_window.hint_due(
                [hint], context_window.context_snapshot(350_000, limit=1_000_000)))
            self.assertTrue(context_window.hint_due(
                [hint], context_window.context_snapshot(410_000, limit=1_000_000)))

    def test_metrics_use_latest_request_not_cumulative(self):
        total = SimpleNamespace(prompt_tokens=999_999, completion_tokens=999)
        usage = SimpleNamespace(prompt_tokens=300_000, completion_tokens=500)
        with mock.patch.object(config, 'CONTEXT_WINDOW_TOKENS', 1_000_000):
            llm._set_context_metrics(total, usage)
        self.assertEqual(total.context_used_tokens, 300_500)
        self.assertEqual(total.context_window_tokens, 1_000_000)
        self.assertAlmostEqual(total.context_percent, 0.3005)

    def test_compaction_hint_is_insert_user(self):
        messages, new_history = [], []
        usage = SimpleNamespace(prompt_tokens=310_000, completion_tokens=100)
        with mock.patch.object(config, 'CONTEXT_COMPACT_THRESHOLD', 0.30), \
                mock.patch.object(config, 'CONTEXT_COMPACT_REPEAT_STEP', 0.10), \
                mock.patch.object(config, 'CONTEXT_WINDOW_TOKENS', 1_000_000), \
                mock.patch.object(llm, '_persist') as persist, \
                mock.patch.object(llm.events, 'ev_warning'):
            added = llm._maybe_context_hint(
                messages, usage, 'session', '', new_history)
        self.assertTrue(added)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]['role'], db.INSERT_USER_ROLE)
        self.assertIn('<context_budget>', messages[0]['content'])
        self.assertEqual(new_history, messages)
        persist.assert_called_once()


if __name__ == '__main__':
    unittest.main()
