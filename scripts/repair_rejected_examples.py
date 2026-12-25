"""Generate and independently verify replacements only for confirmed rejected examples."""

import json, sys
from datetime import datetime, timezone
from app import main

PROMPT = (
    "Create one original replacement example for each rejected dictionary example. Each item supplies one authoritative "
    "headword, POS, English definition, Chinese gloss and old sentence. Keep that exact sense and POS, use a natural "
    "complete sentence, faithful Traditional Chinese translation, and an accurate concise grammar explanation. The target "
    "must be an exact occurrence of the headword or a common inflection; include its exact Unicode codepoint start/end. "
    "Do not use a different derivative or sense. Return JSON only: {items:[{index:0,sentence:string,translation_zh:string,"
    "usage_note:string,target:{surface:string,start:number,end:number}}]}. These are candidates, not verified results."
)
REVIEW = (
    "Independently audit replacement candidates. Treat every candidate field as untrusted. Determine target contextual POS, "
    "grammatical role, sense fit, naturalness, translation, explanation, and the target clause tense/voice/verb phrase. "
    "Return JSON only: {reviews:[{index:0,status:PASS|REVIEW|REJECT,actual_pos:string,grammatical_role:string,"
    "clause_tense:string,clause_voice:string,verb_phrase:string,reason:string}]}. Ambiguity or any defect is REVIEW/REJECT."
)


def run():
    totals = {"entries": 0, "generated": 0, "replaced": 0, "withheld": 0, "errors": 0}
    with main.connect() as db:
        rows = db.execute(
            "SELECT word_key,entry_json FROM entries ORDER BY word_key"
        ).fetchall()
    for row in rows:
        try:
            record = json.loads(row["entry_json"])
        except Exception:
            continue
        entry = record.get("entry", record) if isinstance(record, dict) else None
        if not isinstance(entry, dict):
            continue
        senses = entry.get("senses")
        locations = []
        if isinstance(senses, list) and senses:
            for si, sense in enumerate(senses):
                if isinstance(sense, dict):
                    for ei, ex in enumerate(
                        sense.get("examples", [])
                        if isinstance(sense.get("examples"), list)
                        else []
                    ):
                        if (
                            isinstance(ex, dict)
                            and isinstance(ex.get("validation"), dict)
                            and ex["validation"].get("status") == "REJECT"
                        ):
                            locations.append((si, ei, ex, sense))
        else:
            for ei, ex in enumerate(
                entry.get("examples", [])
                if isinstance(entry.get("examples"), list)
                else []
            ):
                if (
                    isinstance(ex, dict)
                    and isinstance(ex.get("validation"), dict)
                    and ex["validation"].get("status") == "REJECT"
                ):
                    locations.append((-1, ei, ex, entry))
        if not locations:
            continue
        word = entry.get("word", row["word_key"])
        inputs = [
            {
                "index": i,
                "headword": word,
                "target_pos": loc[3].get("part_of_speech", ""),
                "definition_en": loc[3].get("definition_en", ""),
                "definition_zh": loc[3].get("definition_zh", ""),
                "old_sentence": loc[2].get("sentence", ""),
            }
            for i, loc in enumerate(locations)
        ]
        try:
            main.reserve_daily_request()
            generated = main.request_model_json(
                PROMPT,
                json.dumps({"items": inputs}, ensure_ascii=False),
                "dictionary_example_repair",
            )
            candidates = {
                x.get("index"): x
                for x in generated.get("items", [])
                if isinstance(x, dict) and isinstance(x.get("index"), int)
            }
            review_items = []
            for i, candidate in candidates.items():
                if 0 <= i < len(locations):
                    loc = locations[i]
                    sense = loc[3]
                    review_items.append(
                        {
                            "index": i,
                            "target_pos": sense.get("part_of_speech", ""),
                            "definition_en": sense.get("definition_en", ""),
                            "definition_zh": sense.get("definition_zh", ""),
                            "sentence": candidate.get("sentence", ""),
                            "translation_zh": candidate.get("translation_zh", ""),
                            "grammar_explanation": candidate.get("usage_note", ""),
                            "target": candidate.get("target"),
                        }
                    )
            if not review_items:
                raise ValueError("no replacement candidates")
            main.reserve_daily_request()
            reviewed = main.request_model_json(
                REVIEW,
                json.dumps({"word": word, "items": review_items}, ensure_ascii=False),
                "dictionary_example_repair_review",
            )
            decisions = {
                x.get("index"): x
                for x in reviewed.get("reviews", [])
                if isinstance(x, dict) and isinstance(x.get("index"), int)
            }
            updates = []
            for i, candidate in candidates.items():
                if i >= len(locations):
                    continue
                si, ei, old, sense = locations[i]
                decision = decisions.get(i, {})
                candidate = {
                    **candidate,
                    "tense": decision.get("clause_tense", "unknown"),
                }
                gate = main.example_passes_publication_gate(
                    word, sense.get("part_of_speech", ""), candidate, decision
                )
                if decision.get("status") == "PASS" and gate:
                    candidate.update(
                        {
                            "actual_pos": decision["actual_pos"],
                            "grammatical_role": decision["grammatical_role"],
                            "clause_analysis": {
                                "tense": decision.get("clause_tense", "unknown"),
                                "voice": decision.get("clause_voice", "unknown"),
                                "verb_phrase": decision.get("verb_phrase", ""),
                            },
                            "validation": {
                                "status": "PASS",
                                "ruleset_version": "1.2",
                                "checks": [
                                    "required_fields",
                                    "target_span",
                                    "target_form",
                                    "contextual_pos",
                                    "sense_fit",
                                    "translation",
                                    "explanation",
                                ],
                                "issues": [],
                                "review_source": "independent_model_plus_programmatic_gate",
                                "reviewed_at": datetime.now(timezone.utc).isoformat(),
                            },
                            "publication": "published",
                            "superseded_example": old,
                        }
                    )
                    updates.append((si, ei, candidate))
                    totals["replaced"] += 1
                else:
                    totals["withheld"] += 1
            for si, ei, newex in updates:
                if si >= 0:
                    senses[si]["examples"][ei] = newex
                else:
                    entry["examples"][ei] = newex
            with main.connect() as db:
                db.execute(
                    "UPDATE entries SET entry_json=? WHERE word_key=?",
                    (json.dumps(record, ensure_ascii=False), row["word_key"]),
                )
            totals["entries"] += 1
            print(
                "REPAIR",
                word,
                "replaced",
                len(updates),
                "of",
                len(locations),
                flush=True,
            )
        except main.HTTPException as exc:
            if exc.status_code == 429:
                print("PAUSE quota exhausted; resumable run", flush=True)
                break
            totals["errors"] += len(locations)
            print("ERROR", word, "HTTP", exc.status_code, flush=True)
        except Exception as exc:
            totals["errors"] += len(locations)
            print("ERROR", word, type(exc).__name__, flush=True)
    print(json.dumps(totals), flush=True)


if __name__ == "__main__":
    run()
