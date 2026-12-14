from __future__ import annotations

import argparse
import json
import resource
import sqlite3
import tarfile
import time
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


def build(raw: Path, target: Path, cmu: Path) -> dict:
    started = time.perf_counter()
    target.parent.mkdir(parents=True, exist_ok=True)
    working = target.with_suffix(".building.sqlite3")
    working.unlink(missing_ok=True)
    db = sqlite3.connect(working)
    db.executescript("""
      CREATE TABLE source_manifest(source TEXT, version TEXT, license TEXT, attribution TEXT, data_types TEXT, locale TEXT, indexed_rows INTEGER, indexed_at TEXT);
      CREATE TABLE lexemes(word TEXT, pos TEXT, frequency INTEGER DEFAULT 0, PRIMARY KEY(word,pos));
      CREATE TABLE word_forms(form TEXT, base TEXT, pos TEXT, source TEXT, PRIMARY KEY(form,base,pos));
      CREATE TABLE derivations(source TEXT, target TEXT, relation TEXT, source_sense TEXT);
      CREATE INDEX derivation_source ON derivations(source);
      CREATE INDEX derivation_target ON derivations(target);
      CREATE TABLE pronunciations(word TEXT, variant INTEGER, phones TEXT, ipa TEXT, locale TEXT, PRIMARY KEY(word,variant));
      CREATE INDEX pronunciation_word ON pronunciations(word);
      CREATE TABLE phoneme_occurrences(phone TEXT, word TEXT, variant INTEGER, position INTEGER, phones TEXT, ipa TEXT);
      CREATE INDEX phoneme_occurrence_phone ON phoneme_occurrences(phone,word);
      CREATE TABLE engine_cache(cache_key TEXT PRIMARY KEY, payload_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    """)
    wordnet_rows = 0
    with tarfile.open(raw, "r:gz") as archive:
        members = {Path(m.name).name: m for m in archive.getmembers() if m.isfile()}
        for filename, pos in (
            ("data.noun", "n"),
            ("data.verb", "v"),
            ("data.adj", "a"),
            ("data.adv", "r"),
        ):
            member = members.get(filename)
            if not member:
                continue
            stream = archive.extractfile(member)
            for rawline in stream:
                line = rawline.decode("latin-1").strip()
                if not line or line.startswith(" ") or " | " not in line:
                    continue
                try:
                    data, _gloss = line.split(" | ", 1)
                    fields = data.split()
                    offset = fields[0]
                    word_count = int(fields[3], 16)
                    words = fields[4 : 4 + word_count * 2 : 2]
                    pointers_at = 4 + word_count * 2
                    pointer_count = int(fields[pointers_at])
                    ptrpos = pointers_at + 1
                    for word in words:
                        lemma = word.replace("_", " ").casefold()
                        db.execute(
                            "INSERT OR IGNORE INTO lexemes(word,pos) VALUES(?,?)",
                            (lemma, pos),
                        )
                        wordnet_rows += 1
                    for _ in range(pointer_count):
                        symbol, target_offset, target_pos, source_target = fields[
                            ptrpos : ptrpos + 4
                        ]
                        ptrpos += 4
                        if symbol != "+" or source_target == "0000":
                            continue
                        src_i = int(source_target[:2], 16) - 1
                        tgt_i = int(source_target[2:], 16) - 1
                        if src_i < len(words):
                            db.execute(
                                "INSERT INTO derivations(source,target,relation,source_sense) VALUES(?,?,?,?)",
                                (
                                    words[src_i].replace("_", " ").casefold(),
                                    target_offset + ":" + target_pos + ":" + str(tgt_i),
                                    "derivationally_related_form",
                                    offset + ":" + pos,
                                ),
                            )
                except (ValueError, IndexError):
                    continue
        for filename, pos in (
            ("noun.exc", "n"),
            ("verb.exc", "v"),
            ("adj.exc", "a"),
            ("adv.exc", "r"),
        ):
            member = members.get(filename)
            if not member:
                continue
            for rawline in archive.extractfile(member):
                bits = rawline.decode("latin-1").split()
                if len(bits) > 1:
                    for form in bits[1:]:
                        db.execute(
                            "INSERT OR IGNORE INTO word_forms(form,base,pos,source) VALUES(?,?,?,?)",
                            (
                                form.casefold(),
                                bits[0].casefold(),
                                pos,
                                "WordNet 3.1 exception",
                            ),
                        )
    # Resolve WordNet target offsets after all data files are indexed.
    offsets = {}
    with tarfile.open(raw, "r:gz") as archive:
        for member in archive.getmembers():
            name = Path(member.name).name
            if name not in {"data.noun", "data.verb", "data.adj", "data.adv"}:
                continue
            pos = {
                "data.noun": "n",
                "data.verb": "v",
                "data.adj": "a",
                "data.adv": "r",
            }[name]
            for rawline in archive.extractfile(member):
                line = rawline.decode("latin-1").strip()
                if not line or line.startswith(" "):
                    continue
                fields = line.split(" | ", 1)[0].split()
                if len(fields) < 5:
                    continue
                offset = fields[0]
                try:
                    count = int(fields[3], 16)
                    lemmas = fields[4 : 4 + count * 2 : 2]
                except ValueError:
                    continue
                offsets[(offset, pos)] = lemmas
    rows = db.execute("SELECT rowid, target FROM derivations").fetchall()
    for rowid, target_key in rows:
        try:
            off, pos, index = target_key.split(":")
            lemma = offsets[(off, pos)][int(index)].replace("_", " ").casefold()
            db.execute("UPDATE derivations SET target=? WHERE rowid=?", (lemma, rowid))
        except (ValueError, KeyError, IndexError):
            db.execute("DELETE FROM derivations WHERE rowid=?", (rowid,))
    # WordNet sense tag counts provide a modest frequency prior.
    try:
        with tarfile.open(raw, "r:gz") as sense_archive:
            sense_member = next(
                (
                    member
                    for member in sense_archive.getmembers()
                    if Path(member.name).name == "index.sense"
                ),
                None,
            )
            if sense_member:
                for rawline in sense_archive.extractfile(sense_member):
                    bits = rawline.decode("latin-1").split()
                    if len(bits) >= 4:
                        lemma = bits[0].rsplit("%", 1)[0].replace("_", " ").casefold()
                        try:
                            count = int(bits[-1])
                        except ValueError:
                            count = 0
                        db.execute(
                            "UPDATE lexemes SET frequency=frequency+? WHERE word=?",
                            (count, lemma),
                        )
    except Exception:
        pass
    cmu_count = 0
    with cmu.open(encoding="latin-1") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith(";;; "):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            token = parts[0]
            variant = 1
            if token.endswith(")") and "(" in token:
                base, suffix = token.rsplit("(", 1)
                token = base
                variant = int(suffix[:-1])
            word = token.casefold()
            phones = parts[1:]
            from vocabulary_engine import ipa_from_arpabet

            db.execute(
                "INSERT OR REPLACE INTO pronunciations(word,variant,phones,ipa,locale) VALUES(?,?,?,?,?)",
                (word, variant, " ".join(phones), ipa_from_arpabet(phones), "en-US"),
            )
            cmu_count += 1
            db.executemany(
                "INSERT INTO phoneme_occurrences(phone,word,variant,position,phones,ipa) VALUES(?,?,?,?,?,?)",
                [
                    (
                        phone.rstrip("012"),
                        word,
                        variant,
                        index,
                        " ".join(phones),
                        ipa_from_arpabet(phones),
                    )
                    for index, phone in enumerate(phones)
                ],
            )
    unique_lexemes = db.execute("SELECT COUNT(*) FROM lexemes").fetchone()[0]
    db.execute(
        "INSERT INTO source_manifest VALUES(?,?,?,?,?,?,?,datetime('now'))",
        (
            "Princeton WordNet",
            "3.1",
            "WordNet License 3.0; attribution and disclaimer required",
            "Princeton University; WordNet 3.1",
            "synsets, glosses, lexical relations, exceptions, tag counts",
            "en",
            unique_lexemes,
        ),
    )
    db.execute(
        "INSERT INTO source_manifest VALUES(?,?,?,?,?,?,?,datetime('now'))",
        (
            "CMU Pronouncing Dictionary",
            "Git commit 74790861f652b15e4ac49015a90074ad62a27690",
            "BSD 2-Clause",
            "Carnegie Mellon University; CMUdict contributors",
            "US English pronunciation; ARPAbet with stress",
            "en-US",
            cmu_count,
        ),
    )
    db.commit()
    db.execute("ANALYZE")
    db.commit()
    db.close()
    working.replace(target)
    return {
        "build_seconds": round(time.perf_counter() - started, 3),
        "index_bytes": target.stat().st_size,
        "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "wordnet_synset_lemma_occurrences": wordnet_rows,
        "wordnet_unique_lemma_pos_rows": unique_lexemes,
        "cmudict_pronunciations": cmu_count,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--cmu", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.raw, args.output, args.cmu), indent=2))
