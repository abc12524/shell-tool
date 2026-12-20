import hashlib
import io
import json
import os
import tarfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from sht.skills import SkillRegistry, SkillHub
from tests.sht_util import make_settings, temp_base

SKILL_V1 = '''# skill: demo
# description: 演示技能 v1
# usage:
#   arguments.text = 文本
def run(arguments):
    return {"v": 1, "text": arguments.get("text")}
'''

SKILL_V2 = '''# skill: demo
# description: 演示技能 v2
def run(arguments):
    return {"v": 2, "text": arguments.get("text")}
'''

DEMO2 = '''# skill: demo2
# description: 第二个技能
def run(arguments):
    return {"name": "demo2"}
'''


def blob_sha(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    h = hashlib.sha1()
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


class FakeGitea:
    def __init__(self):
        self.repo = "hollow/skills"
        self.branch = "main"
        self.skills = {}
        self.fail_api = False
        self.base_url = ""
        self.add_skill("demo", "1.0.0", {"skill.py": SKILL_V1,
                                         "config.example.json": '{"token": ""}\n'})
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, payload, content_type="application/json"):
                if isinstance(payload, str):
                    payload = payload.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                path = urllib.parse.unquote(parsed.path)
                prefix = "/api/v1/repos/%s/contents/" % outer.repo
                if path.startswith(prefix):
                    if outer.fail_api:
                        self._send(500, '{"message":"boom"}')
                        return
                    target = path[len(prefix):].strip("/")
                    name, _, sub = target.partition("/")
                    if not sub:
                        entries = []
                        for rel, content in outer.skills.get(name, {}).get("files", {}).items():
                            if "/" in rel:
                                continue
                            entries.append({
                                "type": "file",
                                "name": rel,
                                "sha": blob_sha(content),
                                "download_url": "%s/download/%s/%s" % (outer.base_url, name, rel),
                            })
                        self._send(200, json.dumps(entries))
                    else:
                        self._send(404, "[]")
                    return
                if path.startswith("/download/"):
                    target = path[len("/download/"):]
                    name, _, rel = target.partition("/")
                    content = outer.skills.get(name, {}).get("files", {}).get(rel)
                    if content is None:
                        self._send(404, b"missing", "text/plain")
                        return
                    self._send(200, content, "application/octet-stream")
                    return
                if path == "/%s/raw/branch/%s/index.json" % (outer.repo, outer.branch):
                    items = []
                    for name, item in sorted(outer.skills.items()):
                        items.append({"name": name, "description": "demo " + name,
                                      "version": item["version"], "path": name,
                                      "platform": [], "requires": [], "config": []})
                    self._send(200, json.dumps({"skills": items}))
                    return
                if path == "/%s/archive/%s.tar.gz" % (outer.repo, outer.branch):
                    buf = io.BytesIO()
                    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                        for name, item in sorted(outer.skills.items()):
                            for rel, content in item["files"].items():
                                data = content.encode("utf-8")
                                info = tarfile.TarInfo("skills-main/%s/%s" % (name, rel))
                                info.size = len(data)
                                tar.addfile(info, io.BytesIO(data))
                    self._send(200, buf.getvalue(), "application/gzip")
                    return
                self._send(404, b"not found", "text/plain")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def add_skill(self, name, version, files):
        self.skills[name] = {"version": version, "files": files}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class SkillHubTest(unittest.TestCase):
    def setUp(self):
        self.http = FakeGitea()
        self.addCleanup(self.http.close)
        self.base = temp_base(self)
        self.settings = make_settings(
            self.base, skill_hub_type="gitea", skill_hub_base=self.http.base_url,
            skill_hub_repo=self.http.repo, skill_hub_branch=self.http.branch)
        self.session = requests.Session()
        self.session.trust_env = False
        self.reg = SkillRegistry(self.settings)
        self.hub = SkillHub(self.settings, self.reg, session=self.session)

    def test_remote_skills_and_install(self):
        remote = self.hub.remote_skills()
        self.assertEqual([r["name"] for r in remote], ["demo"])
        self.assertFalse(remote[0]["installed"])

        result = self.hub.install("demo")
        self.assertEqual(result["source"], "api")
        self.assertTrue(result["config_created"])
        self.assertIn("skill.py", result["files"])
        self.assertIn("config.example.json", result["files"])
        dest = os.path.join(self.settings.skill_dir, "demo")
        self.assertTrue(os.path.isfile(os.path.join(dest, "config.json")))
        meta = self.hub.read_meta("demo")
        self.assertEqual(meta["version"], "1.0.0")
        self.assertEqual(meta["source"], self.http.base_url + "/" + self.http.repo + "@main (gitea)")
        self.assertIn("skill.py", meta["files"])
        self.assertIn("config.example.json", meta["files"])
        self.assertNotIn("config.json", meta["files"])

        # 安装后热注册且可执行
        self.assertIn("demo", self.reg.disclosed_skills())
        out = json.loads(self.reg.execute("demo", {"text": "hi"}))
        self.assertEqual(out["result"], {"v": 1, "text": "hi"})
        self.assertTrue(self.hub.remote_skills()[0]["installed"])

    def test_install_skips_config_creation_if_exists(self):
        dest = os.path.join(self.settings.skill_dir, "demo")
        os.makedirs(dest)
        with open(os.path.join(dest, "config.json"), "w", encoding="utf-8") as f:
            f.write('{"token": "keep"}')
        result = self.hub.install("demo")
        self.assertFalse(result["config_created"])
        self.assertEqual(result["config_preserved"], ["config.json"])
        with open(os.path.join(dest, "config.json"), encoding="utf-8") as f:
            self.assertIn("keep", f.read())

    def test_check_update_and_update_preserves_config(self):
        self.hub.install("demo")
        plan = self.hub.check_update("demo")
        self.assertFalse(plan["needs_update"], plan["reason"])
        self.assertIn("最新", plan["reason"])

        dest = os.path.join(self.settings.skill_dir, "demo")
        cfg = os.path.join(dest, "config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write('{"token": "custom"}')
        # 只改本地配置不算改动
        self.assertFalse(self.hub.check_update("demo")["needs_update"])

        with open(os.path.join(dest, "skill.py"), "a", encoding="utf-8") as f:
            f.write("\n# local edit\n")
        plan = self.hub.check_update("demo")
        self.assertTrue(plan["needs_update"])
        self.assertEqual(plan["local_modified"], ["skill.py"])

        self.http.add_skill("demo", "2.0.0", {"skill.py": SKILL_V2,
                                              "config.example.json": '{"token": "new"}\n'})
        plan = self.hub.check_update("demo")
        self.assertTrue(plan["needs_update"])
        self.assertIn("版本 1.0.0 -> 2.0.0", plan["reason"])

        self.hub.update("demo")
        with open(os.path.join(dest, "skill.py"), encoding="utf-8") as f:
            self.assertIn("v2", f.read())
        with open(cfg, encoding="utf-8") as f:
            self.assertIn("custom", f.read())
        out = json.loads(self.reg.execute("demo", {"text": "x"}))
        self.assertEqual(out["result"]["v"], 2)
        self.assertFalse(self.hub.check_update("demo")["needs_update"])

    def test_file_sha_change_only_when_version_same(self):
        self.hub.install("demo")
        changed = dict(self.http.skills["demo"]["files"])
        changed["skill.py"] = SKILL_V2.replace("v2", "v1")
        self.http.add_skill("demo", "1.0.0", changed)
        plan = self.hub.check_update("demo")
        self.assertTrue(plan["needs_update"])
        self.assertIn("远程文件有变化", plan["reason"])
        self.assertIn("修改 1", plan["reason"])

    def test_tarball_fallback(self):
        self.http.add_skill("demo2", "1.0.0", {"skill.py": DEMO2})
        self.http.fail_api = True
        result = self.hub.install("demo2")
        self.assertEqual(result["source"], "tarball")
        self.assertIn("demo2", self.reg.disclosed_skills())
        out = json.loads(self.reg.execute("demo2", {}))
        self.assertEqual(out["result"], {"name": "demo2"})

    def test_safe_names_and_actions(self):
        with self.assertRaises(RuntimeError):
            self.hub.install("../evil")
        with self.assertRaises(RuntimeError):
            self.hub.remove("..")
        with self.assertRaises(RuntimeError):
            self.hub.remove("missing")
        err = json.loads(self.hub.skill_hub("install", ""))
        self.assertEqual(err["code"], "missing_argument")
        unknown = json.loads(self.hub.skill_hub("boom"))
        self.assertEqual(unknown["code"], "unknown_action")
        listing = json.loads(self.hub.skill_hub("list"))
        self.assertEqual(listing["result"]["count"], 1)

    def test_remove_uninstalls_and_unregisters(self):
        self.hub.install("demo")
        self.hub.remove("demo")
        self.assertNotIn("demo", self.reg.list_skills())
        self.assertFalse(os.path.isdir(os.path.join(self.settings.skill_dir, "demo")))

    def test_collect_and_write_files_public(self):
        files, source = self.hub.collect_files("demo")
        self.assertEqual(source, "api")
        rels = [rel for rel, _data in files]
        self.assertIn("skill.py", rels)

        # 先放一个本地 config.json，write_files 必须保留它
        dest = os.path.join(self.settings.skill_dir, "demo")
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, "config.json"), "w", encoding="utf-8") as f:
            f.write('{"token": "local"}')
        info = self.hub.write_files("demo", files)
        self.assertEqual(info["path"], dest)
        self.assertEqual(info["config_preserved"], ["config.json"])
        self.assertFalse(info["config_created"])
        with open(os.path.join(dest, "config.json"), encoding="utf-8") as f:
            self.assertIn("local", f.read())
        # write_files 不写版本记录（由 install 负责）
        self.assertFalse(os.path.isfile(self.hub.meta_path("demo")))
        with self.assertRaises(RuntimeError):
            self.hub.write_files("demo", [])
        with self.assertRaises(RuntimeError):
            self.hub.write_files("../evil", [("skill.py", b"x")])


    def test_safe_relpath_rejects_absolute_and_drive_paths(self):
        from sht.skills.hub import safe_relpath, safe_name
        self.assertEqual(safe_relpath("sub/a.py"), "sub/a.py")
        self.assertEqual(safe_relpath("sub//./a.py"), "sub/a.py")
        self.assertEqual(safe_relpath("sub\\a.py"), "sub/a.py")
        for bad in ("", "/etc/passwd", "\\etc\\passwd", "C:/windows/x",
                    "c:\\windows\\x", "a/../b", "..", "a\x00b"):
            self.assertIsNone(safe_relpath(bad), bad)
        self.assertFalse(safe_name(".."))
        self.assertFalse(safe_name("../x"))
        self.assertTrue(safe_name("demo-1"))

    def test_remote_unsafe_name_is_not_marked_installed(self):
        self.http.skills["../evil"] = {"version": "1", "files": {"skill.py": SKILL_V1}}
        remote = {s["name"]: s for s in self.hub.remote_skills()}
        self.assertFalse(remote["../evil"]["installed"])
        with self.assertRaises(RuntimeError):
            self.hub.install("../evil")

    def test_find_skill_public(self):
        index = [{"name": "a"}, {"name": "demo", "version": "1"}]
        self.assertEqual(self.hub.find_skill(index, "demo")["version"], "1")
        self.assertIsNone(self.hub.find_skill(index, "missing"))
        self.assertEqual(self.hub.find_skill(index, "demo"),
                         self.hub._find_skill(index, "demo"))


if __name__ == "__main__":
    unittest.main()
