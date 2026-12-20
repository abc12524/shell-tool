import os
import unittest
from unittest import mock

import requests

from sht.protocols import http as phttp
from sht.protocols.messages import build_messages_headers
from tests.fake_upstream import FakeUpstream, allow_local_bypass_proxy


class _FakeResp:
    """最小响应对象：只提供 iter_lines，用于离线测 SSE 解析。"""

    def __init__(self, lines):
        self._lines = lines

    def iter_lines(self, decode_unicode=False):
        return iter(self._lines)


class TestUrlAndToken(unittest.TestCase):
    def test_build_url(self):
        self.assertEqual(phttp.build_url("https://api.deepseek.com", "responses"),
                         "https://api.deepseek.com/responses")
        self.assertEqual(phttp.build_url("https://api.deepseek.com/", "chat/completions"),
                         "https://api.deepseek.com/chat/completions")
        self.assertEqual(phttp.build_url("https://x/v1/responses", "responses"),
                         "https://x/v1/responses")
        self.assertEqual(phttp.build_url("https://x/v1", "messages"),
                         "https://x/v1/messages")

    def test_session_token(self):
        token = phttp.session_token("20261208_075729")
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        self.assertEqual(token, phttp.session_token("20261208_075729"))
        self.assertNotEqual(token, phttp.session_token("20261208_075730"))
        self.assertEqual(phttp.session_token(None), "")
        self.assertEqual(phttp.session_token(""), "")
        # namespace 参与哈希：其它宿主可用自己的前缀避免同会话同令牌
        self.assertNotEqual(token, phttp.session_token("20261208_075729", namespace="other"))


class TestHeaders(unittest.TestCase):
    def test_bearer_headers(self):
        h = phttp.build_bearer_headers("sk-1")
        self.assertEqual(h["Authorization"], "Bearer sk-1")
        self.assertEqual(h["Content-Type"], "application/json")
        self.assertNotIn("User-Agent", h)
        self.assertNotIn("x-opencode-session", h)

    def test_missing_api_key(self):
        with self.assertRaises(ValueError):
            phttp.build_bearer_headers("")

    def test_bearer_headers_full(self):
        h = phttp.build_bearer_headers(
            "sk-1", session_id="sess-1", namespace="shell-tool",
            session_header="x-opencode-session", user_agent="shell-tool/1.0",
            extra_headers={"x-trace-tag": "team-a", "x-tier": "pro"})
        self.assertEqual(h["User-Agent"], "shell-tool/1.0")
        self.assertEqual(h["x-opencode-session"], phttp.session_token("sess-1"))
        self.assertEqual(h["x-trace-tag"], "team-a")
        self.assertEqual(h["x-tier"], "pro")

    def test_extra_placeholder_and_override(self):
        h = phttp.build_bearer_headers(
            "sk-1", session_id="sess-1", session_header="x-opencode-session",
            extra_headers={"x-opencode-session": "{session}", "x-litellm-session-id": "pre-{session}-post"})
        token = phttp.session_token("sess-1")
        self.assertEqual(h["x-opencode-session"], token)
        self.assertEqual(h["x-litellm-session-id"], "pre-%s-post" % token)

        # 显式值覆盖自动会话头；空值删除
        h2 = phttp.build_bearer_headers(
            "sk-1", session_id="sess-1", session_header="x-opencode-session",
            extra_headers={"x-opencode-session": "fixed"})
        self.assertEqual(h2["x-opencode-session"], "fixed")
        h3 = phttp.build_bearer_headers(
            "sk-1", session_id="sess-1", session_header="x-opencode-session",
            extra_headers={"x-opencode-session": ""})
        self.assertNotIn("x-opencode-session", h3)

    def test_extra_placeholder_without_session(self):
        h = phttp.build_bearer_headers(
            "sk-1", session_id=None, extra_headers={"x-opencode-session": "{session}"})
        self.assertEqual(h["x-opencode-session"], "")

    def test_merge_without_token_keeps_placeholder(self):
        headers = {"x-a": "1"}
        phttp.merge_extra_headers(headers, {"x-b": "{session}"}, token=None)
        self.assertEqual(headers["x-b"], "{session}")

    def test_messages_headers_official(self):
        h = build_messages_headers("sk-1", official=True, needs_files=False)
        self.assertEqual(h["x-api-key"], "sk-1")
        self.assertEqual(h["content-type"], "application/json")
        self.assertEqual(h["accept"], "text/event-stream")
        self.assertNotIn("Authorization", h)
        self.assertNotIn("anthropic-beta", h)

    def test_messages_headers_files_beta(self):
        h = build_messages_headers("sk-1", official=True, needs_files=True,
                                   beta_header="files-api-2025-04-14")
        self.assertEqual(h["anthropic-beta"], "files-api-2025-04-14")
        h2 = build_messages_headers("sk-1", official=False, needs_files=True,
                                    beta_header="files-api-2025-04-14")
        self.assertEqual(h2["Authorization"], "Bearer sk-1")
        self.assertNotIn("anthropic-beta", h2)

    def test_messages_headers_extra_case_insensitive(self):
        h = build_messages_headers(
            "sk-1", official=True, stream=False,
            extra_headers={"X-Api-Key": "override", "x-gw": "v1", "Accept": ""})
        self.assertEqual(h["X-Api-Key"], "override")
        self.assertNotIn("x-api-key", h)
        self.assertEqual(h["x-gw"], "v1")
        # 空值 = 删除同名头（大小写不敏感）
        self.assertNotIn("accept", h)
        h2 = build_messages_headers("sk-1", official=True, stream=False)
        self.assertEqual(h2["accept"], "application/json")

    def test_merge_extra_headers_empty_keep(self):
        headers = {"accept": "text/event-stream", "x-a": "1"}
        phttp.merge_extra_headers(headers, {"Accept": "", "x-b": ""},
                                  case_insensitive=True, empty="keep")
        self.assertEqual(headers["Accept"], "")
        self.assertNotIn("accept", headers)
        self.assertEqual(headers["x-b"], "")
        # build_messages_headers 透传 empty 策略
        h = build_messages_headers(
            "sk-1", official=True, extra_headers={"Accept": "", "X-Gw": "v1"},
            empty="keep")
        self.assertEqual(h["Accept"], "")
        self.assertNotIn("accept", h)
        self.assertEqual(h["X-Gw"], "v1")
        with self.assertRaises(ValueError):
            phttp.merge_extra_headers({}, {"x": ""}, empty="drop")


