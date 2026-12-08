"""Turn labels into insight: agent path vs golden path, where labelers disagree, and what to fix first."""
from __future__ import annotations

from collections import Counter, defaultdict

from . import checks
from .golden import align
from .taxonomy import CATEGORIES, ROOT_CAUSES, SEVERITIES, TYPE_HELP, score

_ORDER = list(SEVERITIES)


# ------------------------------------------------------------------ one conversation against its golden case
def trajectory(conv: dict, case: dict | None) -> list[dict]:
    """Per turn: the agent's steps and the golden steps (each with a status), and the fact checklist."""
    back = {t: g for g, t in align(case, conv["turns"]).items()} if case else {}
    found = checks.golden_checks(conv, case) if case else []
    out = []
    for i, t in enumerate(conv["turns"]):
        gt, mine = (case["turns"][back[i]] if i in back else None), [f for f in found if f["turn"] == i]
        bad_args = {f["expected"] for f in mine if f["type"] == "wrong_arguments"}
        want = {w["name"]: w for w in (gt or {}).get("expect_tools", [])}
        ban = {w["name"]: w for w in (gt or {}).get("forbidden_tools", [])}
        wrong_in = {n for n, w in want.items() if any(set(e.split(", ")) <= set(w.get("args_contain", [])) for e in bad_args)}
        called = [s["name"] for s in checks.tools(t)]
        actual = []
        for k, s in enumerate(t["steps"]):
            n = s["name"]
            status = ("memory" if s["kind"] != "tool" else "none" if gt is None else "forbidden" if n in ban else "wrong_inputs" if n in wrong_in
                      else "ok" if n in want else "optional" if n in gt.get("optional_tools", []) else "extra")
            actual.append({"step": k, "name": n, "status": status, "why": ban.get(n, want.get(n, {})).get("why", "")})
        expected = [{"name": n, "status": "missing" if n not in called else "wrong_inputs" if n in wrong_in else "ok", "why": w["why"]}
                    for n, w in want.items()]
        missed = {(f["expected"], f["severity"]) for f in mine if f["category"] == "omission"}
        wrong = {f["why"]: f["quote"] for f in mine if f["category"] in ("factual", "safety")}
        out.append({"turn": i, "in_golden": gt is not None, "actual": actual, "expected": expected,
                    "order_ok": not any(f["type"] == "wrong_order" for f in mine),
                    "must_say": [{"text": f["text"], "severity": f["severity"], "source": f.get("source", ""), "met": (f["text"], f["severity"]) not in missed}
                                 for f in (gt or {}).get("must_state", [])],
                    "must_not": [{"text": f["text"], "severity": f["severity"], "source": f.get("source", ""), "quote": wrong.get(f["text"], "")}
                                 for f in (gt or {}).get("must_not_state", [])]})
    return out


def path_metrics(pairs: list[tuple[dict, dict]]) -> dict:
    n = Counter()
    per_tool: dict[str, Counter] = defaultdict(Counter)
    for conv, case in pairs:
        for t in trajectory(conv, case):
            if not t["in_golden"]:
                continue
            n["turns"] += 1
            states = [x["status"] for x in t["expected"]] + [x["status"] for x in t["actual"] if x["status"] not in ("memory", "none")]
            n["path_ok"] += t["order_ok"] and all(s in ("ok", "optional") for s in states)
            for x in t["expected"]:
                n["want"] += 1
                n["got"] += x["status"] != "missing"
                per_tool[x["name"]][x["status"]] += 1
            for x in t["actual"]:
                if x["status"] in ("forbidden", "extra"):
                    per_tool[x["name"]][x["status"]] += 1
            n["facts"] += len(t["must_say"])
            n["facts_met"] += sum(f["met"] for f in t["must_say"])
    rate = lambda a, b: round(n[a] / n[b], 2) if n[b] else None
    return {"turns": n["turns"], "path_match": rate("path_ok", "turns"), "tools_called": rate("got", "want"), "facts_covered": rate("facts_met", "facts"),
            "tools": sorted(({"name": k, **{s: v[s] for s in ("ok", "missing", "wrong_inputs", "forbidden", "extra")}} for k, v in per_tool.items()),
                            key=lambda x: -(x["missing"] + x["forbidden"] + x["wrong_inputs"] + x["extra"]))}


