"""Deterministic local vocabulary search over WordNet 3.1 and CMUdict."""

from __future__ import annotations

import json
import hashlib
import sqlite3
import time
from functools import lru_cache
from pathlib import Path


ALGORITHM_VERSION = "local-v9"
RESULT_CACHE_VERSION = "phase2d-cache-v2"
ARPABET_IPA = {
    "AA": "ɑ",
    "AE": "æ",
    "AH": "ʌ",
    "AO": "ɔ",
    "AW": "aʊ",
    "AY": "aɪ",
    "B": "b",
    "CH": "tʃ",
    "D": "d",
    "DH": "ð",
    "EH": "ɛ",
    "ER": "ɝ",
    "EY": "eɪ",
    "F": "f",
    "G": "ɡ",
    "HH": "h",
    "IH": "ɪ",
    "IY": "i",
    "JH": "dʒ",
    "K": "k",
    "L": "l",
    "M": "m",
    "N": "n",
    "NG": "ŋ",
    "OW": "oʊ",
    "OY": "ɔɪ",
    "P": "p",
    "R": "ɹ",
    "S": "s",
    "SH": "ʃ",
    "T": "t",
    "TH": "θ",
    "UH": "ʊ",
    "UW": "u",
    "V": "v",
    "W": "w",
    "Y": "j",
    "Z": "z",
    "ZH": "ʒ",
}


def ipa_from_arpabet(phones: list[str]) -> str:
    result = []
    for phone in phones:
        stress = phone[-1:] if phone[-1:].isdigit() else ""
        base = phone[:-1] if stress else phone
        if stress == "1":
            result.append("ˈ")
        elif stress == "2":
            result.append("ˌ")
        result.append(ARPABET_IPA.get(base, ""))
    return "".join(result)


