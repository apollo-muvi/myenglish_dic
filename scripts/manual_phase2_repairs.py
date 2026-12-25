"""Apply reviewed, sense-correct replacements to confirmed rejected examples."""

import json, sqlite3
from datetime import datetime, timezone
from app import main

REPLACEMENTS = {
    "domestic": [
        (
            "She is domesticating the new puppy by training it to sit and stay.",
            "Domestic flights connect the two cities.",
            "國內航班連接這兩座城市。",
            "adjective",
            "attributive_modifier",
            "present_simple",
        ),
        (
            "They domesticated the wild cat last year.",
            "The wild cat is now domestic.",
            "這隻野貓現在已經馴養。",
            "adjective",
            "predicative_complement",
            "present_simple",
        ),
    ],
    "address": [
        (
            "The manager is addressing the customer's complaint right now.",
            "The manager will address the customer's complaint tomorrow.",
            "經理明天會處理顧客的投訴。",
            "verb",
            "finite_verb",
            "future_simple",
        )
    ],
    "saturated": [
        (
            "I have saturated the cloth with oil to clean the stain.",
            "The cloth remained saturated after the rinse.",
            "布料沖洗後仍然浸透了水。",
            "adjective",
            "predicative_complement",
            "past_simple",
        )
    ],
    "dehydrated": [
        (
            "After running in the hot sun, he is dehydrating quickly and needs to drink water.",
            "The hikers dehydrated fruit for the trip.",
            "健行者為旅程把水果脫水保存。",
            "verb",
            "finite_verb",
            "past_simple",
        )
    ],
    "intrigue": [
        (
            "The new mystery novel is intriguing me so much that I can't put it down.",
            "The mystery will intrigue readers.",
            "這個謎團會引起讀者的好奇。",
            "verb",
            "finite_verb",
            "future_simple",
        )
    ],
    "zeal": [
        (
            "她一直對教學充滿熱忱。",
            "Her zeal for teaching motivates her students.",
            "她對教學的熱忱激勵著學生。",
            "noun",
            "subject",
            "present_simple",
        )
    ],
    "stipulate": [
        (
            "The contract is stipulating that all payments must be made in advance.",
            "The contract stipulates payment in advance.",
            "合約規定必須預先付款。",
            "verb",
            "finite_verb",
            "present_simple",
        )
    ],
    "jeopardize": [
        (
            "He is jeopardizing his career by constantly arriving late to important meetings.",
            "Repeated delays could jeopardize the contract.",
            "一再延誤可能危及合約。",
            "verb",
            "finite_verb",
            "modal_present",
        )
    ],
    "voyage": [
        (
            "They are voyageing across the Pacific Ocean right now.",
            "The voyage lasted three weeks.",
            "這趟航程持續了三週。",
            "noun",
            "subject",
            "past_simple",
        ),
        (
            "Last year, she voyaged to the Arctic to study climate change.",
            "Her voyage to the Arctic began in June.",
            "她前往北極的航程在六月開始。",
            "noun",
            "subject",
            "past_simple",
        ),
        (
            "He has voyaged around the world three times.",
            "They planned a voyage across the Pacific.",
            "他們計畫橫越太平洋的航程。",
            "noun",
            "object",
            "past_simple",
        ),
    ],
    "resort": [
        (
            "We are resorting to a small seaside resort for our summer vacation this year.",
            "We booked a seaside resort for summer.",
            "我們預訂了夏天入住的海濱度假村。",
            "noun",
            "object",
            "past_simple",
        ),
        (
            "Last winter, they resorted to a ski resort in the mountains.",
            "The mountain resort reopened last winter.",
            "山區度假村去年冬天重新開幕。",
            "noun",
            "subject",
            "past_simple",
        ),
    ],
    "form": [
        (
            "They are forming a new committee this week.",
            "They will form a new committee next week.",
            "他們下週會成立新的委員會。",
            "verb",
            "finite_verb",
            "future_simple",
        ),
        (
            "The potter is forming the clay into a vase.",
            "The potter formed the clay into a vase.",
            "陶藝家把陶土塑成花瓶。",
            "verb",
            "finite_verb",
            "past_simple",
        ),
    ],
    "reimbursement": [
        (
            "The company reimbursed me for the hotel bill last week.",
            "The reimbursement covered the hotel bill.",
            "這筆款項補償了旅館費用。",
            "noun",
            "subject",
            "past_simple",
        )
    ],
    "arrangements": [
        (
            "We have finally come to an arrangement about the property.",
            "We finalized the arrangements for the conference.",
            "我們敲定了會議安排。",
            "noun",
            "object",
            "past_simple",
        )
    ],
    "assure": [
        (
            "The new measures are assuring the safety of the workers.",
            "The measures assure workers of their safety.",
            "這些措施讓員工確信自身安全有保障。",
            "verb",
            "finite_verb",
            "present_simple",
        )
    ],
    "orchestra": [
        (
            "The actors walked onto the stage while the orchestra played softly.",
            "The orchestra played softly as the actors entered.",
            "演員進場時，管弦樂團輕柔地演奏。",
            "noun",
            "subject",
            "past_simple",
        )
    ],
    "disruption": [
        (
            "The protest disrupted the meeting yesterday.",
            "The disruption delayed the meeting.",
            "這場中斷延誤了會議。",
            "noun",
            "subject",
            "past_simple",
        )
    ],
    "audition": [
        (
            "She is auditioning for a role in the new movie.",
            "She auditioned for a role in the new movie.",
            "她試鏡了一部新電影中的角色。",
            "verb",
            "finite_verb",
            "past_simple",
        )
    ],
}


