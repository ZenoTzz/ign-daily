#!/usr/bin/env python3
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chinese_punctuation import disallowed_double_quotes, normalize_chinese_quotes, normalize_translation_quotes


class ChinesePunctuationTests(unittest.TestCase):
    def test_normalizes_curly_and_straight_quotes(self) -> None:
        self.assertEqual(
            normalize_chinese_quotes('他说：「这就是『原话』。」另一人说："没错。"'),
            "他说：“这就是‘原话’。”另一人说：“没错。”",
        )

    def test_leaves_plain_text_and_existing_curly_quotes_unchanged(self) -> None:
        for text in ("工作室表示会继续开发。", "他说：“我们会继续开发。”", "他说了『原话』。"):
            result = normalize_chinese_quotes(text)
            self.assertEqual(result, text.replace("『", "“").replace("』", "”"))
            self.assertEqual(normalize_chinese_quotes(result), result)

    def test_normalizes_only_chinese_translation_fields(self) -> None:
        data = {
            "en_title": '"Quoted English title"',
            "cn_title": '\u201c中文标题\u201d',
            "paragraphs": [{"en": '"English"', "cn": '"中文"'}],
        }
        normalize_translation_quotes(data)
        self.assertEqual(data["en_title"], '"Quoted English title"')
        self.assertEqual(data["cn_title"], "“中文标题”")
        self.assertEqual(data["paragraphs"][0]["en"], '"English"')
        self.assertEqual(data["paragraphs"][0]["cn"], "“中文”")

    def test_reports_all_disallowed_double_quote_forms(self) -> None:
        self.assertEqual(
            disallowed_double_quotes('"“”「」＂'),
            ['"', "＂"],
        )


if __name__ == "__main__":
    unittest.main()
