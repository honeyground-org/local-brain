#!/usr/bin/env python3
"""Local reranker, step R0 — the arms measured on a frozen snapshot, before any model is involved.

The plan (2026-12-07) separates what a reranker changes from what a wider candidate pool changes:

    A     the scorecard's own path — `search.recall`, question only, k = hook.MAX_ITEMS + 2. This is the number
          `brain score` reports as "answer found (reading only 3)", so A must reproduce it.
    Amcp  the MCP `recall` an agent calls (question only, no terms): `server.call_tool(..., _measure=True)`,
          final rows captured. Learned synonyms and the two-lane union apply when the words are unsure.
    B     the pool a reranker would see: words POOL ∪ meaning POOL in the union's own order
          (`search.union` with its lane depth set to POOL), the first POOL direct rows.
    C     the same B candidates, ordered by a reranker. R0 ships only `identity`, which keeps B's order — a
          control: C must equal B question by question (no gain, no loss). R1 plugs in the local cross-encoder.

C − B is the reranker's own effect; B − A is the effect of the wider pool. They are never added together.

⛔ Runs on a ★snapshot★ (`--snapshot`, default under the brain's home): the live index keeps changing (the hook
   reindexes, the lexicon learns), and the local vector copy is forced so meaning reads the same frozen corpus.
   Nothing here writes to the live index. Per-question output (`--json`) holds the person's own questions —
   keep it outside the repository.

Usage:
    PYTHONPATH=. python3 tests/measure_local_rerank.py
    PYTHONPATH=. python3 tests/measure_local_rerank.py --arms A,Amcp,B,C --pool 50 --json /path/out.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

ARMS = ("A", "Amcp", "B", "C")
SEED = 20261207
CUTS = (1, 3, 10)


def _snapshot(path: str) -> str:
    """Point this process at a frozen copy of the index — made from the live one the first time."""
    from brain import evalinit, rerank, store
    os.environ.setdefault("BRAIN_CONFIG", store.default_config_path())
    os.environ.setdefault("BRAIN_EVAL_DIR", evalinit.eval_dir())
    os.environ.setdefault("BRAIN_LEDGER", rerank.ledger_path())
    # ⛔ The local embedding client reads its manifest from the brain's home — which is about to become the
    #    snapshot folder. Without this the meaning lane fails on every question (measured 2026-12-07: 57 of 57
    #    "no embedding engine"), and B and Amcp quietly become words-only.
    manifest = os.path.join(store.brain_home(), "embeddinggemma.json")
    if os.path.exists(manifest):
        os.environ.setdefault("BRAIN_EMBED_MANIFEST", manifest)
    os.environ["BRAIN_VECTOR_STORE"] = "sqlite"           # the local scan — the copy is what is measured
    os.environ["BRAIN_GRAPH_STORE"] = "sqlite"
    live = store.db_path()
    os.makedirs(path, exist_ok=True)
    os.environ["BRAIN_HOME"] = path
    copy = store.db_path()
    if not os.path.exists(copy):
        src, dst = sqlite3.connect(live), sqlite3.connect(copy)
        src.backup(dst)
        dst.close()
        src.close()
        print("snapshot taken: %s" % copy)
    return copy


def fingerprint(db: sqlite3.Connection) -> dict:
    """What the numbers were measured on — so two runs can be told apart before they are compared."""
    from brain import calibrate, textindex, vectors
    h = hashlib.sha256()
    for name, sha in db.execute("SELECT name, sha FROM docs ORDER BY name"):
        h.update(("%s\0%s\n" % (name, sha)).encode())
    try:
        commit = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"], capture_output=True,
                                text=True, encoding="utf-8", timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        commit = ""
    return {"docs": db.execute("SELECT count(*) FROM docs").fetchone()[0],
            "corpus_sha": h.hexdigest()[:16],
            "last_indexed": db.execute("SELECT max(indexed_at) FROM docs").fetchone()[0],
            "code": commit, "code_generation": calibrate.CODE_GENERATION,
            "tokenizer": textindex.TOKENIZER_VERSION, "vectors": vectors.model_tag()}


def cases() -> list:
    from brain import evalinit as _ei, scorecard
    with open(scorecard._short_json(), encoding="utf-8") as fh:
        ev = json.load(fh)
    return [(r["q"], r["gold"]) for r in ev.get("A_memory_needed", []) if isinstance(r, dict) and r.get("gold")]


def _direct(rows) -> list:
    return [r for r in rows if not r.get("related")]


def arm_A(db, q):
    from brain import hook, search
    return _direct(search.recall(db, q, k=hook.MAX_ITEMS + 2, log=False))


def arm_Amcp(db, q):
    from brain import server
    cap = []
    server.call_tool(db, "recall", {"query": q}, _measure=True, _capture=cap)
    return _direct(cap)


def arm_B(db, q, pool: int):
    """The candidates a reranker would be given, in the order the brain already has for them."""
    from brain import search
    saved = search.FUSE_POOL
    search.FUSE_POOL = pool
    try:
        wide = search.recall(db, q, k=pool, log=False, bridge=True)
        rows, why = search.union(db, q, wide, pool, extra_terms=list(search.last_bridged() or ()))
    finally:
        search.FUSE_POOL = saved
    return _direct(rows)[:pool], why


def identity(query: str, candidates: list) -> list:
    """The R0 reranker: one score per candidate that keeps the given order (higher is better)."""
    return [float(len(candidates) - i) for i in range(len(candidates))]


def rerank_with(scorer, query: str, candidates: list) -> list:
    """Order candidates by a scorer. ⛔ The candidate set never changes — a reranker only chooses among them;
    any malformed answer (wrong length, NaN) keeps the given order rather than mixing partial scores."""
    try:
        scores = scorer(query, candidates)
    except Exception:                                    # noqa: BLE001 — any failure keeps the given order
        return list(candidates)
    if not isinstance(scores, list) or len(scores) != len(candidates) or any(s != s for s in scores):
        return list(candidates)
    order = sorted(range(len(candidates)), key=lambda i: (-scores[i], i))
    return [candidates[i] for i in order]


def gold_rank(gold, names) -> int:
    """1-based rank of the first gold answer among names; 0 when absent."""
    from brain import evalinit as _ei
    for i, n in enumerate(names, 1):
        if _ei.gold_hit(gold, n):
            return i
    return 0


def summarise(ranks: list, pool: int) -> dict:
    n = len(ranks) or 1
    out = {"n": len(ranks)}
    for c in CUTS + (pool,):
        out["hit@%d" % c] = sum(1 for r in ranks if 0 < r <= c)
    out["mrr@10"] = round(sum(1.0 / r for r in ranks if 0 < r <= 10) / n, 4)
    return out


def paired_ci(a: list, b: list, cut: int = 3, rounds: int = 2000) -> tuple:
    """Bootstrap 95% interval of (hits of b − hits of a) at `cut`, over questions, fixed seed."""
    rng = random.Random(SEED)
    d = [(1 if 0 < y <= cut else 0) - (1 if 0 < x <= cut else 0) for x, y in zip(a, b)]
    if not d:
        return (0, 0)
    sums = sorted(sum(rng.choice(d) for _ in d) for _ in range(rounds))
    return (sums[int(0.025 * rounds)], sums[int(0.975 * rounds) - 1])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--pool", type=int, default=50)
    ap.add_argument("--snapshot", default="")
    ap.add_argument("--json", default="", help="per-question results (holds your own questions)")
    ap.add_argument("--allow-words-only", action="store_true",
                    help="measure even when the meaning lane is unavailable (otherwise that is an error)")
    a = ap.parse_args()
    from brain import store as _store
    snap = a.snapshot or os.path.join(_store.brain_home(), "measure", "local-rerank")
    _snapshot(snap)
    from brain import store
    db = store.connect()
    arms = [x for x in a.arms.split(",") if x]
    fp = fingerprint(db)
    # ⛔ ★A lane that fails is not a lane that found nothing★ — B and Amcp depend on meaning. Check it once, loudly.
    from brain import search as _search
    _m, why = _search.meaning(db, "probe", 1)
    fp["meaning"] = "ok" if not why else why
    if why and not a.allow_words_only:
        print("meaning lane unavailable: %s\n(set BRAIN_CONFIG to the config that chooses the embedding engine, "
              "or pass --allow-words-only)" % why, file=sys.stderr)
        return 2
    rows_out, ranks = [], {x: [] for x in arms}
    secs = {x: 0.0 for x in arms}
    gains, losses = [], []
    for q, gold in cases():
        rec = {"q": q, "gold": gold}
        b_rows = None
        for arm in arms:
            t0 = time.monotonic()
            if arm == "A":
                got = arm_A(db, q)
            elif arm == "Amcp":
                got = arm_Amcp(db, q)
            elif arm in ("B", "C"):
                if b_rows is None:
                    b_rows, why = arm_B(db, q, a.pool)
                    rec["B_meaning_error"] = why or ""
                got = b_rows if arm == "B" else rerank_with(identity, q, b_rows)
            else:
                raise SystemExit("unknown arm %s" % arm)
            secs[arm] += time.monotonic() - t0
            names = [r["name"] for r in got]
            rk = gold_rank(gold, names)
            ranks[arm].append(rk)
            rec[arm] = {"rank": rk, "top": names[:10]}
            if arm == "B":
                rec["B"]["candidates"] = [{"name": r["name"], "score": r.get("score")} for r in got]
        if "B" in arms and "C" in arms:
            b, c = rec["B"]["rank"], rec["C"]["rank"]
            if 0 < c <= 3 and not 0 < b <= 3:
                gains.append(q)
            if 0 < b <= 3 and not 0 < c <= 3:
                losses.append(q)
        rows_out.append(rec)
    failed = sum(1 for r in rows_out if r.get("B_meaning_error"))
    report = {"fingerprint": fp, "pool": a.pool, "snapshot": snap, "meaning_failed_questions": failed,
              "arms": {x: dict(summarise(ranks[x], a.pool), seconds=round(secs[x], 2)) for x in arms}}
    if "B" in arms and "C" in arms:
        report["C_vs_B"] = {"gained": len(gains), "lost": len(losses),
                            "hit@3_diff_ci95": paired_ci(ranks["B"], ranks["C"]),
                            "same_order_everywhere": all(r["B"]["top"] == r["C"]["top"] for r in rows_out)}
        hb, hp = report["arms"]["B"]["hit@3"], report["arms"]["B"]["hit@%d" % a.pool]
        report["B_choice_ratio"] = round(hb / hp, 3) if hp else None
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({"report": report, "questions": rows_out}, fh, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
