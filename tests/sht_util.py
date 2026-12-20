import os
import shutil
import tempfile

from sht import Settings


def temp_base(case):
    path = tempfile.mkdtemp(prefix="sht_test_")
    case.addCleanup(lambda: shutil.rmtree(path, ignore_errors=True))
    return path


def make_settings(base, **overrides):
    data_dir = os.path.join(base, "data")
    skill_dir = os.path.join(base, "skill")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(skill_dir, exist_ok=True)
    overrides.setdefault("output_trim_enabled", False)
    return Settings(data_dir=data_dir, skill_dir=skill_dir, **overrides)


def write_skill(skill_dir, folder, name, description, body, status=None, usage=None, files=None):
    root = os.path.join(skill_dir, folder)
    os.makedirs(root, exist_ok=True)
    header = ["# skill: %s" % name, "# description: %s" % description]
    if status is not None:
        header.append("# status: %s" % status)
    if usage is not None:
        header.append("# usage:")
        for line in usage.splitlines():
            header.append("#   " + line)
    with open(os.path.join(root, "skill.py"), "w", encoding="utf-8") as f:
        f.write("\n".join(header) + "\n" + body)
    for rel, content in (files or {}).items():
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(content)
    return root
