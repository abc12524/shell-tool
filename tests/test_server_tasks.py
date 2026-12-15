"""HTTP 任务队列 / SSE 断线续传 / 鉴权 / 插话的离线测试。"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

_TMP_HOME = tempfile.mkdtemp(prefix="sht-srv-home-")
_SCRIPT_DIR = tempfile.mkdtemp(prefix="sht-srv-script-")
os.environ["SHELL_TOOL_HOME"] = _TMP_HOME

from server import api  # noqa: E402


def _write_script(name, body):
    path = os.path.join(_SCRIPT_DIR, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    return path


FAST_SCRIPT = _write_script("fast_child.py", """
import json, sys
for evt in [
    {"t": "session", "action": "new", "id": "sess-real-1"},
    {"t": "content", "content": "hello "},
    {"t": "content", "content": "world"},
    {"t": "reasoning", "content": "think"},
]:
    print(json.dumps(evt, ensure_ascii=False), flush=True)
sys.exit(0)
""")

SLOW_SCRIPT = _write_script("slow_child.py", """
import json, sys, time
print(json.dumps({"t": "content", "content": "working"}), flush=True)
time.sleep(30)
""")

INTERJECT_SCRIPT = _write_script("interject_child.py", """
import json, sys, time
print(json.dumps({"t": "content", "content": "started"}), flush=True)
line = sys.stdin.readline()
if line:
    try:
        msg = json.loads(line)
        print(json.dumps({"t": "inject_ack", "id": msg.get("id"),
                          "turn_id": msg.get("turn_id")}), flush=True)
        print(json.dumps({"t": "content", "content": " got " + str(msg.get("text"))}),
              flush=True)
    except Exception as exc:
        print(json.dumps({"t": "log", "text": str(exc)}), flush=True)
