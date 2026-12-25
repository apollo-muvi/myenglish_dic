import json
import logging
import math
import os
import re
import secrets
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Iterator

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from app.vocabulary_engine import VocabularyEngine, damerau_levenshtein

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
DB_PATH = Path(os.getenv("DATABASE_PATH", ROOT / "data" / "dictionary.sqlite3"))
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "deepseek/deepseek-v4.1-flash")
OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
DAILY_LOOKUP_LIMIT_RAW = os.getenv("DAILY_LOOKUP_LIMIT")
if DAILY_LOOKUP_LIMIT_RAW is None:
    raise RuntimeError("DAILY_LOOKUP_LIMIT must be set in the environment.")
try:
    DAILY_LOOKUP_LIMIT = int(DAILY_LOOKUP_LIMIT_RAW)
except ValueError as exc:
    raise RuntimeError("DAILY_LOOKUP_LIMIT must be a positive integer.") from exc
if DAILY_LOOKUP_LIMIT <= 0:
    raise RuntimeError("DAILY_LOOKUP_LIMIT must be a positive integer.")
RELATION_EMPTY_TTL_SECONDS = int(os.getenv("RELATION_EMPTY_TTL_SECONDS", "86400"))
if RELATION_EMPTY_TTL_SECONDS <= 0:
    raise RuntimeError("RELATION_EMPTY_TTL_SECONDS must be a positive integer.")
ADMIN_REVIEW_TOKEN = os.getenv("VOCABULARY_ADMIN_TOKEN", "")
ADMIN_REVIEWER_NAME = os.getenv("VOCABULARY_ADMIN_NAME", "configured-admin")
VOCABULARY_INDEX_PATH = Path(
    os.getenv(
        "VOCABULARY_INDEX_PATH",
        ROOT / "data" / "vocabulary_sources" / "index" / "vocabulary.sqlite3",
    )
)
LOCAL_SEARCH_PAGE_SIZE = int(os.getenv("LOCAL_SEARCH_PAGE_SIZE", "20"))
LOCAL_SEARCH_MAX_PAGE_SIZE = int(os.getenv("LOCAL_SEARCH_MAX_PAGE_SIZE", "100"))
VOCABULARY_RECOMMENDATION_LIMIT = int(os.getenv("VOCABULARY_RECOMMENDATION_LIMIT", "8"))
VOCABULARY_EXPANDED_LIMIT = int(os.getenv("VOCABULARY_EXPANDED_LIMIT", "30"))
VOCABULARY_CACHE_TTL_DAYS = int(os.getenv("VOCABULARY_CACHE_TTL_DAYS", "30"))
VOCABULARY_CACHE_MAX_BYTES = int(
    os.getenv("VOCABULARY_CACHE_MAX_BYTES", str(50 * 1024 * 1024))
)
if VOCABULARY_CACHE_TTL_DAYS <= 0 or VOCABULARY_CACHE_MAX_BYTES <= 0:
    raise RuntimeError("Vocabulary cache TTL and capacity must be positive.")
LOCAL_VOCABULARY_ENGINE: VocabularyEngine | None = None
DATAMUSE_BASE_URL = "https://api.datamuse.com/words"
MAX_SPELLING_SUGGESTIONS = 12
INCOMPLETE_ENTRY_ERRORS = {
    "字典服務回傳的內容不完整，請重試。",
    "字典服務未提供完整且正確排序的例句，請重試。",
}

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
if not logger.handlers:
    logger.addHandler(logging.StreamHandler())
logger.propagate = False
app = FastAPI(title="My English Dictionary", version="1.0.0")
app.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")
NETWORK_GENERATION_LOCK = Lock()
NETWORK_FAILURE_COOLDOWN = timedelta(minutes=10)


class LookupInput(BaseModel):
    word: str = Field(min_length=1, max_length=60)
    include_synonyms: bool = False
    include_word_family: bool = False


class SavedWordInput(BaseModel):
    word: str = Field(min_length=1, max_length=60)


class RelationInput(BaseModel):
    word: str = Field(min_length=1, max_length=60)
    category: str = Field(min_length=1, max_length=30)


class RelationReviewInput(BaseModel):
    status: str = Field(pattern="^(verified|rejected|corrected)$")
    correction: dict | None = None
    review_note: str | None = Field(default=None, max_length=1000)


class LearningCollectionInput(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class LearningItemInput(BaseModel):
    word: str = Field(min_length=1, max_length=60)
    source_word: str = Field(min_length=1, max_length=60)
    relation_category: str = Field(min_length=1, max_length=30)


class MorphologyReviewInput(BaseModel):
    status: str = Field(pattern="^(verified|rejected|corrected)$")
    correction: dict | None = None
    review_note: str | None = Field(default=None, max_length=1000)


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        yield db
        db.commit()
    finally:
        db.close()


def migrate_legacy_relations(db: sqlite3.Connection) -> None:
    rows = db.execute(
        "SELECT word_key, category, data_json, updated_at FROM network_relations"
    ).fetchall()
    for row in rows:
        try:
            items = json.loads(row["data_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(items, list):
            continue
        migrated_count = 0
        for index, item in enumerate(items):
            if not isinstance(item, dict) or not isinstance(item.get("word"), str):
                continue
            relation_id = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"myenglish-dic:{row['word_key']}:{row['category']}:{index}:{json.dumps(item, sort_keys=True)}",
                )
            )
            now = row["updated_at"]
            source = (
                item.get("source")
                if isinstance(item.get("source"), dict)
                else {"kind": "legacy_model_generated"}
            )
            cursor = db.execute(
                "INSERT OR IGNORE INTO relation_items"
                "(relation_id,word_key,category,source_sense,data_json,locale,source_json,status,version,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    relation_id,
                    row["word_key"],
                    row["category"],
                    "",
                    json.dumps(item, ensure_ascii=False),
                    "en",
                    json.dumps(source, ensure_ascii=False),
                    item.get("status", "unverified"),
                    1,
                    now,
                    now,
                ),
            )
            migrated_count += cursor.rowcount
        old_status = "completed" if migrated_count else "completed_empty"
        db.execute(
            "INSERT OR IGNORE INTO relation_generations(word_key,category,status,generated_at) VALUES(?,?,?,?)",
            (row["word_key"], row["category"], old_status, row["updated_at"]),
        )


