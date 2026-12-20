"""三协议伪上游：本地 HTTP 服务器按队列返回脚本化响应（SSE / JSON / 错误），并记录请求。"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def allow_local_bypass_proxy():
    """requests 信任环境代理（本机常设 HTTP_PROXY），测试前把回环地址加入 NO_PROXY。"""
    for key in ("NO_PROXY", "no_proxy"):
        parts = [p for p in (os.environ.get(key) or "").split(",") if p]
        for host in ("127.0.0.1", "localhost"):
            if host not in parts:
                parts.append(host)
        os.environ[key] = ",".join(parts)


def sse(chunks):
    """把事件块拼为 SSE 字节：dict/list 自动包成 `data: <json>\\n\\n`，str 原样输出。"""
    out = []
    for chunk in chunks:
        if isinstance(chunk, (dict, list)):
            out.append("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n")
        else:
            out.append(chunk)
    return "".join(out).encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        record = {
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "raw": raw,
        }
        try:
            record["json"] = json.loads(raw.decode("utf-8"))
        except Exception:
            record["json"] = None
        owner = self.server.owner
        with owner.lock:
            owner.requests.append(record)
            item = owner.queue.pop(0) if owner.queue else None
        if item is None:
            body = b'{"error": {"message": "no scripted response"}}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(item["status"])
        self.send_header("Content-Type", item["content_type"])
        self.send_header("Content-Length", str(len(item["body"])))
        for k, v in (item.get("headers") or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(item["body"])


class FakeUpstream:
    """脚本化上游：start() 后 base_url 指向本地端口，enqueue() 逐个消费响应。"""

    def __init__(self):
        self.requests = []
        self.queue = []
        self.lock = threading.Lock()
        self._server = None
        self._thread = None

    def start(self):
        allow_local_bypass_proxy()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.owner = self
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    @property
    def base_url(self):
        host, port = self._server.server_address[:2]
        return "http://%s:%d" % (host, port)

    def enqueue(self, body=b"", status=200, content_type="application/json", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        elif isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.queue.append({"status": status, "body": body,
                           "content_type": content_type, "headers": headers or {}})
        return self

    def enqueue_sse(self, chunks, status=200, headers=None):
        return self.enqueue(sse(chunks), status=status,
                            content_type="text/event-stream", headers=headers)
