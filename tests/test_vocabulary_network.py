import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import main


class VocabularyNetworkPersistenceTests(unittest.TestCase):
    def test_relations_are_persisted_and_reused_by_category(self):
        generated = {"relations": [{
            "word": "attract", "part_of_speech": "verb", "meaning_zh": "吸引",
            "subtype": "shared_root", "reason_zh": "與 contract 共用詞根",
            "source_sense": "", "locale": "en", "ipa": "", "status": "unverified",
            "version": 1, "source": {"kind": "model_generated"},
        }], "partial": False}
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "OPENROUTER_API_KEY", "test-key"),
                patch.object(main, "reserve_daily_request"),
                patch.object(main, "generate_network_relations", return_value={"root": generated}) as generate,
            ):
                main.initialize_database()
                first = main.get_vocabulary_relations(main.RelationInput(word="contract", category="root"))
                second = main.get_vocabulary_relations(main.RelationInput(word="CONTRACT", category="root"))

        self.assertEqual(first["relations"][0]["word"], "attract")
        self.assertEqual(first["relations"][0]["status"], "unverified")
        self.assertEqual(first["relations"][0]["version"], 1)
        self.assertEqual(second["relations"], first["relations"])
        self.assertEqual(second["status"], "completed")
        generate.assert_called_once_with("contract", "root")

    def test_failure_cooldown_is_category_scoped(self):
        empty = {"root": {"relations": [], "partial": False}, "context": {"relations": [], "partial": False}}
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "OPENROUTER_API_KEY", "test-key"),
                patch.object(main, "reserve_daily_request") as reserve,
                patch.object(main, "generate_network_relations",
                    side_effect=[main.HTTPException(502, "invalid"), empty]) as generate,
            ):
                main.initialize_database()
                payload = main.RelationInput(word="international", category="root")
                with self.assertRaises(main.HTTPException) as first:
                    main.get_vocabulary_relations(payload)
                with self.assertRaises(main.HTTPException) as retry:
                    main.get_vocabulary_relations(payload)
                other = main.get_vocabulary_relations(
                    main.RelationInput(word="international", category="context")
                )

        self.assertEqual(first.exception.status_code, 502)
        self.assertEqual(retry.exception.status_code, 503)
        self.assertEqual(other["status"], "completed_empty")
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(reserve.call_count, 2)

    def test_same_category_concurrent_first_requests_generate_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from time import sleep

        generated = {"root": {"relations": [], "partial": False}}
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "OPENROUTER_API_KEY", "test-key"),
                patch.object(main, "reserve_daily_request"),
                patch.object(main, "generate_network_relations",
                    side_effect=lambda _word, _category: (sleep(0.1), generated)[1]) as generate,
            ):
                main.initialize_database()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(
                        lambda _index: main.get_vocabulary_relations(
                            main.RelationInput(word="freight", category="root")
                        ),
                        range(2),
                    ))

        self.assertEqual([result["relations"] for result in results], [[], []])
        self.assertTrue(all(result["status"] == "completed_empty" for result in results))
        generate.assert_called_once_with("freight", "root")

    def test_invalid_candidate_is_skipped_without_losing_valid_candidate(self):
        candidates = [
            {"word": "not a word!", "part_of_speech": "noun", "meaning_zh": "錯誤",
             "subtype": "shared_root", "reason_zh": "錯誤"},
            {"word": "attract", "part_of_speech": "verb", "meaning_zh": "吸引",
             "subtype": "shared_root", "reason_zh": "共用詞根"},
        ]
        with patch.object(main, "request_model_json", return_value={"items": candidates}):
            result = main.generate_network_relations("contract", "root")["root"]

        self.assertEqual([item["word"] for item in result["relations"]], ["attract"])
        self.assertTrue(result["partial"])

    def test_access_noun_examples_retain_noun_usage(self):
        entry = {
            "word": "access", "part_of_speech": "noun; verb",
            "pronunciation_uk": "/ˈæk.ses/", "pronunciation_us": "/ˈæk.ses/",
            "definition_en": "access", "definition_zh": "使用權",
            "examples": [], "senses": [
                {"part_of_speech": "noun", "definition_en": "right to use",
                 "definition_zh": "使用權", "pronunciation_uk": "/ˈæk.ses/",
                 "pronunciation_us": "/ˈæk.ses/", "examples": [
                     {"sentence": "I am accessing it.", "translation_zh": "正在使用",
                      "tense": "Present Continuous", "usage_note": "verb"},
                     {"sentence": "I accessed it.", "translation_zh": "使用了",
                      "tense": "Past Simple", "usage_note": "verb"},
                     {"sentence": "I have accessed it.", "translation_zh": "已使用",
                      "tense": "Present Perfect", "usage_note": "verb"}]},
                {"part_of_speech": "verb", "definition_en": "to retrieve",
                 "definition_zh": "取得", "pronunciation_uk": "/ˈæk.ses/",
                 "pronunciation_us": "/ˈæk.ses/", "examples": []},
            ],
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"):
                main.initialize_database()
                main.save_record("access", entry, [])
                with patch.object(main, "lookup_word_formation", return_value={
                    "status": "no_reliable_analysis", "segments": [],
                    "formation_zh": "無可靠分析", "etymology_zh": "未核實",
                    "mnemonic_zh": "access", "confidence": "low",
                    "confidence_note_zh": "測試",
                }):
                    result = main.lookup(main.LookupInput(word="access"))

        noun = result["entry"]["senses"][0]
        self.assertIn("gaining access", noun["examples"][0]["sentence"])
        self.assertIn("gained access", noun["examples"][1]["sentence"])
        self.assertIn("had access", noun["examples"][2]["sentence"])

    def test_relation_review_requires_admin_token_and_records_version_history(self):
        import json
        relation_id = "relation-review-test"
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "ADMIN_REVIEW_TOKEN", "secret"),
                patch.object(main, "ADMIN_REVIEWER_NAME", "editor"),
            ):
                main.initialize_database()
                now = main.datetime.now(main.timezone.utc).isoformat()
                with main.connect() as db:
                    db.execute(
                        "INSERT INTO relation_items VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (relation_id, "contract", "root", "", json.dumps({
                            "word": "attract", "part_of_speech": "verb", "meaning_zh": "吸引",
                            "subtype": "shared_root", "reason_zh": "同根",
                        }), "en", json.dumps({"kind": "model_generated"}), "unverified", 1, now, now),
                    )
                payload = main.RelationReviewInput(
                    status="verified",
                    correction={"source": {"kind": "dictionary", "reference": "https://example.test/entry"}},
                )
                with self.assertRaises(main.HTTPException) as denied:
                    main.review_relation(relation_id, payload, "wrong")
                with self.assertRaises(main.HTTPException) as missing_note:
                    main.review_relation(relation_id, main.RelationReviewInput(status="rejected"), "secret")
                result = main.review_relation(relation_id, payload, "secret")
                corrected = main.review_relation(
                    relation_id,
                    main.RelationReviewInput(
                        status="corrected",
                        correction={"meaning_zh": "吸引注意"},
                        review_note="更正釋義以符合此義項",
                    ),
                    "secret",
                )
                with main.connect() as db:
                    row = db.execute("SELECT status,version,source_json,data_json FROM relation_items WHERE relation_id=?", (relation_id,)).fetchone()
                    audit_count = db.execute("SELECT count(*) FROM relation_review_audit WHERE relation_id=?", (relation_id,)).fetchone()[0]

        self.assertEqual(denied.exception.status_code, 403)
        self.assertEqual(missing_note.exception.status_code, 422)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(row["status"], "corrected")
        self.assertEqual(row["version"], 3)
        self.assertEqual(json.loads(row["source_json"])["reference"], "https://example.test/entry")
        self.assertEqual(json.loads(row["data_json"])["meaning_zh"], "吸引注意")
        self.assertEqual(corrected["version"], 3)
        self.assertEqual(audit_count, 2)

    def test_senses_keep_pos_ipa_and_examples_together_with_legacy_fields(self):
        def make_sense(pos, ipa, meaning, prefix):
            return {
                "part_of_speech": pos, "definition_en": meaning, "definition_zh": meaning,
                "pronunciation_uk": ipa, "pronunciation_us": ipa,
                "examples": [{"sentence": prefix + str(index), "translation_zh": "例句",
                              "tense": tense, "usage_note": "語境"}
                             for index, tense in enumerate(
                                 ("Present Continuous", "Past Simple", "Present Perfect"))],
            }
        result = {
            "word": "contract",
            "senses": [
                make_sense("noun", "/ˈkɒntrækt/", "agreement", "N"),
                make_sense("verb", "/kənˈtrækt/", "become smaller", "V"),
            ],
        }
        with patch.object(main, "request_model_json", return_value=result):
            entry = main.lookup_with_model("contract")

        self.assertEqual(entry["part_of_speech"], "noun; verb")
        self.assertEqual(len(entry["senses"]), 2)
        self.assertEqual(entry["senses"][0]["pronunciation_uk"], "/ˈkɒntrækt/")
        self.assertEqual(entry["senses"][1]["examples"], [])
        self.assertEqual(entry["examples"], [])

    def test_adjective_example_is_withheld_when_reviewer_pos_is_verb(self):
        example = {
            "sentence": "They celebrated the result.",
            "translation_zh": "他們讚揚了結果。",
            "usage_note": "target role",
            "target": {"surface": "celebrated", "start": 5, "end": 15},
        }
        decision = {
            "status": "PASS",
            "actual_pos": "verb",
            "grammatical_role": "finite_verb",
        }
        self.assertFalse(
            main.example_passes_publication_gate(
                "celebrated", "adjective", example, decision
            )
        )

        self.assertIn("written", main.allowed_target_forms("write"))
        self.assertIn("stopped", main.allowed_target_forms("stop"))

    def test_daily_limit_is_atomic_and_preserves_existing_usage(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "DAILY_LOOKUP_LIMIT", 2),
            ):
                main.initialize_database()
                today = main.datetime.now(main.timezone.utc).date().isoformat()
                with main.connect() as db:
                    db.execute(
                        "INSERT INTO daily_usage(usage_date, requests) VALUES(?, ?)",
                        (today, 1),
                    )
                main.reserve_daily_request()
                with self.assertRaises(main.HTTPException) as exc:
                    main.reserve_daily_request()
                with main.connect() as db:
                    used = db.execute(
                        "SELECT requests FROM daily_usage WHERE usage_date=?",
                        (today,),
                    ).fetchone()["requests"]

        self.assertEqual(exc.exception.status_code, 429)
        self.assertEqual(used, 2)

    def test_all_relation_categories_share_candidate_limits_and_cache_upgrade(self):
        self.assertEqual(main.RELATION_CATEGORY_GENERATION_VERSIONS, {
            category: 2 for category in main.NETWORK_CATEGORIES
        })
        self.assertEqual(main.RELATION_CATEGORY_LIMITS["root"], 12)
        self.assertTrue(all(
            limit == 8
            for category, limit in main.RELATION_CATEGORY_LIMITS.items()
            if category != "root"
        ))
        self.assertEqual(main.VOCABULARY_RECOMMENDATION_LIMIT, 8)

    def test_prefix_and_suffix_are_dynamic_relation_categories(self):
        candidates = {
            "prefix": {
                "word": "transcribe", "part_of_speech": "verb", "meaning_zh": "轉錄",
                "subtype": "shared_prefix", "reason_zh": "由 trans- 與 scribe 構成",
            },
            "suffix": {
                "word": "scribal", "part_of_speech": "adjective", "meaning_zh": "書記的",
                "subtype": "shared_suffix", "reason_zh": "以 -al 構成形容詞",
            },
        }
        for category, candidate in candidates.items():
            with self.subTest(category=category):
                self.assertIn(category, main.NETWORK_CATEGORIES)
                self.assertIn(candidate["subtype"], main.RELATION_ALLOWED_SUBTYPES[category])
                with patch.object(main, "request_model_json", return_value={"items": [candidate]}):
                    result = main.generate_network_relations("scribe", category)[category]
                self.assertEqual(result["relations"][0]["word"], candidate["word"])
                self.assertFalse(result["partial"])


    def test_root_relations_can_return_more_than_three_candidates(self):
        words = ["describe", "inscribe", "prescribe", "transcribe", "ascribe"]
        candidates = [
            {
                "word": word,
                "part_of_speech": "verb",
                "meaning_zh": "與 scrib/script 有關的詞",
                "subtype": "shared_root",
                "reason_zh": "與 scribe 共用拉丁詞根",
            }
            for word in words
        ]
        with patch.object(main, "request_model_json", return_value={"items": candidates}):
            result = main.generate_network_relations("scribe", "root")["root"]

        self.assertEqual([item["word"] for item in result["relations"]], words)
        self.assertFalse(result["partial"])

    def test_old_root_cache_is_expanded_once_and_existing_items_are_preserved(self):
        import json

        original_words = ["describe", "manuscript", "scribble"]
        additional = [
            {
                "word": "transcribe",
                "part_of_speech": "verb",
                "meaning_zh": "轉錄",
                "subtype": "shared_root",
                "reason_zh": "與 scribe 共用 scrib/script 詞根",
                "source_sense": "",
                "locale": "en",
                "ipa": "",
                "status": "unverified",
                "version": 1,
                "source": {"kind": "model_generated"},
            },
            {
                "word": "prescribe",
                "part_of_speech": "verb",
                "meaning_zh": "開立處方；規定",
                "subtype": "shared_root",
                "reason_zh": "與 scribe 共用 scrib/script 詞根",
                "source_sense": "",
                "locale": "en",
                "ipa": "",
                "status": "unverified",
                "version": 1,
                "source": {"kind": "model_generated"},
            },
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(main, "DB_PATH", Path(temp_dir) / "test.sqlite3"),
                patch.object(main, "OPENROUTER_API_KEY", "test-key"),
                patch.object(main, "reserve_daily_request"),
                patch.object(
                    main,
                    "generate_network_relations",
                    return_value={"root": {"relations": additional, "partial": False}},
                ) as generate,
            ):
                main.initialize_database()
                now = main.datetime.now(main.timezone.utc).isoformat()
                with main.connect() as db:
                    for index, word in enumerate(original_words):
                        db.execute(
                            "INSERT INTO relation_items VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                f"old-{index}", "scribe", "root", "",
                                json.dumps({
                                    "word": word,
                                    "part_of_speech": "noun",
                                    "meaning_zh": "既有候選",
                                    "subtype": "shared_root",
                                    "reason_zh": "保留舊關聯",
                                }),
                                "en", '{"kind":"model_generated"}', "unverified", 1,
                                now, now,
                            ),
                        )
                    db.execute(
                        "INSERT INTO relation_generations"
                        "(word_key,category,status,generated_at,retry_after,error) "
                        "VALUES('scribe','root','completed',?,NULL,NULL)",
                        (now,),
                    )
                first = main.get_vocabulary_relations(
                    main.RelationInput(word="scribe", category="root")
                )
                second = main.get_vocabulary_relations(
                    main.RelationInput(word="scribe", category="root")
                )

        self.assertEqual(len(first["relations"]), 5)
        self.assertEqual(
            {item["word"] for item in first["relations"]},
            set(original_words + ["transcribe", "prescribe"]),
        )
        self.assertEqual(second["relations"], first["relations"])
        generate.assert_called_once_with(
            "scribe",
            "root",
            excluded_words=sorted(original_words),
            limit=9,
        )


if __name__ == "__main__":
    unittest.main()
