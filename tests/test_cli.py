"""CLI 参数解析与输出模式的回归测试（标准库 unittest，无额外依赖）。

跑法：python -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

# 必须在 import core 之前隔离配置目录：config.py 在 import 时就会读 SHELL_TOOL_HOME
# 并创建 data/skill 目录，指向临时目录以免碰到真实的会话库与 skill。
_TMP_HOME = tempfile.mkdtemp(prefix="sht-test-")
os.environ["SHELL_TOOL_HOME"] = _TMP_HOME
os.environ.pop("DP_API_MODE", None)
# 假 key：让流程越过「缺 key 直接返回 1」的早退，同时保证测试绝不会真的调用模型
os.environ["DEEPSEEK_API_KEY"] = "test-key-not-used"

from core import console as C  # noqa: E402
from core.main import ExitCode, Options, run  # noqa: E402


def tearDownModule():
    shutil.rmtree(_TMP_HOME, ignore_errors=True)


class TestOptions(unittest.TestCase):
    """Options.from_args：命令行契约（收的是不含程序名的参数列表）"""

    def test_question_words_joined(self):
        self.assertEqual(Options.from_args(["你好", "世界"]).question, "你好 世界")

    def test_new_flag(self):
        opts = Options.from_args(["-n", "hi"])
        self.assertTrue(opts.new)
        self.assertEqual(opts.question, "hi")

    def test_session_without_id_lists(self):
        self.assertTrue(Options.from_args(["-s"]).list_sessions)

    def test_session_with_id(self):
        opts = Options.from_args(["-s", "abc123"])
        self.assertEqual(opts.session, "abc123")
        self.assertFalse(opts.list_sessions)

    def test_skill_without_args_lists(self):
        self.assertTrue(Options.from_args(["-S"]).show_skills)

    def test_skill_with_status(self):
        opts = Options.from_args(["-S", "my_skill", "disable"])
        self.assertEqual(opts.skill_status, ("my_skill", "disable"))

    def test_hub_install_names(self):
        opts = Options.from_args(["-I", "a", "b"])
        self.assertEqual(opts.hub_action, ("install", ["a", "b"]))

    def test_hub_install_without_names_lists(self):
        self.assertEqual(Options.from_args(["-I"]).hub_action, ("list", None))

    def test_skill_update_without_names_updates_all(self):
        self.assertEqual(Options.from_args(["-U"]).skill_update, [])

    def test_skill_update_names(self):
        opts = Options.from_args(["-U", "a", "b"])
        self.assertEqual(opts.skill_update, ["a", "b"])
        self.assertEqual(opts.question, "", "更新技能是动作，不该进问题文本")

    def test_skill_update_accepts_long_flag(self):
        self.assertEqual(Options.from_args(["--update-skills", "weather"]).skill_update,
                         ["weather"])

    def test_help_flag(self):
        self.assertTrue(Options.from_args(["-h"]).show_help)
        self.assertTrue(Options.from_args(["--help"]).show_help)

    def test_update_flags(self):
        for argv in (["-u"], ["--update"]):
            with self.subTest(argv=argv):
                opts = Options.from_args(argv)
                self.assertTrue(opts.update)
                self.assertEqual(opts.question, "", "update 是动作，不该进问题文本")

    def test_bare_update_word_is_question(self):
        self.assertEqual(Options.from_args(["update"]).question, "update")
        self.assertFalse(Options.from_args(["update"]).update)
        opts = Options.from_args(["帮我看看", "update", "逻辑"])
        self.assertFalse(opts.update)
        self.assertEqual(opts.question, "帮我看看 update 逻辑")

    def test_missing_value_raises_exit_code(self):
        for argv in (["-k"], ["-m"], ["-D"], ["-S", "only_name"]):
            with self.subTest(argv=argv):
                with self.assertRaises(ExitCode) as ctx, \
                        contextlib.redirect_stdout(io.StringIO()):
                    Options.from_args(argv)
                self.assertEqual(ctx.exception.code, 1)

    def test_unknown_option_raises_and_prints_usage(self):
        """不认识的 - 选项单独出现：报错、打完整帮助、退出码 1（- / -- 也算）。"""
        for argv in (["-x"], ["--nope"], ["-x", "-y"], ["-"], ["--"]):
            with self.subTest(argv=argv):
                buf = io.StringIO()
                with self.assertRaises(ExitCode) as ctx, contextlib.redirect_stdout(buf):
                    Options.from_args(argv)
                self.assertEqual(ctx.exception.code, 1)
                out = buf.getvalue()
                self.assertIn("使用方法：ai", out)
                for opt in ("-h", "-n", "-s", "-S", "-I", "-D", "-U", "-u", "-k", "-m"):
                    self.assertIn(opt, out, f"帮助里缺少选项 {opt}")

    def test_dash_words_inside_question_are_text(self):
        """问题里夹带的 - / -- 词当问题文本，不触发未知选项报错。"""
        cases = {
            ("解释", "-rf", "的含义"): "解释 -rf 的含义",
            ("你好", "-Z"): "你好 -Z",
            ("-x", "你好"): "-x 你好",
            ("比较", "-", "和", "--"): "比较 - 和 --",
        }
        for argv, expected in cases.items():
            with self.subTest(argv=argv):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    opts = Options.from_args(list(argv))
                self.assertEqual(opts.question, expected)
                self.assertEqual(buf.getvalue(), "", "不该打印报错或帮助")

    def test_plain_words_are_always_question(self):
        """不以 - 开头的 token 一律是问题文本，即使长得像子命令。"""
        self.assertEqual(Options.from_args(["update"]).question, "update")
        self.assertEqual(Options.from_args(["help"]).question, "help")
        opts = Options.from_args(["-n", "update"])
        self.assertTrue(opts.new)
        self.assertEqual(opts.question, "update")


class TestSkillHubMeta(unittest.TestCase):
    """本地版本记录（.hub.json）与更新判断"""

    def test_blob_sha_matches_git(self):
        from core.tools.skill_hub import _blob_sha
        self.assertEqual(_blob_sha(b""), "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391")
        self.assertEqual(_blob_sha(b"hello\n"), "ce013625030ba8dba906f756967f9e9ca394464a")

    def test_read_meta_missing(self):
        import importlib
        skill_hub = importlib.import_module("core.tools.skill_hub")
        self.assertIsNone(skill_hub.read_meta("no_such_skill_for_meta_test"))

    def test_update_and_check_require_installed_skill(self):
        import importlib
        skill_hub = importlib.import_module("core.tools.skill_hub")
        for fn in (skill_hub.update, skill_hub.check_update):
            with self.subTest(fn=fn.__name__), self.assertRaises(RuntimeError):
                fn("no_such_skill_for_update_test")

    def test_check_update_skips_unchanged_and_flags_changes(self):
        import importlib
        skill_hub = importlib.import_module("core.tools.skill_hub")
        name = "meta_probe"
        skill_dir = os.path.join(skill_hub.SKILL_DIR, name)
        shutil.rmtree(skill_dir, ignore_errors=True)
        os.makedirs(skill_dir)
        content = b"print('x')\n"
        entry = {"name": name, "version": "1.0", "path": name}
        try:
            with open(os.path.join(skill_dir, "skill.py"), "wb") as f:
                f.write(content)
            with open(os.path.join(skill_dir, skill_hub.META_FILE), "w", encoding="utf-8") as f:
                json.dump({"name": name, "version": "1.0",
                           "repo": skill_hub._repo(), "branch": skill_hub._branch(),
                           "files": {"skill.py": skill_hub._blob_sha(content)}}, f)

            with mock.patch.object(skill_hub, "_list_via_api",
                                   return_value={"skill.py": skill_hub._blob_sha(content)}):
                plan = skill_hub.check_update(name, [entry])
            self.assertFalse(plan["needs_update"])
            self.assertEqual(plan["local_modified"], [])

            with open(os.path.join(skill_dir, "skill.py"), "wb") as f:
                f.write(b"print('local edit')\n")
            with mock.patch.object(skill_hub, "_list_via_api",
                                   return_value={"skill.py": skill_hub._blob_sha(content)}):
                plan = skill_hub.check_update(name, [entry])
            self.assertTrue(plan["needs_update"])
            self.assertEqual(plan["local_modified"], ["skill.py"])

            with open(os.path.join(skill_dir, "skill.py"), "wb") as f:
                f.write(content)
            remote = {"skill.py": skill_hub._blob_sha(b"new remote\n")}
            with mock.patch.object(skill_hub, "_list_via_api", return_value=remote):
                plan = skill_hub.check_update(name, [entry])
            self.assertTrue(plan["needs_update"])
            self.assertIn("远程文件有变化", plan["reason"])
        finally:
            shutil.rmtree(skill_dir, ignore_errors=True)


    def test_module_fetch_index_patch_reaches_hub_install(self):
        import importlib
        skill_hub = importlib.import_module("core.tools.skill_hub")
        called = []

        def fake_index():
            called.append(1)
            return []

        with mock.patch.object(skill_hub, "fetch_index", side_effect=fake_index):
            # 空索引会在 fetch_index 之后立刻报「远程仓库没有 skill」，不触发网络
            with self.assertRaises(RuntimeError):
                skill_hub.install("probe_fetch")
        self.assertEqual(len(called), 1)


class TestToolsSchemaOrder(unittest.TestCase):
    def test_nested_parameters_keep_legacy_key_order(self):
        from core.tools import TOOLS
        by_name = {t["function"]["name"]: t["function"]
                   for t in TOOLS if t.get("type") == "function"}
        ask = by_name["ask_user"]["parameters"]
        self.assertEqual(list(ask.keys()), ["type", "properties", "required"])
        self.assertEqual(list(ask["properties"].keys()),
                         ["questions", "question", "options", "default",
                          "answers", "answer"])


class TestOutputMode(unittest.TestCase):
    """输出模式：单次调用生效、退出即恢复，且按线程隔离"""

    def test_emit_goes_to_given_stream_and_mode_restores(self):
        buf = io.StringIO()
        with C.output_mode(api_mode=True, stream=buf):
            C.emit("session", action="new", id="x")
            self.assertTrue(C.api_mode())
        self.assertEqual(json.loads(buf.getvalue())["t"], "session")
        self.assertFalse(C.api_mode(), "调用结束后应恢复默认（非 API 模式）")

    def test_redirect_stdout_captures_events(self):
        """不给 stream 时事件应跟随当前 sys.stdout，而不是 import 时的那个。"""
        buf = io.StringIO()
        with C.output_mode(api_mode=True), contextlib.redirect_stdout(buf):
            C.emit("content", content="hi")
        self.assertEqual(json.loads(buf.getvalue())["content"], "hi")

    def test_nested_modes(self):
        outer, inner = io.StringIO(), io.StringIO()
        with C.output_mode(api_mode=True, stream=outer):
            with C.output_mode(api_mode=True, stream=inner):
                C.emit("content", content="in")
            C.emit("content", content="out")
        self.assertIn('"in"', inner.getvalue())
        self.assertIn('"out"', outer.getvalue())
        self.assertNotIn('"out"', inner.getvalue())

    def test_threads_do_not_cross_talk(self):
        """两个并发调用各持自己的流：A 的事件不能出现在 B 的响应里。"""
        res, barrier = {}, threading.Barrier(2)

        def worker(name):
            buf = io.StringIO()
            with C.output_mode(api_mode=True, stream=buf):
                barrier.wait()
                for i in range(100):
                    C.emit("content", content=f"{name}{i}")
            res[name] = buf.getvalue().splitlines()

        threads = [threading.Thread(target=worker, args=(n,)) for n in ("A", "B")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(res["A"]), 100)
        self.assertEqual(len(res["B"]), 100)
        self.assertTrue(all(json.loads(l)["content"].startswith("A") for l in res["A"]))
        self.assertTrue(all(json.loads(l)["content"].startswith("B") for l in res["B"]))


class TestRunEntry(unittest.TestCase):
    """库入口：跨 asyncio.run() 后模式仍然生效，返回码而不是终止进程"""

    def _run(self, options):
        """跑一次库调用，返回（退出码, 结构化事件列表）；终端输出被丢弃。"""
        buf = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()):
            code = run(options, api_mode=True, stream=buf)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line]
        return code, events

    def test_events_reach_given_stream_across_asyncio_run(self):
        """模式设在 asyncio.run 外层，实际发事件在内层 task —— 上下文必须延续。"""
        code, events = self._run(Options(question="hi", session="no-such-session-id"))
        self.assertEqual(code, 1)
        self.assertTrue(events, "事件流为空：模式没有跨 asyncio.run 生效")
        self.assertIn("db", [e["t"] for e in events])
        self.assertFalse(C.api_mode(), "run() 返回后不能残留 API 模式")

    def test_show_skills_returns_zero(self):
        self.assertEqual(self._run(Options(show_skills=True))[0], 0)

    def test_help_returns_zero(self):
        self.assertEqual(self._run(Options(show_help=True))[0], 0)



class TestToolRegistryRuntimeConfig(unittest.TestCase):
    def test_builtin_tools_follow_runtime_config(self):
        import asyncio
        from core import config
        from core.tools import _registry
        from sht.tools import system_tools as sht_system_tools

        raw = ("x" * 1000).encode("utf-8")
        with mock.patch.object(config, "OUTPUT_TRIM_ENABLED", False), \
                mock.patch.object(config, "OUTPUT_TRIM_MAX_CHARS", 200), \
                mock.patch.object(sht_system_tools, "run_cmd_reap",
                                  return_value=(0, raw, b"")):
            result = asyncio.run(_registry.execute({
                "id": "c1",
                "function": {"name": "execute_system_command",
                             "arguments": json.dumps({"command": "echo x"})},
            }))
        data = json.loads(result["content"])
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["result"]["truncated"])
        self.assertLessEqual(len(data["result"]["output"]), 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
