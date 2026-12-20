import unittest

from sht.protocols import ProtocolError, StreamResult
from sht.protocols import http as phttp
from sht.protocols.responses import ResponsesAccumulator, ResponsesAdapter
from tests.fake_upstream import FakeUpstream, allow_local_bypass_proxy


class TestResponsesPayload(unittest.TestCase):
    def test_build_payload(self):
        payload = ResponsesAdapter().build_payload([
            {"role": "system", "content": "sys"},
            {"role": "insert_user", "content": "injected"},
            {"role": "assistant", "content": "ok",
             "output_items": [{"type": "message", "role": "assistant", "content": "ok"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "res"},
        ], [
            {"type": "function", "function": {
                "name": "skill", "description": "d",
                "parameters": {"type": "object", "properties": {}}}},
            {"type": "web_search"},
        ], model="deepseek-v4-flash")
        self.assertEqual(payload, {
            "model": "deepseek-v4-flash",
            "input": [
                {"type": "message", "role": "user", "content": "injected"},
                {"type": "message", "role": "assistant", "content": "ok"},
                {"type": "function_call_output", "call_id": "c1", "output": "res"},
            ],
            "tools": [
                {"type": "function", "name": "skill", "description": "d",
                 "parameters": {"type": "object", "properties": {}}},
                {"type": "web_search"},
            ],
            "tool_choice": "auto",
            "stream": True,
            "instructions": "sys",
        })

    def test_empty_tools_still_sends_tools_list(self):
        # 与旧实现（总是带 tools/ tool_choice）保持一致
        payload = ResponsesAdapter().build_payload(
            [{"role": "user", "content": "hi"}], None, model="m")
        self.assertEqual(payload["tools"], [])
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertNotIn("instructions", payload)


class TestResponsesAccumulator(unittest.TestCase):
    def test_direct_feed_without_network(self):
        acc = ResponsesAccumulator()
        deltas = []
        for ev in [
            {"type": "response.reasoning_text.delta", "delta": "想"},
            {"type": "response.reasoning_summary_text.delta", "delta": "考"},
            {"type": "response.function_call_arguments.delta",
             "output_index": 9, "delta": "ignored-before-added"},
            {"type": "response.output_item.added", "output_index": 2,
             "item": {"type": "function_call", "call_id": "call_2", "name": "second"}},
            {"type": "response.function_call_arguments.delta",
             "output_index": 2, "delta": '{"b": 2}'},
            {"type": "response.output_item.added", "output_index": 1,
             "item": {"type": "function_call", "call_id": "call_1", "name": "first"}},
            {"type": "response.function_call_arguments.delta",
             "output_index": 1, "delta": '{"a":'},
            {"type": "response.function_call_arguments.delta",
             "output_index": 1, "delta": " 1}"},
            {"type": "response.output_item.added", "output_index": 3,
             "item": {"type": "web_search_call", "id": "ws1"}},
            {"type": "response.web_search_call.searching"},
            {"type": "response.web_search_call.completed"},
            {"type": "response.output_text.delta", "delta": "答"},
            {"type": "response.output_text.delta", "delta": "案"},
            {"type": "response.completed", "response": {
                "usage": {"input_tokens": 100, "output_tokens": 20,
                          "input_tokens_details": {"cached_tokens": 40},
                          "output_tokens_details": {"reasoning_tokens": 5}},
                "output": [
                    {"type": "reasoning", "id": "rs1", "content": []},
                    {"type": "message", "id": "m1", "role": "assistant", "content": []},
                    {"type": "web_search_call", "id": "ws1", "status": "completed"},
                    {"type": "function_call", "call_id": "call_1", "name": "first",
                     "arguments": '{"a": 1}'},
                    {"type": "unknown_item", "id": "u1"},
                ],
            }},
        ]:
            deltas.extend(acc.feed(ev))
        self.assertEqual([d["type"] for d in deltas], [
            "reasoning_delta", "reasoning_delta",
            "web_search", "web_search", "web_search",
            "text_delta", "text_delta",
        ])
        self.assertEqual([d["text"] for d in deltas if d["type"] == "reasoning_delta"],
                         ["想", "考"])
        self.assertEqual([d["text"] for d in deltas if d["type"] == "text_delta"],
                         ["答", "案"])
        ws = [d for d in deltas if d["type"] == "web_search"]
        self.assertEqual(ws[0], {"type": "web_search", "status": "call", "id": "ws1"})
        self.assertEqual(ws[1]["status"], "searching")
        self.assertEqual(ws[2]["status"], "completed")

        result = acc.result()
        self.assertIsInstance(result, StreamResult)
        self.assertEqual(result.content, "答案")
        self.assertEqual(result.reasoning, "想考")
        self.assertEqual(result.tool_calls, [
            {"id": "call_1", "type": "function",
             "function": {"name": "first", "arguments": '{"a": 1}'}},
            {"id": "call_2", "type": "function",
             "function": {"name": "second", "arguments": '{"b": 2}'}},
        ])
        self.assertEqual([it["type"] for it in result.output_items],
                         ["reasoning", "message", "web_search_call", "function_call"])
        self.assertEqual(result.usage.prompt_tokens, 100)
        self.assertEqual(result.usage.completion_tokens, 20)
        self.assertEqual(result.usage.prompt_cache_hit_tokens, 40)
        self.assertEqual(result.usage.prompt_cache_miss_tokens, 60)
        self.assertEqual(result.usage.total_tokens, 120)
        self.assertEqual(result.usage.reasoning_tokens, 5)

    def test_reasoning_done_fallback(self):
        acc = ResponsesAccumulator()
        deltas = acc.feed({"type": "response.reasoning_text.done", "text": "完整思考"})
        self.assertEqual(deltas, [{"type": "reasoning_delta", "text": "完整思考"}])
        self.assertEqual(acc.result().reasoning, "完整思考")

        acc2 = ResponsesAccumulator()
        acc2.feed({"type": "response.reasoning_text.delta", "delta": "a"})
        self.assertEqual(
            acc2.feed({"type": "response.reasoning_text.done", "text": "xyz"}), [])
        self.assertEqual(acc2.result().reasoning, "a")

    def test_failed_raises_protocol_error(self):
        acc = ResponsesAccumulator()
        with self.assertRaises(ProtocolError) as cm:
            acc.feed({"type": "response.failed",
                      "response": {"error": {"message": "boom"}}})
        self.assertEqual(str(cm.exception), "Responses API 请求失败: boom")
        self.assertIsInstance(cm.exception, RuntimeError)

        with self.assertRaises(ProtocolError) as cm:
            acc.feed({"type": "response.failed", "response": {"error": "plain"}})
        self.assertEqual(str(cm.exception), "Responses API 请求失败: plain")

    def test_incomplete_stream_has_empty_usage_and_items(self):
        acc = ResponsesAccumulator()
        acc.feed({"type": "response.output_text.delta", "delta": "半截"})
        result = acc.result()
        self.assertEqual(result.content, "半截")
        self.assertIsNone(result.usage)
        self.assertEqual(result.output_items, [])
        self.assertEqual(result.tool_calls, [])
        self.assertEqual(result.as_tuple(),
                         ("半截", "", [], [], None))


class TestResponsesEndToEnd(unittest.TestCase):
    def test_fake_upstream_roundtrip(self):
        up = FakeUpstream().start()
        self.addCleanup(up.stop)
        up.enqueue_sse([
            {"type": "response.output_text.delta", "delta": "hi"},
            {"type": "response.completed", "response": {
                "usage": {"input_tokens": 3, "output_tokens": 2},
                "output": [{"type": "message", "id": "m1", "role": "assistant",
                            "content": [{"type": "output_text", "text": "hi"}]}],
            }},
        ])
        adapter = ResponsesAdapter()
        payload = adapter.build_payload([{"role": "user", "content": "hi"}],
                                        [], model="m")
        headers = phttp.build_bearer_headers(
            "sk-test", session_id="sess-1", session_header="x-opencode-session")
        resp = phttp.post_stream(phttp.build_url(up.base_url, "responses"),
                                 headers, payload)
        acc = adapter.new_accumulator()
        for ev in adapter.iter_events(resp):
            acc.feed(ev)
        result = acc.result()
        self.assertEqual(result.content, "hi")
        self.assertEqual(result.usage.prompt_tokens, 3)
        self.assertEqual(result.usage.completion_tokens, 2)

        req = up.requests[0]
        self.assertEqual(req["path"], "/responses")
        self.assertEqual(req["headers"]["authorization"], "Bearer sk-test")
        self.assertEqual(req["headers"]["x-opencode-session"],
                         phttp.session_token("sess-1"))
        self.assertEqual(req["json"]["model"], "m")


if __name__ == "__main__":
    unittest.main()