time.sleep(0.1)
sys.exit(0)
""")

FAIL_SCRIPT = _write_script("fail_child.py", """
import sys
sys.stderr.write("boom from child\\n")
sys.exit(3)
""")


def tearDownModule():
    shutil.rmtree(_TMP_HOME, ignore_errors=True)
    shutil.rmtree(_SCRIPT_DIR, ignore_errors=True)


def _parse_sse(text):
    """解析 SSE 文本为 [(event_id|None, dict), ...]。"""
    events = []
    for block in text.split("\n\n"):
        block = block.strip("\n")
        if not block or block.lstrip().startswith(":"):
            continue
        eid = None
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("id:"):
                eid = int(line[3:].strip())
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((eid, json.loads("\n".join(data_lines))))
    return events


def _wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


class TestServerTasks(unittest.TestCase):
    def setUp(self):
        self.manager = api.TaskManager(
            max_workers=2, max_queue=4, event_buffer=50,
            ttl_seconds=60, max_retained=20)
        self.client = api.app.test_client()
        self.patches = [
            mock.patch.object(api, "TASK_MANAGER", self.manager),
            mock.patch.object(api, "DEEPSEEK_PATH", FAST_SCRIPT),
            mock.patch.object(api, "_access_key", return_value=""),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.manager.shutdown()

    def test_stream_emits_ids_and_resume_by_last_event_id(self):
        resp = self.client.post("/chat/stream", json={"question": "hi"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/event-stream")
        task_id = resp.headers.get("X-Task-Id")
        self.assertTrue(task_id)

        events = _parse_sse(resp.get_data(as_text=True))
        self.assertGreaterEqual(len(events), 5)
        ids = [eid for eid, _ in events]
        self.assertEqual(ids, list(range(1, len(events) + 1)))
        types = [evt.get("type") for _, evt in events]
        self.assertEqual(types[0], "start")
        self.assertIn("content", types)
        self.assertEqual(types[-1], "done")
        self.assertEqual(events[0][1].get("task_id"), task_id)
        self.assertTrue(all(evt.get("task_id") == task_id for _, evt in events))

        # 查询任务状态
        status = self.client.get("/tasks/%s" % task_id).get_json()
        self.assertEqual(status["status"], "done")
        self.assertEqual(status["session"], "sess-real-1")
        self.assertEqual(status["last_event_id"], ids[-1])
        self.assertEqual(self.client.get("/tasks/no-such-task").status_code, 404)
        listed = self.client.get("/tasks").get_json()
        self.assertEqual(listed["status"], "ok")
        self.assertTrue(any(t["task_id"] == task_id for t in listed["tasks"]))

        # 头部 Last-Event-ID 续传：只重放 id > 2 的事件
        resp2 = self.client.get(
            "/chat/stream?task_id=%s" % task_id,
            headers={"Last-Event-ID": "2"})
        self.assertEqual(resp2.status_code, 200)
        ev2 = _parse_sse(resp2.get_data(as_text=True))
        self.assertEqual([eid for eid, _ in ev2],
                         [i for i in ids if i > 2])
        self.assertNotIn("start", [evt.get("type") for _, evt in ev2])

        # 头优先于查询参数
        resp3 = self.client.get(
            "/chat/stream?task_id=%s&last_event_id=5" % task_id,
            headers={"Last-Event-ID": "2"})
        ev3 = _parse_sse(resp3.get_data(as_text=True))
        self.assertEqual([eid for eid, _ in ev3],
                         [i for i in ids if i > 2])

        # GET 查询参数续传
        resp4 = self.client.get(
            "/chat/stream?task_id=%s&last_event_id=4" % task_id)
        ev4 = _parse_sse(resp4.get_data(as_text=True))
        self.assertEqual([eid for eid, _ in ev4],
                         [i for i in ids if i > 4])

        # POST 方式带 task_id 续传（请求体 last_event_id 生效）
        resp5 = self.client.post(
            "/chat/stream?last_event_id=3",
            json={"task_id": task_id})
        ev5 = _parse_sse(resp5.get_data(as_text=True))
        self.assertEqual([eid for eid, _ in ev5],
                         [i for i in ids if i > 3])

        # 未知 task_id
        self.assertEqual(
            self.client.get("/chat/stream?task_id=nope").status_code, 404)

    def test_sync_chat_uses_task_layer(self):
        resp = self.client.post("/chat", json={"question": "hi"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["result"]["reply"], "hello worldthink")
        self.assertIsNone(data["result"]["error"])
        self.assertTrue(data["result"].get("task_id"))

    def test_error_task_status_and_sse(self):
        with mock.patch.object(api, "DEEPSEEK_PATH", FAIL_SCRIPT):
            resp = self.client.post("/chat/stream", json={"question": "hi"})
            events = _parse_sse(resp.get_data(as_text=True))
            self.assertEqual(events[-1][1]["type"], "error")
            self.assertEqual(events[-1][1]["code"], "process_error")
            self.assertIn("boom from child", events[-1][1]["error"])
            status = self.client.get(
                "/tasks/%s" % resp.headers.get("X-Task-Id")).get_json()
            self.assertEqual(status["status"], "error")
            self.assertIn("boom from child", status["error"])

    def test_ring_buffer_bounded_and_gap_warning(self):
        task = api.Task("t-ring", max_events=5)
        for i in range(10):
            task.emit("content", content=str(i))
        task.finish("done", "done", {})
        info = task.info()
        self.assertEqual(info["event_count"], 5)
        self.assertEqual(info["first_event_id"], 8)
        self.assertEqual(info["last_event_id"], 12)
        chunks = list(api._task_sse_generator(task, last_event_id=1))
        self.assertTrue(chunks)
        warn = json.loads(chunks[0].split("data: ", 1)[1])
        self.assertEqual(warn["code"], "events_missed")
        replay_ids = [int(c.split("id: ", 1)[1].split("\n", 1)[0])
                      for c in chunks[1:]]
        self.assertEqual(replay_ids, [8, 9, 10, 11, 12])

    def test_cancel_running_task(self):
        with mock.patch.object(api, "DEEPSEEK_PATH", SLOW_SCRIPT):
            task = self.manager.submit({"question": "cancel me"}, [], question="cancel me")
            self.assertTrue(_wait_until(
                lambda: task.info()["status"] == "running", timeout=5))
            self.assertTrue(_wait_until(
                lambda: task.info()["event_count"] >= 2, timeout=5))
            resp = self.client.post("/tasks/%s/cancel" % task.id)
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertEqual(data["status"], "cancelled")
            self.assertTrue(data["cancelled"])
            self.assertIn("cancelled",
                          [evt.get("code") for _, evt in
                           _parse_sse("".join(api._task_sse_generator(task, 0)))])

    def test_queue_limit_and_concurrency_bound(self):
        small = api.TaskManager(
            max_workers=1, max_queue=1, event_buffer=20,
            ttl_seconds=30, max_retained=10)
        try:
            with mock.patch.object(api, "DEEPSEEK_PATH", SLOW_SCRIPT):
                t1 = small.submit({}, [], question="1")
                self.assertTrue(_wait_until(
                    lambda: t1.info()["status"] == "running", timeout=5))
                small.submit({}, [], question="2")
                with self.assertRaises(api.TaskQueueFull):
                    small.submit({}, [], question="3")
                small.cancel(t1.id)
        finally:
            small.shutdown()

    def test_interject_still_works_with_task_id(self):
        with mock.patch.object(api, "DEEPSEEK_PATH", INTERJECT_SCRIPT):
            task = self.manager.submit({"question": "hi"}, [], question="hi")
            self.assertTrue(_wait_until(
                lambda: task.info()["event_count"] >= 2, timeout=5))
            self.assertTrue(_wait_until(
                lambda: api._pick_turn(task_id=task.id) is not None, timeout=5))
            resp = self.client.post("/interject", json={
                "text": "steer", "task_id": task.id, "wait": 2})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["status"], "injected")
            self.assertTrue(_wait_until(
                lambda: task.info()["status"] == "done", timeout=5))
            events = _parse_sse("".join(api._task_sse_generator(task, 0)))
            texts = "".join(evt.get("content", "") for _, evt in events
                            if evt.get("type") == "content")
            self.assertIn("got steer", texts)

    def test_access_key_protects_all_non_health_routes(self):
        with mock.patch.object(api, "_access_key", return_value="secret123"):
            self.assertEqual(self.client.get("/health").status_code, 200)
            for path in ("/interject/status", "/tasks/x", "/tasks"):
                with self.subTest(path=path):
                    self.assertEqual(self.client.get(path).status_code, 401)
            resp = self.client.post("/chat/stream", json={"question": "hi"})
            self.assertEqual(resp.status_code, 401)
            resp = self.client.get(
                "/interject/status",
                headers={"Authorization": "Bearer secret123"})
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.get_json()["access_required"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
