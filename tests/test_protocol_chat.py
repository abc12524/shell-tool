import unittest

from sht.protocols import http as phttp
from sht.protocols.chat import ChatAccumulator, ChatAdapter, delta_reasoning
from tests.fake_upstream import FakeUpstream


class TestChatPayload(unittest.TestCase):
    def test_build_payload(self):
        payload = ChatAdapter().build_payload([
            {"role": "system", "content": "sys"},
            {"role": "insert_user", "content": "inj"},
            {"role": "assistant", "content": "", "reasoning_content": "r",
             "output_items": [{"type": "reasoning"}],
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "skill", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ], [
            {"type": "function", "function": {
                "name": "skill", "description": "d",
                "parameters": {"type": "object", "properties": {}}}},
            {"type": "web_search"},
        ], model="m")
        self.assertEqual(payload["model"], "m")
        self.assertEqual(payload["stream"], True)
        self.assertEqual(payload["stream_options"], {"include_usage": True})
        self.assertEqual(payload["messages"][0], {"role": "system", "content": "sys"})
        self.assertEqual(payload["messages"][1], {"role": "user", "content": "inj"})
        assistant = payload["messages"][2]
        self.assertEqual(assistant["reasoning_content"], "r")
        self.assertNotIn("output_items", assistant)
        self.assertEqual(assistant["tool_calls"], [
            {"id": "c1", "type": "function",
             "function": {"name": "skill", "arguments": "{}"}}])
        self.assertEqual(payload["messages"][3],
                         {"role": "tool", "tool_call_id": "c1", "content": "ok"})
        self.assertEqual([t["function"]["name"] for t in payload["tools"]], ["skill"])
        self.assertEqual(payload["tool_choice"], "auto")

    def test_no_tools_omits_tools_keys(self):
        payload = ChatAdapter().build_payload(
            [{"role": "user", "content": "hi"}], [], model="m")
        self.assertNotIn("tools", payload)
        self.assertNotIn("tool_choice", payload)


class TestChatAccumulator(unittest.TestCase):
    def test_delta_reasoning_variants(self):
        self.assertEqual(delta_reasoning({"reasoning_content": "a"}), "a")
        self.assertEqual(delta_reasoning({"reasoning": "b"}), "b")
        self.assertEqual(delta_reasoning({"content": "x"}), "")
        self.assertEqual(delta_reasoning({}), "")

    def test_accumulates_content_reasoning_and_tool_calls(self):
        acc = ChatAccumulator()
        chunks = [
            {"choices": [{"delta": {"reasoning_content": "想"}}]},
            {"choices": [{"delta": {"reasoning": "考"}}]},
            {"choices": [{"delta": {"content": "你"}}]},
            {"choices": [{"delta": {"content": "好"}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 1, "id": "c2", "function": {"name": "second", "arguments": '{"b":'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "c0", "function": {"name": "first", "arguments": '{"a":1}'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 1, "function": {"arguments": " 2}"}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {
                "prompt_tokens": 10, "completion_tokens": 5,
                "prompt_cache_hit_tokens": 4, "prompt_cache_miss_tokens": 6,
                "total_tokens": 15,
                "completion_tokens_details": {"reasoning_tokens": 2}}},
        ]
        deltas = []
        for chunk in chunks:
            deltas.extend(acc.feed(chunk))
        self.assertEqual(deltas, [
            {"type": "reasoning_delta", "text": "想"},
            {"type": "reasoning_delta", "text": "考"},
            {"type": "text_delta", "text": "你"},
            {"type": "text_delta", "text": "好"},
        ])
        result = acc.result()
        self.assertEqual(result.content, "你好")
        self.assertEqual(result.reasoning, "想考")
        self.assertEqual(result.tool_calls, [
            {"id": "c0", "type": "function",
             "function": {"name": "first", "arguments": '{"a":1}'}},
            {"id": "c2", "type": "function",
             "function": {"name": "second", "arguments": '{"b": 2}'}},
        ])
        self.assertEqual(result.stop_reason, "tool_calls")
        self.assertEqual(result.output_items, [])
        self.assertEqual(result.usage.prompt_tokens, 10)
        self.assertEqual(result.usage.completion_tokens, 5)
        self.assertEqual(result.usage.prompt_cache_hit_tokens, 4)
        self.assertEqual(result.usage.prompt_cache_miss_tokens, 6)
        self.assertEqual(result.usage.total_tokens, 15)
        self.assertEqual(result.usage.reasoning_tokens, 2)

    def test_openai_style_usage(self):
        acc = ChatAccumulator()
        acc.feed({"choices": [], "usage": {
            "prompt_tokens": 20, "completion_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 8}}})
        usage = acc.result().usage
        self.assertEqual(usage.prompt_cache_hit_tokens, 8)
        self.assertEqual(usage.prompt_cache_miss_tokens, 12)
        self.assertEqual(usage.total_tokens, 30)
        self.assertEqual(usage.reasoning_tokens, 0)

    def test_usage_last_chunk_wins(self):
        acc = ChatAccumulator()
        acc.feed({"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                           "prompt_cache_hit_tokens": 0,
                                           "prompt_cache_miss_tokens": 1}})
        acc.feed({"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 3,
                                           "prompt_cache_hit_tokens": 1,
                                           "prompt_cache_miss_tokens": 1}})
        usage = acc.result().usage
        self.assertEqual((usage.prompt_tokens, usage.completion_tokens), (2, 3))


class TestChatEndToEnd(unittest.TestCase):
    def test_fake_upstream_roundtrip(self):
        up = FakeUpstream().start()
        self.addCleanup(up.stop)
        up.enqueue_sse([
            {"choices": [{"delta": {"content": "hi"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}},
            "data: [DONE]\n\n",
            {"choices": [{"delta": {"content": "should-not-be-read"}}]},
        ])
        adapter = ChatAdapter()
        payload = adapter.build_payload([{"role": "user", "content": "hi"}],
                                        [], model="m")
        resp = phttp.post_stream(
            phttp.build_url(up.base_url, "chat/completions"),
            phttp.build_bearer_headers("sk-test"), payload)
        acc = adapter.new_accumulator()
        for chunk in adapter.iter_events(resp):
            acc.feed(chunk)
        result = acc.result()
        self.assertEqual(result.content, "hi")
        self.assertEqual(result.stop_reason, "stop")
        self.assertEqual(result.usage.prompt_tokens, 3)
        self.assertEqual(up.requests[0]["path"], "/chat/completions")


if __name__ == "__main__":
    unittest.main()