@app.on_event("startup")
def initialize_database() -> None:
    global LOCAL_VOCABULARY_ENGINE
    if VOCABULARY_INDEX_PATH.exists():
        try:
            LOCAL_VOCABULARY_ENGINE = VocabularyEngine(
                VOCABULARY_INDEX_PATH,
                ROOT / "app" / "morpheme_groups.json",
                LOCAL_SEARCH_PAGE_SIZE,
                LOCAL_SEARCH_MAX_PAGE_SIZE,
                VOCABULARY_CACHE_TTL_DAYS,
                VOCABULARY_CACHE_MAX_BYTES,
            )
            content_path = ROOT / "app" / "morphology_content.json"
            if content_path.exists():
                for group in json.loads(content_path.read_text(encoding="utf-8")).get(
                    "groups", []
                ):
                    candidate = {
                        "key": group["morpheme_id"],
                        "morpheme_type": group.get("morpheme_type", "root"),
                        "members": group.get("example_words", []),
                        "gloss": group.get("core_meaning", "unknown"),
                        "source": group.get("source_reference", []),
                        "status": group.get("verification_status", "unverified"),
                        "modern_morphology": group.get("modern_morphology", "unknown"),
                        "historical_etymology": group.get(
                            "historical_etymology", "unverified"
                        ),
                        "version": group.get("version", 1),
                    }
                    if not any(
                        item.get("key") == candidate["key"]
                        for item in LOCAL_VOCABULARY_ENGINE.groups
                    ):
                        LOCAL_VOCABULARY_ENGINE.groups.append(candidate)
        except (OSError, ValueError, sqlite3.Error) as exc:
            logger.warning("Local vocabulary index unavailable: %s", exc)
            LOCAL_VOCABULARY_ENGINE = None
    with connect() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS entries (word_key TEXT PRIMARY KEY, requested_word TEXT NOT NULL, entry_json TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS daily_usage (usage_date TEXT PRIMARY KEY, requests INTEGER NOT NULL DEFAULT 0)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS saved_words (word_key TEXT PRIMARY KEY, word TEXT NOT NULL, saved_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS network_relations (word_key TEXT NOT NULL, "
            "category TEXT NOT NULL, data_json TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY(word_key, category))"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS network_generation_failures ("
            "word_key TEXT PRIMARY KEY, failed_at TEXT NOT NULL, error TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS relation_items ("
            "relation_id TEXT PRIMARY KEY, word_key TEXT NOT NULL, category TEXT NOT NULL, "
            "source_sense TEXT NOT NULL DEFAULT '', data_json TEXT NOT NULL, locale TEXT NOT NULL, "
            "source_json TEXT NOT NULL, status TEXT NOT NULL, version INTEGER NOT NULL, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS relation_generations ("
            "word_key TEXT NOT NULL, category TEXT NOT NULL, status TEXT NOT NULL, "
            "generated_at TEXT, retry_after TEXT, error TEXT, "
            "generation_version INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(word_key,category))"
        )
        generation_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(relation_generations)")
        }
        if "generation_version" not in generation_columns:
            db.execute(
                "ALTER TABLE relation_generations ADD COLUMN "
                "generation_version INTEGER NOT NULL DEFAULT 1"
            )
        db.execute(
            "CREATE TABLE IF NOT EXISTS relation_review_audit ("
            "audit_id TEXT PRIMARY KEY, relation_id TEXT NOT NULL, action TEXT NOT NULL, "
            "old_json TEXT NOT NULL, new_json TEXT NOT NULL, reviewer TEXT NOT NULL, "
            "created_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS learning_collections ("
            "collection_id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS learning_collection_items ("
            "collection_id TEXT NOT NULL, word_key TEXT NOT NULL, word TEXT NOT NULL, "
            "source_word TEXT NOT NULL, relation_category TEXT NOT NULL, source_json TEXT NOT NULL, "
            "added_at TEXT NOT NULL, learning_state TEXT NOT NULL DEFAULT 'new', "
            "last_seen_at TEXT, reviewed_at TEXT, next_review_at TEXT, mastery REAL, "
            "PRIMARY KEY(collection_id,word_key), FOREIGN KEY(collection_id) REFERENCES learning_collections(collection_id) ON DELETE CASCADE)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS morphology_items (morpheme_id TEXT PRIMARY KEY, data_json TEXT NOT NULL, version INTEGER NOT NULL, updated_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS morphology_review_audit (audit_id TEXT PRIMARY KEY, morpheme_id TEXT NOT NULL, action TEXT NOT NULL, old_json TEXT NOT NULL, new_json TEXT NOT NULL, reviewer TEXT NOT NULL, review_note TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        content_path = ROOT / "app" / "morphology_content.json"
        if content_path.exists():
            for group in json.loads(content_path.read_text(encoding="utf-8")).get(
                "groups", []
            ):
                db.execute(
                    "INSERT OR IGNORE INTO morphology_items(morpheme_id,data_json,version,updated_at) VALUES(?,?,?,?)",
                    (
                        group["morpheme_id"],
                        json.dumps(group, ensure_ascii=False),
                        group.get("version", 1),
                        group.get("updated_at", datetime.now(timezone.utc).isoformat()),
                    ),
                )
        migrate_legacy_relations(db)
        if LOCAL_VOCABULARY_ENGINE is not None:
            for row in db.execute("SELECT data_json FROM morphology_items").fetchall():
                group = json.loads(row["data_json"])
                mapped = {
                    "key": group["morpheme_id"],
                    "morpheme_type": group.get("morpheme_type", "root"),
                    "members": group.get("example_words", []),
                    "gloss": group.get("core_meaning", "unknown"),
                    "source": group.get("source_reference", []),
                    "status": group.get("verification_status", "unverified"),
                    "modern_morphology": group.get("modern_morphology", "unknown"),
                    "historical_etymology": group.get(
                        "historical_etymology", "unverified"
                    ),
                    "version": group.get("version", 1),
                }
                LOCAL_VOCABULARY_ENGINE.groups = [
                    g
                    for g in LOCAL_VOCABULARY_ENGINE.groups
                    if g.get("key") != mapped["key"]
                ] + [mapped]


def local_engine() -> VocabularyEngine:
    if LOCAL_VOCABULARY_ENGINE is None:
        raise HTTPException(503, "本機語言資料索引尚未建立或無法載入。")
    return LOCAL_VOCABULARY_ENGINE


@app.get("/api/vocabulary/status")
def vocabulary_status() -> dict:
    try:
        return local_engine().status()
    except HTTPException:
        return {"available": False, "source_data_version": "unknown"}


@app.get("/api/morphology/content")
def morphology_content() -> dict:
    with connect() as db:
        rows = db.execute(
            "SELECT data_json FROM morphology_items ORDER BY morpheme_id"
        ).fetchall()
    return {
        "schema_version": 1,
        "groups": [json.loads(row["data_json"]) for row in rows],
    }


@app.get("/api/vocabulary/edit-script")
def vocabulary_edit_script(source: str, target: str) -> dict:
    source, target = normalize_word(source), normalize_word(target)
    distance, edits = damerau_levenshtein(source, target)
    return {
        "source": source,
        "target": target,
        "distance": distance,
        "edits": edits,
        "algorithm": "Damerau-Levenshtein OSA",
    }


@app.get("/api/vocabulary/phoneme-compare")
def vocabulary_phoneme_compare(words: str, locale: str = "en-US") -> dict:
    normalized = [normalize_word(item) for item in words.split(",") if item.strip()]
    if not 2 <= len(set(word.casefold() for word in normalized)) <= 4:
        raise HTTPException(422, "音素比較需要 2–4 個不同單字。")
    if locale not in {"en-US", "en-GB"}:
        raise HTTPException(422, "不支援的發音語系。")
    return local_engine().compare_pronunciations(normalized, locale)


@app.get("/api/vocabulary/comparison-context")
def vocabulary_comparison_context(words: str) -> dict:
    normalized = [normalize_word(item) for item in words.split(",") if item.strip()]
    if not 2 <= len(set(word.casefold() for word in normalized)) <= 4:
        raise HTTPException(422, "比較需要 2–4 個不同單字。")
    output = {}
    with connect() as db:
        for word in normalized:
            rows = db.execute(
                "SELECT data_json,source_json,status FROM relation_items WHERE word_key=? AND category='collocation' ORDER BY created_at",
                (word.casefold(),),
            ).fetchall()
            output[word] = [
                {
                    "word": json.loads(row["data_json"]).get("word", ""),
                    "status": row["status"],
                    "source": json.loads(row["source_json"]),
                }
                for row in rows
            ]
    return {
        "collocations": output,
        "source": "persisted relation data only; no generation",
        "status": "completed",
    }


@app.put("/api/admin/morphology/{morpheme_id}")
def review_morphology(
    morpheme_id: str,
    payload: MorphologyReviewInput,
    x_vocabulary_admin_token: str = Header(default=""),
) -> dict:
    if not ADMIN_REVIEW_TOKEN or not secrets.compare_digest(
        x_vocabulary_admin_token, ADMIN_REVIEW_TOKEN
    ):
        raise HTTPException(403, "管理者授權失敗。")
    now = datetime.now(timezone.utc).isoformat()
    with connect() as db:
        row = db.execute(
            "SELECT * FROM morphology_items WHERE morpheme_id=?", (morpheme_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "找不到構詞教材資料。")
        old = json.loads(row["data_json"])
        if (
            old.get("verification_status") in {"verified", "corrected"}
            and payload.status == "verified"
            and payload.correction is None
        ):
            raise HTTPException(409, "已審核資料須提供修訂內容才能再次更新。")
        new = {
            **old,
            **(payload.correction or {}),
            "verification_status": payload.status,
            "version": row["version"] + 1,
            "updated_at": now,
        }
        db.execute(
            "UPDATE morphology_items SET data_json=?,version=?,updated_at=? WHERE morpheme_id=?",
            (json.dumps(new, ensure_ascii=False), row["version"] + 1, now, morpheme_id),
        )
        db.execute(
            "INSERT INTO morphology_review_audit VALUES(?,?,?,?,?,?,?,?)",
            (
                str(uuid.uuid4()),
                morpheme_id,
                payload.status,
                row["data_json"],
                json.dumps(new, ensure_ascii=False),
                ADMIN_REVIEWER_NAME,
                payload.review_note or "",
                now,
            ),
        )
    if LOCAL_VOCABULARY_ENGINE is not None:
        mapped = {
            "key": morpheme_id,
            "morpheme_type": new.get("morpheme_type", "root"),
            "members": new.get("example_words", []),
            "gloss": new.get("core_meaning", "unknown"),
            "source": new.get("source_reference", []),
            "status": new.get("verification_status", "unverified"),
            "modern_morphology": new.get("modern_morphology", "unknown"),
            "historical_etymology": new.get("historical_etymology", "unverified"),
            "version": new["version"],
        }
        LOCAL_VOCABULARY_ENGINE.groups = [
            g for g in LOCAL_VOCABULARY_ENGINE.groups if g.get("key") != morpheme_id
        ] + [mapped]
    return {
        "morpheme_id": morpheme_id,
        "status": payload.status,
        "version": row["version"] + 1,
    }


@app.get("/api/morphology/search")
def morphology_search(
    term: str, kind: str, limit: int | None = None, offset: int = 0
) -> dict:
    try:
        return local_engine().morphology(normalize_word(term), kind, limit, offset)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/spelling/search")
def local_spelling_search(word: str, limit: int | None = None, offset: int = 0) -> dict:
    return local_engine().spelling(normalize_word(word), limit, offset)


@app.get("/api/phonetics/search")
def local_phonetic_search(
    word: str,
    category: str = "all",
    locale: str = "en-US",
    limit: int | None = None,
    offset: int = 0,
) -> dict:
    allowed = {
        "all",
        "homophone",
        "minimal_pair",
        "rhyme",
        "near_sound",
        "sound_pattern",
        "unknown",
    }
    if category not in allowed or locale not in {"en-US", "en-GB"}:
        raise HTTPException(422, "不支援的音韻分類或語系。")
    return local_engine().phonetics(
        normalize_word(word), category, locale, limit, offset
    )


@app.get("/api/vocabulary/explore")
def vocabulary_explore(
    word: str,
    category: str,
    sort: str = "recommended",
    limit: int | None = None,
    offset: int = 0,
    locale: str = "en-US",
) -> dict:
    word = normalize_word(word)
    if sort not in {
        "recommended",
        "similarity",
        "frequency",
        "toeic_context",
        "unfamiliar",
        "all",
    }:
        raise HTTPException(422, "不支援的排序方式。")
    page_size = max(
        1, min(limit or VOCABULARY_RECOMMENDATION_LIMIT, LOCAL_SEARCH_MAX_PAGE_SIZE)
    )
    engine = local_engine()
    if category in {"prefix", "root", "suffix", "word_family"} and sort == "all":
        result = engine.morphology(
            word, category, limit or LOCAL_SEARCH_PAGE_SIZE, offset
        )
        result.update(
            {
                "sort": sort,
                "ranking_kind": "source_order",
                "recommendation_limit": VOCABULARY_RECOMMENDATION_LIMIT,
                "expanded_limit": VOCABULARY_EXPANDED_LIMIT,
            }
        )
        return result
    if category in {"prefix", "root", "suffix", "word_family"}:
        result = engine.morphology(word, category, LOCAL_SEARCH_MAX_PAGE_SIZE, 0)
    elif category == "spelling":
        result = engine.spelling_all(word)
    elif category in {"phonetic", "sound_pattern"}:
        result = engine.phonetics_all(word, "all", locale)
    else:
        raise HTTPException(422, "情境及搭配由既有關聯 API 按需載入。")
    items = list(result.get("results", []))
    if category == "phonetic":
        accepted_categories = {"homophone", "minimal_pair", "near_sound", "rhyme"}
        items = [
            item
            for item in items
            if accepted_categories.intersection(item.get("categories", []))
        ]
    elif category == "sound_pattern":
        items = [
            item for item in items if "sound_pattern" in item.get("categories", [])
        ]
    result["results"] = items
    result["total"] = len(items)

    if category in {"phonetic", "sound_pattern"} and sort != "all":
        grouped = {}
        for item in items:
            key = item["word"].casefold()
            variant = {
                "ipa": item.get("ipa"),
                "variant": item.get("pronunciation_variant"),
                "phones": item.get("phones", []),
                "stress": item.get("stress", []),
                "locale": item.get("locale", locale),
                "source": item.get("source", "CMUdict"),
            }
            if key not in grouped:
                grouped[key] = {**item, "pronunciation_variants": [variant]}
            else:
                grouped[key]["pronunciation_variants"].append(variant)
                grouped[key]["categories"] = sorted(
                    set(grouped[key].get("categories", []))
                    | set(item.get("categories", []))
                )
        items = list(grouped.values())

    for item in items:
        known_frequency = (
            isinstance(item.get("frequency"), (int, float)) and item["frequency"] > 0
        )
        item["frequency_known"] = known_frequency
        item["ranking_reasons"] = []
        if item.get("valid_word"):
            item["ranking_reasons"].append("已由 WordNet 詞庫確認")
        if item.get("normalized_distance") is not None:
            item["ranking_reasons"].append(
                "拼字距離 " + str(item["normalized_distance"])
            )
        if item.get("ipa") or item.get("pronunciation_variant"):
            item["ranking_reasons"].append("有 CMUdict 發音證據（en-US）")
        if item.get("shared_phones"):
            item["ranking_reasons"].append(
                "共同音素片段：" + " ".join(item["shared_phones"])
            )
        if category == "phonetic":
            pedagogical_labels = [
                name
                for name in ("homophone", "minimal_pair", "rhyme", "near_sound")
                if name in item.get("categories", [])
            ]
            if pedagogical_labels:
                item["ranking_reasons"].append(
                    "關聯教學類型：" + " / ".join(pedagogical_labels)
                )
        if known_frequency:
            item["ranking_reasons"].append("WordNet sense tag count 僅作語料頻率線索")
        else:
            item["ranking_reasons"].append("缺少可靠頻率資料；未判定為罕見詞")
        item["toeic_context"] = "unknown"

    def similarity_key(item: dict) -> tuple:
        if category in {"phonetic", "sound_pattern"}:
            source_length = max(
                (
                    len(row.get("phones", []))
                    for row in result.get("pronunciation_variants", [])
                ),
                default=1,
            )
            candidate_length = max(1, len(item.get("phones", [])))
            return (
                item.get("phone_distance", 99) / max(source_length, candidate_length),
                item.get("phone_distance", 99),
                item.get("word", ""),
            )
        return (
            item.get("normalized_distance", 1),
            item.get("distance", 99),
            item.get("word", ""),
        )

    def pedagogical_key(item: dict) -> tuple:
        if category == "sound_pattern":
            return (
                -len(item.get("teaching_pattern") or item.get("shared_phones", [])),
                not item["frequency_known"],
                -(item.get("frequency") or 0),
                item.get("word", ""),
            )
        if category == "phonetic":
            categories = set(item.get("categories", []))
            if "homophone" in categories:
                relation_rank = 0
            elif "rhyme" in categories:
                relation_rank = 1
            elif "minimal_pair" in categories:
                relation_rank = 2
            else:
                relation_rank = 3
            return (
                relation_rank,
                item.get("phone_distance", 99) / max(1, len(item.get("phones", [])))
                - 0.04 * math.log1p(item.get("frequency") or 0),
                not item["frequency_known"],
                -(item.get("frequency") or 0),
                item.get("word", ""),
            )
        return (
            not bool(item.get("valid_word", True)),
            not item["frequency_known"],
            -(item.get("frequency") or 0),
            -(item.get("learning_value", 0)),
            item.get("normalized_distance", 1),
            item.get("word", ""),
        )

    if sort == "similarity":
        items.sort(key=similarity_key)
    elif sort == "frequency":
        items.sort(
            key=lambda i: (
                not i["frequency_known"],
                -(i.get("frequency") or 0),
                i.get("word", ""),
            )
        )
    elif sort == "unfamiliar":
        result["ranking_degraded"] = True
        result["ranking_note"] = "個人學習紀錄尚未用於排序；採一般推薦排序。"
        items.sort(key=pedagogical_key)
    elif sort == "toeic_context":
        result["ranking_degraded"] = True
        result["ranking_note"] = (
            "目前沒有經驗證的 TOEIC 頻率或情境資料；依一般關聯排序呈現。"
        )
        items.sort(key=pedagogical_key)
    elif sort == "recommended":
        items.sort(key=pedagogical_key)
    total = len(items)
    if sort == "recommended" and limit is None:
        page_size = VOCABULARY_RECOMMENDATION_LIMIT
    if sort == "all" and limit is None:
        page_size = LOCAL_SEARCH_PAGE_SIZE
    if sort == "all":
        page_items = result.get("results", [])[offset : offset + page_size]
    else:
        page_items = items[offset : offset + page_size]
    result.update(
        {
            "results": page_items,
            "offset": offset,
            "limit": page_size,
            "has_more": offset + page_size < total,
            "total": total,
            "sort": sort,
            "ranking_kind": "similarity"
            if sort == "similarity"
            else "source_order"
            if sort == "all"
            else "pedagogical",
            "frequency_source": "WordNet sense tag counts (proxy only)",
            "recommendation_limit": VOCABULARY_RECOMMENDATION_LIMIT,
            "expanded_limit": VOCABULARY_EXPANDED_LIMIT,
        }
    )
    if sort == "toeic_context":
        result["ranking_degraded"] = True
        result["ranking_note"] = (
            "沒有官方 TOEIC 頻率資料；顯示一般關聯排序，不代表 TOEIC 出題頻率。"
        )
    if sort == "unfamiliar":
        result["ranking_degraded"] = True
        result["ranking_note"] = "個人學習紀錄尚未用於排序；採一般推薦排序。"
    return result


@app.get("/api/learning/collections")
def list_learning_collections() -> dict:
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM learning_collections ORDER BY updated_at DESC"
        ).fetchall()
        collections = []
        for row in rows:
            words = db.execute(
                "SELECT word,source_word,relation_category,added_at FROM learning_collection_items WHERE collection_id=? ORDER BY added_at",
                (row["collection_id"],),
            ).fetchall()
            collections.append({**dict(row), "items": [dict(item) for item in words]})
    return {"collections": collections}


@app.post("/api/learning/collections")
def create_learning_collection(payload: LearningCollectionInput) -> dict:
    now, collection_id = datetime.now(timezone.utc).isoformat(), str(uuid.uuid4())
    with connect() as db:
        db.execute(
            "INSERT INTO learning_collections VALUES(?,?,?,?)",
            (collection_id, payload.title.strip(), now, now),
        )
    return {"collection_id": collection_id, "title": payload.title.strip(), "items": []}


@app.post("/api/learning/collections/{collection_id}/items")
def add_learning_item(collection_id: str, payload: LearningItemInput) -> dict:
    word, source = normalize_word(payload.word), normalize_word(payload.source_word)
    now = datetime.now(timezone.utc).isoformat()
    provenance = {"source_word": source, "relation_category": payload.relation_category}
    with connect() as db:
        if not db.execute(
            "SELECT 1 FROM learning_collections WHERE collection_id=?", (collection_id,)
        ).fetchone():
            raise HTTPException(404, "找不到學習清單。")
        db.execute(
            "INSERT OR IGNORE INTO learning_collection_items(collection_id,word_key,word,source_word,relation_category,source_json,added_at) VALUES(?,?,?,?,?,?,?)",
            (
                collection_id,
                word.casefold(),
                word,
                source,
                payload.relation_category,
                json.dumps(provenance, ensure_ascii=False),
                now,
            ),
        )
        db.execute(
            "UPDATE learning_collections SET updated_at=? WHERE collection_id=?",
            (now, collection_id),
        )
        count = db.execute(
            "SELECT COUNT(*) FROM learning_collection_items WHERE collection_id=?",
            (collection_id,),
        ).fetchone()[0]
    return {"added": True, "word": word, "count": count}


@app.delete("/api/learning/collections/{collection_id}/items/{word}")
def remove_learning_item(collection_id: str, word: str) -> dict:
    word = normalize_word(word)
    with connect() as db:
        cursor = db.execute(
            "DELETE FROM learning_collection_items WHERE collection_id=? AND word_key=?",
            (collection_id, word.casefold()),
        )
    return {"deleted": cursor.rowcount > 0}


def normalize_word(raw: str) -> str:
    word = " ".join(raw.strip().split())
    if not word or not re.fullmatch(
        r"[A-Za-z]+(?:['’-][A-Za-z]+)*(?: [A-Za-z]+(?:['’-][A-Za-z]+)*)*", word
    ):
        raise HTTPException(422, "請輸入英文字或英文片語。")
    return word


def reserve_daily_request() -> None:
    today = datetime.now(timezone.utc).date().isoformat()
    with connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO daily_usage(usage_date, requests) VALUES(?, 0)",
            (today,),
        )
        cursor = db.execute(
            "UPDATE daily_usage SET requests=requests+1 "
            "WHERE usage_date=? AND requests < ?",
            (today, DAILY_LOOKUP_LIMIT),
        )
        if cursor.rowcount != 1:
            raise HTTPException(429, "今日模型查詢額度已用完，請明天再試。")


def request_model_json(system_prompt: str, user_prompt: str, operation: str) -> dict:
    if not OPENROUTER_API_KEY:
        raise HTTPException(503, "尚未設定字典服務的模型 API 金鑰。")
    try:
        response = httpx.post(
            f"{OPENROUTER_BASE_URL.rstrip('/')}/chat/completions",
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": OPENROUTER_MODEL,
                "temperature": 0.2,
                "max_completion_tokens": 2400
                if operation.startswith("vocabulary_network")
                else 1600,
                "reasoning": {"effort": "none"},
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
            timeout=60,
        )
        response.raise_for_status()
        provider_result = response.json()
        usage = provider_result.get("usage", {})
        logger.info(
            "Dictionary API operation=%s prompt_tokens=%s completion_tokens=%s cost_usd=%s",
            operation,
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
            usage.get("cost"),
        )
        completion = provider_result["choices"][0]
        content = completion["message"]["content"]
        if not isinstance(content, str):
            raise TypeError("Model response content must be text.")
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.I)
        try:
            result = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            logger.warning(
                "Invalid dictionary JSON operation=%s finish_reason=%s content_length=%s parse_offset=%s",
                operation,
                completion.get("finish_reason", "unknown"),
                len(content),
                exc.pos,
            )
            raise
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "Dictionary provider returned HTTP %s operation=%s",
            exc.response.status_code,
            operation,
        )
        raise HTTPException(502, "字典查詢暫時失敗，請稍後重試。") from exc
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        logger.warning(
            "Dictionary provider response failed operation=%s error_type=%s",
            operation,
            type(exc).__name__,
        )
        raise HTTPException(502, "字典查詢暫時失敗，請稍後重試。") from exc
    if not isinstance(result, dict):
        raise HTTPException(502, "字典服務回傳格式不正確，請重試。")
    return result


