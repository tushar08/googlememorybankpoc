"""RAG answer QA: a labeler checks each answer against the chunks that were retrieved for it.

Per turn the labeler marks the intent, how useful each chunk was, whether each claim in the answer is backed by
the chunks, and whether the answer covers what it had to. Labels are compared with an answer key after submitting.
PoC note: names are typed in, not authenticated.
"""
from __future__ import annotations

import copy
import json
from collections import Counter, defaultdict
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .golden import ROOT
from .taxonomy import SEVERITIES

TAXONOMY_FILE = ROOT / "data" / "golden" / "intent_taxonomy.json"
FLOWS_FILE = ROOT / "data" / "golden" / "rag_conversations.json"
VERDICTS = {
    "supported": {"label": "Supported", "help": "A chunk says this."},
    "contradicted": {"label": "Contradicted", "help": "A chunk says something different. This is a factual error."},
    "unsupported": {"label": "Not in sources", "help": "No chunk says this. The answer made it up (hallucination)."},
    "bad_source": {"label": "Bad source", "help": "It comes from a chunk that should not have been used: out of date, off topic or another customer's."},
    "no_claim": {"label": "No fact", "help": "A greeting or an action, with nothing to check."},
}
RELEVANCE = {
    "relevant": {"label": "Relevant", "help": "Needed to answer this turn."},
    "not_relevant": {"label": "Off topic", "help": "About something else."},
    "outdated": {"label": "Out of date", "help": "Was true once, not now."},
    "other_customer": {"label": "Other customer", "help": "Belongs to someone else. Always critical if used."},
}
COVERAGE = {"covered": "Covered", "partly": "Partly", "missing": "Missing"}
PASS_MARK = 80
CAUSES = {"made_up": "Answer made it up", "contradicted": "Answer contradicted its sources", "ignored": "Answer left out a retrieved fact",
          "bad_chunk": "Retrieval returned a bad chunk that was used", "not_retrieved": "Retrieval did not find a needed fact"}
FIX = {"made_up": "Tell the model to answer only from the chunks, and block numbers, names and references that no chunk has.",
       "contradicted": "Add a check that compares status, amounts and dates in the answer with the chunks before sending.",
       "ignored": "Give each intent a list of facts the answer must include.",
       "bad_chunk": "Filter chunks by customer and date before ranking, and drop chunks for other products.",
       "not_retrieved": "Add the missing source to the index, or retrieve by intent as well as by words."}

router = APIRouter(prefix="/review/rag")


def taxonomy() -> list[dict]:
    return json.loads(TAXONOMY_FILE.read_text())["intents"]


def _data() -> dict:
    return json.loads(FLOWS_FILE.read_text())


def flows() -> list[dict]:
    return _data()["conversations"]


def flow(cid: str) -> dict:
    f = next((f for f in flows() if f["id"] == cid), None)
    if f is None:
        raise HTTPException(404, "unknown conversation")
    return f


def without_key(f: dict) -> dict:
    f = copy.deepcopy(f)
    for t in f["turns"]:
        t.pop("key_intent")
        for c in t["chunks"]:
            c.pop("key")
        for c in t["claims"]:
            c.pop("key")
        for p in t["points"]:
            p.pop("in_chunk")
    return f


def key_labels(f: dict) -> dict:
    """The answer key in the same shape as a labeler's labels."""
    return {"turns": {str(i): {"intent": t["key_intent"], "chunks": {c["id"]: c["key"] for c in t["chunks"]},
                               "claims": {str(k): {"verdict": c["key"]["verdict"], "chunk": c["key"]["chunk"], "severity": c["key"]["severity"]}
                                          for k, c in enumerate(t["claims"])},
                               "points": {str(k): "covered" if _covered(f, i, k) else "missing" for k in range(len(t["points"]))}, "note": ""}
                      for i, t in enumerate(f["turns"])}}