class TestSseParsing(unittest.TestCase):
    def test_iter_sse_data(self):
        resp = _FakeResp([
            b"",
            b"data: {\"a\": 1}",
            b"",                       # 空行可省；逐行独立解析
            b": comment",
            b"event: message",
            b"data: not-json",
            b"data: [DONE]",
            b"data: {\"a\": 2}",
        ])
        self.assertEqual(list(phttp.iter_sse_data(resp)), [{"a": 1}])

    def test_iter_sse_events_blocks(self):
        resp = _FakeResp([
            b": comment line",
            b"event: content_block_delta",
            b"data: {\"type\": \"content_block_delta\",",
            b"data:  \"index\": 0}",
            b"",
            b"data: {\"type\": \"message_stop\"}",
            b"",
            b"event: ping",
            b"data: {\"type\": \"ping\"}",
        ])
        events = list(phttp.iter_sse_events(resp))
        self.assertEqual(events[0], ("content_block_delta",
                                     '{"type": "content_block_delta",\n"index": 0}'))
        self.assertEqual(events[1], (None, '{"type": "message_stop"}'))
        self.assertEqual(events[2], ("ping", '{"type": "ping"}'))


class TestPostStream(unittest.TestCase):
    def setUp(self):
        allow_local_bypass_proxy()
        self.up = FakeUpstream().start()
        self.addCleanup(self.up.stop)

    def test_success_sends_request(self):
        self.up.enqueue_sse(['data: {"ok": 1}\n\n'])
        resp = phttp.post_stream(self.up.base_url + "/responses",
                                 {"Content-Type": "application/json", "X-Test": "1"},
                                 {"model": "m", "stream": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([e for e in phttp.iter_sse_data(resp)], [{"ok": 1}])
        req = self.up.requests[0]
        self.assertEqual(req["path"], "/responses")
        self.assertEqual(req["headers"]["x-test"], "1")
        self.assertEqual(req["json"], {"model": "m", "stream": True})

    def test_drops_stream_options_and_retries(self):
        self.up.enqueue({"error": {"message": "stream_options is not supported"}}, status=400)
        self.up.enqueue_sse(['data: {"ok": 1}\n\n'])
        payload = {"model": "m", "stream": True, "stream_options": {"include_usage": True}}
        resp = phttp.post_stream(self.up.base_url + "/chat/completions", {}, payload)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.up.requests), 2)
        self.assertIn("stream_options", self.up.requests[0]["json"])
        self.assertNotIn("stream_options", self.up.requests[1]["json"])
        self.assertNotIn("stream_options", payload)


    def test_drops_stream_options_even_with_single_attempt(self):
        self.up.enqueue({"error": {"message": "stream_options is not supported"}}, status=400)
        self.up.enqueue_sse(['data: {"ok": 1}\n\n'])
        payload = {"model": "m", "stream": True, "stream_options": {"include_usage": True}}
        resp = phttp.post_stream(self.up.base_url + "/chat/completions", {}, payload,
                                 max_attempts=1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.up.requests), 2)
        self.assertNotIn("stream_options", payload)

    def test_retries_transient_with_backoff(self):
        self.up.enqueue({"error": {"message": "busy"}}, status=429)
        self.up.enqueue_sse(['data: {"ok": 1}\n\n'])
        notices = []

        def notify(msg, code):
            notices.append((msg, code))

        with mock.patch.object(phttp.time, "sleep") as sleep:
            resp = phttp.post_stream(self.up.base_url + "/responses", {}, {"stream": True},
                                     max_attempts=3, notify=notify)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.up.requests), 2)
        sleep.assert_called_once_with(2)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][1], "api_retry")
        self.assertIn("429", notices[0][0])
        self.assertIn("第 1/2 次", notices[0][0])

    def test_exhausted_transient_raises_readable_message(self):
        for _ in range(2):
            self.up.enqueue({"error": {"message": "Service is too busy"}}, status=503)
        notices = []
        with mock.patch.object(phttp.time, "sleep"):
            with self.assertRaises(RuntimeError) as cm:
                phttp.post_stream(self.up.base_url + "/responses", {}, {"stream": True},
                                  max_attempts=2, notify=lambda m, c: notices.append((m, c)))
        self.assertEqual(str(cm.exception), "API 503: Service is too busy")
        self.assertEqual(len(self.up.requests), 2)
        self.assertEqual(len(notices), 1)

    def test_non_transient_error_extracts_message(self):
        self.up.enqueue({"error": {"message": "bad model"}}, status=400)
        with self.assertRaises(RuntimeError) as cm:
            phttp.post_stream(self.up.base_url + "/responses", {}, {"stream": True})
        self.assertEqual(str(cm.exception), "API 400: bad model")
        self.assertEqual(len(self.up.requests), 1)

    def test_non_json_error_body_uses_truncated_text(self):
        self.up.enqueue("gateway exploded", status=400, content_type="text/plain")
        with self.assertRaises(RuntimeError) as cm:
            phttp.post_stream(self.up.base_url + "/responses", {}, {"stream": True})
        self.assertEqual(str(cm.exception), "API 400: gateway exploded")

    def test_request_exceptions_mapping(self):
        with mock.patch.object(phttp.requests, "post", side_effect=requests.exceptions.Timeout()):
            with self.assertRaises(RuntimeError) as cm:
                phttp.post_stream("http://127.0.0.1:1/x", {}, {})
            self.assertEqual(str(cm.exception), "API 请求超时，请稍后重试")
        with mock.patch.object(phttp.requests, "post",
                               side_effect=requests.exceptions.ConnectionError()):
            with self.assertRaises(RuntimeError) as cm:
                phttp.post_stream("http://127.0.0.1:1/x", {}, {})
            self.assertEqual(str(cm.exception), "API 连接失败，请检查网络")
        with mock.patch.object(phttp.requests, "post",
                               side_effect=requests.exceptions.RequestException("boom")):
            with self.assertRaises(RuntimeError) as cm:
                phttp.post_stream("http://127.0.0.1:1/x", {}, {})
            self.assertEqual(str(cm.exception), "API 请求异常: boom")


if __name__ == "__main__":
    unittest.main()