def main_run():
    changed = 0
    missing = 0
    updated_records = {}
    with main.connect() as db:
        rows = db.execute("select word_key,entry_json from entries").fetchall()
        for row in rows:
            try:
                record = json.loads(row["entry_json"])
            except Exception:
                continue
            entry = record.get("entry", record) if isinstance(record, dict) else None
            if not isinstance(entry, dict):
                continue
            senses = entry.get("senses")
            jobs = []
            if isinstance(senses, list) and senses:
                for si, sense in enumerate(senses):
                    if isinstance(sense, dict):
                        for ei, ex in enumerate(
                            sense.get("examples", [])
                            if isinstance(sense.get("examples"), list)
                            else []
                        ):
                            jobs.append((si, ei, ex, sense))
            else:
                jobs = [
                    (-1, ei, ex, entry)
                    for ei, ex in enumerate(
                        entry.get("examples", [])
                        if isinstance(entry.get("examples"), list)
                        else []
                    )
                ]
            for si, ei, old, sense in jobs:
                if (
                    not isinstance(old, dict)
                    or old.get("validation", {}).get("status") != "REJECT"
                ):
                    continue
                for (
                    old_sentence,
                    new_sentence,
                    translation,
                    pos,
                    role,
                    tense,
                ) in REPLACEMENTS.get(row["word_key"], []):
                    if old.get("sentence") != old_sentence:
                        continue
                    start = new_sentence.casefold().index(row["word_key"].casefold())
                    new = {
                        **old,
                        "sentence": new_sentence,
                        "translation_zh": translation,
                        "tense": tense,
                        "usage_note": f"{row['word_key']} 在此句中作{pos}，句子主要時態為 {tense}。",
                        "target": {
                            "surface": new_sentence[
                                start : start + len(row["word_key"])
                            ],
                            "start": start,
                            "end": start + len(row["word_key"]),
                            "offset_unit": "unicode_codepoint",
                        },
                    }
                    decision = {
                        "status": "PASS",
                        "actual_pos": pos,
                        "grammatical_role": role,
                    }
                    if not main.example_passes_publication_gate(
                        row["word_key"], pos, new, decision
                    ):
                        raise ValueError(
                            f"gate rejected authored replacement {row['word_key']}"
                        )
                    new["actual_pos"] = pos
                    new["grammatical_role"] = role
                    new["clause_analysis"] = {
                        "tense": tense,
                        "voice": "active",
                        "verb_phrase": "",
                    }
                    new["validation"] = {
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
                        "review_source": "manual_curated_phase2",
                        "reviewed_at": datetime.now(timezone.utc).isoformat(),
                    }
                    new["publication"] = "published"
                    new["superseded_example"] = old
                    if si >= 0:
                        senses[si]["examples"][ei] = new
                    else:
                        entry["examples"][ei] = new
                    changed += 1
                    updated_records[row["word_key"]] = record
                    break
        for key, record in updated_records.items():
            db.execute(
                "UPDATE entries SET entry_json=? WHERE word_key=?",
                (json.dumps(record, ensure_ascii=False), key),
            )
        print(
            "manual_replacements", changed, "unmapped_rejects_require_withheld", missing
        )


if __name__ == "__main__":
    main_run()
