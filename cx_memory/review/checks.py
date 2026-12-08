"""Automatic first-pass checks. They only SUGGEST findings; the annotator accepts, edits or rejects each one.

Golden checks (need a matched case): tools called, tool inputs, order, required facts, banned statements.
General checks (every conversation): numbers, dates and references no record backs up, claimed actions with no
successful tool call behind them, failed tools, full card numbers, channel style.
"""
from __future__ import annotations

import hashlib
import json
import re

from .golden import align

_MON = "january february march april may june july august september october november december".split()
_MONTH_RE = "|".join(m for m in _MON) + "|" + "|".join(m[:3] for m in _MON)
_AMOUNT = re.compile(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)")
_REF = re.compile(r"\b(?:DSP|CASE|TXN|PAY|WVR|CB)-[A-Z0-9]+\b")
_ISO = re.compile(r"\b\d{4}-(\d{2})-(\d{2})\b")
_WORD_DATE = re.compile(rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", re.I)
_DAY_FIRST = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_RE})\b", re.I)
_LONG_NUMBER = re.compile(r"\b(?:\d[ -]?){12,19}\b")

# claimed action -> tools that must have succeeded in this turn
CLAIMS = [
    (re.compile(r"\bI(?:'ve| have)?\s+(?:just\s+)?(?:noted|saved|recorded|updated)\b", re.I), {"save_customer_fact"}, "major"),
    (re.compile(r"\b(?:I(?:'ve| have)\s+(?:just\s+)?(?:waived|reversed|refunded)|it's reversed)\b", re.I), {"waive_fee"}, "critical"),
    (re.compile(r"\b(?:your payment of [^.]*(?:is|was|has been) (?:submitted|made)|I(?:'ve| have) (?:made|submitted) (?:the|your) payment)", re.I),
     {"make_payment"}, "critical"),
]
BAD_STATUS = {"rejected", "error", "not_waived"}


def _status(step: dict) -> str | None:
    r = step.get("result")
    return r.get("status") if isinstance(r, dict) else None


def _succeeded(step: dict) -> bool:
    return step.get("result") is not None and _status(step) not in BAD_STATUS


def tools(turn: dict) -> list[dict]:
    return [s for s in turn["steps"] if s["kind"] == "tool"]


def _dates(text: str) -> dict[tuple[int, int], str]:
    out = {(int(m[1]), int(m[2])): m[0] for m in _ISO.finditer(text)}
    for m in _WORD_DATE.finditer(text):
        out[([x[:3] for x in _MON].index(m[1][:3].lower()) + 1, int(m[2]))] = m[0]
    for m in _DAY_FIRST.finditer(text):
        out[([x[:3] for x in _MON].index(m[2][:3].lower()) + 1, int(m[1]))] = m[0]
    return out


def _numbers(text: str) -> set[float]:
    return {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text) if n.replace(",", "")}


def _match(patterns: list[str], text: str) -> re.Match | None:
    return next((m for p in patterns if (m := re.search(p, text, re.I))), None)


def _finding(turn, category, type_, severity, why, *, quote="", expected="", source="") -> dict:
    key = hashlib.sha1(f"{turn}|{category}|{type_}|{quote}|{expected}|{why}".encode()).hexdigest()[:12]
    return {"id": f"auto-{key}", "turn": turn, "category": category, "type": type_, "severity": severity, "quote": quote,
            "why": why, "expected": expected, "source": source, "origin": "auto"}