def damerau_levenshtein(source: str, target: str) -> tuple[int, list[dict]]:
    """Optimal-string-alignment distance and deterministic edit script."""
    a, b = source.casefold(), target.casefold()
    n, m = len(a), len(b)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    back = [[None] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        dp[i][0], back[i][0] = i, "delete"
    for j in range(1, m + 1):
        dp[0][j], back[0][j] = j, "insert"
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            if a[i - 1] == b[j - 1]:
                dp[i][j], back[i][j] = dp[i - 1][j - 1], "match"
            else:
                options = [
                    (dp[i - 1][j - 1] + 1, "substitute"),
                    (dp[i - 1][j] + 1, "delete"),
                    (dp[i][j - 1] + 1, "insert"),
                ]
                if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                    options.insert(0, (dp[i - 2][j - 2] + 1, "transpose"))
                dp[i][j], back[i][j] = min(options, key=lambda item: item[0])
    edits, i, j = [], n, m
    while i or j:
        op = back[i][j]
        if op == "match":
            i -= 1
            j -= 1
        elif op == "substitute":
            edits.append(
                {"type": op, "from": a[i - 1], "to": b[j - 1], "position": i - 1}
            )
            i -= 1
            j -= 1
        elif op == "transpose":
            edits.append(
                {
                    "type": op,
                    "from": a[i - 2 : i],
                    "to": b[j - 2 : j],
                    "position": i - 2,
                }
            )
            i -= 2
            j -= 2
        elif op == "delete":
            edits.append({"type": op, "from": a[i - 1], "position": i - 1})
            i -= 1
        else:
            edits.append({"type": op, "to": b[j - 1], "position": i})
            j -= 1
    edits.reverse()
    return dp[n][m], edits


def damerau_within(source: str, target: str, cutoff: int) -> bool:
    a, b = source.casefold(), target.casefold()
    if abs(len(a) - len(b)) > cutoff:
        return False
    previous_previous = None
    previous = list(range(len(b) + 1))
    for i, left in enumerate(a, 1):
        current = [i] + [cutoff + 1] * len(b)
        low, high = max(1, i - cutoff), min(len(b), i + cutoff)
        for j in range(low, high + 1):
            if left == b[j - 1]:
                current[j] = previous[j - 1]
            else:
                current[j] = min(
                    previous[j - 1] + 1, previous[j] + 1, current[j - 1] + 1
                )
                if (
                    i > 1
                    and j > 1
                    and previous_previous is not None
                    and left == b[j - 2]
                    and a[i - 2] == b[j - 1]
                ):
                    current[j] = min(current[j], previous_previous[j - 2] + 1)
        previous_previous, previous = previous, current
        if min(current[max(0, low - 1) : high + 1]) > cutoff:
            return False
    return previous[len(b)] <= cutoff


def phone_distance(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    previous = list(range(len(b) + 1))
    for i, left in enumerate(a, 1):
        current = [i]
        for j, right in enumerate(b, 1):
            current.append(
                min(current[-1] + 1, previous[j] + 1, previous[j - 1] + (left != right))
            )
        previous = current
    return previous[-1]


def longest_common_phone_segment(
    a: tuple[str, ...], b: tuple[str, ...]
) -> tuple[str, ...]:
    best = ()
    for i in range(len(a)):
        for j in range(len(b)):
            length = 0
            while (
                i + length < len(a)
                and j + length < len(b)
                and a[i + length] == b[j + length]
            ):
                length += 1
                if length > len(best):
                    best = a[i : i + length]
    return best


def phone_edit_script(a: tuple[str, ...], b: tuple[str, ...]) -> list[dict]:
    rows, cols = len(a), len(b)
    dp = [[0] * (cols + 1) for _ in range(rows + 1)]
    back = [[None] * (cols + 1) for _ in range(rows + 1)]
    for i in range(1, rows + 1):
        dp[i][0], back[i][0] = i, "delete"
    for j in range(1, cols + 1):
        dp[0][j], back[0][j] = j, "insert"
    for i in range(1, rows + 1):
        for j in range(1, cols + 1):
            if a[i - 1] == b[j - 1]:
                dp[i][j], back[i][j] = dp[i - 1][j - 1], "match"
            else:
                choices = [
                    (dp[i - 1][j - 1] + 1, "substitute"),
                    (dp[i - 1][j] + 1, "delete"),
                    (dp[i][j - 1] + 1, "insert"),
                ]
                dp[i][j], back[i][j] = min(choices, key=lambda item: item[0])
    edits, i, j = [], rows, cols
    while i or j:
        operation = back[i][j]
        if operation == "match":
            i -= 1
            j -= 1
        elif operation == "substitute":
            edits.append(
                {"type": operation, "from": a[i - 1], "to": b[j - 1], "position": i - 1}
            )
            i -= 1
            j -= 1
        elif operation == "delete":
            edits.append({"type": operation, "from": a[i - 1], "position": i - 1})
            i -= 1
        else:
            edits.append({"type": operation, "to": b[j - 1], "position": i})
            j -= 1
    return list(reversed(edits))


def inflection_pair(a: str, b: str) -> bool:
    short, long = sorted((a.casefold(), b.casefold()), key=len)
    if len(long) - len(short) > 4:
        return False
    patterns = {
        short + "s",
        short + "es",
        short + "ed",
        short + "d",
        short + "ing",
        short[:-1] + "ies" if short.endswith("y") else "",
        short[:-1] + "ied" if short.endswith("y") else "",
        short[:-1] + "ing" if short.endswith("e") else "",
        short[:-1] + "ed" if short.endswith("e") else "",
    }
    return long in patterns


class VocabularyEngine:
    def __init__(
        self,
        db_path: Path,
        groups_path: Path,
        page_default: int = 20,
        page_max: int = 100,
        cache_ttl_days: int = 30,
        cache_max_bytes: int = 50 * 1024 * 1024,
    ):
        self.db_path, self.groups_path = db_path, groups_path
        self.page_default, self.page_max = page_default, page_max
        self.cache_ttl_days = cache_ttl_days
        self.cache_max_bytes = cache_max_bytes
        self.cache_hits = 0
        self.cache_misses = 0
        self.cache_evictions = 0
        self.loaded_at = time.monotonic()
        self.groups = (
            json.loads(groups_path.read_text(encoding="utf-8"))
            if groups_path.exists()
            else []
        )

    def _db(self):
        db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2)
        db.row_factory = sqlite3.Row
        return db

    def _page(self, limit: int | None, offset: int) -> tuple[int, int]:
        return max(1, min(int(limit or self.page_default), self.page_max)), max(
            0, int(offset)
        )

    def _cached(
        self,
        kind: str,
        word: str,
        category: str,
        locale: str,
        limit: int,
        offset: int,
        compute,
    ):
        groups_version = hashlib.sha256(
            json.dumps(self.groups, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        material = f"{word.casefold()}|{category}|{locale}|{ALGORITHM_VERSION}|{RESULT_CACHE_VERSION}|WordNet-3.1|CMU-74790861|{groups_version}|{limit}|{offset}"
        key = hashlib.sha256(material.encode()).hexdigest()
        try:
            with self._db() as db:
                row = db.execute(
                    "SELECT payload_json FROM engine_cache WHERE cache_key=?", (key,)
                ).fetchone()
            if row:
                self.cache_hits += 1
                return json.loads(row["payload_json"])
        except sqlite3.Error:
            pass
        self.cache_misses += 1
        result = compute()
        result.setdefault("algorithm_version", ALGORITHM_VERSION)
        result.setdefault("source_data_version", "wordnet-3.1+cmu-74790861f652")
        try:
            with sqlite3.connect(self.db_path, timeout=2) as db:
                db.execute(
                    "INSERT OR REPLACE INTO engine_cache(cache_key,payload_json) VALUES(?,?)",
                    (key, json.dumps(result, ensure_ascii=False)),
                )
                before = db.total_changes
                db.execute(
                    "DELETE FROM engine_cache WHERE created_at < datetime('now', ?)",
                    (f"-{self.cache_ttl_days} days",),
                )
                db.execute(
                    "DELETE FROM engine_cache WHERE cache_key IN ("
                    "SELECT cache_key FROM (SELECT cache_key, "
                    "SUM(length(payload_json)) OVER (ORDER BY rowid DESC) AS running_bytes "
                    "FROM engine_cache) WHERE running_bytes > ?)",
                    (self.cache_max_bytes,),
                )
                self.cache_evictions += db.total_changes - before
        except sqlite3.Error:
            pass
        return result

    def status(self) -> dict:
        if not self.db_path.exists():
            return {"available": False, "source_data_version": "unknown"}
        with self._db() as db:
            manifest = [
                dict(row)
                for row in db.execute(
                    "SELECT source,version,locale,indexed_rows FROM source_manifest"
                )
            ]
            try:
                cache_metrics = dict(
                    db.execute(
                        "SELECT COUNT(*) AS cache_entries, COALESCE(SUM(length(payload_json)),0) AS cache_payload_bytes FROM engine_cache"
                    ).fetchone()
                )
            except sqlite3.Error:
                cache_metrics = {"cache_entries": 0, "cache_payload_bytes": 0}
        return {
            "available": True,
            "algorithm_version": ALGORITHM_VERSION,
            "sources": manifest,
            "index_bytes": self.db_path.stat().st_size,
            **cache_metrics,
            "cache_ttl_days": self.cache_ttl_days,
            "cache_max_bytes": self.cache_max_bytes,
            "cache_hits_since_start": self.cache_hits,
            "cache_misses_since_start": self.cache_misses,
            "cache_evictions_since_start": self.cache_evictions,
            "engine_uptime_seconds": round(time.monotonic() - self.loaded_at, 6),
        }

    @lru_cache(maxsize=1024)
    def _word_exists(self, word: str) -> bool:
        with self._db() as db:
            return (
                db.execute(
                    "SELECT 1 FROM lexemes WHERE word=? LIMIT 1", (word.casefold(),)
                ).fetchone()
                is not None
            )

    def morphology(
        self, term: str, kind: str, limit: int | None = None, offset: int = 0
    ) -> dict:
        term = term.strip().casefold()
        limit, offset = self._page(limit, offset)
        return self._cached(
            "morphology",
            term,
            kind,
            "en",
            limit,
            offset,
            lambda: self._morphology(term, kind, limit, offset),
        )

    def _morphology(self, term: str, kind: str, limit: int, offset: int) -> dict:
        if kind not in {"prefix", "root", "suffix", "word_family"}:
            raise ValueError("unsupported morphology kind")
        with self._db() as db:
            if kind == "root":
                groups = [
                    g
                    for g in self.groups
                    if g.get("morpheme_type", "root") == "root"
                    and (
                        g["key"].casefold() == term
                        or term in {word.casefold() for word in g["members"]}
                    )
                ]
                items = []
                seen_members = set()
                for group in groups:
                    for word in group["members"]:
                        if word.casefold() == term:
                            continue
                        member_key = (word.casefold(), group["key"].casefold())
                        if member_key in seen_members:
                            continue
                        seen_members.add(member_key)
                        items.append(
                            {
                                "word": word,
                                "kind": kind,
                                "morpheme": group["key"],
                                "analysis": group["gloss"],
                                "root": group["key"],
                                "modern_morphology": group.get(
                                    "modern_morphology", "unknown"
                                ),
                                "historical_etymology": group.get(
                                    "historical_etymology", "unverified"
                                ),
                                "source": group["source"],
                                "status": group.get("status", "unverified"),
                            }
                        )
            elif kind == "word_family":
                items = [
                    dict(row)
                    for row in db.execute(
                        "SELECT target AS word, MIN(relation) AS kind, MIN(source_sense) AS source_sense FROM derivations WHERE source=? AND target<>? GROUP BY target ORDER BY word LIMIT ? OFFSET ?",
                        (term, term, limit + 1, offset),
                    )
                ]
                has_more = len(items) > limit
                items = items[:limit]
                return {
                    "term": term,
                    "kind": kind,
                    "results": [
                        dict(
                            i,
                            source="WordNet 3.1",
                            status="unverified",
                            evidence="derivational pointer",
                        )
                        for i in items
                    ],
                    "offset": offset,
                    "limit": limit,
                    "has_more": has_more,
                    "status": "completed" if items else "completed_empty",
                }
            else:
                op = "starts with" if kind == "prefix" else "ends with"
                sqlop = "LIKE ?"
                pattern = term + "%" if kind == "prefix" else "%" + term
                rows = db.execute(
                    f"SELECT word, pos, frequency FROM lexemes WHERE word {sqlop} ORDER BY frequency DESC, word LIMIT ? OFFSET ?",
                    (pattern, limit + 1, offset),
                ).fetchall()
                has_more = len(rows) > limit
                rows = rows[:limit]
                items = [
                    {
                        "word": row["word"],
                        "kind": kind,
                        "matched_form": term,
                        "analysis": "spelling match only; morpheme status unknown",
                        "pos": row["pos"],
                        "frequency": row["frequency"],
                        "status": "unverified",
                        "evidence": op,
                        "source": "WordNet 3.1",
                    }
                    for row in rows
                ]
                return {
                    "term": term,
                    "kind": kind,
                    "results": items,
                    "offset": offset,
                    "limit": limit,
                    "has_more": has_more,
                    "status": "completed" if items else "completed_empty",
                }
        items.sort(key=lambda item: (item["word"] != term, item["word"]))
        return {
            "term": term,
            "kind": kind,
            "results": items[offset : offset + limit],
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < len(items),
            "status": "completed" if items else "unknown",
        }

    def spelling(self, word: str, limit: int | None = None, offset: int = 0) -> dict:
        word = word.casefold().strip()
        limit, offset = self._page(limit, offset)
        full = self.spelling_all(word)
        result = dict(full)
        result["results"] = full.get("results", [])[offset : offset + limit]
        result["offset"] = offset
        result["limit"] = limit
        result["has_more"] = offset + limit < full.get("total", 0)
        return result

    def spelling_all(self, word: str) -> dict:
        word = word.casefold().strip()
        return self._cached(
            "spelling",
            word,
            "spelling",
            "en",
            0,
            0,
            lambda: self._spelling(word, 1_000_000, 0),
        )

    def _spelling(self, word: str, limit: int, offset: int) -> dict:
        if not self._word_exists(word):
            return {
                "word": word,
                "results": [],
                "offset": offset,
                "limit": limit,
                "has_more": False,
                "status": "unknown",
            }
        max_distance = 1 if len(word) <= 5 else 2
        candidates = []
        with self._db() as db:
            rows = db.execute(
                "SELECT word, MIN(frequency) frequency, GROUP_CONCAT(DISTINCT pos) pos FROM lexemes WHERE instr(word,' ')=0 AND length(word) BETWEEN ? AND ? AND word<>? GROUP BY word",
                (max(1, len(word) - 2), len(word) + 2, word),
            )
            for row in rows:
                candidate = row["word"]
                if not damerau_within(word, candidate, max_distance):
                    continue
                distance, edits = damerau_levenshtein(word, candidate)
                if distance > max_distance:
                    continue
                normalized = distance / max(len(word), len(candidate), 1)
                derived = db.execute(
                    "SELECT 1 FROM derivations WHERE (source=? AND target=?) OR (source=? AND target=?) LIMIT 1",
                    (word, candidate, candidate, word),
                ).fetchone()
                inflection = db.execute(
                    "SELECT 1 FROM word_forms WHERE (form=? AND base=?) OR (form=? AND base=?) LIMIT 1",
                    (word, candidate, candidate, word),
                ).fetchone()
                candidates.append(
                    {
                        "word": candidate,
                        "distance": distance,
                        "normalized_distance": round(normalized, 4),
                        "edits": edits,
                        "classification": "inflection"
                        if inflection or inflection_pair(word, candidate)
                        else "derivative"
                        if derived
                        else "confusable",
                        "valid_word": True,
                        "pos": row["pos"],
                        "frequency": row["frequency"],
                        "source": "WordNet 3.1",
                        "status": "unverified",
                        "learning_value": round(
                            (1 - normalized) * min(1.0, 0.55 + len(word) * 0.04), 4
                        ),
                    }
                )
        candidates.sort(
            key=lambda item: (
                -item["learning_value"],
                item["normalized_distance"],
                item["word"],
            )
        )
        selected = candidates[offset : offset + limit]
        return {
            "word": word,
            "results": selected,
            "offset": offset,
            "limit": limit,
            "total": len(candidates),
            "has_more": offset + limit < len(candidates),
            "status": "completed",
        }

    def phonetics(
        self,
        word: str,
        category: str = "all",
        locale: str = "en-US",
        limit: int | None = None,
        offset: int = 0,
    ) -> dict:
        word, limit, offset = word.casefold().strip(), *self._page(limit, offset)
        full = self.phonetics_all(word, "all", locale)
        if category != "all":
            full = dict(full)
            full["results"] = [
                item
                for item in full.get("results", [])
                if category in item.get("categories", [])
            ]
            full["total"] = len(full["results"])
            full["category"] = category
        page = dict(full)
        page["results"] = full.get("results", [])[offset : offset + limit]
        page["offset"] = offset
        page["limit"] = limit
        page["has_more"] = offset + limit < full.get("total", 0)
        return page

    def phonetics_all(
        self, word: str, category: str = "all", locale: str = "en-US"
    ) -> dict:
        word = word.casefold().strip()
        return self._cached(
            "phonetics",
            word,
            category,
            locale,
            0,
            0,
            lambda: self._phonetics(word, category, locale, 1_000_000, 0),
        )

    def compare_pronunciations(self, words: list[str], locale: str = "en-US") -> dict:
        normalized = list(dict.fromkeys(word.casefold().strip() for word in words))
        if locale != "en-US":
            return {
                "locale": locale,
                "source": "unknown",
                "variants": {},
                "pairs": [],
                "status": "unknown",
            }
        variants = {}
        with self._db() as db:
            for word in normalized:
                rows = db.execute(
                    "SELECT phones,ipa,variant FROM pronunciations WHERE word=? ORDER BY variant",
                    (word,),
                ).fetchall()
                variants[word] = [
                    {
                        "phones": row["phones"].split(),
                        "ipa": row["ipa"],
                        "variant": row["variant"],
                        "stress": [
                            {"position": i, "level": int(phone[-1])}
                            for i, phone in enumerate(row["phones"].split())
                            if phone[-1:].isdigit()
                        ],
                        "locale": "en-US",
                        "source": "CMUdict (ARPAbet converted deterministically to IPA)",
                        "status": "unverified",
                    }
                    for row in rows
                ]
        pairs = []
        for index, left_word in enumerate(normalized):
            for right_word in normalized[index + 1 :]:
                left_variants, right_variants = (
                    variants[left_word],
                    variants[right_word],
                )
                if not left_variants or not right_variants:
                    pairs.append(
                        {
                            "left": left_word,
                            "right": right_word,
                            "status": "unknown",
                            "source": "unknown",
                        }
                    )
                    continue
                options = []
                for left in left_variants:
                    a = tuple(phone.rstrip("012") for phone in left["phones"])
                    for right in right_variants:
                        b = tuple(phone.rstrip("012") for phone in right["phones"])
                        options.append((phone_distance(a, b), left, right, a, b))
                distance, left, right, a, b = min(
                    options,
                    key=lambda item: (item[0], item[1]["variant"], item[2]["variant"]),
                )
                pairs.append(
                    {
                        "left": left_word,
                        "right": right_word,
                        "status": "unverified",
                        "left_variant": left["variant"],
                        "right_variant": right["variant"],
                        "left_ipa": left["ipa"],
                        "right_ipa": right["ipa"],
                        "left_stress": left["stress"],
                        "right_stress": right["stress"],
                        "distance": distance,
                        "difference": phone_edit_script(a, b),
                        "stress_difference": left["stress"] != right["stress"],
                        "source": "CMUdict (ARPAbet converted deterministically to IPA)",
                    }
                )
        return {
            "locale": locale,
            "source": "CMUdict (ARPAbet converted deterministically to IPA)",
            "variants": variants,
            "pairs": pairs,
            "status": "completed",
        }

    def _phonetics(
        self, word: str, category: str, locale: str, limit: int, offset: int
    ) -> dict:
        if locale != "en-US":
            return {
                "word": word,
                "category": "unknown",
                "results": [],
                "status": "unknown",
                "reason": "本機音素來源僅涵蓋 en-US。",
                "pronunciation_variants": [],
                "offset": offset,
                "limit": limit,
                "has_more": False,
            }
        with self._db() as db:
            forms = db.execute(
                "SELECT phones, ipa, variant FROM pronunciations WHERE word=?", (word,)
            ).fetchall()
            source_pos = [
                row["pos"]
                for row in db.execute(
                    "SELECT DISTINCT pos FROM lexemes WHERE word=? ORDER BY pos",
                    (word,),
                )
            ]
            if not forms:
                return {
                    "word": word,
                    "category": "unknown",
                    "results": [],
                    "status": "unknown",
                    "reason": "CMUdict 無此詞的可靠音素資料。",
                    "pronunciation_variants": [],
                    "offset": offset,
                    "limit": limit,
                    "has_more": False,
                }
            sources = [tuple(row["phones"].split()) for row in forms]
            source_bases = [tuple(p.rstrip("012") for p in src) for src in sources]
            source_primary_patterns = []
            for src, base in zip(sources, source_bases):
                primary_stress = next(
                    (i for i, phone in enumerate(src) if phone.endswith("1")), None
                )
                source_primary_patterns.append(
                    base[primary_stress:] if primary_stress is not None else ()
                )
            source_patterns = [
                {
                    base[i : i + n]
                    for n in range(3, min(len(base), 6) + 1)
                    for i in range(len(base) - n + 1)
                }
                for base in source_bases
            ]
            # Query same phoneme signatures and final-stress rhyme buckets; bounded set is deterministic.
            phones_for_candidates = sorted(
                {p.rstrip("012") for src in sources for p in src}
            )
            placeholders = ",".join("?" for _ in phones_for_candidates)
            rows = db.execute(
                "SELECT p.word,p.phones,p.ipa,p.variant,GROUP_CONCAT(DISTINCT l.pos) AS pos,MAX(l.frequency) AS frequency FROM phoneme_occurrences p "
                "JOIN lexemes l ON l.word=p.word WHERE p.word<>? AND p.phone IN ("
                + placeholders
                + ") GROUP BY p.word,p.phones,p.ipa,p.variant "
                "ORDER BY p.word,p.variant",
                (word, *phones_for_candidates),
            ).fetchall()
            results, seen = [], set()
            for row in rows:
                candidate = row["word"]
                phones = tuple(row["phones"].split())
                matched_categories, diff = set(), None
                right = tuple(p.rstrip("012") for p in phones)
                best_phone_distance = max(len(source_bases[0]), len(right)) + 1
                best_shared_segment = ()
                primary_pattern_match = ()
                candidate_patterns = None
                for src, left, patterns, primary_pattern in zip(
                    sources, source_bases, source_patterns, source_primary_patterns
                ):
                    best_phone_distance = min(
                        best_phone_distance, phone_distance(left, right)
                    )
                    shared_segment = longest_common_phone_segment(left, right)
                    if len(shared_segment) > len(best_shared_segment):
                        best_shared_segment = shared_segment
                    if len(primary_pattern) >= 3 and len(primary_pattern) > len(
                        primary_pattern_match
                    ):
                        if any(
                            right[i : i + len(primary_pattern)] == primary_pattern
                            for i in range(len(right) - len(primary_pattern) + 1)
                        ):
                            primary_pattern_match = primary_pattern
                    if left == right:
                        matched_categories.add("homophone")
                    if len(left) == len(right):
                        mismatches = [
                            (i, a, b)
                            for i, (a, b) in enumerate(zip(left, right))
                            if a != b
                        ]
                        if len(mismatches) == 1:
                            matched_categories.add("minimal_pair")
                            diff = [
                                {"position": i, "from": a, "to": b}
                                for i, a, b in mismatches
                            ]
                    stress_idx = max(
                        (i for i, p in enumerate(src) if p.endswith("1")), default=-1
                    )
                    stress_idx2 = max(
                        (i for i, p in enumerate(phones) if p.endswith("1")), default=-1
                    )
                    if (
                        stress_idx >= 0
                        and stress_idx2 >= 0
                        and left[stress_idx:] == right[stress_idx2:]
                    ):
                        matched_categories.add("rhyme")
                    if phone_distance(left, right) <= 2:
                        matched_categories.add("near_sound")
                    if candidate_patterns is None:
                        candidate_patterns = {
                            right[i : i + n]
                            for n in range(3, min(len(right), 6) + 1)
                            for i in range(len(right) - n + 1)
                        }
                    if patterns.intersection(candidate_patterns):
                        matched_categories.add("sound_pattern")
                if primary_pattern_match:
                    # For teaching common stress-bearing endings (e.g. -ation),
                    # prefer that bounded pattern over a longer incidental overlap.
                    best_shared_segment = primary_pattern_match
                variant_key = (candidate, row["variant"])
                if (
                    matched_categories
                    and (category == "all" or category in matched_categories)
                    and variant_key not in seen
                ):
                    seen.add(variant_key)
                    if diff is None and matched_categories & {
                        "near_sound",
                        "minimal_pair",
                    }:
                        diff = phone_edit_script(source_bases[0], right)
                    priority = (
                        "homophone",
                        "minimal_pair",
                        "rhyme",
                        "near_sound",
                        "sound_pattern",
                    )
                    subtype = next(
                        item for item in priority if item in matched_categories
                    )
                    if category in matched_categories:
                        subtype = category
                    vowels = {
                        "AA",
                        "AE",
                        "AH",
                        "AO",
                        "AW",
                        "AY",
                        "EH",
                        "ER",
                        "EY",
                        "IH",
                        "IY",
                        "OW",
                        "OY",
                        "UH",
                        "UW",
                    }
                    vowel_change = (
                        any(
                            edit.get("type") == "substitute"
                            and edit.get("from") in vowels
                            and edit.get("to") in vowels
                            for edit in (diff or [])
                        )
                        and len(diff or []) == 1
                    )
                    results.append(
                        {
                            "word": candidate,
                            "category": subtype,
                            "categories": sorted(matched_categories),
                            "phones": list(phones),
                            "shared_phones": list(best_shared_segment),
                            "teaching_pattern": list(primary_pattern_match),
                            "ipa": row["ipa"],
                            "pronunciation_variant": row["variant"],
                            "locale": "en-US",
                            "stress": [
                                i
                                for i, p in enumerate(phones)
                                if p.endswith(("1", "2"))
                            ],
                            "difference": diff,
                            "vowel_minimal_pair": vowel_change,
                            "phone_distance": best_phone_distance,
                            "source": "CMUdict",
                            "part_of_speech": row["pos"],
                            "frequency": row["frequency"],
                            "source_sense": "not_provided_by_cmudict",
                            "status": "unverified",
                            "evidence": "ARPAbet deterministic comparison; Sound Pattern denotes shared segment only",
                        }
                    )
        results.sort(
            key=lambda item: (
                item["category"] if category == "all" else "",
                not item.get("vowel_minimal_pair", False)
                if category in {"near_sound", "minimal_pair"}
                else False,
                item["phone_distance"]
                if category in {"near_sound", "minimal_pair"}
                else 0,
                -item.get("frequency", 0),
                item["word"],
            )
        )
        return {
            "word": word,
            "part_of_speech": source_pos,
            "source_sense": "not_provided_by_cmudict; pronunciation match is word-level",
            "category": category,
            "pronunciation_variants": [
                {
                    "phones": row["phones"].split(),
                    "ipa": row["ipa"],
                    "variant": row["variant"],
                    "locale": "en-US",
                    "source": "CMUdict (ARPAbet converted deterministically to IPA)",
                    "status": "unverified",
                }
                for row in forms
            ],
            "results": results[offset : offset + limit],
            "total": len(results),
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < len(results),
            "status": "completed" if results else "completed_empty",
        }
