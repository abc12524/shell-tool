"""系统类工具：实现迁入 sht.tools.system_tools，这里保留 shell-tool 的旧入口签名。"""
from sht.tools.system_tools import (  # noqa: F401
    get_system_info,
    _ps_encode_command,
    _kill_process_tree,
    run_cmd_reap,
    _decode_output,
    _truncate_keep_ends,
)
from sht.tools.system_tools import execute_system_command as _execute
from . import _runtime


def execute_system_command(command: str) -> str:
    return _execute(command, _runtime.settings(), _runtime.trimmer())