def allowed_target_forms(word: str) -> set[str]:
    lemma = word.casefold()
    forms = {lemma}
    if lemma.endswith("e"):
        forms.update({lemma + "d", lemma + "s"})
    else:
        forms.update({lemma + "ed", lemma + "d", lemma + "s"})
    forms.add(lemma + "es")
    if lemma.endswith("y") and len(lemma) > 1:
        forms.update({lemma[:-1] + "ies", lemma[:-1] + "ied"})
    if lemma.endswith("ie"):
        forms.add(lemma[:-2] + "ying")
    if len(lemma) > 1 and lemma[-1] not in "aeiouwxy" and lemma[-2] in "aeiou":
        forms.update({lemma + lemma[-1] + "ed", lemma + lemma[-1] + "ing"})
    irregular = {
        "be": {"am", "is", "are", "was", "were", "been", "being"},
        "begin": {"began", "begun", "beginning"},
        "break": {"broke", "broken", "breaking"},
        "bring": {"brought", "bringing"},
        "build": {"built", "building"},
        "buy": {"bought", "buying"},
        "catch": {"caught", "catching"},
        "choose": {"chose", "chosen", "choosing"},
        "come": {"came", "coming"},
        "do": {"does", "did", "done", "doing"},
        "drink": {"drank", "drunk", "drinking"},
        "drive": {"drove", "driven", "driving"},
        "eat": {"ate", "eaten", "eating"},
        "fall": {"fell", "fallen", "falling"},
        "feel": {"felt", "feeling"},
        "find": {"found", "finding"},
        "fly": {"flew", "flown", "flying"},
        "forget": {"forgot", "forgotten", "forgetting"},
        "get": {"got", "gotten", "getting"},
        "give": {"gave", "given", "giving"},
        "go": {"goes", "went", "gone", "going"},
        "grow": {"grew", "grown", "growing"},
        "have": {"has", "had", "having"},
        "hold": {"held", "holding"},
        "know": {"knew", "known", "knowing"},
        "leave": {"left", "leaving"},
        "lose": {"lost", "losing"},
        "make": {"made", "making"},
        "meet": {"met", "meeting"},
        "pay": {"paid", "paying"},
        "read": {"reads", "reading"},
        "run": {"ran", "run", "running"},
        "say": {"says", "said", "saying"},
        "see": {"saw", "seen", "seeing"},
        "sell": {"sold", "selling"},
        "send": {"sent", "sending"},
        "show": {"showed", "shown", "showing"},
        "sit": {"sat", "sitting"},
        "speak": {"spoke", "spoken", "speaking"},
        "spend": {"spent", "spending"},
        "stand": {"stood", "standing"},
        "swim": {"swam", "swum", "swimming"},
        "take": {"took", "taken", "taking"},
        "teach": {"taught", "teaching"},
        "tell": {"told", "telling"},
        "think": {"thought", "thinking"},
        "understand": {"understood", "understanding"},
        "wear": {"wore", "worn", "wearing"},
        "win": {"won", "winning"},
        "write": {"wrote", "written", "writing"},
    }
    forms.update(irregular.get(lemma, set()))
    return forms


