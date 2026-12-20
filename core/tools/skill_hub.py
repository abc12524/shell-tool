"""skill_hub 入口：实现迁入 sht.skills.hub，保留 shell-tool 的模块级函数 API。

两者的差别只在配置来源：旧实现每次调用读 config 模块全局量，这里通过 _hub()
按当前 config 构造 Settings 传入，保证运行期 patch config 仍能生效。
旧的 _list_via_api / _collect_via_api / _collect_via_tarball 钩子名保留为可 mock 的
模块级函数（tests 会 patch skill_hub._list_via_api）。
"""
from sht.skills.hub import (  # noqa: F401
    DEFAULT_REPO, DEFAULT_BRANCH, TIMEOUT, META_FILE,
    _NAME_RE, _safe_name, _safe_relpath, _blob_sha, _is_local_conf,
)
from sht.skills.hub import SkillHub
from .. import config
from . import _runtime

SKILL_DIR = config.SKILL_DIR


class _HostHub(SkillHub):
    def fetch_index(self):
        return fetch_index()

    def _list_via_api(self, path):
        return _list_via_api(path)

    def _collect_via_api(self, path):
        return _collect_via_api(path)

    def _collect_via_tarball(self, path):
        return _collect_via_tarball(path)


def _hub():
    return _HostHub(_runtime.settings(), _runtime.skills())


def _base_hub():
    return SkillHub(_runtime.settings(), _runtime.skills())


# ---------- 远程仓库配置（实时读 config） ----------

def _repo():
    return _hub()._repo()


def _branch():
    return _hub()._branch()


def _base():
    return _hub()._base()


def _type():
    return _hub()._type()


def source_label():
    return _hub().source_label()


def _index_url():
    return _hub()._index_url()


def _tarball_url():
    return _hub()._tarball_url()


def _headers():
    return _hub()._headers()


# ---------- 远程索引 / 下载（模块级钩子，可被测试 patch） ----------

def fetch_index():
    return _base_hub().fetch_index()


def _local_installed(name):
    return _hub()._local_installed(name)


def remote_skills():
    return _hub().remote_skills()


def search_skills(skills, keyword):
    return _hub().search_skills(skills, keyword)


def _find_skill(index, name):
    return _hub()._find_skill(index, name)


def _contents_api(path):
    return _hub()._contents_api(path)


def _collect_via_api(path):
    return _base_hub()._collect_via_api(path)


def _list_via_api(path):
    return _base_hub()._list_via_api(path)


def _collect_via_tarball(path):
    return _base_hub()._collect_via_tarball(path)


# ---------- 本地版本记录 ----------

def meta_path(name):
    return _hub().meta_path(name)


def read_meta(name):
    return _hub().read_meta(name)


def _write_meta(dest_dir, name, entry, hashes):
    return _hub()._write_meta(dest_dir, name, entry, hashes)


def _local_changed(name, files):
    return _hub()._local_changed(name, files)


# ---------- 安装 / 更新 / 卸载 ----------

def install(name, index=None):
    return _hub().install(name, index=index)


def _not_installed_hint(name, fn):
    """旧实现的错误文案带「可用 ai -I <名称> 安装」提示，内核不写死宿主命令，在适配层保留。"""
    clean = (name or "").strip()
    try:
        return fn(clean)
    except RuntimeError as e:
        if str(e) == "未安装 skill '%s'" % clean:
            raise RuntimeError("未安装 skill '%s'（可用 ai -I %s 安装）" % (clean, clean))
        raise


def update(name, index=None):
    return _not_installed_hint(name, lambda n: _hub().update(n, index=index))


def check_update(name, index=None):
    return _not_installed_hint(name, lambda n: _hub().check_update(n, index=index))


def remove(name):
    return _hub().remove(name)


def skill_hub(action: str = "list", name: str = ""):
    return _hub().skill_hub(action, name)
