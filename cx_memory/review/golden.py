"""Golden cases: load, match a conversation to a case, and line up their turns."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_FILE = ROOT / "data" / "golden" / "golden_set.json"
SAMPLES_FILE = ROOT / "data" / "golden" / "sample_conversations.json"
DEMOS_FILE = ROOT / "data" / "golden" / "demos.json"
MATCH_MIN = 0.5
_STOP = set("a an the is are was to of for on in and or my me i you it do does what with your have can please hi".split())


def load_golden() -> list[dict]:
    return json.loads(GOLDEN_FILE.read_text())["cases"]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOP}


def similarity(a: str, b: str) -> float:
    x, y = _words(a), _words(b)
    if not x or not y:
        return float(a.strip().lower() == b.strip().lower())
    return len(x & y) / len(x | y)


def align(case: dict, turns: list[dict]) -> dict[int, int]:
    """{golden turn index: conversation turn index}, in order. Golden turns with no counterpart are left out."""
    out, start = {}, 0
    for gi, gt in enumerate(case["turns"]):
        best, best_s = None, MATCH_MIN
        for ci in range(start, len(turns)):
            s = similarity(gt["user"], turns[ci]["user"])
            if s > best_s or (s == best_s and best is None):
                best, best_s = ci, s
        if best is not None:
            out[gi], start = best, best + 1
    return out


def best_match(conv: dict, cases: list[dict], token_of) -> str | None:
    """Same customer, same channel, and most golden turns found in the conversation."""
    ranked = []
    for c in cases:
        if c["channel"] != conv["channel"] or token_of(c["customer_id"]) != conv["customer_token"]:
            continue
        found = align(c, conv["turns"])
        if 0 in found:
            sim = sum(similarity(c["turns"][g]["user"], conv["turns"][t]["user"]) for g, t in found.items())
            ranked.append((len(found) / len(c["turns"]), sim, c["id"]))
    return max(ranked)[2] if ranked else None