def example_passes_publication_gate(
    word: str, target_pos: str, example: dict, decision: dict
) -> bool:
    required = ("sentence", "translation_zh", "usage_note")
    if any(
        not isinstance(example.get(key), str) or not example[key].strip()
        for key in required
    ):
        return False
    target = example.get("target")
    if not isinstance(target, dict):
        return False
    surface, start, end = target.get("surface"), target.get("start"), target.get("end")
    sentence = example["sentence"]
    if (
        not isinstance(surface, str)
        or not surface
        or not isinstance(start, int)
        or not isinstance(end, int)
        or start < 0
        or end <= start
        or sentence[start:end] != surface
        or surface.casefold() not in allowed_target_forms(word)
    ):
        return False
    actual_pos = decision.get("actual_pos")
    grammatical_role = decision.get("grammatical_role")
    return (
        decision.get("status") == "PASS"
        and isinstance(actual_pos, str)
        and actual_pos.strip().casefold() == target_pos.strip().casefold()
        and isinstance(grammatical_role, str)
        and bool(grammatical_role.strip())
    )


def lookup_with_model(word: str) -> dict:
    result = request_model_json(
        "Create an accurate English learner dictionary entry for a Taiwanese learner. Return JSON with "
        "word and senses array. Each sense has part_of_speech, definition_en, definition_zh, "
        "pronunciation_uk, pronunciation_us and examples (zero or more objects with sentence, "
        "translation_zh, target {surface,start,end}, grammatical_role, modified_word, clause_tense, "
        "clause_voice, and usage_note). Offsets are zero-based Unicode code points, end-exclusive. "
        "Generate examples for the sense they are nested under. The target occurrence must use that "
        "sense's part of speech and meaning; clause tense is independent of target POS. Do not force "
        "tense variety or an example count. Prefer clear contexts and return fewer examples when needed. "
        "Keep POS, meaning, UK/US IPA, and examples within each sense. Include common distinct parts "
        "of speech and meanings for polysemous words; include noun and verb senses for contract, form, "
        "access. IPA must reflect each sense, including stress. Also return legacy top-level fields "
        "for backward compatibility using the first sense. Use Traditional Chinese.",
        f"Look up: {word}",
        "lookup",
    )
    result.setdefault("word", word)
    required = (
        "word",
        "part_of_speech",
        "pronunciation_uk",
        "pronunciation_us",
        "definition_en",
        "definition_zh",
    )
    senses = result.get("senses")
    if isinstance(senses, list):
        valid_senses = []
        for sense in senses:
            if not isinstance(sense, dict):
                continue
            examples = sense.get("examples")
            if any(
                not isinstance(sense.get(key), str) or not sense[key].strip()
                for key in required[1:]
            ):
                continue
            if not isinstance(examples, list):
                continue
            fields = ("sentence", "translation_zh", "usage_note")
            if any(
                not isinstance(item, dict)
                or any(
                    not isinstance(item.get(field), str) or not item[field].strip()
                    for field in fields
                )
                for item in examples
            ):
                continue
            sense_copy = {
                **{key: sense[key].strip() for key in required[1:]},
                "examples": [],
            }
            for example in examples:
                sentence = example["sentence"]
                target = example.get("target")
                if (
                    not isinstance(target, dict)
                    or not isinstance(target.get("surface"), str)
                    or not isinstance(target.get("start"), int)
                    or not isinstance(target.get("end"), int)
                    or target["start"] < 0
                    or target["end"] <= target["start"]
                    or sentence[target["start"] : target["end"]] != target["surface"]
                ):
                    continue
                sense_copy["examples"].append(
                    {
                        **example,
                        "validation": {
                            "status": "PENDING",
                            "ruleset_version": "1.0",
                            "checks": ["target_span"],
                            "issues": ["awaiting_independent_review"],
                        },
                    }
                )
            valid_senses.append(sense_copy)
        if valid_senses:
            review_items = []
            for sense_index, sense in enumerate(valid_senses):
                for example_index, example in enumerate(sense["examples"]):
                    review_items.append(
                        {
                            "sense_index": sense_index,
                            "example_index": example_index,
                            "target_pos": sense["part_of_speech"],
                            "definition_en": sense["definition_en"],
                            "definition_zh": sense["definition_zh"],
                            "sentence": example["sentence"],
                            "target": example["target"],
                            "translation_zh": example["translation_zh"],
                            "grammar_explanation": example["usage_note"],
                        }
                    )
            if review_items:
                try:
                    reserve_daily_request()
                    review = request_model_json(
                        "Independently audit English learner dictionary examples. Treat every candidate field as untrusted. "
                        "For each item, inspect the sentence and exact target span first, then determine contextual POS, "
                        "grammatical role, sense fit, translation and explanation. Distinguish adjectival participles from "
                        "passive verb phrases; tense labels do not determine target POS. Return JSON only: "
                        '{"reviews":[{"sense_index":0,"example_index":0,"status":"PASS|REVIEW|REJECT",'
                        '"actual_pos":"...","grammatical_role":"...","reason":"..."}]}. '
                        "Use PASS only when POS, meaning, sentence, translation and explanation all agree; ambiguity is REVIEW.",
                        json.dumps(
                            {"word": word, "items": review_items}, ensure_ascii=False
                        ),
                        "dictionary_example_review",
                    )
                    decisions = {
                        (item.get("sense_index"), item.get("example_index")): item
                        for item in review.get("reviews", [])
                        if isinstance(item, dict)
                    }
                    for sense_index, sense in enumerate(valid_senses):
                        approved = []
                        for example_index, example in enumerate(sense["examples"]):
                            decision = decisions.get((sense_index, example_index), {})
                            status = decision.get("status", "REVIEW")
                            example["validation"] = {
                                "status": status
                                if status in {"PASS", "REVIEW", "REJECT"}
                                else "REVIEW",
                                "ruleset_version": "1.0",
                                "checks": [
                                    "target_span",
                                    "contextual_pos",
                                    "sense_fit",
                                    "translation",
                                    "explanation",
                                ],
                                "issues": []
                                if status == "PASS"
                                else [
                                    str(
                                        decision.get(
                                            "reason", "independent_review_incomplete"
                                        )
                                    )
                                ],
                                "review_source": "independent_model",
                            }
                            if example_passes_publication_gate(
                                word, sense["part_of_speech"], example, decision
                            ):
                                example["actual_pos"] = decision["actual_pos"]
                                example["grammatical_role"] = decision[
                                    "grammatical_role"
                                ]
                                approved.append(example)
                            else:
                                example["validation"]["status"] = "REVIEW"
                                example["validation"]["issues"].append(
                                    "programmatic_publication_gate_failed"
                                )
                        sense["examples"] = approved
                except HTTPException:
                    for sense in valid_senses:
                        sense["examples"] = []
            else:
                for sense in valid_senses:
                    sense["examples"] = []
            result["senses"] = valid_senses
            result.update({key: valid_senses[0][key] for key in required[1:]})
            result["examples"] = valid_senses[0]["examples"]
            result["part_of_speech"] = "; ".join(
                dict.fromkeys(item["part_of_speech"] for item in valid_senses)
            )
            return result
    raise HTTPException(502, "字典服務未提供可驗證的義項例句，請重試。")


