import json
import unittest

from sht.protocols import http as phttp
from sht.protocols.messages import (ANTHROPIC_USAGE_KEYS, MessagesAccumulator,
                                    MessagesAdapter, build_messages_headers,
                                    messages_needs_files, parse_tool_input)
from tests.fake_upstream import FakeUpstream


def _ev(name, obj):
    return "event: %s\ndata: %s\n\n" % (name, json.dumps(obj, ensure_ascii=False))


class TestMessagesHelpers(unittest.TestCase):
    def test_parse_tool_input_public(self):
        self.assertEqual(parse_tool_input('{"a": 1}'), ({"a": 1}, None))
        self.assertEqual(parse_tool_input(""), ({}, None))
        args, err = parse_tool_input("{oops")
        self.assertEqual(args, {})
        self.assertTrue(err)
        self.assertEqual(parse_tool_input("[1, 2]")[1],
                         "参数不是 JSON 对象（收到 list）")

    def test_needs_files(self):
        file_block = {"role": "user", "content": [
            {"type": "image", "source": {"type": "file", "file_id": "f1"}}]}
        b64_block = {"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "data": "xxx"}}]}
        text_msg = {"role": "user", "content": "plain"}
        self.assertTrue(messages_needs_files([file_block]))
        self.assertFalse(messages_needs_files([b64_block]))
        self.assertFalse(messages_needs_files([text_msg]))
        self.assertFalse(messages_needs_files([]))
        doc_block = {"role": "user", "content": [
            {"type": "document", "source": {"type": "file"}}]}
        self.assertTrue(messages_needs_files([doc_block]))

    def test_usage_keys_constant(self):
        self.assertEqual(ANTHROPIC_USAGE_KEYS, (
            'input_tokens', 'cache_creation_input_tokens',
            'cache_read_input_tokens', 'output_tokens'))


class TestMessagesPayload(unittest.TestCase):
    def test_build_payload(self):
        payload = MessagesAdapter().build_payload(
            [{"role": "user", "content": "hi"}],
            [{"name": "skill", "description": "d",
              "parameters": {"type": "object", "properties": {}}}],
            model="m", system="sys", max_tokens=1024,
            thinking={"type": "enabled", "budget_tokens": 2048})
        self.assertEqual(payload, {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "system": "sys",
            "tools": [{"name": "skill", "description": "d",
                       "input_schema": {"type": "object", "properties": {}}}],
            "max_tokens": 1024,
            "thinking": {"type": "enabled", "budget_tokens": 2048},
        })

    def test_minimal_payload_omits_optional_keys(self):
        payload = MessagesAdapter().build_payload([], model="m")
        self.assertEqual(payload, {"model": "m", "messages": [], "stream": True})

    def test_native_tools_preserved(self):
        tool = {"name": "t", "description": "d", "input_schema": {"type": "object"}}
        payload = MessagesAdapter().build_payload([], [tool], model="m")
        self.assertEqual(payload["tools"], [tool])

    def test_headers(self):
        headers = build_messages_headers("sk-1", official=False, needs_files=True,
                                         beta_header="files-beta")
        self.assertEqual(headers["x-api-key"], "sk-1")
        self.assertEqual(headers["Authorization"], "Bearer sk-1")
        self.assertEqual(headers["accept"], "text/event-stream")
        self.assertNotIn("anthropic-beta", headers)


class TestMessagesAccumulator(unittest.TestCase):
    def test_accumulates_blocks_and_usage(self):
        acc = MessagesAccumulator()
        deltas = []
        events = [
            {"type": "ping"},
            {"type": "message_start", "message": {"usage": {
                "input_tokens": 12, "cache_creation_input_tokens": 3,
                "cache_read_input_tokens": 5, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "thinking_delta", "thinking": "想"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "signature_delta", "signature": "sig-1"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1,
             "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "text_delta", "text": "答"}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "text_delta", "text": "案"}},
            {"type": "content_block_stop", "index": 1},
            {"type": "content_block_start", "index": 2,
             "content_block": {"type": "tool_use", "id": "toolu_1",
                               "name": "skill", "input": {}}},
            {"type": "content_block_delta", "index": 2,
             "delta": {"type": "input_json_delta", "partial_json": '{"skill": '}},
            {"type": "content_block_delta", "index": 2,
             "delta": {"type": "input_json_delta", "partial_json": '"witr"}'}},
            {"type": "content_block_stop", "index": 2},
            {"type": "content_block_start", "index": 3,
             "content_block": {"type": "tool_use", "id": "toolu_2",
                               "name": "x", "input": {}}},
            {"type": "content_block_delta", "index": 3,
             "delta": {"type": "input_json_delta", "partial_json": "not-json"}},
            {"type": "content_block_stop", "index": 3},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
             "usage": {"output_tokens": 9}},
            {"type": "message_stop"},
        ]
        for event in events:
            deltas.extend(acc.feed(event))
        self.assertEqual(deltas, [
            {"type": "reasoning_delta", "text": "想"},
            {"type": "text_delta", "text": "答"},
            {"type": "text_delta", "text": "案"},
        ])
        result = acc.result()
        self.assertEqual(result.content, "答案")
        self.assertEqual(result.reasoning, "想")
        self.assertEqual(result.stop_reason, "tool_use")
        self.assertEqual(result.output_items, [])
        self.assertEqual(result.error, None)
        self.assertEqual(len(result.tool_calls), 2)
        first = result.tool_calls[0]
        self.assertEqual(first, {
            "id": "toolu_1", "type": "function",
            "function": {"name": "skill", "arguments": '{"skill": "witr"}'}})
        second = result.tool_calls[1]
        self.assertEqual(second["id"], "toolu_2")
        self.assertEqual(second["function"]["arguments"], "not-json")
        self.assertTrue(second.get("parse_error"))
        self.assertEqual(acc.usage_raw, {
            "input_tokens": 12, "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 5, "output_tokens": 9})
        usage = result.usage
        self.assertEqual(usage.prompt_tokens, 20)
        self.assertEqual(usage.completion_tokens, 9)
        self.assertEqual(usage.prompt_cache_hit_tokens, 5)
        self.assertEqual(usage.prompt_cache_miss_tokens, 15)
        self.assertEqual(usage.total_tokens, 29)
        self.assertEqual(usage.reasoning_tokens, 0)

    def test_truncated_tool_block_keeps_partial_json(self):
        acc = MessagesAccumulator()
        acc.feed({"type": "content_block_start", "index": 0,
                  "content_block": {"type": "tool_use", "id": "t1",
                                    "name": "skill", "input": {}}})
        acc.feed({"type": "content_block_delta", "index": 0,
                  "delta": {"type": "input_json_delta", "partial_json": '{"a": 1}'}})
        # 流被截断：没有 content_block_stop 与 message_stop
        call = acc.result().tool_calls[0]
        self.assertEqual(call["function"]["arguments"], '{"a": 1}')
        self.assertNotIn("parse_error", call)

    def test_non_object_json_arguments_is_parse_error(self):
        acc = MessagesAccumulator()
        acc.feed({"type": "content_block_start", "index": 0,
                  "content_block": {"type": "tool_use", "id": "t1", "name": "x"}})
        acc.feed({"type": "content_block_delta", "index": 0,
                  "delta": {"type": "input_json_delta", "partial_json": "[1, 2]"}})
        acc.feed({"type": "content_block_stop", "index": 0})
        call = acc.result().tool_calls[0]
        self.assertEqual(call["function"]["arguments"], "[1, 2]")
        self.assertIn("参数不是 JSON 对象", call["parse_error"])

    def test_empty_tool_input_becomes_empty_object(self):
        acc = MessagesAccumulator()
        acc.feed({"type": "content_block_start", "index": 0,
                  "content_block": {"type": "tool_use", "id": "t1",
                                    "name": "get_system_info"}})
        acc.feed({"type": "content_block_stop", "index": 0})
        call = acc.result().tool_calls[0]
        self.assertEqual(call["function"]["arguments"], "{}")
        self.assertNotIn("parse_error", call)

    def test_error_event(self):
        acc = MessagesAccumulator()
        deltas = acc.feed({"type": "error", "error": {"message": "rate limited"}})
        self.assertEqual(deltas, [{"type": "error", "error": {"message": "rate limited"}}])
        self.assertEqual(acc.result().error, "rate limited")

    def test_usage_only_from_message_delta(self):
        acc = MessagesAccumulator()
        acc.feed({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                  "usage": {"output_tokens": 7}})
        self.assertEqual(acc.usage_raw["output_tokens"], 7)
        self.assertEqual(acc.result().usage.completion_tokens, 7)
        self.assertEqual(acc.result().usage.prompt_tokens, 0)
        self.assertEqual(acc.result().stop_reason, "end_turn")


class TestMessagesEndToEnd(unittest.TestCase):
    def test_fake_upstream_roundtrip(self):
        up = FakeUpstream().start()
        self.addCleanup(up.stop)
        chunks = [
            ": keepalive\n\n",
            _ev("message_start", {"type": "message_start", "message": {
                "usage": {"input_tokens": 12, "cache_creation_input_tokens": 3,
                          "cache_read_input_tokens": 5, "output_tokens": 1}}}),
            _ev("ping", {"type": "ping"}),
            _ev("content_block_start", {
                "type": "content_block_start", "index": 0,
                "content_block": {"type": "text", "text": ""}}),
            _ev("content_block_delta", {
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": "hi"}}),
            _ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
            # message_delta 的 JSON 故意跨两行 data，验证宽容块解析
            "event: message_delta\n"
            'data: {"type": "message_delta", "delta": {"stop_reason": "end_turn"},\n'
            'data:  "usage": {"output_tokens": 9}}\n\n',
            _ev("message_stop", {"type": "message_stop"}),
        ]
        up.enqueue_sse(chunks)
        adapter = MessagesAdapter()
        payload = adapter.build_payload(
            [{"role": "user", "content": "hi"}], [], model="m", system="sys",
            max_tokens=256)
        headers = build_messages_headers("sk-test", official=False)
        resp = phttp.post_stream(phttp.build_url(up.base_url, "messages"),
                                 headers, payload)
        acc = adapter.new_accumulator()
        for event in adapter.iter_events(resp):
            acc.feed(event)
        result = acc.result()
        self.assertEqual(result.content, "hi")
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(result.usage.prompt_tokens, 20)
        self.assertEqual(result.usage.completion_tokens, 9)
        self.assertEqual(acc.usage_raw["output_tokens"], 9)

        req = up.requests[0]
        self.assertEqual(req["path"], "/messages")
        self.assertEqual(req["headers"]["x-api-key"], "sk-test")
        self.assertEqual(req["headers"]["authorization"], "Bearer sk-test")
        self.assertEqual(req["json"]["system"], "sys")
        self.assertEqual(req["json"]["max_tokens"], 256)


if __name__ == "__main__":
    unittest.main()
