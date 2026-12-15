"""自动上下文压缩（硬水位）与当前轮内压缩的单元测试（离线，mock LLM）。"""
import asyncio
import copy
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from core import config, context_window, db, llm  # noqa: E402


def _usage(prompt=600_000, completion=1000):
    return SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)


def _tool_call(call_id="c1", name="execute_system_command", args="{}"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


def _old_messages(count=16):
    msgs = [{"role": "system", "content": "SYSTEM PROMPT"}]
    for i in range(count):
        msgs.append({"role": "user", "content": "OLD_%02d marker" % i})
    msgs.append({"role": "user", "content": "CURRENT REQUEST"})
    return msgs


class TestConfigAndHardDue(unittest.TestCase):
    def test_defaults_and_env_example(self):
        self.assertAlmostEqual(config.CONTEXT_HARD_PERCENT, 0.50)
        self.assertTrue(config.CONTEXT_AUTO_COMPRESS)
        self.assertTrue(config.CONTEXT_AUTO_SUMMARY)
        self.assertAlmostEqual(config.CONTEXT_COMPACT_THRESHOLD, 0.30)
        path = os.path.join(_ROOT, ".env.example")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("CONTEXT_HARD_PERCENT=0.50", text)
        self.assertIn("CONTEXT_AUTO_COMPRESS=true", text)
        self.assertIn("CONTEXT_KEEP_MESSAGES=", text)

    def test_hard_due_default_half(self):
        with mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", True), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50):
            self.assertFalse(context_window.hard_due(
                context_window.context_snapshot(490_000, limit=1_000_000)))
            self.assertTrue(context_window.hard_due(
                context_window.context_snapshot(500_000, limit=1_000_000)))
            self.assertTrue(context_window.hard_due(
                context_window.context_snapshot(600_000, limit=1_000_000)))

    def test_hard_due_respects_switch_and_zero(self):
        snap = context_window.context_snapshot(900_000, limit=1_000_000)
        with mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", False):
            self.assertFalse(context_window.hard_due(snap))
        with mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", True), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0):
            self.assertFalse(context_window.hard_due(snap))

    def test_snapshot_for_context_usage_vs_estimate(self):
        messages = [{"role": "user", "content": "x" * 350}]
        with mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 1000):
            snap_usage = context_window.snapshot_for_context(
                messages, usage=SimpleNamespace(prompt_tokens=300,
                                               completion_tokens=100))
            self.assertEqual(snap_usage["used"], 400)
            snap_est = context_window.snapshot_for_context(messages, usage=None)
            self.assertGreater(snap_est["used"], 0)


class TestRebuildMessages(unittest.TestCase):
    def test_preserves_system_summary_and_tool_pair(self):
        huge = "X" * 10000
        msgs = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "OLD"},
            {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1")]},
            {"role": "tool", "tool_call_id": "c1", "content": huge},
            {"role": "user", "content": "CURRENT"},
        ]
        with mock.patch.object(config, "CONTEXT_KEEP_MESSAGES", 2), \
                mock.patch.object(config, "CONTEXT_KEEP_TOOL_CHARS", 200), \
                mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 100000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50):
            out = context_window.rebuild_messages(msgs, "SUMMARY TEXT")
        self.assertEqual(out[0], {"role": "system", "content": "SYS"})
        self.assertEqual(out[1]["role"], db.INSERT_USER_ROLE)
        self.assertIn("SUMMARY TEXT", out[1]["content"])
        self.assertIn("<history>", out[1]["content"])
        contents = [m.get("content", "") for m in out]
        self.assertNotIn("OLD", contents)
        self.assertIn("CURRENT", contents)
        # 工具调用必须和它的 tool 结果成对保留，且超大结果被截断
        self.assertTrue(any(m.get("tool_calls") for m in out))
        tool_msgs = [m for m in out if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(tool_msgs[0]["tool_call_id"], "c1")
        self.assertLessEqual(len(tool_msgs[0]["content"]), 200)
        self.assertIn("截断", tool_msgs[0]["content"])

    def test_keep_one_unit_never_leaves_orphan_tool(self):
        msgs = [
            {"role": "system", "content": "SYS"},
            {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1")]},
            {"role": "tool", "tool_call_id": "c1", "content": "RESULT"},
            {"role": "user", "content": "CURRENT"},
        ]
        with mock.patch.object(config, "CONTEXT_KEEP_MESSAGES", 1), \
                mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 100000), \
                mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50):
            out = context_window.rebuild_messages(msgs, "SUMMARY")
        self.assertEqual([m["role"] for m in out],
                         ["system", db.INSERT_USER_ROLE, "user"])
        self.assertFalse(any(m.get("role") == "tool" for m in out))

    def test_orphan_tool_is_dropped(self):
        msgs = [{"role": "system", "content": "SYS"},
                {"role": "tool", "tool_call_id": "ghost", "content": "ORPHAN"},
                {"role": "user", "content": "CURRENT"}]
        with mock.patch.object(config, "CONTEXT_KEEP_MESSAGES", 5):
            out = context_window.rebuild_messages(msgs, "SUMMARY")
        self.assertFalse(any(m.get("role") == "tool" for m in out))


