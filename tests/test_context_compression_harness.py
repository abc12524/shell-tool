"""上下文压缩方案升级（P1–P4 + O2/O3/O4）的单元测试。"""
import asyncio
import inspect
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from core import config, context_window, db, llm, main as main_mod  # noqa: E402
from core import tools as tools_mod  # noqa: E402


def _tool_call(call_id="c1", name="execute_system_command", args="{}"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


def _usage(prompt=600_000, completion=1000):
    return SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)


class TestHistoryFramework(unittest.TestCase):
    def test_format_history_message_wraps_preamble_and_summary(self):
        out = context_window.format_history_message("SUM")
        self.assertTrue(out.startswith("<history>\n"))
        self.assertTrue(out.endswith("\n</history>"))
        self.assertIn(context_window.HISTORY_PREAMBLE, out)
        self.assertIn("SUM", out)
        self.assertEqual(context_window.format_compressed_message("SUM"), out)
        self.assertIn("checkpoint", context_window.HISTORY_PREAMBLE)
        self.assertIn("todo", context_window.HISTORY_PREAMBLE)
        self.assertIn("不要复制待办正文", context_window.HISTORY_PREAMBLE)

    def test_format_history_message_empty_summary_safe(self):
        out = context_window.format_history_message("")
        self.assertTrue(out.startswith("<history>\n"))
        self.assertTrue(out.endswith("\n</history>"))
        self.assertIn(context_window.HISTORY_PREAMBLE, out)

    def test_rebuild_messages_uses_history_framework(self):
        msgs = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "CURRENT"},
        ]
        with mock.patch.object(config, "CONTEXT_KEEP_MESSAGES", 4), \
                mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 100000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50):
            out = context_window.rebuild_messages(msgs, "REBUILD SUM")
        hist = [m for m in out if m.get("role") == db.INSERT_USER_ROLE]
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["content"],
                         context_window.format_history_message("REBUILD SUM"))

    def test_main_pinned_summary_uses_shared_formatter(self):
        source = inspect.getsource(main_mod)
        self.assertIn("context_window.format_history_message(pinned_content)",
                      source)


class TestCompressionContracts(unittest.TestCase):
    def test_hints_contain_contract_and_keep_tags(self):
        snap = context_window.context_snapshot(310_000, limit=1_000_000)
        hint = context_window.build_hint(snap)
        self.assertIn("<context_budget>", hint)
        self.assertIn("</context_budget>", hint)
        self.assertIn("31.0%", hint)
        self.assertIn("310,000 / 1,000,000 tokens", hint)
        for kw in ("关键决策", "关键结论", "文件路径", "约束与用户偏好",
                   "关键数据", "合并", "不要复制待办正文"):
            self.assertIn(kw, hint)
        hard = context_window.build_hard_hint(snap)
        self.assertIn("<context_hard_watermark>", hard)
        self.assertIn("</context_hard_watermark>", hard)
        self.assertIn("31.0%", hard)
        self.assertIn("50%", hard)
        for kw in ("关键决策", "关键结论", "文件路径", "约束与用户偏好",
                   "关键数据", "合并", "不要复制"):
            self.assertIn(kw, hard)

    def test_compress_context_tool_description_contains_contract(self):
        tool = next(t for t in tools_mod.TOOLS
                    if t["function"]["name"] == "compress_context")
        desc = tool["function"]["description"]
        content_desc = tool["function"]["parameters"]["properties"]["content"]["description"]
        for text in (desc, content_desc):
            self.assertIn("关键决策", text)
            self.assertIn("关键数据", text)
        self.assertIn("不要丢弃", desc)
        self.assertIn("不要复制待办正文", content_desc)

    def test_system_prompt_has_todo_mismatch_rule(self):
        prompt = main_mod.build_system_prompt()
        self.assertIn("若现有 todo 与当前任务不再匹配", prompt)
        self.assertIn("cancelled", prompt)
        self.assertIn("todo_add", prompt)