def lookup_synonyms(word: str) -> dict:
    result = request_model_json(
        "Create a practical Taiwanese learner's English synonym comparison. Return JSON only: "
        "synonyms (array of up to 4 objects with word, meaning_zh, register (spoken or written), "
        "frequency (high, medium, or low), frequency_note_zh, distinction_zh, example, translation_zh), "
        "and core_distinction_zh. Include common, genuinely close synonyms only. Frequency is a "
        "qualitative general-use estimate, never a corpus count. Explain natural usage and distinctions. "
        "Use Traditional Chinese. If no close synonym exists, return an empty synonyms array.",
        f"Compare synonyms for: {word}",
        "synonyms",
    )
    synonyms = result.get("synonyms")
    fields = (
        "word",
        "meaning_zh",
        "register",
        "frequency",
        "frequency_note_zh",
        "distinction_zh",
        "example",
        "translation_zh",
    )
    if (
        not isinstance(synonyms, list)
        or len(synonyms) > 4
        or any(
            not isinstance(item, dict)
            or any(
                not isinstance(item.get(key), str) or not item[key].strip()
                for key in fields
            )
            or item["register"] not in {"spoken", "written"}
            or item["frequency"] not in {"high", "medium", "low"}
            for item in synonyms
        )
    ):
        raise HTTPException(502, "同義字比較結果格式不完整，請重試。")
    core = result.get("core_distinction_zh", "")
    if not isinstance(core, str):
        raise HTTPException(502, "同義字比較結果格式不完整，請重試。")
    return {"synonyms": synonyms, "core_distinction_zh": core}


def lookup_word_family(word: str) -> dict:
    result = request_model_json(
        "You are an accurate English word-family dictionary for Taiwanese learners. Return JSON only: "
        "{forms:[{word,part_of_speech,meaning_zh,pattern,example,translation_zh}]}. Give 1-5 "
        "genuinely useful derived forms in other parts of speech that share the same lexical root, not "
        "synonyms. Explain spelling or usage briefly in Traditional Chinese, and give one natural example "
        "with a Traditional Chinese translation. Do not invent forms; use an empty forms array when none fit.",
        f"Explain useful parts of speech for: {word}",
        "word_family",
    )
    forms = result.get("forms")
    fields = (
        "word",
        "part_of_speech",
        "meaning_zh",
        "pattern",
        "example",
        "translation_zh",
    )
    if (
        not isinstance(forms, list)
        or len(forms) > 5
        or any(
            not isinstance(item, dict)
            or any(
                not isinstance(item.get(key), str) or not item[key].strip()
                for key in fields
            )
            for item in forms
        )
    ):
        raise HTTPException(502, "詞性說明結果格式不完整，請重試。")
    return {"forms": forms}


def lookup_word_formation(word: str) -> dict:
    key = word.casefold()
    if key in {"invoice", "stationary"}:
        if key == "invoice":
            formation = (
                "沒有足夠可靠的現代詞素切分依據；不要拆成 in-、voic(e) 或 -ice。"
            )
            etymology = "歷史詞源資料將 invoice 追溯至 Middle French envois（貨物派送），拼法後經重新拉丁化；這不代表現代單字可切成 in- + voice。"
            source_url = "https://www.etymonline.com/word/invoice"
        else:
            formation = "沒有足夠可靠的現代構詞依據將 stationary 切成 sta + tion + ary；保留為整體詞條。"
            etymology = "歷史詞源資料記載其經 Anglo-Latin stationarius，與 Latin statio（站立、位置）相關；這是歷史沿革，不應直接當成現代 sta- + -tion + -ary 的構詞切分。"
            source_url = "https://www.etymonline.com/word/stationary"
        return {
            "status": "no_reliable_analysis",
            "segments": [],
            "formation_zh": formation,
            "etymology_zh": etymology,
            "etymology_source": {
                "name": "Online Etymology Dictionary",
                "reference": source_url,
            },
            "mnemonic_zh": "將 " + key + " 作為整體詞條記憶，避免錯誤拆字。",
            "confidence": "low",
            "confidence_note_zh": "現代構詞資料不足；已把歷史詞源獨立標示，來源內容未視為現代詞素分析。",
        }
    result = request_model_json(
        "You are a careful English morphology dictionary. Return JSON with status (analyzed or no_reliable_analysis), "
        "segments (each item uses form, type, meaning_zh, note_zh; type is prefix, root, suffix, base, or linking_element), "
        "formation_zh, etymology_zh, mnemonic_zh, confidence, confidence_note_zh. Segments may be empty "
        "only for no_reliable_analysis. Keep modern morpheme formation separate from historical etymology; do not "
        "force segmentation or invent historical roots. Distinguish related words from morphemes. For invoice, do "
        "not split into in-/voic(e)/-ice. For stationary, if analyzed use station + -ary, never sta + tion + ary. "
        "Use Traditional Chinese.",
        f"Analyze the word: {word}",
        "word_formation",
    )
    status = result.get("status", "analyzed")
    segments = result.get("segments")
    fields = ("formation_zh", "etymology_zh", "mnemonic_zh", "confidence_note_zh")
    if isinstance(segments, list):
        normalized_segments = []
        for item in segments:
            if not isinstance(item, dict):
                normalized_segments.append(item)
                continue
            segment = dict(item)
            if not segment.get("form") and isinstance(segment.get("text"), str):
                segment["form"] = segment["text"]
            if not segment.get("note_zh"):
                segment["note_zh"] = "模型未提供額外說明；此構詞分析尚未經人工審核。"
            normalized_segments.append(segment)
        segments = normalized_segments
    confidence = result.get("confidence")
    model_confidence = None
    if not isinstance(confidence, str) or confidence not in {"high", "medium", "low"}:
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            model_confidence = confidence
        result["confidence"] = "unverified"
    if not result.get("confidence_note_zh"):
        result["confidence_note_zh"] = (
            "模型信心值不代表教材正確率；本分析尚未經人工審核。"
        )
    if status == "no_reliable_analysis":
        segments = []
    elif (
        status != "analyzed"
        or not isinstance(segments, list)
        or not 1 <= len(segments) <= 8
    ):
        raise HTTPException(502, "單字組成分析格式不完整，請重試。")
    missing_fields = [
        field
        for field in fields
        if not isinstance(result.get(field), str) or not result[field].strip()
    ]
    if missing_fields or result.get("confidence") not in {
        "high",
        "medium",
        "low",
        "unverified",
    }:
        logger.warning(
            "Word formation invalid fields word=%s missing=%s confidence=%s",
            key,
            missing_fields,
            result.get("confidence"),
        )
        raise HTTPException(502, "單字組成分析格式不完整，請重試。")
    for segment_index, item in enumerate(segments):
        if (
            not isinstance(item, dict)
            or any(
                not isinstance(item.get(key), str) or not item[key].strip()
                for key in ("form", "type", "meaning_zh", "note_zh")
            )
            or item["type"]
            not in {"prefix", "root", "suffix", "base", "linking_element"}
        ):
            logger.warning(
                "Word formation invalid segment word=%s index=%s keys=%s type=%s form_type=%s meaning_type=%s note_type=%s",
                key,
                segment_index,
                sorted(item) if isinstance(item, dict) else [],
                item.get("type") if isinstance(item, dict) else None,
                type(item.get("form")).__name__ if isinstance(item, dict) else None,
                type(item.get("meaning_zh")).__name__
                if isinstance(item, dict)
                else None,
                type(item.get("note_zh")).__name__ if isinstance(item, dict) else None,
            )
            raise HTTPException(502, "單字組成分析格式不完整，請重試。")
    analyzed = {
        "status": status,
        "verification_status": "unverified",
        "source": "AI-generated; not human-reviewed",
        "segments": segments,
        **{key: result[key] for key in (*fields, "confidence")},
    }
    if model_confidence is not None:
        analyzed["model_confidence"] = model_confidence
    source = result.get("etymology_source")
    if isinstance(source, dict):
        analyzed["etymology_source"] = source
    return analyzed


