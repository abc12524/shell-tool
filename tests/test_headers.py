"""请求头构造的回归测试（标准库 unittest，无额外依赖）。

跑法：python -m unittest discover -s tests -v
"""
import os
import shutil
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

# 必须在 import core 之前隔离配置目录（config.py 在 import 时读 SHELL_TOOL_HOME）
_TMP_HOME = tempfile.mkdtemp(prefix="sht-hdr-test-")
os.environ["SHELL_TOOL_HOME"] = _TMP_HOME
os.environ["DEEPSEEK_API_KEY"] = "test-key"
# .env 由 config 自动从模板复制；显式清掉可能从外部继承的头配置
for _k in ("LLM_EXTRA_HEADERS", "LLM_SESSION_HEADER", "LLM_USER_AGENT", "LLM_PROVIDER"):
    os.environ.pop(_k, None)

from core import config, llm  # noqa: E402


def tearDownModule():
    shutil.rmtree(_TMP_HOME, ignore_errors=True)


class TestParseHeaders(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(
            config._parse_headers("x-a=1,x-b=2"),
            {"x-a": "1", "x-b": "2"},
        )

    def test_semicolon_and_spaces(self):
        self.assertEqual(
            config._parse_headers(" x-a = 1 ; x-b=2 "),
            {"x-a": "1", "x-b": "2"},
        )

    def test_value_keeps_equals(self):
        self.assertEqual(config._parse_headers("x-a=k=v"), {"x-a": "k=v"})

    def test_empty_value_kept(self):
        self.assertEqual(config._parse_headers("x-a="), {"x-a": ""})

    def test_ignores_malformed(self):
        self.assertEqual(config._parse_headers("noise,x-a=1"), {"x-a": "1"})

    def test_empty_input(self):
        self.assertEqual(config._parse_headers(""), {})
        self.assertEqual(config._parse_headers(None), {})


class TestGetHeaders(unittest.TestCase):
    def setUp(self):
        self._saved = dict(config.LLM_EXTRA_HEADERS)
        self._saved_session = config.LLM_SESSION_HEADER
        self._saved_ua = config.LLM_USER_AGENT
        config.LLM_EXTRA_HEADERS = {}
        config.LLM_SESSION_HEADER = ""
        config.LLM_USER_AGENT = ""

    def tearDown(self):
        config.LLM_EXTRA_HEADERS = self._saved
        config.LLM_SESSION_HEADER = self._saved_session
        config.LLM_USER_AGENT = self._saved_ua

    def test_base_headers(self):
        h = llm._get_headers()
        # 用当前生效的 key 断言：同进程里别的测试模块可能已改过 DEEPSEEK_API_KEY
        self.assertEqual(h["Authorization"], f"Bearer {config.DEEPSEEK_API_KEY}")
        self.assertEqual(h["Content-Type"], "application/json")

    def test_extra_headers_sent(self):
        config.LLM_EXTRA_HEADERS = {"x-trace-tag": "team-a", "x-tier": "pro"}
        h = llm._get_headers("sess-1")
        self.assertEqual(h["x-trace-tag"], "team-a")
        self.assertEqual(h["x-tier"], "pro")

    def test_session_placeholder_substituted(self):
        config.LLM_EXTRA_HEADERS = {"x-opencode-session": "{session}"}
        raw = "20261208_075729"
        sent = llm._get_headers(raw)["x-opencode-session"]
        self.assertEqual(sent, llm._session_token(raw))
        self.assertNotEqual(sent, raw)
        self.assertRegex(sent, r"^[0-9a-f]{32}$")

    def test_session_header_hashed(self):
        config.LLM_SESSION_HEADER = "x-litellm-session-id"
        raw = "20261208_075729"
        h = llm._get_headers(raw)
        self.assertEqual(h["x-litellm-session-id"], llm._session_token(raw))
        self.assertNotIn("20261208_075729", h["x-litellm-session-id"])
        # 同一会话稳定，不同会话不同
        self.assertEqual(
            llm._get_headers(raw)["x-litellm-session-id"],
            llm._get_headers(raw)["x-litellm-session-id"],
        )
        self.assertNotEqual(
            llm._get_headers(raw)["x-litellm-session-id"],
            llm._get_headers("20261208_075730")["x-litellm-session-id"],
        )

    def test_session_placeholder_without_session(self):
        config.LLM_EXTRA_HEADERS = {"x-opencode-session": "{session}"}
        self.assertEqual(llm._get_headers(None)["x-opencode-session"], "")

    def test_extra_overrides_auto_session_header(self):
        config.LLM_SESSION_HEADER = "x-opencode-session"
        config.LLM_EXTRA_HEADERS = {"x-opencode-session": "fixed-value"}
        h = llm._get_headers("sess-1")
        self.assertEqual(h["x-opencode-session"], "fixed-value")

    def test_empty_value_drops_auto_header(self):
        config.LLM_SESSION_HEADER = "x-opencode-session"
        config.LLM_EXTRA_HEADERS = {"x-opencode-session": ""}
        self.assertNotIn("x-opencode-session", llm._get_headers("sess-1"))

    def test_user_agent(self):
        config.LLM_USER_AGENT = "shell-tool/1.0"
        self.assertEqual(llm._get_headers()["User-Agent"], "shell-tool/1.0")


class TestEnvExampleDocumentsExtraHeaders(unittest.TestCase):
    def test_example_has_key(self):
        path = os.path.join(_ROOT, ".env.example")
        with open(path, encoding="utf-8") as f:
            self.assertIn("LLM_EXTRA_HEADERS=", f.read())


if __name__ == "__main__":
    unittest.main()


class TestProviderSessionHeaderDefaults(unittest.TestCase):
    def test_infer_commandcode_from_base_url(self):
        self.assertEqual(
            config._infer_provider("https://api.commandcode.ai/provider/v1"),
            "commandcode",
        )
        self.assertEqual(
            config._infer_provider("https://opencode.ai/zen/go/v1"),
            "opencode-go",
        )

    def test_example_documents_commandcode_header(self):
        path = os.path.join(_ROOT, ".env.example")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("CommandCode-Session-Id", text)
