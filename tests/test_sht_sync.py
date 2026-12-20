import importlib.util
import json
import os
import unittest

from tests.sht_util import temp_base

_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "scripts", "sht_sync.py")
_spec = importlib.util.spec_from_file_location("sht_sync_mod", _SCRIPT)
sht_sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sht_sync)


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


class ShtSyncTest(unittest.TestCase):
    def setUp(self):
        self.base = temp_base(self)
        self.src = os.path.join(self.base, "src", "sht")
        _write(os.path.join(self.src, "__init__.py"), '__version__ = "9.9.9"\n')
        _write(os.path.join(self.src, "tools", "a.py"), "A = 1\n")
        _write(os.path.join(self.src, "tools", "__pycache__", "a.cpython-314.pyc"), "junk")
        self.target_parent = os.path.join(self.base, "host", "backend")
        os.makedirs(self.target_parent)
        self.target = os.path.join(self.target_parent, "sht")

    def test_manifest_and_digest_ignore_pycache(self):
        manifest = sht_sync.tree_manifest(self.src)
        self.assertEqual(sorted(manifest), ["__init__.py", "tools/a.py"])
        self.assertEqual(sht_sync.tree_digest(manifest),
                         sht_sync.tree_digest(dict(manifest)))
        self.assertEqual(sht_sync.read_version(self.src), "9.9.9")

    def test_sync_then_check_ok_and_detects_drift(self):
        lock = sht_sync.build_lock(self.src, root=self.base)
        self.assertFalse(lock["dirty"])
        self.assertEqual(lock["version"], "9.9.9")
        self.assertEqual(lock["files"], 2)

        sht_sync.sync_target(self.src, self.target, lock=lock)
        ok, messages, actual = sht_sync.check_target(self.src, self.target)
        self.assertTrue(ok, messages)
        self.assertEqual(actual["tree_sha256"], lock["tree_sha256"])
        self.assertTrue(os.path.isfile(self.target + ".lock"))

        # 改写内容 → DIFF，再 sync 恢复
        _write(os.path.join(self.target, "tools", "a.py"), "A = 2\n")
        ok, messages, _ = sht_sync.check_target(self.src, self.target)
        self.assertFalse(ok)
        self.assertTrue(any("内容不同" in m and "tools/a.py" in m for m in messages), messages)

        # 多余文件也会被发现并清掉
        _write(os.path.join(self.target, "stale.py"), "STALE = 1\n")
        ok, messages, _ = sht_sync.check_target(self.src, self.target)
        self.assertTrue(any("多余" in m and "stale.py" in m for m in messages), messages)

        sht_sync.sync_target(self.src, self.target, lock=lock)
        ok, messages, _ = sht_sync.check_target(self.src, self.target)
        self.assertTrue(ok, messages)
        self.assertFalse(os.path.exists(os.path.join(self.target, "stale.py")))

    def test_lock_mismatch_and_bad_target(self):
        sht_sync.sync_target(self.src, self.target)
        lock_file = self.target + ".lock"
        with open(lock_file, encoding="utf-8") as f:
            data = json.load(f)
        data["version"] = "0.0.0"
        with open(lock_file, "w", encoding="utf-8") as f:
            json.dump(data, f)
        ok, messages, _ = sht_sync.check_target(self.src, self.target)
        self.assertFalse(ok)
        self.assertTrue(any("lock.version" in m for m in messages), messages)

        with self.assertRaises(ValueError):
            sht_sync.sync_target(self.src, os.path.join(self.target_parent, "wrong"))
        with self.assertRaises(ValueError):
            sht_sync.sync_target(self.src, os.path.join(self.base, "nope", "sht"))

    def test_main_reports_missing_target(self):
        code = sht_sync.main(["check", os.path.join(self.target_parent, "sht"), "--src", self.src])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