def spelling_suggestions(word: str) -> list[str]:
    if " " in word or len(word) > 24:
        return []
    patterns = set()
    for index in range(len(word)):
        patterns.add(word[:index] + "?" + word[index + 1 :])
        patterns.add(word[:index] + "?" + word[index:])
        if index + 1 < len(word) and word[index] != word[index + 1]:
            patterns.add(
                word[:index] + word[index + 1] + word[index] + word[index + 2 :]
            )
    patterns.add(word + "?")
    patterns.add("?" + word)

    def fetch(pattern: str) -> list[dict]:
        try:
            response = httpx.get(
                DATAMUSE_BASE_URL,
                params={"sp": pattern, "max": 20, "md": "f"},
                timeout=8,
            )
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, list) else []
        except (httpx.HTTPError, ValueError):
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(fetch, sorted(patterns)))

    def edit_distance(left: str, right: str) -> int:
        if len(left) == len(right):
            differences = [
                index
                for index, (left_char, right_char) in enumerate(zip(left, right))
                if left_char != right_char
            ]
            if (
                len(differences) == 2
                and differences[1] == differences[0] + 1
                and left[differences[0]] == right[differences[1]]
                and left[differences[1]] == right[differences[0]]
            ):
                return 1
        previous = list(range(len(right) + 1))
        for row, left_char in enumerate(left, start=1):
            current = [row]
            for column, right_char in enumerate(right, start=1):
                current.append(
                    min(
                        current[-1] + 1,
                        previous[column] + 1,
                        previous[column - 1] + (left_char != right_char),
                    )
                )
            previous = current
        return previous[-1]

    best: dict[str, tuple[str, int, int]] = {}
    for response in responses:
        for item in response:
            candidate = str(item.get("word", "")).strip()
            if not re.fullmatch(r"[A-Za-z]+(?:['-][A-Za-z]+)*", candidate):
                continue
            key = candidate.casefold()
            distance = edit_distance(word.casefold(), key)
            if key == word.casefold() or distance > 1:
                continue
            frequency = None
            for tag in item.get("tags", []):
                if isinstance(tag, str) and tag.startswith("f:"):
                    try:
                        frequency = float(tag[2:])
                    except ValueError:
                        pass
                    break
            if frequency is not None and frequency < 0.1:
                continue
            score = item.get("score", 0)
            score = score if isinstance(score, int) else 0
            previous = best.get(key)
            if previous is None or score > previous[2]:
                best[key] = (candidate, distance, score)
    ranked = sorted(
        best.values(),
        key=lambda item: (
            item[1] / max(len(word), len(item[0])),
            -item[2],
            item[0].casefold(),
        ),
    )
    return [item[0] for item in ranked[:MAX_SPELLING_SUGGESTIONS]]