class TestToolTailTruncation(unittest.TestCase):
    def test_truncate_keeps_head_and_tail_and_is_idempotent(self):
        text = "HEAD_MARKER" + "x" * 5000 + "TAIL_ERROR"
        with mock.patch.object(config, "CONTEXT_KEEP_TOOL_TAIL_CHARS", 60):
            out = context_window._truncate_tool_text(text, 300)
        self.assertLessEqual(len(out), 300)
        self.assertTrue(out.startswith("HEAD_MARKER"))
        self.assertTrue(out.endswith("TAIL_ERROR"))
        self.assertIn("已截断", out)
        self.assertIn(str(len(text)), out)
        self.assertEqual(context_window._truncate_tool_text(out, 300), out)

    def test_truncate_tiny_budget_never_exceeds(self):
        text = "A" * 1000
        for max_chars in (1, 5, 10, 40):
            out = context_window._truncate_tool_text(text, max_chars, tail_chars=20)
            self.assertLessEqual(len(out), max_chars)

    def test_rebuild_messages_keeps_tool_tail_error(self):
        huge = "LOG" + "y" * 10000 + "TAIL_ERROR"
        msgs = [
            {"role": "system", "content": "SYS"},
            {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1")]},
            {"role": "tool", "tool_call_id": "c1", "content": huge},
            {"role": "user", "content": "CURRENT"},
        ]
        with mock.patch.object(config, "CONTEXT_KEEP_MESSAGES", 2), \
                mock.patch.object(config, "CONTEXT_KEEP_TOOL_CHARS", 300), \
                mock.patch.object(config, "CONTEXT_KEEP_TOOL_TAIL_CHARS", 60), \
                mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 100000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50):
            out = context_window.rebuild_messages(msgs, "SUMMARY")
        tool_msgs = [m for m in out if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertLessEqual(len(tool_msgs[0]["content"]), 300)
        self.assertTrue(tool_msgs[0]["content"].endswith("TAIL_ERROR"))

    def test_new_config_defaults_and_env_example(self):
        self.assertEqual(config.CONTEXT_KEEP_TOOL_TAIL_CHARS, 800)
        self.assertTrue(config.CONTEXT_PRUNE_TOOL_ON_HARD)
        self.assertEqual(config.CONTEXT_LOCAL_COMPRESS_MAX_RETRIES, 1)
        path = os.path.join(_ROOT, ".env.example")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("CONTEXT_KEEP_TOOL_TAIL_CHARS=800", text)
        self.assertIn("CONTEXT_PRUNE_TOOL_ON_HARD=true", text)
        self.assertIn("CONTEXT_LOCAL_COMPRESS_MAX_RETRIES=1", text)


class TestHardPrune(unittest.TestCase):
    def test_prune_only_long_tool_strings_and_not_todo(self):
        long_todo_json = ('{"status":"ok","result":{"kind":"todo","items":["'
                          + "T" * 600 + '"]}}')
        long_todo_block = "<todo version=\"1\">" + "待办" * 300 + "</todo>"
        msgs = [
            {"role": "tool", "tool_call_id": "c1",
             "content": "HEAD" + "x" * 1000 + "TAIL"},
            {"role": "tool", "tool_call_id": "c2", "content": long_todo_json},
            {"role": "tool", "tool_call_id": "c3", "content": long_todo_block},
            {"role": db.INSERT_USER_ROLE, "content": long_todo_block},
            {"role": "tool", "tool_call_id": "c4",
             "content": [{"type": "text", "text": "x" * 1000}]},
            {"role": "tool", "tool_call_id": "c5", "content": "short"},
            {"role": "tool", "tool_call_id": "c6",
             "content": "HEAD2" + "z" * 1000 + "TAIL2"},
        ]
        orig_first = msgs[0]
        orig_last = msgs[-1]
        with mock.patch.object(config, "CONTEXT_KEEP_TOOL_TAIL_CHARS", 40):
            changed = context_window.prune_tool_results(msgs, max_chars=200)
        self.assertEqual(changed, 2)
        self.assertEqual(len(msgs[0]["content"]), 200)
        self.assertIn("已截断", msgs[0]["content"])
        self.assertTrue(msgs[0]["content"].endswith("TAIL"))
        self.assertIsNot(msgs[0], orig_first)
        self.assertGreater(len(orig_first["content"]), 1000)
        self.assertIsNot(msgs[-1], orig_last)
        self.assertGreater(len(orig_last["content"]), 1000)
        # todo 工具结果 / insert_user todo / 非 str 均未变
        self.assertEqual(msgs[1]["content"], long_todo_json)
        self.assertEqual(msgs[2]["content"], long_todo_block)
        self.assertEqual(msgs[3]["content"], long_todo_block)
        self.assertIsInstance(msgs[4]["content"], list)
        self.assertEqual(msgs[5]["content"], "short")
        # 幂等
        with mock.patch.object(config, "CONTEXT_KEEP_TOOL_TAIL_CHARS", 40):
            self.assertEqual(
                context_window.prune_tool_results(msgs, max_chars=200), 0)

    def test_maybe_auto_compress_prunes_and_returns_pruned(self):
        content = "HEAD" + "A" * 4000 + "TAIL_ERROR"
        messages = [
            {"role": "system", "content": "SYS"},
            {"role": "assistant", "content": "",
             "tool_calls": [_tool_call("c1")]},
            {"role": "tool", "tool_call_id": "c1", "content": content},
        ]
        warnings = []

        def fake_warn(message, code=None, silent=False):
            warnings.append((message, code))

        with mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 2000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50), \
                mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", True), \
                mock.patch.object(config, "CONTEXT_PRUNE_TOOL_ON_HARD", True), \
                mock.patch.object(config, "CONTEXT_KEEP_TOOL_CHARS", 200), \
                mock.patch.object(config, "CONTEXT_KEEP_TOOL_TAIL_CHARS", 60), \
                mock.patch.object(llm.events, "ev_warning", side_effect=fake_warn), \
                mock.patch.object(llm.db, "save_handoff") as save_handoff, \
                mock.patch.object(llm.db, "save_summary") as save_summary:
            state = {"reminded": False}
            result = asyncio.run(llm._maybe_auto_compress(
                messages, None, None, "", [], state=state))
        self.assertEqual(result, "pruned")
        self.assertFalse(state["reminded"])
        self.assertTrue(any(c == "context_pruned" for _, c in warnings))
        self.assertFalse(any(m.get("role") == db.INSERT_USER_ROLE
                             and "context_hard_watermark" in (m.get("content") or "")
                             for m in messages))
        self.assertFalse(any(m.get("role") == db.INSERT_USER_ROLE
                             and "context_budget" in (m.get("content") or "")
                             for m in messages))
        save_handoff.assert_not_called()
        save_summary.assert_not_called()
        self.assertLessEqual(len(messages[2]["content"]), 200)
        self.assertTrue(messages[2]["content"].endswith("TAIL_ERROR"))

    def test_maybe_auto_compress_still_hard_reminds_after_prune(self):
        content = "HEAD" + "A" * 4000 + "TAIL_ERROR"
        messages = [
            {"role": "system", "content": "SYS"},
            {"role": "assistant", "content": "",
             "tool_calls": [_tool_call("c1")]},
            {"role": "tool", "tool_call_id": "c1", "content": content},
            {"role": "user", "content": "U" * 4000},
        ]
        warnings = []

        def fake_warn(message, code=None, silent=False):
            warnings.append((message, code))

        with mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 2000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50), \
                mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", True), \
                mock.patch.object(config, "CONTEXT_PRUNE_TOOL_ON_HARD", True), \
                mock.patch.object(config, "CONTEXT_KEEP_TOOL_CHARS", 200), \
                mock.patch.object(config, "CONTEXT_KEEP_TOOL_TAIL_CHARS", 60), \
                mock.patch.object(llm.events, "ev_warning", side_effect=fake_warn), \
                mock.patch.object(llm, "_persist"):
            state = {"reminded": False}
            result = asyncio.run(llm._maybe_auto_compress(
                messages, None, None, "", [], state=state))
        self.assertEqual(result, "reminded")
        self.assertTrue(state["reminded"])
        codes = [c for _, c in warnings]
        self.assertIn("context_pruned", codes)
        self.assertIn("context_hard_watermark", codes)
        self.assertTrue(any(m.get("role") == db.INSERT_USER_ROLE
                            and "context_hard_watermark" in (m.get("content") or "")
                            for m in messages))

    def test_prune_switch_off_skips_pruning(self):
        content = "HEAD" + "A" * 4000 + "TAIL_ERROR"
        messages = [
            {"role": "assistant", "content": "",
             "tool_calls": [_tool_call("c1")]},
            {"role": "tool", "tool_call_id": "c1", "content": content},
        ]
        with mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 2000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50), \
                mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", True), \
                mock.patch.object(config, "CONTEXT_PRUNE_TOOL_ON_HARD", False), \
                mock.patch.object(llm.events, "ev_warning"), \
                mock.patch.object(llm, "_persist"):
            result = asyncio.run(llm._maybe_auto_compress(
                messages, None, None, "", [], state={"reminded": False}))
        self.assertEqual(result, "reminded")
        self.assertEqual(messages[1]["content"], content)


