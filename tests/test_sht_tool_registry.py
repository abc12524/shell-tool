import asyncio
import json
import os
import time
import unittest

from sht import ToolRegistry
from sht.tools import parse_tool_arguments
from sht.tools.system_tools import get_system_info
from tests.sht_util import make_settings, temp_base, write_skill

ECHO_BODY = '''
def run(arguments):
    return {"echo": arguments.get("text"), "keys": sorted(arguments)}
'''


class ToolRegistryTest(unittest.TestCase):
    def setUp(self):
        self.base = temp_base(self)
        self.settings = make_settings(self.base)
        write_skill(self.settings.skill_dir, "echo", "echo", "回显", ECHO_BODY)
        self.reg = ToolRegistry(self.settings)

    def test_builtin_specs_are_static_and_complete(self):
        names = [s["name"] for s in self.reg.specs()]
        self.assertEqual(names[:4], ["get_system_info", "execute_system_command",
                                     "skill", "skill_hub"])
        for spec in self.reg.specs():
            self.assertEqual(spec["parameters"]["type"], "object")
            self.assertIsInstance(spec["description"], str)
            self.assertTrue(spec["description"])
        # schema 不得混入 skill 名单等动态内容
        self.assertNotIn("echo", json.dumps(self.reg.specs(), ensure_ascii=False))

    def test_register_custom_and_disable(self):
        def add(args, ctx):
            return json.dumps({"status": "ok", "result": {"sum": args["a"] + args["b"]}})

        self.reg.register("add", "add two numbers",
                          {"type": "object",
                           "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                           "required": ["a", "b"]}, add)
        self.assertIn("add", self.reg.names())
        out = asyncio.run(self.reg.execute(
            {"id": "c1", "function": {"name": "add", "arguments": '{"a": 2, "b": 3}'}}))
        self.assertEqual(out["tool_call_id"], "c1")
        self.assertEqual(out["role"], "tool")
        self.assertEqual(json.loads(out["content"])["result"]["sum"], 5)

        self.reg.register("ghost", "disabled tool",
                          {"type": "object", "properties": {}, "required": []},
                          add, enabled=lambda: False)
        self.assertNotIn("ghost", self.reg.names())
        out = asyncio.run(self.reg.execute(
            {"id": "c2", "function": {"name": "ghost", "arguments": "{}"}}))
        self.assertIn("未知工具", out["content"])

    def test_argument_repair_and_errors(self):
        self.assertEqual(parse_tool_arguments('{"a": 1,}')[0], {"a": 1})
        self.assertEqual(parse_tool_arguments('{"a": {"b": 1}')[0], {"a": {"b": 1}})
        self.assertEqual(parse_tool_arguments('{"a": [1, 2')[0], {"a": [1, 2]})
        self.assertIsNotNone(parse_tool_arguments("not json")[1])
        for non_object in ("[]", "[1, 2]", "123", '"text"', "null"):
            args, err = parse_tool_arguments(non_object)
            self.assertIsNone(args, non_object)
            self.assertIn("JSON 对象", err)
        out = asyncio.run(self.reg.execute(
            {"id": "arr", "function": {"name": "echo", "arguments": "[1, 2]"}}))
        self.assertIn("参数不是合法 JSON", out["content"])
        self.assertIn("Error:", out["content"])

        out = asyncio.run(self.reg.execute(
            {"id": "x", "function": {"name": "echo", "arguments": "{bad"}}))
        self.assertIn("参数不是合法 JSON", out["content"])

        def boom(args, ctx):
            raise RuntimeError("kaput")

        self.reg.register("boom", "raises", {"type": "object", "properties": {}}, boom)
        out = asyncio.run(self.reg.execute(
            {"id": "y", "function": {"name": "boom", "arguments": "{}"}}))
        self.assertIn("kaput", out["content"])

    def test_skill_builtin_and_ctx_whitelist(self):
        out = asyncio.run(self.reg.execute(
            {"id": "s1", "function": {"name": "skill",
                                      "arguments": '{"skill": "echo", "arguments": {"text": "hi"}}'}},
            ctx={"session_id": "S"}))
        payload = json.loads(out["content"])
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["result"]["keys"], ["text"])

        listing = asyncio.run(self.reg.execute(
            {"id": "s2", "function": {"name": "skill", "arguments": '{"all": true}'}}))
        data = json.loads(listing["content"])
        self.assertEqual(data["result"]["count"], 1)
        self.assertIn("echo", data["result"]["skills"])

    def test_observer_events(self):
        events = []
        self.reg.register("note", "note", {"type": "object", "properties": {}},
                          lambda args, ctx: '{"status": "ok", "result": {}}')
        asyncio.run(self.reg.execute(
            {"id": "o1", "function": {"name": "note", "arguments": "{}"}},
            observer=events.append))
        self.assertEqual([e["type"] for e in events], ["tool_call", "tool_result"])
        self.assertEqual(events[0]["call_id"], "o1")
        self.assertEqual(events[1]["name"], "note")

    def test_process_tool_calls_concurrent_order(self):
        def slow(args, ctx):
            time.sleep(args.get("d", 0))
            return json.dumps({"status": "ok", "result": {"n": args["n"]}})

        self.reg.register("slow", "slow", {"type": "object", "properties": {}}, slow)
        calls = [
            {"id": "a", "function": {"name": "slow", "arguments": '{"n": 1, "d": 0.25}'}},
            {"id": "b", "function": {"name": "slow", "arguments": '{"n": 2, "d": 0.05}'}},
            {"id": "c", "function": {"name": "slow", "arguments": '{"n": 3, "d": 0.15}'}},
        ]
        started = time.monotonic()
        results = asyncio.run(self.reg.process_tool_calls(calls, ctx={"session_id": "S"}))
        elapsed = time.monotonic() - started
        self.assertEqual([r["tool_call_id"] for r in results], ["a", "b", "c"])
        self.assertEqual([json.loads(r["content"])["result"]["n"] for r in results], [1, 2, 3])
        self.assertLess(elapsed, 0.5)

    def test_system_info_and_command(self):
        info = get_system_info()
        self.assertTrue(info["os"])
        self.assertTrue(info["python_version"])
        out = asyncio.run(self.reg.execute(
            {"id": "e", "function": {"name": "execute_system_command",
                                     "arguments": json.dumps({"command": "echo hello"})}}))
        data = json.loads(out["content"])
        self.assertEqual(data["status"], "ok")
        self.assertIn("hello", data["result"]["output"])
        self.assertEqual(data["result"]["exit_code"], 0)


if __name__ == "__main__":
    unittest.main()