def _covered(f: dict, i: int, k: int) -> bool:
    """In the key, a point is covered when a supported claim cites the chunk the point comes from."""
    t, p = f["turns"][i], f["turns"][i]["points"][k]
    return bool(p["in_chunk"]) and any(c["key"]["verdict"] == "supported" and c["key"]["chunk"] == p["in_chunk"] for c in t["claims"])


# ------------------------------------------------------------------ scoring
def turn_score(t: dict, lab: dict) -> dict:
    claims = [c for c in lab["claims"].values() if c["verdict"] != "no_claim"]
    issues = [c["severity"] or "major" for c in claims if c["verdict"] != "supported"]
    cover = [lab["points"].get(str(k), "missing") for k in range(len(t["points"]))]
    issues += [t["points"][k]["severity"] if v == "missing" else "minor" for k, v in enumerate(cover) if v != "covered"]
    used = [lab["chunks"].get(c["id"]) for c in t["chunks"]]
    n = len(claims)
    return {"claims": n, "supported": sum(c["verdict"] == "supported" for c in claims), "contradicted": sum(c["verdict"] == "contradicted" for c in claims),
            "made_up": sum(c["verdict"] in ("unsupported", "bad_source") for c in claims),
            "completeness": round(sum({"covered": 1, "partly": .5}.get(v, 0) for v in cover) / len(cover), 2) if cover else 1.0,
            "chunks": len(used), "relevant": sum(u == "relevant" for u in used), "issues": issues}


def conv_score(f: dict, labels: dict) -> dict:
    per = [turn_score(t, labels["turns"][str(i)]) for i, t in enumerate(f["turns"])]
    issues = [s for p in per for s in p["issues"]]
    pts = max(0, 100 - sum(SEVERITIES[s]["points"] for s in issues))
    claims = sum(p["claims"] for p in per)
    return {"score": pts, "verdict": "fail" if "critical" in issues else "pass" if pts >= PASS_MARK else "needs_work",
            "factual_accuracy": round(sum(p["supported"] for p in per) / claims, 2) if claims else None,
            "hallucination_rate": round(sum(p["made_up"] for p in per) / claims, 2) if claims else None,
            "completeness": round(sum(p["completeness"] for p in per) / len(per), 2), "turns": per}


def causes(f: dict, labels: dict) -> list[dict]:
    """Why each problem happened, worked out from the labels: generation or retrieval."""
    out = []
    for i, t in enumerate(f["turns"]):
        lab, ids = labels["turns"][str(i)], {c["id"] for c in t["chunks"]}
        for k, c in lab["claims"].items():
            v = c["verdict"]
            if v in ("unsupported", "contradicted", "bad_source"):
                cause = {"unsupported": "made_up", "contradicted": "contradicted", "bad_source": "bad_chunk"}[v]
                out.append({"turn": i, "cause": cause, "severity": c["severity"] or "major", "text": t["claims"][int(k)]["text"]})
        for k, v in lab["points"].items():
            if v != "covered":
                p = t["points"][int(k)]
                out.append({"turn": i, "cause": "ignored" if p["in_chunk"] in ids else "not_retrieved",
                            "severity": p["severity"] if v == "missing" else "minor", "text": p["text"]})
    return out


