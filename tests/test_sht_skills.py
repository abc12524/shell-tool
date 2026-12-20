import json
import os
import unittest

from sht.skills import SkillRegistry
from tests.sht_util import make_settings, temp_base, write_skill

ECHO_BODY = '''
from ._helper import wrap


def run(arguments):
    return {"echo": wrap(str(arguments.get("text", ""))), "keys": sorted(arguments)}
'''

ECHO_HELPER = '''
def wrap(text):
    return "<" + text + ">"
'''

CTX_BODY = '''
def run(arguments):
    return {"ctx": arguments.get("_ctx")}
'''

DISABLED_BODY = '''
def run(arguments):
    return {"ran": True}
'''

FAIL_BODY = '''
def run(arguments):
    raise RuntimeError("boom")
'''

STR_BODY = '''
def run(arguments):
    return "plain-string-result"
'''

LEGACY_BODY = '''
try:
    from _envelope import ok, error
except ImportError:
    from core.tools.envelope import ok, error


def run(arguments):
    return ok({"legacy": True})
'''


class SkillRegistryTest(unittest.TestCase):
    def setUp(self):
        self.base = temp_base(self)
        self.settings = make_settings(self.base, skill_ctx_skills=("ctx_only",))
        write_skill(self.settings.skill_dir, "echo", "echo", "回显参数", ECHO_BODY,
                    usage="arguments.text = 文本", files={"_helper.py": ECHO_HELPER})
        write_skill(self.settings.skill_dir, "ctx_only", "ctx_only", "需要上下文", CTX_BODY)
        write_skill(self.settings.skill_dir, "off_skill", "off_skill", "被停用", DISABLED_BODY,
                    status="disable")
        write_skill(self.settings.skill_dir, "failer", "failer", "总是失败", FAIL_BODY)
        write_skill(self.settings.skill_dir, "str_skill", "str_skill", "返回字符串", STR_BODY)
        write_skill(self.settings.skill_dir, "legacy", "legacy", "旧导入写法", LEGACY_BODY)
        self.reg = SkillRegistry(self.settings)

    def envelope(self, result):
        data = json.loads(result)
        self.assertIn("status", data)
        return data

    def test_scan_and_disclosure(self):
        self.assertEqual(set(self.reg.list_skills()),
                         {"echo", "ctx_only", "off_skill", "failer", "str_skill", "legacy"})
        self.assertNotIn("off_skill", self.reg.disclosed_skills())
        self.assertEqual(self.reg.skills_overview()["off_skill"][0], "disable")
        self.assertTrue(os.path.isfile(os.path.join(self.settings.data_dir, "skill_registry.json")))

    def test_skill_tool_list_and_usage(self):
        data = self.envelope(self.reg.skill_tool(all=True))
        self.assertEqual(data["status"], "ok")
        self.assertNotIn("off_skill", data["result"]["skills"])
        self.assertEqual(data["result"]["count"], 5)

        usage = self.envelope(self.reg.skill_tool(skill="echo"))
        self.assertEqual(usage["result"]["usage"], "arguments.text = 文本")
        unknown = self.envelope(self.reg.skill_tool(skill="nope"))
        self.assertEqual(unknown["code"], "unknown_skill")

    def test_execute_relative_import_and_envelope(self):
        data = self.envelope(self.reg.execute("echo", {"text": "hi", "extra": 1}))
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["result"]["echo"], "<hi>")
        self.assertEqual(data["result"]["keys"], ["extra", "text"])

    def test_ctx_injected_only_to_whitelist(self):
        allowed = self.envelope(self.reg.execute("ctx_only", {}, {"session_id": "s1"}))
        self.assertEqual(allowed["result"]["ctx"], {"session_id": "s1"})
        other = self.envelope(self.reg.execute("echo", {"text": "x"}, {"session_id": "s1"}))
        self.assertEqual(other["result"]["keys"], ["text"])

    def test_string_result_passthrough_and_failure(self):
        self.assertEqual(self.reg.execute("str_skill", {}), "plain-string-result")
        fail = self.envelope(self.reg.execute("failer", {}))
        self.assertEqual(fail["status"], "error")
        self.assertIn("boom", fail["error"])
        self.assertEqual(self.envelope(self.reg.execute("missing", {}))["code"], "unknown_skill")

    def test_set_status_rewrites_header_and_reloads(self):
        ok, msg = self.reg.set_status("echo", "disable")
        self.assertTrue(ok, msg)
        self.assertNotIn("echo", self.reg.disclosed_skills())
        with open(os.path.join(self.settings.skill_dir, "echo", "skill.py"), encoding="utf-8") as f:
            head = f.read()
        self.assertIn("# status: disable", head)
        ok, _ = self.reg.set_status("echo", "enable")
        self.assertTrue(ok)
        self.assertIn("echo", self.reg.disclosed_skills())
        self.assertFalse(self.reg.set_status("echo", "maybe")[0])

    def test_legacy_envelope_import_compat(self):
        data = self.envelope(self.reg.execute("legacy", {}))
        self.assertEqual(data, {"status": "ok", "result": {"legacy": True}})

    def test_reload_picks_up_new_skill(self):
        write_skill(self.settings.skill_dir, "added", "added", "新技能", STR_BODY)
        self.assertNotIn("added", self.reg.list_skills())
        self.reg.reload()
        self.assertIn("added", self.reg.list_skills())

    def test_public_metas_and_is_enabled(self):
        metas = self.reg.metas()
        self.assertEqual(metas["off_skill"]["status"], "disable")
        self.assertEqual(self.reg.registry["echo"]["name"], "echo")
        # metas 返回副本：外部修改不影响注册表
        metas["echo"]["description"] = "changed"
        self.assertNotEqual(self.reg.metas()["echo"]["description"], "changed")
        self.assertTrue(SkillRegistry.is_enabled({"status": "enable"}))
        self.assertTrue(SkillRegistry.is_enabled({}))
        self.assertFalse(SkillRegistry.is_enabled({"status": "off"}))
        self.assertFalse(SkillRegistry.is_enabled({"status": "0"}))

    def test_public_load_run(self):
        run = self.reg.load_run("echo")
        self.assertTrue(callable(run))
        self.assertEqual(run({"text": "x"})["echo"], "<x>")


    def test_distinct_skill_folders_do_not_collide_in_module_names(self):
        base = temp_base(self)
        settings = make_settings(base)
        write_skill(settings.skill_dir, "a-b", "a-b", "连字符", DISABLED_BODY.replace(
            '{"ran": True}', '{"which": "dash"}'))
        write_skill(settings.skill_dir, "a_b", "a_b", "下划线", DISABLED_BODY.replace(
            '{"ran": True}', '{"which": "underscore"}'))
        write_skill(settings.skill_dir, "中文目录", "中文技能", "中文", DISABLED_BODY.replace(
            '{"ran": True}', '{"which": "cjk"}'))
        reg = SkillRegistry(settings)
        self.assertEqual(self.envelope(reg.execute("a-b", {}))["result"]["which"], "dash")
        self.assertEqual(self.envelope(reg.execute("a_b", {}))["result"]["which"], "underscore")
        self.assertEqual(self.envelope(reg.execute("中文技能", {}))["result"]["which"], "cjk")

    def test_legacy_absolute_skill_package_import(self):
        body = """
from skill.abs_demo._helper import wrap


def run(arguments):
    return {"wrapped": wrap(arguments.get("text", ""))}
"""
        write_skill(self.settings.skill_dir, "abs_demo", "abs_demo", "绝对导入",
                    body, files={"_helper.py": ECHO_HELPER})
        self.reg.reload()
        data = self.envelope(self.reg.execute("abs_demo", {"text": "x"}))
        self.assertEqual(data["result"]["wrapped"], "<x>")

    def test_registry_property_stays_live_across_reload(self):
        live = self.reg.registry
        write_skill(self.settings.skill_dir, "live_added", "live_added", "新技能", STR_BODY)
        self.reg.reload()
        self.assertIs(self.reg.registry, live)
        self.assertIn("live_added", live)

    def test_compat_alias_does_not_shadow_host_core_tools(self):
        # 宿主已有 core 包但还没导入 core.tools 时，不得向 sys.modules 注入假 core.tools
        import subprocess
        import sys
        import tempfile

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "core", "tools"))
            open(os.path.join(tmp, "core", "__init__.py"), "w").close()
            open(os.path.join(tmp, "core", "config.py"), "w").close()
            with open(os.path.join(tmp, "core", "tools", "__init__.py"), "w") as f:
                f.write("MARK = 'real'\n")
            env = dict(os.environ)
            env["PYTHONPATH"] = repo_root
            code = (
                "import sys\n"
                "sys.path.insert(0, %r)\n"
                "import core.config\n"
                "from sht.skills import registry\n"
                "registry._ensure_compat_aliases()\n"
                "import core.tools\n"
                "assert getattr(core.tools, 'MARK', None) == 'real', core.tools\n"
            ) % tmp
            proc = subprocess.run([sys.executable, "-c", code], cwd=tmp, env=env,
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_import_error_keeps_root_cause(self):
        write_skill(self.settings.skill_dir, "broken", "broken", "坏脚本",
                    "import no_such_module_xyz\n\ndef run(arguments):\n    return 1\n")
        self.reg.reload()
        data = self.envelope(self.reg.execute("broken", {}))
        self.assertEqual(data["status"], "error")
        self.assertIn("no_such_module_xyz", data["error"])

    def test_two_registries_are_isolated(self):
        other_base = temp_base(self)
        other_settings = make_settings(other_base)
        write_skill(other_settings.skill_dir, "echo", "echo", "另一份", STR_BODY)
        other = SkillRegistry(other_settings)
        self.assertEqual(self.reg.execute("echo", {"text": "a"}).count("<a>"), 1)
        self.assertEqual(other.execute("echo", {}), "plain-string-result")
        self.reg.reload()
        self.assertEqual(other.execute("echo", {}), "plain-string-result")


if __name__ == "__main__":
    unittest.main()