class TestCompressionGainAndLocalCap(unittest.TestCase):
    def test_estimate_compression_gain_signs(self):
        big = [{"role": "user", "content": "x" * 700}]
        small = [{"role": "user", "content": "ok"}]
        self.assertGreater(
            context_window.estimate_compression_gain(big, small), 0)
        self.assertLess(
            context_window.estimate_compression_gain(small, big), 0)
        self.assertEqual(context_window.estimate_compression_gain([], []), 0)

    def test_compress_not_smaller_warns_but_applies(self):
        messages = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "hi"},
        ]
        warnings = []

        def fake_warn(message, code=None, silent=False):
            warnings.append((message, code))

        with mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 1_000_000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50), \
                mock.patch.object(config, "CONTEXT_KEEP_MESSAGES", 4), \
                mock.patch.object(llm.events, "ev_warning", side_effect=fake_warn):
            res = llm._compress_messages_in_place(
                messages, "S" * 5000, "auto",
                context_window.context_snapshot(100, limit=1_000_000),
                None, "", [], mode="local", persist=False)
        self.assertIsNotNone(res)
        self.assertIn("context_compress_not_smaller",
                      [c for _, c in warnings])
        self.assertTrue(any("S" * 100 in (m.get("content") or "")
                            for m in messages))

    def test_local_compress_cap_one_per_state(self):
        messages = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "hello"},
        ]
        state = {"reminded": True}
        warnings = []

        def fake_warn(message, code=None, silent=False):
            warnings.append((message, code))

        class Usage:
            prompt_tokens = 600_000
            completion_tokens = 1000

        with mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 1_000_000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50), \
                mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", True), \
                mock.patch.object(config, "CONTEXT_PRUNE_TOOL_ON_HARD", True), \
                mock.patch.object(config, "CONTEXT_LOCAL_COMPRESS_MAX_RETRIES", 1), \
                mock.patch.object(llm.events, "ev_warning", side_effect=fake_warn), \
                mock.patch.object(llm, "_compress_messages_in_place") as comp, \
                mock.patch.object(llm.db, "save_handoff") as save_handoff, \
                mock.patch.object(llm.db, "save_summary") as save_summary:
            r1 = asyncio.run(llm._maybe_auto_compress(
                messages, Usage(), None, "", [], state=state,
                allow_remind=False))
            r2 = asyncio.run(llm._maybe_auto_compress(
                messages, Usage(), None, "", [], state=state,
                allow_remind=False))
        self.assertEqual(r1, "compressed")
        self.assertIsNone(r2)
        self.assertEqual(comp.call_count, 1)
        self.assertEqual(state["local_compress_count"], 1)
        codes = [c for _, c in warnings]
        self.assertIn("context_auto_compress_capped", codes)
        save_handoff.assert_not_called()
        save_summary.assert_not_called()

    def test_local_compress_zero_limit_means_unlimited(self):
        messages = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "hello"},
        ]
        state = {"reminded": True}
        warnings = []

        def fake_warn(message, code=None, silent=False):
            warnings.append((message, code))

        class Usage:
            prompt_tokens = 600_000
            completion_tokens = 1000

        with mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 1_000_000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50), \
                mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", True), \
                mock.patch.object(config, "CONTEXT_PRUNE_TOOL_ON_HARD", True), \
                mock.patch.object(config, "CONTEXT_LOCAL_COMPRESS_MAX_RETRIES", 0), \
                mock.patch.object(llm.events, "ev_warning", side_effect=fake_warn), \
                mock.patch.object(llm, "_compress_messages_in_place") as comp:
            r1 = asyncio.run(llm._maybe_auto_compress(
                messages, Usage(), None, "", [], state=state,
                allow_remind=False))
            r2 = asyncio.run(llm._maybe_auto_compress(
                messages, Usage(), None, "", [], state=state,
                allow_remind=False))
        self.assertEqual((r1, r2), ("compressed", "compressed"))
        self.assertEqual(comp.call_count, 2)
        self.assertEqual(state["local_compress_count"], 2)
        self.assertNotIn("context_auto_compress_capped",
                         [c for _, c in warnings])


class TestTodoCliAliases(unittest.TestCase):
    def test_status_aliases_parse_as_update_actions(self):
        cases = {
            "complete": "done",
            "completed": "done",
            "cancelled": "cancelled",
            "canceled": "cancelled",
            "todo": "pending",
            "progress": "in_progress",
            "doing": "in_progress",
            "done": "done",
            "cancel": "cancelled",
            "pending": "pending",
            "in_progress": "in_progress",
        }
        for alias, expected in cases.items():
            opts = main_mod.Options.from_args(["--todo", alias, "1"])
            self.assertEqual(opts.todo_action, (expected, ["1"]),
                             "alias %s" % alias)
            self.assertNotEqual(opts.todo_action[0], "list")


if __name__ == "__main__":
    unittest.main(verbosity=2)
