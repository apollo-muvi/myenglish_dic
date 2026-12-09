import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from app import main


class MisspelledWordLookupTests(unittest.TestCase):
    def test_adjacent_transposition_can_suggest_the_intended_word(self):
        class FakeResponse:
            def __init__(self, data):
                self.data = data

            def raise_for_status(self):
                return None

            def json(self):
                return self.data

        def fetch(_url, params, timeout):
            data = (
                [{"word": "amble", "score": 100, "tags": ["f:10"]}]
                if params["sp"] == "amble"
                else []
            )
            return FakeResponse(data)

        with patch("app.main.httpx.get", side_effect=fetch):
            suggestions = main.spelling_suggestions("ambel")

        self.assertIn("amble", suggestions)

    def test_incomplete_entry_returns_and_caches_spelling_suggestions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "OPENROUTER_API_KEY", "test-key"),
                patch.object(main, "reserve_daily_request"),
                patch.object(
                    main,
                    "lookup_with_model",
                    side_effect=HTTPException(
                        502, "字典服務回傳的內容不完整，請重試。"
                    ),
                ) as lookup,
                patch.object(
                    main,
                    "spelling_suggestions",
                    return_value=["amble", "amber"],
                ) as suggest,
            ):
                main.initialize_database()
                first = main.lookup(main.LookupInput(word="ambel"))
                second = main.lookup(main.LookupInput(word="ambel"))

        self.assertIsNone(first["entry"])
        self.assertTrue(first["suggestions_only"])
        self.assertEqual(first["similar_spelling"], ["amble", "amber"])
        self.assertTrue(second["cached"])
        self.assertEqual(second["similar_spelling"], ["amble", "amber"])
        lookup.assert_called_once_with("ambel")
        suggest.assert_called_once_with("ambel")


if __name__ == "__main__":
    unittest.main()