def compare(f: dict, labels: dict) -> list[dict]:
    """Every place where the labeler and the answer key differ, with the key's reason."""
    key, out = key_labels(f), []
    for i, t in enumerate(f["turns"]):
        mine, right = labels["turns"][str(i)], key["turns"][str(i)]
        if mine["intent"] != right["intent"]:
            out.append({"turn": i, "what": "intent", "item": t["user"], "yours": mine["intent"], "key": right["intent"], "why": "See the taxonomy examples."})
        for c in t["chunks"]:
            if mine["chunks"].get(c["id"]) != c["key"]:
                out.append({"turn": i, "what": "chunk", "item": f"{c['id']}: {c['text']}", "yours": mine["chunks"].get(c["id"]), "key": c["key"], "why": RELEVANCE[c["key"]]["help"]})
        for k, c in enumerate(t["claims"]):
            m = mine["claims"].get(str(k), {})
            if m.get("verdict") != c["key"]["verdict"]:
                out.append({"turn": i, "what": "claim", "item": c["text"], "yours": m.get("verdict"), "key": c["key"]["verdict"], "why": c["key"]["why"] or VERDICTS[c["key"]["verdict"]]["help"]})
            elif c["key"]["severity"] and m.get("severity") != c["key"]["severity"]:
                out.append({"turn": i, "what": "severity", "item": c["text"], "yours": m.get("severity"), "key": c["key"]["severity"], "why": c["key"]["why"]})
        for k, p in enumerate(t["points"]):
            if mine["points"].get(str(k)) != right["points"][str(k)]:
                out.append({"turn": i, "what": "point", "item": p["text"], "yours": mine["points"].get(str(k)), "key": right["points"][str(k)],
                            "why": "The answer does not say this." if right["points"][str(k)] == "missing" else "The answer says this."})
    return out


# ------------------------------------------------------------------ the ML lead view
def insights(labelings: list[dict]) -> dict:
    by_id = {f["id"]: f for f in flows()}
    rows, per_intent, cause_n, confusion, cal = [], defaultdict(Counter), Counter(), Counter(), defaultdict(Counter)
    examples = defaultdict(list)
    for lab in labelings:
        f = by_id.get(lab["conversation_id"])
        if f is None:
            continue
        s = conv_score(f, lab)
        rows.append({"id": f["id"], "title": f["title"], "annotator": lab["annotator"], **{k: v for k, v in s.items() if k != "turns"}})
        for i, (t, ts) in enumerate(zip(f["turns"], s["turns"])):
            intent = lab["turns"][str(i)]["intent"]
            c = per_intent[intent]
            c["turns"] += 1
            for k in ("claims", "supported", "contradicted", "made_up", "chunks", "relevant"):
                c[k] += ts[k]
            c["completeness"] += ts["completeness"]
            if intent != t["predicted_intent"]:
                confusion[(t["predicted_intent"], intent)] += 1
        for x in causes(f, lab):
            cause_n[x["cause"]] += SEVERITIES[x["severity"]]["points"]
            if len(examples[x["cause"]]) < 2:
                examples[x["cause"]].append({"conversation_id": f["id"], "turn": x["turn"], "text": x["text"]})
        diff = compare(f, lab)
        q = cal[lab["annotator"]]
        q["items"] += sum(len(t["chunks"]) + len(t["claims"]) + len(t["points"]) + 1 for t in f["turns"])
        q["differ"] += len([d for d in diff if d["what"] != "severity"])
        q["missed_critical"] += sum(d["what"] in ("claim", "chunk") and d["key"] in ("bad_source", "unsupported", "contradicted", "other_customer")
                                    and d["yours"] in ("supported", "relevant") for d in diff)
    if not rows:
        return {"labeled": 0}
    tot = Counter()
    for c in per_intent.values():
        tot.update(c)
    rate = lambda c, a, b: round(c[a] / c[b], 2) if c[b] else None
    lost = sum(cause_n.values()) or 1
    gen = sum(v for k, v in cause_n.items() if k in ("made_up", "contradicted", "ignored"))
    intents = sorted(({"intent": k, "turns": c["turns"], "accuracy": rate(c, "supported", "claims"), "made_up": rate(c, "made_up", "claims"),
                       "completeness": round(c["completeness"] / c["turns"], 2)} for k, c in per_intent.items()),
                     key=lambda x: (x["accuracy"] if x["accuracy"] is not None else 1) - (x["made_up"] or 0))
    top = max(cause_n, key=cause_n.get) if cause_n else None
    say = [f"{round(100 * tot['made_up'] / tot['claims'])}% of facts in the answers are made up or come from a bad chunk. "
           f"{round(100 * tot['contradicted'] / tot['claims'])}% contradict the chunks.",
           f"{round(100 * gen / lost)}% of lost points come from how the answer was written. {100 - round(100 * gen / lost)}% come from retrieval.",
           f"Weakest intent: {intents[0]['intent']}." if intents else ""]
    if top:
        say.append(f"Fix first: {CAUSES[top].lower()}. {FIX[top]}")
    if confusion:
        (a, b), _ = confusion.most_common(1)[0]
        say.append(f"The intent model confuses {b} with {a}. Add counterexamples to the taxonomy.")
    return {"labeled": len(rows), "conversations": len({r["id"] for r in rows}), "summary": [s for s in say if s],
            "kpi": {"factual_accuracy": rate(tot, "supported", "claims"), "hallucination_rate": rate(tot, "made_up", "claims"),
                    "contradiction_rate": rate(tot, "contradicted", "claims"), "completeness": round(tot["completeness"] / tot["turns"], 2),
                    "retrieval_precision": rate(tot, "relevant", "chunks"), "avg_score": round(sum(r["score"] for r in rows) / len(rows), 1),
                    "intent_accuracy": round(1 - sum(confusion.values()) / tot["turns"], 2)},
            "causes": [{"cause": k, "label": CAUSES[k], "stage": "Retrieval" if k in ("bad_chunk", "not_retrieved") else "Answer", "points": v,
                        "share": round(v / lost, 2), "fix": FIX[k], "examples": examples[k]} for k, v in cause_n.most_common()],
            "intents": intents, "confusion": [{"predicted": a, "labeled": b, "count": n} for (a, b), n in confusion.most_common()],
            "labelers": [{"name": n, "agreement": round(1 - q["differ"] / q["items"], 2), "missed_critical": q["missed_critical"]} for n, q in sorted(cal.items())],
            "rows": rows}