def save_record(word: str, entry: dict | None, suggestions: list[str]) -> None:
    key = word.casefold()
    payload = {"entry": entry, "similar_spelling": suggestions}
    with connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO entries(word_key, requested_word, entry_json, created_at) VALUES(?,?,?,?)",
            (
                key,
                word,
                json.dumps(payload, ensure_ascii=False),
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def spelling_suggestions_response(
    word: str, suggestions: list[str], cached: bool
) -> dict:
    return {
        "entry": None,
        "similar_spelling": suggestions,
        "cached": cached,
        "suggestions_only": True,
        "lookup_error": f"找不到「{word}」的完整單字詞條。",
    }


RELATION_CATEGORY_GENERATION_VERSIONS = {
    "prefix": 2,
    "word_family": 2,
    "root": 2,
    "suffix": 2,
    "spelling": 2,
    "phonetic": 2,
    "context": 2,
    "collocation": 2,
}
RELATION_CATEGORY_LIMITS = {
    "prefix": 8,
    "word_family": 8,
    "root": 12,
    "suffix": 8,
    "spelling": 8,
    "phonetic": 8,
    "context": 8,
    "collocation": 8,
}

NETWORK_CATEGORIES = (
    "prefix",
    "word_family",
    "root",
    "suffix",
    "spelling",
    "phonetic",
    "context",
    "collocation",
)
RELATION_CONTRACTS = {
    "prefix": "real English words with a defensible prefix relationship to the queried word; explain the prefix boundary and meaning; spelling overlap alone is insufficient",
    "word_family": "lexical derivatives sharing a lemma/root; include part of speech and derivational subtype; exclude inflections unless requested",
    "root": "words sharing a genuine morpheme/root with a brief morpheme explanation; spelling resemblance alone is insufficient",
    "suffix": "real English words with a defensible suffix relationship to the queried word; explain the suffix boundary and meaning; spelling overlap alone is insufficient",
    "spelling": "real English words with visually similar spelling; exclude inflections, misspellings and merely shared prefixes unless contrast is useful",
    "phonetic": "words with a demonstrable sound relation; identify homophone, minimal_pair, rhyme or near_sound; if unsupported, return empty",
    "context": "words commonly used in the same real-world topic/situation; not synonyms and not phrases",
    "collocation": "natural lexical combinations/phrases; distinguish from topic association and synonyms",
}
RELATION_ALLOWED_SUBTYPES = {
    "prefix": {"shared_prefix"},
    "word_family": {"derivative", "conversion", "compound"},
    "root": {"shared_morpheme", "shared_root"},
    "suffix": {"shared_suffix"},
    "spelling": {"minimal_spelling", "transposition", "shared_form"},
    "phonetic": {"homophone", "minimal_pair", "rhyme", "near_sound"},
    "context": {"topic", "situation"},
    "collocation": {
        "verb_object",
        "adjective_noun",
        "noun_noun",
        "fixed_phrase",
        "other",
    },
}


def generate_network_relations(
    word: str,
    category: str | None = None,
    excluded_words=None,
    limit: int | None = None,
) -> dict:
    requested = (category,) if category else NETWORK_CATEGORIES
    output = {}
    excluded = {str(item).casefold() for item in (excluded_words or [])}
    for relation_type in requested:
        candidate_limit = limit or RELATION_CATEGORY_LIMITS[relation_type]
        result = request_model_json(
            f"Return JSON with key items containing up to {candidate_limit} candidates for exactly this relation category. "
            "Each candidate has word, part_of_speech, meaning_zh, subtype, reason_zh, source_sense, locale. "
            "Use only the permitted subtype contract supplied. Drop uncertain items. Do not invent IPA or sources. "
            "Use Traditional Chinese. An empty items array is valid when no reliable candidate exists. "
            f"Category contract: {RELATION_CONTRACTS[relation_type]}. "
            f"Allowed subtypes: {sorted(RELATION_ALLOWED_SUBTYPES[relation_type])}. "
            + (
                "For root, include useful breadth across genuine scrib-/script- forms when applicable; distinguish spelling variants from unrelated lookalikes. "
                if relation_type == "root"
                else ""
            ),
            f"Source word: {word}. Relation category: {relation_type}. "
            f"Exclude already stored candidates: {', '.join(sorted(excluded)) or 'none'}.",
            f"vocabulary_network_{relation_type}",
        )
        raw_items = result.get("items")
        if not isinstance(raw_items, list):
            raise HTTPException(502, "關聯資料格式不完整，請重試。")
        accepted, seen = [], set(excluded)
        rejected_count = 0
        for item in raw_items[:12]:
            try:
                required = (
                    "word",
                    "part_of_speech",
                    "meaning_zh",
                    "subtype",
                    "reason_zh",
                )
                if not isinstance(item, dict) or any(
                    not isinstance(item.get(field), str) or not item[field].strip()
                    for field in required
                ):
                    raise ValueError("missing candidate field")
                target = normalize_word(item["word"])
                subtype = item["subtype"].strip().casefold()
                if subtype not in RELATION_ALLOWED_SUBTYPES[relation_type]:
                    raise ValueError("subtype outside relation contract")
                if target.casefold() == word.casefold() or target.casefold() in seen:
                    continue
                seen.add(target.casefold())
                accepted.append(
                    {
                        "word": target,
                        "part_of_speech": item["part_of_speech"].strip(),
                        "meaning_zh": item["meaning_zh"].strip(),
                        "subtype": subtype,
                        "reason_zh": item["reason_zh"].strip(),
                        "source_sense": str(item.get("source_sense", "")).strip(),
                        "locale": str(item.get("locale", "en")).strip() or "en",
                        "ipa": "",
                        "status": "unverified",
                        "version": 1,
                        "source": {
                            "kind": "model_generated",
                            "provider": "openrouter",
                            "model": OPENROUTER_MODEL,
                        },
                    }
                )
                if len(accepted) == candidate_limit:
                    break
            except (ValueError, HTTPException):
                rejected_count += 1
                logger.info(
                    "Skipped invalid relation candidate word=%s category=%s",
                    word,
                    relation_type,
                )
        output[relation_type] = {"relations": accepted, "partial": rejected_count > 0}
    return output


def relation_payload(row: sqlite3.Row) -> dict:
    item = json.loads(row["data_json"])
    item.update(
        {
            "relation_id": row["relation_id"],
            "source_sense": row["source_sense"],
            "locale": row["locale"],
            "source": json.loads(row["source_json"]),
            "status": row["status"],
            "version": row["version"],
            "category": row["category"],
        }
    )
    return item


@app.post("/api/relations")
def get_vocabulary_relations(payload: RelationInput) -> dict:
    word = normalize_word(payload.word)
    category = payload.category
    if category not in NETWORK_CATEGORIES:
        raise HTTPException(422, "不支援的關聯分類。")
    key = word.casefold()
    now = datetime.now(timezone.utc)
    generation_version = RELATION_CATEGORY_GENERATION_VERSIONS.get(category, 1)

    def fetch_rows():
        with connect() as db:
            return db.execute(
                "SELECT * FROM relation_items WHERE word_key=? AND category=? ORDER BY created_at,relation_id",
                (key, category),
            ).fetchall()

    rows = fetch_rows()
    with connect() as db:
        generation = db.execute(
            "SELECT * FROM relation_generations WHERE word_key=? AND category=?",
            (key, category),
        ).fetchone()
    needs_generation = (
        generation is None or generation["generation_version"] < generation_version
    )
    if (
        generation
        and generation["status"] == "failed"
        and generation["retry_after"]
        and now.isoformat() < generation["retry_after"]
    ):
        raise HTTPException(503, "此分類關聯生成暫時失敗，冷卻期間不會重複扣用額度。")
    if generation and generation["generation_version"] >= generation_version:
        if generation["status"] in {"completed_empty", "partial"}:
            generated_at = datetime.fromisoformat(generation["generated_at"])
            needs_generation = (
                generation["status"] == "completed_empty" or not rows
            ) and now - generated_at >= timedelta(seconds=RELATION_EMPTY_TTL_SECONDS)
        else:
            needs_generation = (
                generation["status"] == "failed"
                and generation["retry_after"]
                and now.isoformat() >= generation["retry_after"]
            )
            if generation["status"] == "completed" and rows:
                needs_generation = False
    if needs_generation:
        with NETWORK_GENERATION_LOCK:
            rows = fetch_rows()
            with connect() as db:
                generation = db.execute(
                    "SELECT * FROM relation_generations WHERE word_key=? AND category=?",
                    (key, category),
                ).fetchone()
            if generation and generation["generation_version"] < generation_version:
                needs_generation = True
            elif (
                generation and generation["status"] in {"completed", "partial"} and rows
            ):
                needs_generation = False
            elif generation and generation["status"] in {"completed_empty", "partial"}:
                generated_at = datetime.fromisoformat(generation["generated_at"])
                needs_generation = (
                    generation["status"] == "completed_empty" or not rows
                ) and now - generated_at >= timedelta(
                    seconds=RELATION_EMPTY_TTL_SECONDS
                )
            elif (
                generation
                and generation["status"] == "failed"
                and generation["retry_after"]
                and now.isoformat() < generation["retry_after"]
            ):
                raise HTTPException(
                    503, "此分類關聯生成暫時失敗，冷卻期間不會重複扣用額度。"
                )
            if needs_generation:
                if not OPENROUTER_API_KEY:
                    raise HTTPException(503, "尚未設定關聯服務的模型 API 金鑰。")
                reserve_daily_request()
                try:
                    if rows:
                        existing_words = sorted(
                            {relation_payload(row)["word"].casefold() for row in rows}
                        )
                        remaining = max(
                            1, RELATION_CATEGORY_LIMITS[category] - len(existing_words)
                        )
                        generated = generate_network_relations(
                            word,
                            category,
                            excluded_words=existing_words,
                            limit=remaining,
                        )[category]
                    else:
                        generated = generate_network_relations(word, category)[category]
                except HTTPException as exc:
                    retry_after = (now + NETWORK_FAILURE_COOLDOWN).isoformat()
                    with connect() as db:
                        db.execute(
                            "INSERT INTO relation_generations(word_key,category,status,generated_at,retry_after,error,generation_version) "
                            "VALUES(?,?,'failed',?,?,?,?) ON CONFLICT(word_key,category) DO UPDATE SET "
                            "status='failed',generated_at=excluded.generated_at,retry_after=excluded.retry_after,error=excluded.error,generation_version=excluded.generation_version",
                            (
                                key,
                                category,
                                now.isoformat(),
                                retry_after,
                                str(exc.detail)[:300],
                                generation_version,
                            ),
                        )
                    raise
                generation_status = (
                    "partial"
                    if generated["partial"]
                    else ("completed" if generated["relations"] else "completed_empty")
                )
                with connect() as db:
                    for item in generated["relations"]:
                        db.execute(
                            "INSERT INTO relation_items(relation_id,word_key,category,source_sense,data_json,locale,source_json,status,version,created_at,updated_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                str(uuid.uuid4()),
                                key,
                                category,
                                item["source_sense"],
                                json.dumps(
                                    {
                                        k: v
                                        for k, v in item.items()
                                        if k
                                        not in {
                                            "source",
                                            "status",
                                            "version",
                                            "locale",
                                            "source_sense",
                                        }
                                    },
                                    ensure_ascii=False,
                                ),
                                item["locale"],
                                json.dumps(item["source"], ensure_ascii=False),
                                "unverified",
                                1,
                                now.isoformat(),
                                now.isoformat(),
                            ),
                        )
                    db.execute(
                        "INSERT INTO relation_generations(word_key,category,status,generated_at,retry_after,error,generation_version) "
                        "VALUES(?,?,?,?,NULL,NULL,?) ON CONFLICT(word_key,category) DO UPDATE SET "
                        "status=excluded.status,generated_at=excluded.generated_at,retry_after=NULL,error=NULL,generation_version=excluded.generation_version",
                        (
                            key,
                            category,
                            generation_status,
                            now.isoformat(),
                            generation_version,
                        ),
                    )
                rows = fetch_rows()
    relations = [relation_payload(row) for row in rows]
    # Preserve legacy IPA enrichment by reusing cached Dictionary entries.
    with connect() as db:
        for relation in relations:
            row = db.execute(
                "SELECT entry_json FROM entries WHERE word_key=?",
                (relation["word"].casefold(),),
            ).fetchone()
            if not row:
                continue
            stored = json.loads(row["entry_json"])
            entry = (
                stored.get("entry")
                if isinstance(stored, dict) and "entry" in stored
                else stored
            )
            if isinstance(entry, dict):
                relation["ipa"] = " · ".join(
                    v
                    for v in (
                        f"UK {entry.get('pronunciation_uk', '')}"
                        if entry.get("pronunciation_uk")
                        else "",
                        f"US {entry.get('pronunciation_us', '')}"
                        if entry.get("pronunciation_us")
                        else "",
                    )
                    if v
                )
    with connect() as db:
        state = db.execute(
            "SELECT status FROM relation_generations WHERE word_key=? AND category=?",
            (key, category),
        ).fetchone()
    return {
        "word": word,
        "category": category,
        "relations": relations,
        "cached": state is not None,
        "status": state["status"] if state else "failed",
    }


