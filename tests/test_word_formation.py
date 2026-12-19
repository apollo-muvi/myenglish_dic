import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import main


class WordFormationCacheTests(unittest.TestCase):
    def test_analysis_is_persisted_and_not_regenerated(self):
        entry = {
            "word": "excursion",
            "part_of_speech": "noun",
            "pronunciation_uk": "/ɪkˈskɜːʃən/",
            "pronunciation_us": "/ɪkˈskɝːʒən/",
            "definition_en": "a short journey",
            "definition_zh": "短途旅行",
            "examples": [],
        }
        formation = {
            "segments": [
                {
                    "form": "ex-",
                    "type": "prefix",
                    "meaning_zh": "向外",
                    "note_zh": "前綴",
                }
            ],
            "formation_zh": "從詞源構成而來。",
            "etymology_zh": "源自拉丁文。",
            "mnemonic_zh": "聯想一次外出旅程。",
            "confidence": "medium",
            "confidence_note_zh": "切分方式有詞源背景。",
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "OPENROUTER_API_KEY", "test-key"),
                patch.object(main, "lookup_with_model", return_value=entry),
                patch.object(main, "spelling_suggestions", return_value=[]),
                patch.object(
                    main, "lookup_word_formation", return_value=formation
                ) as analyze,
            ):
                main.initialize_database()
                first = main.lookup(main.LookupInput(word="excursion"))
                second = main.lookup(main.LookupInput(word="excursion"))

        self.assertEqual(first["entry"]["word_formation"], formation)
        self.assertEqual(second["entry"]["word_formation"], formation)
        self.assertEqual(analyze.call_count, 1)

    def test_optional_enrichment_failure_keeps_core_entry_available(self):
        entry = {
            "word": "perspicacity",
            "part_of_speech": "noun",
            "pronunciation_uk": "",
            "pronunciation_us": "",
            "definition_en": "the ability to understand things clearly",
            "definition_zh": "洞察力",
            "examples": [],
            "word_formation": {"segments": []},
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "OPENROUTER_API_KEY", "test-key"),
                patch.object(main, "reserve_daily_request"),
                patch.object(main, "lookup_with_model", return_value=entry),
                patch.object(main, "spelling_suggestions", return_value=[]),
                patch.object(
                    main,
                    "lookup_synonyms",
                    side_effect=main.HTTPException(502, "provider unavailable"),
                ),
                patch.object(
                    main,
                    "lookup_word_family",
                    side_effect=main.HTTPException(502, "provider unavailable"),
                ),
            ):
                main.initialize_database()
                result = main.lookup(
                    main.LookupInput(
                        word="perspicacity",
                        include_synonyms=True,
                        include_word_family=True,
                    )
                )

        self.assertEqual(result["entry"]["definition_zh"], "洞察力")
        self.assertEqual(result["synonym_error"], "provider unavailable")
        self.assertEqual(result["word_family_error"], "provider unavailable")

    def test_invoice_and_stationary_do_not_receive_forced_false_segmentation(self):
        invoice = main.lookup_word_formation("invoice")
        stationary = main.lookup_word_formation("stationary")

        self.assertEqual(invoice["status"], "no_reliable_analysis")
        self.assertEqual(invoice["segments"], [])
        self.assertIn("in-", invoice["formation_zh"])
        self.assertEqual(stationary["status"], "no_reliable_analysis")
        self.assertEqual(stationary["segments"], [])
        self.assertIn("sta + tion + ary", stationary["formation_zh"])
        self.assertNotEqual(invoice["etymology_zh"], stationary["etymology_zh"])
        self.assertIn("reference", invoice["etymology_source"])

    def test_analysis_failure_keeps_entry_available_and_can_be_retried(self):
        entry = {
            "word": "procurement",
            "part_of_speech": "noun",
            "pronunciation_uk": "/prəˈkjʊəmənt/",
            "pronunciation_us": "/prəˈkjʊrmənt/",
            "definition_en": "the process of obtaining supplies",
            "definition_zh": "採購",
            "examples": [],
        }
        formation = {
            "segments": [
                {
                    "form": "pro-",
                    "type": "prefix",
                    "meaning_zh": "向前",
                    "note_zh": "前綴",
                }
            ],
            "formation_zh": "由 procure 加上 -ment 構成。",
            "etymology_zh": "歷史詞源另見說明。",
            "mnemonic_zh": "聯想取得所需物品的過程。",
            "confidence": "medium",
            "confidence_note_zh": "不同分析方式會有差異。",
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "OPENROUTER_API_KEY", "test-key"),
                patch.object(main, "lookup_with_model", return_value=entry),
                patch.object(main, "spelling_suggestions", return_value=[]),
                patch.object(
                    main,
                    "lookup_word_formation",
                    side_effect=[
                        main.HTTPException(502, "analysis unavailable"),
                        formation,
                    ],
                ) as analyze,
            ):
                main.initialize_database()
                first = main.lookup(main.LookupInput(word="procurement"))
                second = main.lookup(main.LookupInput(word="procurement"))

        self.assertEqual(first["entry"]["definition_zh"], "採購")
        self.assertEqual(first["word_formation_error"], "analysis unavailable")
        self.assertEqual(second["entry"]["word_formation"], formation)
        self.assertEqual(analyze.call_count, 2)


if __name__ == "__main__":
    unittest.main()