class TestToolLoopAutoCompress(unittest.TestCase):
    def _run_auto_loop(self, summary_request=None):
        messages = _old_messages()
        calls = []
        save_calls = []
        warnings = []

        async def fake_stream(msgs, session_id=None):
            calls.append([copy.deepcopy(m) for m in msgs])
            if len(calls) == 1:
                return "", "", [_tool_call("c1")], [], _usage(600_000, 1000)
            return "FINAL ANSWER", "", [], [], _usage(1000, 10)

        async def fake_tools(tool_calls, session_id=None):
            return [{"role": "tool", "tool_call_id": "c1",
                     "content": "TOOL_OUTPUT"}]

        def fake_save_handoff(session_id, body):
            save_calls.append((session_id, body))
            return "uid-auto", len(body)

        def fake_warn(message, code=None, silent=False):
            warnings.append((message, code))

        patches = [
            mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 1_000_000),
            mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50),
            mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", True),
            mock.patch.object(config, "CONTEXT_COMPACT_THRESHOLD", 0.30),
            mock.patch.object(config, "CONTEXT_AUTO_SUMMARY", summary_request is not None),
            mock.patch.object(config, "CONTEXT_SUMMARY_TIMEOUT", 5),
            mock.patch.object(config, "CONTEXT_KEEP_MESSAGES", 2),
            mock.patch.object(config, "CONTEXT_KEEP_TOOL_CHARS", 2000),
            mock.patch.object(config, "DEEPSEEK_API_KEY", "test-key"),
            mock.patch.object(llm, "stream_llm", side_effect=fake_stream),
            mock.patch.object(llm, "process_tool_calls", side_effect=fake_tools),
            mock.patch.object(llm, "_persist"),
            mock.patch.object(llm, "_inject_background", return_value=0),
            mock.patch.object(llm.db, "save_handoff", side_effect=fake_save_handoff),
            mock.patch.object(llm.events, "ev_warning", side_effect=fake_warn),
        ]
        if summary_request is not None:
            patches.append(mock.patch.object(
                llm, "_request_summary_text", side_effect=summary_request))
        for p in patches:
            p.start()
        try:
            result = asyncio.run(llm.chat_completion_with_tools(
                messages, session_id="sess-1"))
        finally:
            for p in reversed(patches):
                p.stop()
        return result, messages, calls, save_calls, warnings

    def test_hard_watermark_triggers_local_fallback_in_tool_loop(self):
        result, messages, calls, save_calls, warnings = \
            self._run_auto_loop(summary_request=None)
        self.assertEqual(result[0], "FINAL ANSWER")
        self.assertEqual(len(calls), 2)
        # 第一次请求前还没触发；第二次请求拿到的是压缩后的 messages
        second = calls[1]
        self.assertEqual(second[0]["role"], "system")
        self.assertTrue(any(m.get("role") == db.INSERT_USER_ROLE
                            and "自动上下文压缩摘要" in (m.get("content") or "")
                            for m in second))
        # 最早的旧消息被截断，当前 assistant+tool 结果仍保留且配对完整
        self.assertFalse(any("OLD_00" in (m.get("content") or "")
                             for m in second))
        self.assertTrue(any(m.get("role") == "assistant" and m.get("tool_calls")
                            for m in second))
        self.assertTrue(any(m.get("role") == "tool" and m.get("tool_call_id") == "c1"
                            for m in second))
        # 外部 messages 列表被原地替换
        self.assertFalse(any("OLD_00" in (m.get("content") or "")
                             for m in messages))
        self.assertEqual(len(save_calls), 1)
        self.assertEqual(save_calls[0][0], "sess-1")
        self.assertIn("自动上下文压缩摘要", save_calls[0][1])
        self.assertIn("context_auto_compressed", [c for _, c in warnings])
        # 压缩后估算 token 明显下降
        self.assertLess(context_window.estimate_messages_tokens(messages), 500_000)

    def test_hard_watermark_prefers_model_summary(self):
        result, messages, calls, save_calls, warnings = \
            self._run_auto_loop(summary_request=lambda *a, **k: "MODEL HANDOFF")
        self.assertEqual(result[0], "FINAL ANSWER")
        self.assertEqual(len(save_calls), 1)
        self.assertEqual(save_calls[0][1], "MODEL HANDOFF")
        self.assertTrue(any("MODEL HANDOFF" in (m.get("content") or "")
                            for m in calls[1]))
        self.assertTrue(any("模型摘要" in msg for msg, _ in warnings))

    def test_manual_compress_context_takes_effect_in_current_turn(self):
        messages = _old_messages()
        calls = []
        save_calls = []
        warnings = []

        async def fake_stream(msgs, session_id=None):
            calls.append([copy.deepcopy(m) for m in msgs])
            if len(calls) == 1:
                return "", "", [_tool_call("c1", "compress_context", "{}")], [], _usage(1000, 10)
            return "DONE", "", [], [], _usage(1000, 10)

        async def fake_tools(tool_calls, session_id=None):
            return [{"role": "tool", "tool_call_id": "c1",
                     "content": '{"status":"ok","result":{"saved":true,"uid":"u1"}}'}]

        def fake_warn(message, code=None, silent=False):
            warnings.append((message, code))

        patches = [
            mock.patch.object(config, "CONTEXT_WINDOW_TOKENS", 1_000_000),
            mock.patch.object(config, "CONTEXT_HARD_PERCENT", 0.50),
            mock.patch.object(config, "CONTEXT_AUTO_COMPRESS", True),
            mock.patch.object(config, "CONTEXT_KEEP_MESSAGES", 2),
            mock.patch.object(llm, "stream_llm", side_effect=fake_stream),
            mock.patch.object(llm, "process_tool_calls", side_effect=fake_tools),
            mock.patch.object(llm, "_persist"),
            mock.patch.object(llm, "_inject_background", return_value=0),
            mock.patch.object(llm.db, "save_handoff", side_effect=lambda *a: save_calls.append(a)),
            mock.patch.object(llm.db, "get_message_content",
                              return_value="<history>\nMANUAL DOC\n</history>"),
            mock.patch.object(llm.events, "ev_warning", side_effect=fake_warn),
        ]
        for p in patches:
            p.start()
        try:
            result = asyncio.run(llm.chat_completion_with_tools(
                messages, session_id="sess-manual"))
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(result[0], "DONE")
        self.assertEqual(len(calls), 2)
        second = calls[1]
        self.assertTrue(any("MANUAL DOC" in (m.get("content") or "")
                            for m in second))
        self.assertFalse(any("OLD_00" in (m.get("content") or "")
                             for m in second))
        self.assertTrue(any(m.get("role") == "tool" and m.get("tool_call_id") == "c1"
                            for m in second))
        self.assertEqual(save_calls, [], "手工压缩已落库，不应再次保存交接文档")
        self.assertIn("context_manual_compressed", [c for _, c in warnings])


class TestLocalSummary(unittest.TestCase):
    def test_local_summary_includes_user_tool_and_assistant(self):
        msgs = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "请检查服务"},
            {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1", "exec", "{}")]},
            {"role": "tool", "tool_call_id": "c1", "content": "exit 1: boom"},
            {"role": "assistant", "content": "发现了错误"},
        ]
        text = context_window.build_local_summary(
            msgs, snap=context_window.context_snapshot(600_000, limit=1_000_000))
        self.assertIn("请检查服务", text)
        self.assertIn("exec", text)
        self.assertIn("exit 1: boom", text)
        self.assertIn("发现了错误", text)
        self.assertIn("60.0%", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
