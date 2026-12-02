"""流式分块渲染的纯函数测试（离线，不需要终端/网络）。

覆盖：
- 显示宽度与行数估算（CJK 按 2 列）
- 块结束判定（空行 + 代码围栏闭合）
- 超屏时的安全切点（不切在代码块内部、切完剩余部分仍装得下）
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import console as _console  # noqa: E402
from core.console import (  # noqa: E402
    LiveMarkdown,
    _est_lines,
    _fence_state,
    _safe_commit_end,
    _vis_width,
)


class TestWidth(unittest.TestCase):
    def test_ascii(self):
        self.assertEqual(_vis_width("abc"), 3)

    def test_cjk_is_double(self):
        self.assertEqual(_vis_width("中文"), 4)

    def test_mixed(self):
        self.assertEqual(_vis_width("a中"), 3)


class TestEstimate(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(_est_lines("", 20), 0)

    def test_ascii_wrap(self):
        self.assertEqual(_est_lines("a" * 100, 10), 10)

    def test_cjk_wrap(self):
        self.assertEqual(_est_lines("中" * 10, 10), 2)

    def test_blank_lines_counted(self):
        self.assertEqual(_est_lines("a\n\n\nb", 20), 4)


class TestBlockDone(unittest.TestCase):
    def setUp(self):
        self.stream = LiveMarkdown()

    def test_paragraph_finished(self):
        self.assertTrue(self.stream._block_done("一段话\n\n"))

    def test_still_typing(self):
        self.assertFalse(self.stream._block_done("一段话\n"))

    def test_trailing_spaces_on_blank_line(self):
        self.assertTrue(self.stream._block_done("一段话\n   \n"))

    def test_fence_still_open(self):
        self.assertFalse(self.stream._block_done("```python\nprint(1)\n\n"))

    def test_fence_closed(self):
        self.assertTrue(self.stream._block_done("```python\nprint(1)\n```\n\n"))

    def test_whitespace_only(self):
        self.assertFalse(self.stream._block_done("\n\n"))


class TestSafeCommit(unittest.TestCase):
    def test_no_cut_when_fits(self):
        self.assertEqual(_safe_commit_end("短\n\n文本\n", 20, 10), 0)

    def test_cut_at_paragraph_boundary(self):
        text = "".join("段%02d 内容内容内容内容\n\n" % i for i in range(10))
        cut = _safe_commit_end(text, 20, 6)
        self.assertGreater(cut, 0)
        self.assertEqual(text[cut - 2:cut], "\n\n")
        self.assertLessEqual(_est_lines(text[cut:], 20), 6)

    def test_never_cut_inside_fence(self):
        text = "前言\n\n```\n" + "code line\n" * 20 + "```\n\n后记\n\n"
        cut = _safe_commit_end(text, 20, 6)
        self.assertGreater(cut, 0)
        self.assertEqual(text[:cut].count("```") % 2, 0, "切点落在了未闭合的代码块里")

    def test_hard_cut_when_single_huge_block(self):
        text = "".join("第%03d行 一段没有空行的超长内容\n" % i for i in range(60))
        cut = _safe_commit_end(text, 20, 8)
        self.assertGreater(cut, 0)
        self.assertLessEqual(_est_lines(text[cut:], 20), 8)
        self.assertEqual(text[cut - 1], "\n", "硬切必须落在行边界")


class TestFenceState(unittest.TestCase):
    def test_closed(self):
        self.assertEqual(_fence_state("```py\na\n```\n"), (False, ""))

    def test_open(self):
        self.assertEqual(_fence_state("```py\na\n"), (True, "py"))

    def test_open_without_language(self):
        self.assertEqual(_fence_state("```\na\n"), (True, ""))

    def test_first_fence_closes_when_starting_inside(self):
        # 结算点落在代码块内部时，这条 ``` 是「闭合」而不是「开启」
        self.assertEqual(_fence_state("```\n后续段落\n", True, "py"), (False, ""))

    def test_continues_inside(self):
        self.assertEqual(_fence_state("line3\nline4\n", True, "py"), (True, "py"))


class TestFenceSplitRender(unittest.TestCase):
    """超长代码块被硬切成两半时，两半都要能按代码行渲染，而不是并成一段。"""

    def setUp(self):
        self.stream = LiveMarkdown()
        self.printed = []
        self._orig_print = _console.console.print

        class _StubLive:
            def update(self, *a, **k):
                pass

            def refresh(self, *a, **k):
                pass

        self.stream._live = _StubLive()
        _console.console.print = lambda *a, **k: self.printed.append(a[0] if a else None)

    def tearDown(self):
        _console.console.print = self._orig_print

    def test_head_gets_closing_fence(self):
        head = "```python\nline1 = 1\nline2 = 2\n"
        self.stream._settle(head)
        self.assertEqual(self.stream._open_fence, "python")
        self.assertIn("```", self.printed[-1].markup)

    def test_tail_gets_opening_fence(self):
        self.stream._open_fence = "python"
        rendered = self.stream._render("line3 = 3\nline4 = 4")
        self.assertTrue(rendered.markup.startswith("```python\n"))
        self.assertIn("line3 = 3\nline4 = 4", rendered.markup)

    def test_block_done_after_closing_fence(self):
        # 起点在代码块内部时，出现一条 ``` 之后即视为围栏已闭合
        self.stream._open_fence = "python"
        self.assertTrue(self.stream._block_done("line3\n```\n\n"))
        self.assertFalse(self.stream._block_done("line3\n"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
