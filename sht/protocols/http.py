"""HTTP / SSE 公共层：端点拼接、会话令牌、请求头、流式 POST 重试、SSE 解析、错误提取。"""
import hashlib
import json
import time

import requests

# 瞬时错误状态码（限流 / 服务过载 / 网关抖动）：自动重试
TRANSIENT_STATUS = (429, 500, 502, 503, 504)


def build_url(base_url, path):
    """按 base_url 拼接端点路径；base_url 已含该路径时直接使用。

    path 形如 'responses' / 'chat/completions' / 'messages'。
    """
    base_url = (base_url or '').rstrip('/')
    if base_url.endswith('/' + path):
        return base_url
    return "%s/%s" % (base_url, path)


def session_token(session_id, namespace="shell-tool"):
    """会话 id 的对外令牌：本地 id 是日期时间，直接发送会暴露创建时刻。

    同一会话稳定、不同会话不可预测；32 位小写十六进制满足网关对
    session 头（>=8 字符，仅字母数字连字符下划线）的格式要求。
    """
    if not session_id:
        return ''
    raw = "%s:%s" % (namespace, session_id)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]


def merge_extra_headers(headers, extra_headers, *, token="", case_insensitive=False,
                        empty="delete"):
    """把自定义请求头合并进 headers（原地修改并返回）。

    - 空字符串值的策略由 empty 决定：
      * "delete"（默认）：删除同名头（含服务商默认带出的会话头）；
      * "keep"：保留为空值头（覆盖同名头的值为空串），兼容把空串当显式置空的宿主；
    - 值里的 `{session}` 替换成当前会话令牌；
    - case_insensitive=True 时按大小写不敏感替换已有同名头（Anthropic 网关场景），
      否则按键名精确覆盖（shell-tool / xiaofy 既有行为）。
    """
    if empty not in ("delete", "keep"):
        raise ValueError("empty 只能是 'delete' 或 'keep'（收到 %r）" % (empty,))
    for name, value in (extra_headers or {}).items():
        if value == '' and empty == "delete":
            if case_insensitive:
                for existing in [k for k in headers if k.lower() == name.lower()]:
                    headers.pop(existing, None)
            else:
                headers.pop(name, None)
            continue
        if case_insensitive:
            for existing in [k for k in headers if k.lower() == name.lower()]:
                headers.pop(existing, None)
        headers[name] = value if token is None else value.replace('{session}', token)
    return headers


def build_bearer_headers(api_key, *, session_id=None, namespace="shell-tool",
                         session_header="", user_agent="", extra_headers=None):
    """构造 Bearer 鉴权请求头（Responses / Chat Completions 使用）。

    顺序：鉴权 + Content-Type → UA → 会话哈希令牌头 → 自定义头（优先级最高）。
    """
    if not api_key:
        raise ValueError("DEEPSEEK_API_KEY 未设置")
    headers = {
        "Authorization": "Bearer %s" % api_key,
        "Content-Type": "application/json",
    }
    if user_agent:
        headers['User-Agent'] = user_agent
    token = session_token(session_id, namespace)
    if session_header and token:
        headers[session_header] = token
    return merge_extra_headers(headers, extra_headers, token=token)


def extract_api_message(body, fallback):
    """从错误响应体提取可读信息：优先 JSON 的 error.message，退回原文截断 / 异常串。

    DeepSeek 过载时返回 {"error":{"message":"Service is too busy. ..."}}，
    直接透传原文比让用户面对整段 JSON 更容易看懂。
    """
    try:
        err = json.loads(body).get('error')
        if isinstance(err, dict) and err.get('message'):
            return err['message']
    except (ValueError, AttributeError):
        pass
    return (body or '').strip()[:300] or fallback


def post_stream(url, headers, payload, *, max_attempts=4, notify=None,
                timeout=(15, 600), transient=TRANSIENT_STATUS):
    """发起流式 POST 并返回响应对象。

    - 网关不支持 stream_options 时去掉该字段重试一次；
    - 429/5xx 等瞬时错误（限流、服务过载）按指数退避自动重试，
      每次重试经 notify(message, code) 通知宿主；重试耗尽后抛出可读 RuntimeError。
    """
    attempts = max(1, int(max_attempts))
    attempt = 0
    while attempt < attempts:
        attempt += 1
        try:
            resp = requests.post(url, headers=headers, json=payload, stream=True,
                                 timeout=timeout)
            resp.raise_for_status()
            return resp
        except requests.exceptions.HTTPError as e:
            body = ''
            if e.response is not None:
                try:
                    body = e.response.text or ''
                except Exception:
                    body = ''
            status = e.response.status_code if e.response is not None else '?'
            if 'stream_options' in body.lower() and 'stream_options' in payload:
                payload.pop('stream_options', None)
                # 降级重试不消耗瞬时错误重试预算（即使 max_attempts=1 也要试一次）
                attempt -= 1
                continue
            if status in transient and attempt < attempts:
                delay = 2 ** attempt
                if notify is not None:
                    notify(
                        "API %s（服务繁忙/限流），%ds 后自动重试（第 %d/%d 次）"
                        % (status, delay, attempt, attempts - 1),
                        "api_retry",
                    )
                time.sleep(delay)
                continue
            raise RuntimeError("API %s: %s" % (status, extract_api_message(body, str(e))))
        except requests.exceptions.Timeout:
            raise RuntimeError("API 请求超时，请稍后重试")
        except requests.exceptions.ConnectionError:
            raise RuntimeError("API 连接失败，请检查网络")
        except requests.exceptions.RequestException as e:
            raise RuntimeError("API 请求异常: %s" % (str(e)))
    raise RuntimeError("API 请求失败")


def iter_sse_data(resp):
    """逐行解析 SSE 的 data: 行为 JSON 对象（Responses / Chat Completions 用）。

    容忍无空行分隔的流与坏 JSON 行；遇 [DONE] 结束。
    """
    for line in resp.iter_lines(decode_unicode=False):
        if not line:
            continue
        text = line.decode("utf-8", errors="replace")
        if not text.startswith("data:"):
            continue
        data_str = text[5:].strip()
        if data_str == "[DONE]":
            break
        try:
            yield json.loads(data_str)
        except json.JSONDecodeError:
            continue


def iter_sse_events(resp):
    """按 SSE 事件块解析，产出 (event_name, data_str)（Anthropic Messages 用）。

    宽容处理注释行（:）、event: 名称与跨行 data；空行分派一个事件。
    """
    name = None
    data_lines = []
    for raw in resp.iter_lines(decode_unicode=False):
        if raw is None:
            continue
        line = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else str(raw)
        if line == '':
            if data_lines:
                yield name, '\n'.join(data_lines)
            name = None
            data_lines = []
            continue
        if line.startswith(':'):
            continue
        if line.startswith('event:'):
            name = line[6:].strip()
        elif line.startswith('data:'):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        yield name, '\n'.join(data_lines)