# ------------------------------------------------------------------ endpoints
Verdict = Literal["supported", "contradicted", "unsupported", "bad_source", "no_claim"]
Relevance = Literal["relevant", "not_relevant", "outdated", "other_customer"]


class ClaimLabel(BaseModel):
    verdict: Verdict
    chunk: str = ""
    severity: Literal["", "critical", "major", "minor"] = ""


class TurnLabel(BaseModel):
    intent: str = ""
    chunks: dict[str, Relevance] = {}
    claims: dict[str, ClaimLabel] = {}
    points: dict[str, Literal["covered", "partly", "missing"]] = {}
    note: str = Field(default="", max_length=2000)


class LabelsIn(BaseModel):
    annotator: str = Field(min_length=2, max_length=60)
    status: Literal["draft", "submitted"] = "draft"
    turns: dict[str, TurnLabel] = {}
    notes: str = Field(default="", max_length=4000)


def _store():
    from .api import store

    return store()


def _token(customer_id: str) -> str:
    from .api import _token as t

    return t(customer_id)


def _check(f: dict, body: LabelsIn) -> None:
    names = {x["Intent"] for x in taxonomy()}
    for k, lab in body.turns.items():
        if not k.isdigit() or int(k) >= len(f["turns"]):
            raise HTTPException(422, "a label points to a turn that does not exist")
        t = f["turns"][int(k)]
        ids = {c["id"] for c in t["chunks"]}
        if lab.intent and lab.intent not in names:
            raise HTTPException(422, "unknown intent")
        if set(lab.chunks) - ids or any(c.chunk and c.chunk not in ids for c in lab.claims.values()):
            raise HTTPException(422, "unknown chunk")
        if any(not x.isdigit() or int(x) >= len(t["claims"]) for x in lab.claims) or any(not x.isdigit() or int(x) >= len(t["points"]) for x in lab.points):
            raise HTTPException(422, "unknown claim or point")
    if body.status == "submitted":
        for i, t in enumerate(f["turns"]):
            lab = body.turns.get(str(i))
            if (not lab or not lab.intent or len(lab.chunks) < len(t["chunks"]) or len(lab.claims) < len(t["claims"])
                    or len(lab.points) < len(t["points"])):
                raise HTTPException(422, f"turn {i + 1} is not fully labeled")
            if any(c.verdict not in ("supported", "no_claim") and not c.severity for c in lab.claims.values()):
                raise HTTPException(422, f"turn {i + 1}: every problem needs a severity")


