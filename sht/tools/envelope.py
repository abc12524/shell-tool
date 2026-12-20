"""统一的工具结果信封：对齐 OpenViking / DSH 规范输出。

成功 {"status": "ok", "result": {...}}；失败 {"status": "error", "error": "...", "code": "..."}。
"""
import json


def ok(result=None):
    """构造成功信封。result 应为 dict（可空）。"""
    if result is None:
        result = {}
    return json.dumps({"status": "ok", "result": result}, ensure_ascii=False)


def error(message, code=None, **extra):
    """构造失败信封。code 为可选的稳定错误类别；extra 为附加字段。"""
    payload = {"status": "error", "error": str(message)}
    if code is not None:
        payload["code"] = code
    for key, value in extra.items():
        if value is not None and key not in ("status", "error", "code"):
            payload[key] = value
    return json.dumps(payload, ensure_ascii=False)


def is_error(value):
    """判断一个已解析的响应 dict 是否为失败信封。"""
    return isinstance(value, dict) and value.get("status") == "error"


def passthrough(result):
    """透传 OpenViking 后端返回的规范信封；非 dict 降级为错误信封。"""
    if isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False)
    return error("OpenViking 返回了非预期的数据格式", code="bad_response")