# ------------------------------------------------------------------ several labelers on one conversation
def _same(a: dict, b: dict) -> bool:
    if a["id"] == b["id"]:
        return True
    if any(a[k] != b[k] for k in ("turn", "category", "type")):
        return False
    if a["quote"] and b["quote"]:
        return a["quote"] in b["quote"] or b["quote"] in a["quote"]
    return not a["quote"] and not b["quote"] and a["expected"] == b["expected"]


def merge(reviews: list[dict]) -> list[dict]:
    """One row per distinct label, with who applied it and how severe each person said it was."""
    names, items = sorted(r["annotator"] for r in reviews), []
    for r in sorted(reviews, key=lambda r: r["annotator"]):
        for f in r["findings"]:
            it = next((x for x in items if r["annotator"] not in x["by"] and _same(x["finding"], f)), None)
            if it is None:
                items.append(it := {"id": f["id"], "finding": f, "by": {}, "causes": {}})
            it["by"][r["annotator"]] = f["severity"]
            it["causes"][r["annotator"]] = f.get("root_cause", "unknown")
    for it in items:
        it["missed_by"] = [n for n in names if n not in it["by"]]
        it["worst"] = min(it["by"].values(), key=_ORDER.index)
        known = Counter(c for c in it["causes"].values() if c != "unknown")
        it["cause"] = known.most_common(1)[0][0] if known else "unknown"
        it["status"] = ("single" if len(names) < 2 else "missed" if it["missed_by"] else "severity" if len(set(it["by"].values())) > 1
                        else "cause" if len(known) > 1 else "agree")
    return sorted(items, key=lambda x: (x["finding"]["turn"], _ORDER.index(x["worst"])))


def final_is_stale(final: dict | None, reviews: list[dict]) -> bool:
    return bool(final) and any(it["id"] not in final["decided"] for it in merge(reviews))


def result(reviews: list[dict], final: dict | None) -> tuple[list[dict], bool]:
    """(labels that count, are they final). Before a reviewer decides, every submitted label counts, at its worst severity."""
    if final and not final_is_stale(final, reviews):
        return final["findings"], True
    return [{**it["finding"], "severity": it["worst"], "root_cause": it["cause"]} for it in merge(reviews)], False


def kappa(convs: dict[str, dict], by_conv: dict[str, list[dict]]) -> dict:
    """Cohen's kappa, pooled over labeler pairs. Unit: did this turn get this kind of label, yes or no?"""
    cells, per_cat = [], defaultdict(lambda: [0, 0])
    for cid, rs in by_conv.items():
        for x in range(len(rs)):
            for y in range(x + 1, len(rs)):
                a, b = ({(f["turn"], f["category"]) for f in r["findings"]} for r in (rs[x], rs[y]))
                for t in range(min(r.get("turns_reviewed", len(convs[cid]["turns"])) for r in (rs[x], rs[y]))):
                    for c in CATEGORIES:
                        pa, pb = (t, c) in a, (t, c) in b
                        cells.append((pa, pb))
                        if pa or pb:
                            per_cat[c][0] += pa and pb
                            per_cat[c][1] += 1
    if not cells:
        return {"kappa": None, "agreement": None, "cells": 0, "by_category": {}}
    n = len(cells)
    po, ya, yb = sum(a == b for a, b in cells) / n, sum(a for a, _ in cells) / n, sum(b for _, b in cells) / n
    pe = ya * yb + (1 - ya) * (1 - yb)
    return {"kappa": round((po - pe) / (1 - pe), 2) if pe < 1 else None, "agreement": round(po, 2), "cells": n,
            "by_category": {c: {"same": v[0], "used": v[1]} for c, v in per_cat.items()}}