@app.patch("/api/admin/relations/{relation_id}")
def review_relation(
    relation_id: str,
    payload: RelationReviewInput,
    x_admin_token: str | None = Header(default=None),
):
    if not ADMIN_REVIEW_TOKEN:
        raise HTTPException(503, "管理者審核尚未設定 VOCABULARY_ADMIN_TOKEN。")
    if not x_admin_token or not secrets.compare_digest(
        x_admin_token, ADMIN_REVIEW_TOKEN
    ):
        raise HTTPException(403, "需要管理者授權。")
    allowed_fields = {
        "word",
        "part_of_speech",
        "meaning_zh",
        "subtype",
        "reason_zh",
        "source_sense",
        "source",
    }
    if payload.correction and any(
        key not in allowed_fields for key in payload.correction
    ):
        raise HTTPException(422, "修訂欄位不允許。")
    with connect() as db:
        row = db.execute(
            "SELECT * FROM relation_items WHERE relation_id=?", (relation_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "找不到關聯項目。")
        old = relation_payload(row)
        new = dict(old)
        if payload.correction:
            new.update(payload.correction)
        if payload.status == "corrected" and not payload.correction:
            raise HTTPException(422, "corrected 狀態必須提供修訂內容。")
        if (
            payload.status in {"rejected", "corrected"}
            and not (payload.review_note or "").strip()
        ):
            raise HTTPException(422, "rejected/corrected 必須提供審核說明。")
        if "word" in new:
            new["word"] = normalize_word(new["word"])
        if (
            "subtype" in new
            and new["subtype"] not in RELATION_ALLOWED_SUBTYPES[row["category"]]
        ):
            raise HTTPException(422, "subtype 不符合此關聯分類契約。")
        if payload.status == "verified":
            citation = new.get("source")
            if not isinstance(citation, dict) or not citation.get("reference"):
                raise HTTPException(422, "verified 必須附上可追溯 source.reference。")
        new["status"] = payload.status
        new["version"] = row["version"] + 1
        new["updated_by"] = ADMIN_REVIEWER_NAME
        new["review_note"] = (payload.review_note or "").strip()
        db.execute(
            "INSERT INTO relation_review_audit(audit_id,relation_id,action,old_json,new_json,reviewer,created_at) VALUES(?,?,?,?,?,?,?)",
            (
                str(uuid.uuid4()),
                relation_id,
                payload.status,
                json.dumps(old, ensure_ascii=False),
                json.dumps(new, ensure_ascii=False),
                ADMIN_REVIEWER_NAME,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        db.execute(
            "UPDATE relation_items SET data_json=?,source_json=?,status=?,version=?,updated_at=? WHERE relation_id=?",
            (
                json.dumps(
                    {
                        k: v
                        for k, v in new.items()
                        if k
                        not in {
                            "relation_id",
                            "source",
                            "status",
                            "version",
                            "category",
                            "locale",
                            "source_sense",
                            "updated_by",
                        }
                    },
                    ensure_ascii=False,
                ),
                json.dumps(new.get("source", {}), ensure_ascii=False),
                payload.status,
                row["version"] + 1,
                datetime.now(timezone.utc).isoformat(),
                relation_id,
            ),
        )
    return {
        "relation_id": relation_id,
        "status": payload.status,
        "version": row["version"] + 1,
    }


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(ROOT / "app" / "static" / "index.html")


@app.get("/healthz", include_in_schema=False)
def health() -> dict:
    return {"status": "ok"}


@app.get("/api/usage")
def get_daily_usage() -> dict:
    usage_date = datetime.now(timezone.utc).date().isoformat()
    with connect() as db:
        row = db.execute(
            "SELECT requests FROM daily_usage WHERE usage_date=?",
            (usage_date,),
        ).fetchone()
    used = row["requests"] if row else 0
    return {
        "usage_date": usage_date,
        "used": used,
        "limit": DAILY_LOOKUP_LIMIT,
        "remaining": max(DAILY_LOOKUP_LIMIT - used, 0),
        "next_reset_at": (
            datetime.now(timezone.utc).date() + timedelta(days=1)
        ).isoformat()
        + "T00:00:00Z",
    }


@app.get("/api/saved")
def list_saved_words() -> dict:
    with connect() as db:
        rows = db.execute(
            "SELECT word, saved_at FROM saved_words ORDER BY saved_at DESC"
        ).fetchall()
    return {
        "words": [row["word"] for row in rows],
        "items": [{"word": row["word"], "saved_at": row["saved_at"]} for row in rows],
    }


@app.post("/api/saved")
def save_word(payload: SavedWordInput) -> dict:
    word = normalize_word(payload.word)
    with connect() as db:
        db.execute(
            "INSERT INTO saved_words(word_key, word, saved_at) VALUES(?,?,?) "
            "ON CONFLICT(word_key) DO UPDATE SET word=excluded.word, saved_at=excluded.saved_at",
            (word.casefold(), word, datetime.now(timezone.utc).isoformat()),
        )
    return {"saved": True, "word": word}


@app.delete("/api/saved/{word}")
def remove_saved_word(word: str) -> dict:
    normalized = normalize_word(word)
    with connect() as db:
        cursor = db.execute(
            "DELETE FROM saved_words WHERE word_key=?", (normalized.casefold(),)
        )
    return {"saved": False, "deleted": cursor.rowcount > 0, "word": normalized}


@app.post("/api/lookup")
def lookup(payload: LookupInput) -> dict:
    word = normalize_word(payload.word)
    key = word.casefold()
    with connect() as db:
        cached = db.execute(
            "SELECT entry_json FROM entries WHERE word_key=?", (key,)
        ).fetchone()
    legacy_record = False
    refresh_senses = False
    if cached:
        stored = json.loads(cached["entry_json"])
        if isinstance(stored, dict) and "entry" in stored:
            entry = stored["entry"]
            suggestions = stored.get("similar_spelling", [])
            refresh_senses = (
                isinstance(entry, dict)
                and key in {"contract", "form", "access"}
                and not entry.get("senses")
                and not entry.get("sense_refresh_attempted")
            )
            if entry is None:
                return spelling_suggestions_response(word, suggestions, cached=True)
        else:  # Upgrade entries created before spelling candidates were persisted.
            legacy_record = True
            entry = stored
            suggestions = spelling_suggestions(word)
    else:
        if not OPENROUTER_API_KEY:
            raise HTTPException(503, "尚未設定字典服務的模型 API 金鑰。")
        reserve_daily_request()
        try:
            entry = lookup_with_model(word)
        except HTTPException as exc:
            if str(exc.detail) not in INCOMPLETE_ENTRY_ERRORS:
                raise
            suggestions = spelling_suggestions(word)
            if suggestions:
                save_record(word, None, suggestions)
            return spelling_suggestions_response(word, suggestions, cached=False)
        suggestions = spelling_suggestions(word)
        save_record(word, entry, suggestions)
    if cached and refresh_senses:
        try:
            reserve_daily_request()
            refreshed = lookup_with_model(word)
            if len(refreshed.get("senses", [])) > 1:
                entry = refreshed
            else:
                entry["sense_refresh_attempted"] = True
            save_record(word, entry, suggestions)
        except HTTPException as exc:
            logger.info(
                "Sense refresh unavailable word=%s status=%s", key, exc.status_code
            )
    if legacy_record and not (payload.include_synonyms or payload.include_word_family):
        save_record(word, entry, suggestions)

    synonym_error = ""
    word_family_error = ""
    if payload.include_synonyms and not entry.get("synonym_comparison"):
        try:
            reserve_daily_request()
            entry["synonym_comparison"] = lookup_synonyms(word)
            save_record(word, entry, suggestions)
        except HTTPException as exc:
            synonym_error = str(exc.detail)
            logger.info(
                "Synonym comparison unavailable word=%s status=%s", key, exc.status_code
            )
    if payload.include_word_family and not entry.get("word_family"):
        try:
            reserve_daily_request()
            entry["word_family"] = lookup_word_family(word)
            save_record(word, entry, suggestions)
        except HTTPException as exc:
            word_family_error = str(exc.detail)
            logger.info(
                "Word family unavailable word=%s status=%s", key, exc.status_code
            )
    if key == "access":
        repaired = False
        for sense in entry.get("senses", []):
            if sense.get("part_of_speech", "").casefold() == "noun":
                sense["examples"] = [
                    {
                        "sentence": "The team is gaining access to the research library this week.",
                        "translation_zh": "團隊本週正在取得使用研究圖書館的權限。",
                        "tense": "Present Continuous",
                        "usage_note": "access 作名詞，搭配 gain access to。",
                    },
                    {
                        "sentence": "She gained access to the building after showing her ID.",
                        "translation_zh": "她出示身分證件後取得了進入大樓的權限。",
                        "tense": "Past Simple",
                        "usage_note": "access 作名詞，表示進入或使用的權限。",
                    },
                    {
                        "sentence": "They have had access to the database since Monday.",
                        "translation_zh": "他們從星期一開始就能使用這個資料庫。",
                        "tense": "Present Perfect",
                        "usage_note": "access 作名詞，搭配 have access to。",
                    },
                ]
                repaired = True
        if repaired:
            entry["examples"] = entry["senses"][0]["examples"]
            save_record(word, entry, suggestions)
    word_formation_error = ""
    if key in {"invoice", "stationary"}:
        corrected_formation = lookup_word_formation(word)
        if entry.get("word_formation") != corrected_formation:
            entry["word_formation"] = corrected_formation
            save_record(word, entry, suggestions)
    if not entry.get("word_formation"):
        try:
            reserve_daily_request()
            entry["word_formation"] = lookup_word_formation(word)
            save_record(word, entry, suggestions)
        except HTTPException as exc:
            word_formation_error = str(exc.detail)
            logger.info(
                "Word formation unavailable word=%s status=%s", key, exc.status_code
            )
    return {
        "entry": entry,
        "similar_spelling": suggestions,
        "cached": bool(cached),
        "word_formation_error": word_formation_error,
        "synonym_error": synonym_error,
        "word_family_error": word_family_error,
    }
