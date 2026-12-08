"""普通数据表的列宽契约：按内容排、剩余宽度交给末尾空列、长文本列允许换行。

这几条是「表格被平均分撑散」的唯一防线：一旦 table() 回到 width:100% 平均分
或末尾少了那个空列，几百页的短列又会各自空出两三百像素。测试不比对整段 HTML，
只钉住三件影响排版的标记和一条对应的 CSS 规则。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for candidate in (ROOT, Path(__file__).resolve().parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import app  # noqa: E402


class TableLayoutTest(unittest.TestCase):
    def test_rows_carry_pad_column(self):
        html = app.table(("物料", "数量"), [("A", "1")], (1,))
        self.assertIn('<table class="data">', html)
        self.assertIn('<th class="pad"></th>', html)
        self.assertIn('<td class="pad"></td>', html)
        self.assertIn('<td class="num">1</td>', html)

    def test_prose_header_gets_wrap_class(self):
        html = app.table(("物料", "说明", "负责人"), [("A", "很长的一段话", "张三")])
        self.assertIn('<td class="wrap">很长的一段话</td>', html)
        self.assertNotIn('<td class="wrap">张三</td>', html)

    def test_short_headers_stay_single_line(self):
        # 备注、标题、待办这类多是短句，强制换行只会把行高撑成三四行
        html = app.table(("物料", "备注", "标题", "待办"), [("A", "b", "c", "d")])
        self.assertNotIn('class="wrap"', html)

    def test_wrap_can_be_overridden(self):
        html = app.table(("物料", "负责人"), [("A", "张三")], wrap=(1,))
        self.assertIn('<td class="wrap">张三</td>', html)

    def test_styles_keep_content_width_columns(self):
        # 样式在 CSS 常量里：列宽 1% 按内容、pad 列吃剩余、wrap 列换行
        for needle in ("table.data th,table.data td{width:1%",
                       "table.data th.pad,table.data td.pad{width:auto",
                       "table.data th.wrap,table.data td.wrap{width:auto;white-space:normal"):
            self.assertIn(needle, app.CSS)


if __name__ == "__main__":
    unittest.main()