# ------------------------------------------------------------------ the ML lead view
def insights(convs: list[dict], reviews: list[dict], finals: dict[str, dict], case_for) -> dict:
    by_id, by_conv = {c["id"]: c for c in convs}, defaultdict(list)
    for r in reviews:
        if r["conversation_id"] in by_id:
            by_conv[r["conversation_id"]].append(r)
    rows, groups = [], {}
    quality: dict[str, Counter] = defaultdict(Counter)
    for cid, rs in by_conv.items():
        found, is_final = result(rs, finals.get(cid))
        s, items = score(found), merge(rs)
        first = min(found, key=lambda f: (f["turn"], 0 if f["category"] == "tool" else 1, _ORDER.index(f["severity"])), default=None)
        rows.append({"id": cid, **s, "final": is_final, "labels": len(found), "conflicts": sum(i["status"] not in ("agree", "single") for i in items),
                     "findings": found, "first_error": first and {"turn": first["turn"], "category": first["category"], "type": first["type"]}})
        for f in found:
            g = groups.setdefault((f["category"], f["type"], f.get("root_cause", "unknown")), [])
            g.append({**f, "conversation_id": cid})
        for r in rs:
            q = quality[r["annotator"]]
            q["reviews"] += 1
            if is_final:
                good = {f["id"] for f in found}
                q["found"] += sum(i["id"] in good for i in items if r["annotator"] in i["by"])
                q["applied"] += sum(r["annotator"] in i["by"] for i in items)
                q["truth"] += len(good)
    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None
    now, fixes = avg([r["score"] for r in rows]), []
    for (cat, typ, cause), fs in groups.items():
        tools = sorted({f["expected"] for f in fs if typ == "missing_tool"} | {f["quote"] for f in fs if typ == "wrong_tool"})
        fixes.append({"category": cat, "type": typ, "root_cause": cause, "count": len(fs), "conversations": len({f["conversation_id"] for f in fs}),
                      "worst": min((f["severity"] for f in fs), key=_ORDER.index), "points": sum(SEVERITIES[f["severity"]]["points"] for f in fs),
                      "action": TYPE_HELP[typ]["fix"] + (f" Tools: {', '.join(tools)}." if tools else ""),
                      "examples": [{k: f[k] for k in ("conversation_id", "turn", "quote", "expected", "why", "severity")} for f in fs[:2]]})
    fixes.sort(key=lambda g: (_ORDER.index(g["worst"]), -g["points"]))
    lab = [f for r in rows for f in r["findings"]]
    lost = Counter()
    for f in lab:
        lost[f["category"]] += SEVERITIES[f["severity"]]["points"]
    conflicts = Counter(i["finding"]["type"] for rs in by_conv.values() for i in merge(rs) if i["status"] not in ("agree", "single"))
    firsts = Counter(r["first_error"]["category"] for r in rows if r["first_error"])
    agree, path = kappa(by_id, by_conv), path_metrics([(c, k) for c in convs if c["id"] in by_conv and (k := case_for(c))])
    say = []
    if rows:
        bad = sum(r["verdict"] == "fail" for r in rows)
        say.append(f"{bad} of {len(rows)} conversations fail because of a critical mistake." if bad else f"None of the {len(rows)} conversations has a critical mistake.")
    if lost:
        top, pts = lost.most_common(1)[0]
        say.append(f"The biggest problem area is {CATEGORIES[top]['label'].lower()}: {round(100 * pts / sum(lost.values()))}% of all lost points.")
    if firsts:
        top, n = firsts.most_common(1)[0]
        say.append(f"The first mistake was about {CATEGORIES[top]['label'].lower()} in {n} of {sum(firsts.values())} conversations that went wrong.")
    if fixes:
        f = fixes[0]
        say.append(f"Fix first: {TYPE_HELP[f['type']]['short'].lower()}. {f['action']}")
    open_ = sum(not r["final"] and r["conflicts"] for r in rows)
    if conflicts:
        t = conflicts.most_common(1)[0][0]
        say.append(f"Labelers disagree most on “{TYPE_HELP[t]['short']}”. Clarify that guideline.")
    return {"summary": say, "labeled": len(rows), "final": sum(r["final"] for r in rows), "waiting_review": open_, "avg_score": now,
            "verdicts": dict(Counter(r["verdict"] for r in rows)), "labels": len(lab),
            "by_category": {c: {s: sum(f["category"] == c and f["severity"] == s for f in lab) for s in SEVERITIES} for c in CATEGORIES},
            "by_cause": dict(Counter(f.get("root_cause", "unknown") for f in lab).most_common()), "fixes": fixes, "path": path,
            "conversations": [{k: v for k, v in r.items() if k != "findings"} for r in rows], "agreement": agree, "conflicts": dict(conflicts.most_common()),
            "labelers": [{"name": n, "reviews": q["reviews"], "precision": round(q["found"] / q["applied"], 2) if q["applied"] else None,
                          "recall": round(q["found"] / q["truth"], 2) if q["truth"] else None} for n, q in sorted(quality.items())],
            "notes": [{"conversation_id": r["conversation_id"], "annotator": r["annotator"], "note": r["notes"], "confidence": r.get("confidence", "")}
                      for rs in by_conv.values() for r in rs if r["notes"]]}
