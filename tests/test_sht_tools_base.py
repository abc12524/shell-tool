import json
import unittest

from sht.tools import envelope
from sht.tools.output_route import fidelity_class, route_mode
from sht.tools.output_trim import OutputTrimmer
from sht.skills import SkillRegistry
from tests.sht_util import make_settings, temp_base, write_skill


class EnvelopeTest(unittest.TestCase):
    def test_ok_and_error(self):
        self.assertEqual(json.loads(envelope.ok({"a": 1})), {"status": "ok", "result": {"a": 1}})
        self.assertEqual(json.loads(envelope.ok()), {"status": "ok", "result": {}})
        err = json.loads(envelope.error("bad", code="x", matches=["a"], status="ignored"))
        self.assertEqual(err, {"status": "error", "error": "bad", "code": "x", "matches": ["a"]})
        self.assertTrue(envelope.is_error(err))
        self.assertFalse(envelope.is_error({"status": "ok"}))
        self.assertEqual(json.loads(envelope.passthrough({"status": "ok", "result": {}})),
                         {"status": "ok", "result": {}})
        self.assertEqual(json.loads(envelope.passthrough("oops"))["code"], "bad_response")


class RouteTest(unittest.TestCase):
    def test_fidelity_classes(self):
        self.assertEqual(fidelity_class("git diff", "x"), "cmd")
        diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
        self.assertEqual(fidelity_class("cat x", diff), "diff")
        self.assertEqual(fidelity_class("cat x.json", '{"a": 1, "b": 2}'), "json")
        table = "| a | b |\n|---|---|\n| 1 | 2 |\n"
        self.assertEqual(fidelity_class("cat t.md", table), "table")
        source = "def f():\n    return 1\n\nclass A:\n    pass\n\nif x:\n    return 2\n"
        self.assertEqual(fidelity_class("less a.py", "    " + source), "source")
        log = "".join("2026-01-01 10:00:0%d INFO ok\n" % i for i in range(6))
        self.assertEqual(fidelity_class("cat app.log", log), "log")
        listing = "total 4\n" + "".join(
            "-rw-r--r-- 1 u g 12 Jan 1 00:00 f%d\n" % i for i in range(4))
        self.assertEqual(fidelity_class("ls -la", listing), "listing")
        conf = "".join("key%d = value\n" % i for i in range(6))
        self.assertEqual(fidelity_class("cat app.conf", conf), "config")
        self.assertEqual(fidelity_class("echo hi", "hello world"), "")

    def test_route_mode(self):
        base = temp_base(self)
        s = make_settings(base)
        diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n"
        self.assertEqual(route_mode("cat x", diff, s), "chain")
        self.assertEqual(route_mode("echo hi", "hello world", s), "auto")
        s_chain = s.evolve(output_trim_mode="chain")
        self.assertEqual(route_mode("echo hi", "hello world", s_chain), "chain")
        s_off = s.evolve(output_trim_route="off")
        self.assertEqual(route_mode("cat x", diff, s_off), "auto")


TRIM_SKILL = '''
CALLS = 0
LAST = None


def trim(text, **options):
    global CALLS, LAST
    CALLS += 1
    LAST = options
    if text == "boom":
        raise RuntimeError("down")
    limit = options.get("max_chars", 100000)
    return text[:max(1, min(len(text) - 1, limit))][:max(1, len(text) // 2)]
'''


class OutputTrimTest(unittest.TestCase):
    def setUp(self):
        self.base = temp_base(self)
        self.settings = make_settings(
            self.base, output_trim_enabled=True, output_trim_skill="trim_skill",
            output_trim_retry_seconds=60, output_trim_max_chars=400)
        write_skill(self.settings.skill_dir, "trim_skill", "trim_skill", "裁剪", TRIM_SKILL)
        self.reg = SkillRegistry(self.settings)
        self.trimmer = OutputTrimmer(self.settings, self.reg)

    def test_trim_shortens_with_stats_and_options(self):
        trimmed = self.trimmer.trim_text("abcdefghij", "echo hi")
        self.assertIsNotNone(trimmed)
        text, stats = trimmed
        self.assertEqual(text, "abcde")
        self.assertEqual(stats["saved_percent"], 50.0)
        self.assertEqual(stats["via"], "skill:trim_skill")
        self.assertEqual(stats["mode"], "auto")
        module = self.reg.get_module("trim_skill")
        self.assertEqual(module.LAST["max_chars"], 400)
        self.assertEqual(module.LAST["format"], "term")
        self.assertEqual(module.LAST["timeout"], 10.0)

    def test_disabled_or_missing_skill_returns_none(self):
        off = make_settings(self.base, output_trim_enabled=False,
                            output_trim_skill="trim_skill")
        self.assertIsNone(OutputTrimmer(off, self.reg).trim_text("abcdefghij"))
        missing = make_settings(self.base, output_trim_enabled=True,
                                output_trim_skill="not_installed")
        self.assertIsNone(OutputTrimmer(missing, self.reg).trim_text("abcdefghij"))

    def test_failure_trips_circuit_breaker(self):
        self.assertIsNone(self.trimmer.trim_text("boom"))
        module = self.reg.get_module("trim_skill")
        self.assertEqual(module.CALLS, 1)
        self.assertIsNone(self.trimmer.trim_text("abcdefghij"))
        self.assertEqual(module.CALLS, 1)
        zero = self.settings.evolve(output_trim_retry_seconds=0)
        breaker_off = OutputTrimmer(zero, self.reg)
        self.assertIsNone(breaker_off.trim_text("boom"))
        self.assertEqual(module.CALLS, 2)
        self.assertIsNotNone(breaker_off.trim_text("abcdefghij"))


if __name__ == "__main__":
    unittest.main()
