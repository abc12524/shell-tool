"""工具参数兜底 / Responses message type / MySQL 建表回归测试（标准库 unittest）。

跑法：python -m unittest discover -s tests -v
"""
import contextlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

_TMP_HOME = tempfile.mkdtemp(prefix="sht-sanitize-test-")
os.environ["SHELL_TOOL_HOME"] = _TMP_HOME
os.environ["DEEPSEEK_API_KEY"] = "test-key-not-used"
os.environ["DB_ONLINE"] = "false"

from core import db, llm  # noqa: E402


def tearDownModule():
    shutil.rmtree(_TMP_HOME, ignore_errors=True)


# 与线上真实故障完全同形（消息 3549，577 字符）：第 4 个 option 的 label 混入
# 转义串，导致整串无法 json.loads。
BAD_ARGS = r'''{"options": [{"description": "本机已在运行 /root 包里的 7.3.8，且含 Use-After-Rebirth 修复，无需改动、无需重启", "label": "什么都不做，保持现状（推荐）"}, {"description": "只会重建 initramfs/GRUB，内核版本与内容不变，且会中断服务（litellm 等），我会先征求你确认再重启", "label": "仍强制重装 7.3.8 并重启"}, {"description": "新包到位后，你告诉我路径，我做 CPU 兼容性/校验检查后安装", "label": "我另有更新的内核包（稍后放到 /root 或告知路径）"}, {"description": "本机只有 /opt/dlan 下的 linux-7.3.1 / 7.2.9 / 7.3-rc6 源码，缺 7.3.8 源码；需要编译机 r210ii 或提供 7.3.8 源码与 fix 之外的新补丁", "label": " 源码与 fix 之外的新补丁\", \"label\": \"基于源码 + 补丁编译一个新版本（7.3.9/带额外修复）\"}], \"question\": \"本机内核已经是 /root 里那个 7.3.8 构建（内容完全一致），接下来怎么做？\"}]"}'''

VALID_ARGS = '{"command": "echo hi"}'


class TestResponsesInput(unittest.TestCase):
    def test_message_items_carry_type(self):
        items = llm.to_responses_input([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok"},
        ])
        self.assertEqual(items, [
            {"type": "message", "role": "user", "content": "hi"},
            {"type": "message", "role": "assistant", "content": "ok"},
        ])

    def test_raw_output_items_bad_function_call_is_sanitized(self):
        self.assertRaises(ValueError, json.loads, BAD_ARGS)
        output_items = [
            {"type": "reasoning", "content": []},
            {"type": "function_call", "call_id": "c1", "name": "ask_user",
             "arguments": BAD_ARGS},
            {"type": "function_call", "call_id": "c2", "name": "x",
             "arguments": VALID_ARGS},
        ]
        msgs = [{"role": "assistant", "content": "", "output_items": output_items}]
        items = llm.to_responses_input(msgs)
        fcs = [it for it in items if it.get("type") == "function_call"]
        self.assertEqual(len(fcs), 2)
        self.assertEqual(fcs[0]["arguments"], "{}")
        self.assertEqual(fcs[1]["arguments"], VALID_ARGS)
        # 不改调用方/原始历史对象
        self.assertEqual(output_items[1]["arguments"], BAD_ARGS)

    def test_fallback_tool_calls_are_sanitized(self):
        msgs = [{"role": "assistant", "content": "checking", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "ask_user", "arguments": BAD_ARGS}},
            {"id": "c2", "type": "function",
             "function": {"name": "x", "arguments": VALID_ARGS}},
        ]}]
        items = llm.to_responses_input(msgs)
        self.assertEqual(items[0], {"type": "message", "role": "assistant",
                                    "content": "checking"})
        fcs = [it for it in items if it.get("type") == "function_call"]
        self.assertEqual([fc["arguments"] for fc in fcs], ["{}", VALID_ARGS])


class TestChatAndStorage(unittest.TestCase):
    def test_chat_messages_sanitize_bad_arguments(self):
        msgs = [{"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "ask_user", "arguments": BAD_ARGS}},
            {"id": "c2", "type": "function",
             "function": {"name": "x", "arguments": VALID_ARGS}},
        ]}]
        out = llm.to_chat_messages(msgs)
        fcs = out[0]["tool_calls"]
        self.assertEqual([fc["function"]["arguments"] for fc in fcs],
                         ["{}", VALID_ARGS])

    def test_build_assistant_msg_sanitizes_what_will_be_persisted(self):
        output_items = [{"type": "function_call", "call_id": "c1",
                         "name": "ask_user", "arguments": BAD_ARGS}]
        tool_calls = [{"id": "c1", "type": "function",
                       "function": {"name": "ask_user", "arguments": BAD_ARGS}}]
        msg = llm.build_assistant_msg("", "", tool_calls, output_items)
        self.assertEqual(msg["tool_calls"][0]["function"]["arguments"], "{}")
        self.assertEqual(msg["output_items"][0]["arguments"], "{}")
        # 原始对象不动（执行侧还要靠原始坏串生成错误提示）
        self.assertEqual(tool_calls[0]["function"]["arguments"], BAD_ARGS)
        self.assertEqual(output_items[0]["arguments"], BAD_ARGS)

    def test_sanitize_tool_pairs_cleans_loaded_history(self):
        msgs = [
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "ask_user",
                                          "arguments": BAD_ARGS}}],
             "output_items": [{"type": "function_call", "call_id": "c1",
                               "name": "ask_user", "arguments": BAD_ARGS}]},
            {"role": "tool", "tool_call_id": "c1", "content": "Error: bad json"},
        ]
        out = db.sanitize_tool_pairs(msgs)
        self.assertEqual(out[0]["tool_calls"][0]["function"]["arguments"], "{}")
        self.assertEqual(out[0]["output_items"][0]["arguments"], "{}")
        self.assertEqual(msgs[0]["output_items"][0]["arguments"], BAD_ARGS)


class TestMysqlSchema(unittest.TestCase):
    def test_init_schema_mysql_creates_all_mirror_tables(self):
        executed = []
        class FakeCursor:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def execute(self, sql, params=None):
                executed.append(sql)
            def fetchone(self):
                return {"n": 1}
        class FakeConn:
            def __init__(self):
                self.committed = False
            def cursor(self):
                return FakeCursor()
            def commit(self):
                self.committed = True
        fake = FakeConn()
        @contextlib.contextmanager
        def fake_mysql_conn():
            yield fake
        with mock.patch.object(db, "_mysql_conn", fake_mysql_conn):
            db._init_schema_mysql()
        joined = "\n".join(executed)
        for table in ("chat_sessions", "chat_messages", "work_threads",
                      "session_work", "todo_items", "summary_versions",
                      "thread_handoffs"):
            self.assertIn("CREATE TABLE IF NOT EXISTS " + table, joined)
        self.assertTrue(fake.committed)


if __name__ == "__main__":
    unittest.main()