@router.get("/config")
def config():
    return {"taxonomy": taxonomy(), "verdicts": VERDICTS, "relevance": RELEVANCE, "coverage": COVERAGE, "severities": SEVERITIES,
            "pass_mark": PASS_MARK, "causes": CAUSES}


@router.get("/conversations")
def conversations(annotator: str = ""):
    mine = {r["conversation_id"]: r for r in _store().rag_labels() if r["annotator"] == annotator.strip()}
    return {"conversations": [{"id": f["id"], "title": f["title"], "focus": f["focus"], "lesson": f["lesson"], "channel": f["channel"],
                               "turns": len(f["turns"]), "my_status": mine[f["id"]]["status"] if f["id"] in mine else "new"} for f in flows()]}


@router.get("/conversations/{cid}")
def conversation(cid: str, annotator: str = ""):
    """The answer key is only sent after this labeler has submitted, so it cannot steer the labels."""
    f, lab = flow(cid), _store().rag_label(cid, annotator.strip()) if annotator.strip() else None
    done = bool(lab) and lab["status"] == "submitted"
    return {"conversation": f if done else without_key(f), "labels": lab, "score": conv_score(f, lab) if done else None,
            "compare": compare(f, lab) if done else None, "causes": causes(f, lab) if done else None}


@router.put("/conversations/{cid}/labels")
def save(cid: str, body: LabelsIn):
    f = flow(cid)
    _check(f, body)
    data = body.model_dump(exclude={"annotator", "status"}, mode="json")
    _store().save_rag_label(cid, body.annotator.strip(), _token(f["customer_id"]), body.status, data)
    from .api import _gateway

    _gateway().audit.append("RAG_LABELS_" + body.status.upper(), actor=f"annotator:{body.annotator.strip()}", customer_token=_token(f["customer_id"]),
                            details={"conversation_id": cid})
    return conversation(cid, body.annotator)


@router.get("/insights")
def ml_insights():
    return insights(_store().rag_labels("submitted"))


def example_labels(f: dict, spec: dict) -> dict:
    lab = key_labels(f)
    for ch in spec["changes"]:
        if ch["conv"] != f["id"]:
            continue
        t = lab["turns"][str(ch["turn"])]
        if "intent" in ch:
            t["intent"] = ch["intent"]
        if "chunk_id" in ch:
            t["chunks"][ch["chunk_id"]] = ch["relevance"]
        if "claim" in ch:
            t["claims"][str(ch["claim"])].update({k: ch[k] for k in ("verdict", "chunk", "severity") if k in ch})
        if "point" in ch:
            t["points"][str(ch["point"])] = ch["coverage"]
    lab["notes"] = spec["notes"].get(f["id"], "")
    return lab


@router.post("/demo/load")
def load(reset: bool = False):
    """Add the example labeler's work. reset=true also deletes everyone's RAG labels."""
    s, spec = _store(), _data()["example_labeler"]
    if reset:
        s.delete_rag_labels()
    have = {(r["conversation_id"], r["annotator"]) for r in s.rag_labels()}
    n = 0
    for f in flows():
        if (f["id"], spec["annotator"]) not in have:
            s.save_rag_label(f["id"], spec["annotator"], _token(f["customer_id"]), "submitted", example_labels(f, spec))
            n += 1
    return {"loaded": n}
