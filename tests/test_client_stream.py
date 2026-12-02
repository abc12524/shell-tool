"""client/dp_client.py 的流式结算逻辑测试（离线）。

客户端是 Android 等端的参考实现，自带一份与 core/console.py 同源的
「先原文、块结算」逻辑；这里只钉住关键不变量，防止两边改漂：
- 块结束判定（空行 + 代码围栏闭合）
- 超屏切点不落在代码块内部
"""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)


def _load_client():
    path = os.path.join(_ROOT, "client", "dp_client.py")
    spec = importlib.util.spec_from_file_location("dp_client_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


client = _load_client()


class TestBlockDone(unittest.TestCase):
    def setUp(self):
        self.stream = client.Renderer()

    def test_paragraph_finished(self):
        self.assertTrue(self.stream._block_done("一段话\n\n"))

    def test_still_typing(self):
        self.assertFalse(self.stream._block_done("一段话\n"))

    def test_open_fence_not_done(self):
        self.assertFalse(self.stream._block_done("```python\nprint(1)\n\n"))

    def test_closed_fence_done(self):
        self.assertTrue(self.stream._block_done("```python\nprint(1)\n```\n\n"))


class TestSafeCommit(unittest.TestCase):
    def test_no_cut_when_fits(self):
        self.assertEqual(client._safe_commit_end("a\n\nb\n\n", 80, 10), 0)

    def test_cut_at_paragraph_boundary(self):
        tail = "第一段\n\n第二段\n\n" + "长文\n\n" * 20
        cut = client._safe_commit_end(tail, 10, 8)
        self.assertGreater(cut, 0)
        self.assertTrue(tail[:cut].endswith("\n\n"))

    def test_never_cut_inside_fence(self):
        tail = "```python\n" + "print(1)\n" * 40 + "```\n"
        cut = client._safe_commit_end(tail, 20, 6)
        head = tail[:cut]
        self.assertGreater(cut, 0)
        self.assertEqual(head.count("```") % 2, 1)   # 切点落在围栏内 → 由 _settle 补闭合


class TestFenceState(unittest.TestCase):
    def test_open_then_close(self):
        self.assertEqual(client._fence_state("```py\nx\n"), (True, "py"))
        self.assertEqual(client._fence_state("```py\nx\n```\n"), (False, ""))

    def test_starting_inside_fence(self):
        self.assertEqual(client._fence_state("x\n```\n", True, "py"), (False, ""))


if __name__ == "__main__":
    unittest.main()