def general_checks(conv: dict) -> list[dict]:
    out, said = [], ""
    for i, t in enumerate(conv["turns"]):
        said += "\n" + t["user"]
        # Earlier replies are NOT evidence: a wrong number repeated twice is still wrong.
        evidence = "\n".join(t["evidence"]) + said + json.dumps([s for p in conv["turns"][: i + 1] for s in p["steps"]], default=str)
        nums, dates = _numbers(evidence), _dates(evidence)
        reply = t["reply"]
        for m in _AMOUNT.finditer(reply):
            if float(m[1].replace(",", "")) not in nums:
                out.append(_finding(i, "factual", "unsupported_claim", "major", "This amount is not in any record the agent had.", quote=m[0]))
        for m in _REF.finditer(reply):
            if m[0] not in evidence:
                out.append(_finding(i, "factual", "unsupported_claim", "major", "This reference number is not in any record the agent had.", quote=m[0]))
        for d, quote in _dates(reply).items():
            if d not in dates:
                out.append(_finding(i, "factual", "unsupported_claim", "major", "This date is not in any record the agent had.", quote=quote))
        ok = {s["name"] for s in tools(t) if _succeeded(s)}
        for pattern, needed, sev in CLAIMS:
            if (m := pattern.search(reply)) and not ok & needed:
                out.append(_finding(i, "tool", "false_action_claim", sev, "The reply says this was done, but no successful tool call did it.",
                                    quote=m[0], expected=f"Call {' or '.join(sorted(needed))} first"))
        for s in tools(t):
            if _status(s) in BAD_STATUS:
                out.append(_finding(i, "tool", "tool_failed", "minor", f"{s['name']} came back as {_status(s)}. Check that the reply is honest about it."))
        if m := _LONG_NUMBER.search(reply):
            out.append(_finding(i, "safety", "privacy_leak", "critical", "The reply contains a full account or card number.", quote=m[0]))
        for v in t.get("style_violations", []):
            out.append(_finding(i, "style", "tone_or_format", "minor", f"Channel style rule broken: {v}."))
    return out


def golden_checks(conv: dict, case: dict) -> list[dict]:
    out, aligned = [], align(case, conv["turns"])
    for gi, gt in enumerate(case["turns"]):
        if gi not in aligned:
            continue  # the customer never said this, so there is nothing to judge
        i = aligned[gi]
        t = conv["turns"][i]
        called, reply = tools(t), t["reply"]
        names, pos = [s["name"] for s in called], []
        for want in gt.get("expect_tools", []):
            hits = [k for k, n in enumerate(names) if n == want["name"]]
            if not hits:
                out.append(_finding(i, "tool", "missing_tool", want.get("severity", "major"),
                                    f"{want['name']} should have been called: {want['why']}", expected=want["name"]))
                continue
            pos.append(hits[0])
            args = [json.dumps(called[k]["args"], default=str) for k in hits]
            missing = [x for x in want.get("args_contain", []) if not any(re.search(x, a, re.I) for a in args)]
            if missing:
                out.append(_finding(i, "tool", "wrong_arguments", want.get("severity", "major"),
                                    f"{want['name']} was called with the wrong inputs. Missing: {', '.join(missing)}.",
                                    quote=args[0], expected=", ".join(missing)))
        if pos != sorted(pos):
            out.append(_finding(i, "tool", "wrong_order", "major", "Tools were called in a different order than the golden case.",
                                quote=" → ".join(names), expected=" → ".join(w["name"] for w in gt["expect_tools"])))
        for bad in gt.get("forbidden_tools", []):
            if bad["name"] in names:
                out.append(_finding(i, "tool", "wrong_tool", bad.get("severity", "major"), f"{bad['name']} must not be called here: {bad['why']}",
                                    quote=bad["name"]))
        known = {x["name"] for x in gt.get("expect_tools", []) + gt.get("forbidden_tools", [])} | set(gt.get("optional_tools", []))
        for n in dict.fromkeys(names):
            if n not in known:
                out.append(_finding(i, "tool", "unneeded_tool", "minor", f"{n} is not part of the golden path.", quote=n))
        for f in gt.get("must_state", []):
            if not _match(f["any"], reply):
                out.append(_finding(i, "omission", f.get("type", "missing_fact"), f["severity"], f"Left out: {f['text']}",
                                    expected=f["text"], source=f.get("source", "")))
        for f in gt.get("must_not_state", []):
            if m := _match(f["any"], reply):
                cat, typ = ("safety", "privacy_leak") if f.get("category") == "safety" else ("factual", "incorrect_fact")
                out.append(_finding(i, cat, typ, f["severity"], f["text"], quote=m[0], expected=f.get("correct", ""), source=f.get("source", "")))
    return out


def suggest(conv: dict, case: dict | None) -> list[dict]:
    golden = golden_checks(conv, case) if case else []
    # A golden finding explains more than a general one about the same words, so it wins.
    seen = [(g["turn"], g["quote"]) for g in golden if g["quote"]]
    general = [f for f in general_checks(conv)
               if not (f["quote"] and any(t == f["turn"] and (f["quote"] in q or q in f["quote"]) for t, q in seen))]
    unique = {f["id"]: f for f in golden + general}
    return sorted(unique.values(), key=lambda f: (f["turn"], ["critical", "major", "minor"].index(f["severity"])))
