"""Unit tests for Layer 1-4 zero-bloat dictionary & style learning modules."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from dict_candidates_store import append_dict_candidates
from mine_gdocs_polish import mine_files, parse_gdoc_articles
from style_postprocess import apply_deterministic_style, postprocess_translation_payload


class StylePostprocessTests(unittest.TestCase):
    def test_deterministic_fixes_and_url_protection(self) -> None:
        text = "据外媒报导，Xbox 与《真人快打II》新作登陆 https://www.xbox.com/en-US/games，还有《《双重书名号》》。"
        out = apply_deterministic_style(text)
        self.assertIn("据外媒报道", out)
        self.assertIn("XBOX", out)
        self.assertIn("https://www.xbox.com/en-US/games", out)
        self.assertIn("《真人快打2》", out)
        self.assertIn("《双重书名号》", out)
        self.assertNotIn("《《", out)

    def test_postprocess_translation_payload(self) -> None:
        payload = {
            "cn_title": "Xbox 报导《真人快打II》新情报",
            "summary": "外媒报导 Xbox 平台最新进展。",
            "paragraphs": [
                {"en": "Xbox announced Mortal Kombat II.", "cn": "据报导，Xbox 公布了《真人快打II》。"}
            ],
        }
        out = postprocess_translation_payload(payload)
        self.assertEqual(out["cn_title"], "XBOX 报道《真人快打2》新情报")
        self.assertEqual(out["summary"], "外媒报道 XBOX 平台最新进展。")
        self.assertEqual(out["paragraphs"][0]["cn"], "据报道，XBOX 公布了《真人快打2》。")


class DictCandidatesStoreTests(unittest.TestCase):
    def test_dedup_against_dict_and_pending(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            (data_dir / "dict.json").write_text(
                json.dumps({"_meta": {}, "games": {"Mortal Kombat II": "真人快打2"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            res1 = append_dict_candidates(
                [
                    {"en": "Mortal Kombat II", "cn": "真人快打2", "category": "games"},
                    {"en": "Expedition 33", "cn": "《光与影：33号远征队》", "category": "games", "note": "test"},
                    {"en": "Expedition 33", "cn": "光与影：33号远征队", "category": "games"},
                ],
                candidates_path=data_dir / "dict_candidates.json",
                dictionary_path=data_dir / "dict.json",
            )
            self.assertEqual(res1["added"], 1)
            store = json.loads((data_dir / "dict_candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(len(store["candidates"]), 1)
            self.assertEqual(store["candidates"][0]["cn"], "光与影：33号远征队")

            # Second run should deduplicate against existing pending
            res2 = append_dict_candidates(
                [{"en": "expedition 33", "cn": "光与影：33号远征队", "category": "games"}],
                candidates_path=data_dir / "dict_candidates.json",
                dictionary_path=data_dir / "dict.json",
            )
            self.assertEqual(res2["added"], 0)


class MineGdocsPolishTests(unittest.TestCase):
    def test_parse_and_mine_dry_run_and_write(self) -> None:
        sample_doc = (
            "26/12/08 《生化奇兵》新作确认开发中\n"
            "终于等到你\n"
            "发行商今天确认，《生化奇兵》系列全新作品由新团队接手开发，达里奥·阿莫迪（Dario Amodei）也给出了回应。\n"
            "更多发售窗口与平台信息将在明年公布。\n"
        )
        parsed = parse_gdoc_articles(sample_doc)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["date"], "2026-12-08")
        self.assertEqual(parsed[0]["subtitle"], "终于等到你")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            tdir = data_dir / "2026-12-08" / "translations"
            tdir.mkdir(parents=True, exist_ok=True)
            (data_dir / "dict.json").write_text(json.dumps({"_meta": {}, "games": {}}, ensure_ascii=False), encoding="utf-8")
            (tdir / "01.json").write_text(
                json.dumps({
                    "id": 1,
                    "url": "https://www.ign.com/articles/bioshock-new-game",
                    "en_title": "BioShock New Game Confirmed in Development",
                    "cn_title": "《BioShock》新游戏确认正在开发中",
                    "category": "游戏新闻",
                    "paragraphs": [
                        {
                            "en": "The publisher confirmed a new BioShock game is in development by a new team.",
                            "cn": "发行商今天正式确认，《BioShock》系列全新游戏作品由一支新的开发团队负责制作中。",
                        },
                        {
                            "en": "More release window and platform details will be shared next year.",
                            "cn": "更多发售窗口与平台信息将在明年公布。",
                        },
                    ],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            doc_file = root / "doc.txt"
            doc_file.write_text(sample_doc, encoding="utf-8")

            summary = mine_files([doc_file], data_dir, dry_run=False)
            self.assertEqual(summary["matched"], 1)
            self.assertGreaterEqual(summary["title_exemplars"], 1)
            self.assertGreaterEqual(summary["candidates_store"]["added"], 2)
            ex = json.loads((data_dir / "learning" / "style-exemplars.json").read_text(encoding="utf-8"))
            self.assertEqual(ex["title_exemplars"][0]["user_subtitle"], "终于等到你")


if __name__ == "__main__":
    unittest.main()
