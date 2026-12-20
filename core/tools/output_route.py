"""命令输出分流：算法在 sht.tools.output_route，这里保留按 config 取配置的旧接口。"""
from sht.tools.output_route import fidelity_class  # noqa: F401
from sht.tools.output_route import route_mode as _route_mode
from . import _runtime


def route_mode(command, output):
    return _route_mode(command, output, _runtime.settings())
