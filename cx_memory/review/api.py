"""/review/* endpoints behind the annotator screen (/annotate).

PoC note: annotator names are typed in, not authenticated. Put real sign-in and roles in front before using real data.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import uuid
from collections import Counter, defaultdict
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, field_validator

from .. import clock
from ..profiles import _load
from . import checks, golden, insights
from .store import ReviewStore
from .taxonomy import CATEGORIES, COLORS, PASS_MARK, ROOT_CAUSES, SEVERITIES, TYPE_HELP, score

router = APIRouter(prefix="/review")
_store: ReviewStore | None = None
_run_lock = asyncio.Lock()


def store() -> ReviewStore:
    global _store
    if _store is None:
        _store = ReviewStore()
    return _store


def _gateway():
    from ..api import gateway

    return gateway()


def _token(customer_id: str) -> str:
    return _gateway().scope(customer_id)[1]


def all_cases(include_proposed: bool = False) -> list[dict]:
    return golden.load_golden() + [c for c in store().extra_golden() if include_proposed or c["status"] == "approved"]


def _case(golden_id: str | None) -> dict | None:
    return next((c for c in all_cases() if c["id"] == golden_id), None) if golden_id and golden_id != "none" else None


def _case_for(conv: dict) -> dict | None:
    """The case an annotator linked ('none' = deliberately no case), else the best automatic match."""
    return _case(conv["golden_id"] or golden.best_match(conv, all_cases(), _token))


def _conv(cid: str) -> dict:
    c = store().conversation(cid)
    if c is None:
        raise HTTPException(404, "unknown conversation")
    return c


# ------------------------------------------------------------------ models
class Finding(BaseModel):
    id: str
    turn: int = Field(ge=0)
    category: str
    type: str
    severity: Literal["critical", "major", "minor"]
    quote: str = ""
    start: int | None = Field(default=None, ge=0)  # where the quote starts in the reply
    why: str = ""
    expected: str = ""
    source: str = ""
    root_cause: str = "unknown"
    origin: Literal["auto", "human"] = "human"

    @field_validator("category")
    @classmethod
    def _category(cls, v):
        if v not in CATEGORIES:
            raise ValueError("unknown category")
        return v

    @field_validator("type")
    @classmethod
    def _type(cls, v, info):
        if v not in CATEGORIES.get(info.data.get("category"), {}).get("types", {}):
            raise ValueError("this type does not belong to the category")
        return v

    @field_validator("root_cause")
    @classmethod
    def _cause(cls, v):
        if v not in ROOT_CAUSES:
            raise ValueError("unknown root cause")
        return v


class Correction(BaseModel):
    answer: str = ""
    tools: list[str] | None = None  # the tools that should have been called, in order


class ReviewIn(BaseModel):
    annotator: str = Field(min_length=2, max_length=60)
    status: Literal["draft", "submitted"] = "draft"
    findings: list[Finding] = []
    rejected: list[str] = []          # auto suggestions the annotator disagreed with
    corrections: dict[int, Correction] = {}
    notes: str = ""
    outcome: Literal["", "yes", "partly", "no"] = ""        # did the customer get what they needed?
    confidence: Literal["", "low", "medium", "high"] = ""   # how sure is the labeler?

    @field_validator("annotator")
    @classmethod
    def _name(cls, v):
        return v.strip()


class FinalIn(BaseModel):
    reviewer: str = Field(min_length=2, max_length=60)
    findings: list[Finding] = []
    rejected: list[str] = []
    note: str = ""


class NameIn(BaseModel):
    annotator: str = Field(min_length=2, max_length=60)


class LinkIn(BaseModel):
    golden_id: str | None = None      # null = match automatically, "none" = no golden case


# ------------------------------------------------------------------ queue and review
@router.get("/config")
def config():
    return {"categories": CATEGORIES, "severities": SEVERITIES, "root_causes": ROOT_CAUSES, "pass_mark": PASS_MARK,
            "types": TYPE_HELP, "colors": COLORS,
            "demos": [{k: d[k] for k in ("id", "title", "focus", "lesson", "guide", "channel")} for d in _demos()]}


def _demos() -> list[dict]:
    return json.loads(golden.DEMOS_FILE.read_text())["demos"]


@router.get("/conversations")
def conversations(annotator: str = ""):
    by_conv = defaultdict(dict)
    for r in store().reviews():
        by_conv[r["conversation_id"]][r["annotator"]] = r
    rows, titles, finals = [], {d["id"]: d["title"] for d in _demos()}, store().finals()
    for c in store().conversations():
        case, mine = _case_for(c), by_conv[c["id"]].get(annotator)
        status = mine["status"] if mine else "new"
        if status == "submitted" and len(c["turns"]) > mine.get("turns_reviewed", len(c["turns"])):
            status = "updated"  # the customer said more after this review
        found = checks.suggest(c, case)
        sent = [r for r in by_conv[c["id"]].values() if r["status"] == "submitted"]
        done = insights.final_is_stale(finals.get(c["id"]), sent)
        rows.append({"final": "none" if c["id"] not in finals else "stale" if done else "done",
                     "conflicts": sum(i["status"] not in ("agree", "single") for i in insights.merge(sent)),
                     "id": c["id"], "channel": c["channel"], "source": c["source"], "updated": c["updated"], "turns": len(c["turns"]),
                     "title": titles.get(c["id"]) or next((t["user"] for t in c["turns"] if not t["user"].startswith("[")), c["turns"][0]["user"]),
                     "golden_id": case["id"] if case else None, "worst": next((s for s in SEVERITIES if any(f["severity"] == s for f in found)), None),
                     "suggestions": len(found), "my_status": status,
                     "submitted_by": sum(r["status"] == "submitted" for r in by_conv[c["id"]].values())})
    return {"conversations": rows}


@router.get("/conversations/{cid}")
def conversation(cid: str, annotator: str = ""):
    """Other annotators' reviews are left out on purpose, so each review is independent."""
    c = _conv(cid)
    case = _case_for(c)
    return {"conversation": c, "golden": case, "aligned": golden.align(case, c["turns"]) if case else {},
            "path": insights.trajectory(c, case), "suggestions": checks.suggest(c, case), "review": store().review(cid, annotator.strip()) if annotator else None}


@router.put("/conversations/{cid}/golden")
def link(cid: str, body: LinkIn):
    c = _conv(cid)
    if body.golden_id and body.golden_id != "none" and _case(body.golden_id) is None:
        raise HTTPException(404, "unknown golden case")
    store().link_golden(c["id"], body.golden_id)
    return {"status": "linked"}


@router.put("/conversations/{cid}/review")
def save_review(cid: str, body: ReviewIn):
    c = _conv(cid)
    n = len(c["turns"])
    if any(f.turn >= n for f in body.findings) or any(not 0 <= k < n for k in body.corrections):
        raise HTTPException(422, "a finding or correction points to a turn that does not exist")
    if body.status == "submitted":
        decided = {f.id for f in body.findings} | set(body.rejected)
        todo = [s for s in checks.suggest(c, _case_for(c)) if s["id"] not in decided]
        if todo:
            raise HTTPException(422, f"{len(todo)} suggestion(s) still need a decision")
    data = body.model_dump(exclude={"annotator", "status"}, mode="json")
    data["turns_reviewed"] = n
    data.update(score([f.model_dump() for f in body.findings]))
    store().save_review(cid, body.annotator, body.status, data)
    _gateway().audit.append("REVIEW_" + body.status.upper(), actor=f"annotator:{body.annotator}", customer_token=c["customer_token"],
                            details={"conversation_id": cid, "findings": len(body.findings)})
    return store().review(cid, body.annotator)


# ------------------------------------------------------------------ reviewer: settle differences between labelers
@router.get("/conversations/{cid}/compare")
def compare(cid: str):
    c = _conv(cid)
    case, sent = _case_for(c), [r for r in store().reviews("submitted") if r["conversation_id"] == cid]
    final = store().finals().get(cid)
    return {"conversation": c, "golden": case, "path": insights.trajectory(c, case), "items": insights.merge(sent), "final": final,
            "stale": insights.final_is_stale(final, sent), "agreement": insights.kappa({cid: c}, {cid: sent}),
            "labelers": [{k: r.get(k, "") for k in ("annotator", "notes", "outcome", "confidence", "score", "verdict")} for r in sent]}


@router.put("/conversations/{cid}/final")
def save_final(cid: str, body: FinalIn):
    c, who = _conv(cid), body.reviewer.strip()
    sent = [r for r in store().reviews("submitted") if r["conversation_id"] == cid]
    if not sent:
        raise HTTPException(409, "nobody has submitted labels yet")
    if who.lower() in {r["annotator"].lower() for r in sent}:
        raise HTTPException(403, "you labeled this conversation, so a different person must review it")
    items = {i["id"] for i in insights.merge(sent)}
    kept, dropped = {f.id for f in body.findings}, set(body.rejected)
    if (kept | dropped) != items or kept & dropped:
        raise HTTPException(422, "every label needs exactly one decision. Reload if the labels changed")
    if any(f.turn >= len(c["turns"]) for f in body.findings):
        raise HTTPException(422, "a label points to a turn that does not exist")
    found = [f.model_dump(mode="json") for f in body.findings]
    store().save_final(cid, who, {"findings": found, "rejected": body.rejected, "note": body.note, "decided": sorted(items), **score(found)})
    _gateway().audit.append("REVIEW_FINAL", actor=f"reviewer:{who}", customer_token=c["customer_token"],
                            details={"conversation_id": cid, "labels": len(found)})
    return store().finals()[cid]


# ------------------------------------------------------------------ golden set
@router.get("/golden")
def golden_set():
    return {"cases": all_cases(include_proposed=True)}


@router.post("/conversations/{cid}/propose-golden")
def propose(cid: str, body: NameIn):
    """Turn a submitted review into a new golden case. A second person must approve it before it counts."""
    c, who = _conv(cid), body.annotator.strip()
    r = store().review(cid, who)
    if not r or r["status"] != "submitted":
        raise HTTPException(409, "submit your review first")
    gw = _gateway()
    # The vault can only look up tokens it has seen since start-up, so compare against known customers instead.
    from ..profiles import all_customer_ids

    cust = next((x for x in all_customer_ids() if _token(x) == c["customer_token"]), None)
    if cust is None:
        raise HTTPException(409, "customer not found")
    gw.vault.detokenize(c["customer_token"], purpose="golden case proposal", actor=f"annotator:{who}")
    contact = next(x for x in _load()["crm"]["customers"] if x["customer_id"] == cust)
    identifier = {"voice": contact["phones"][0], "email": contact["emails"][0]}.get(c["channel"], contact["account_ids"][0])
    turns = []
    for i, t in enumerate(c["turns"]):
        if t["user"].startswith("["):
            continue
        fix = r["corrections"].get(str(i), {})
        mine = [f for f in r["findings"] if f["turn"] == i]
        names = fix.get("tools")
        if names is None:
            names = list(dict.fromkeys(s["name"] for s in checks.tools(t)))
        esc = golden.re.escape
        turns.append({
            "user": t["user"], "expect_tools": [{"name": n, "why": "set by the annotator", "args_contain": [], "severity": "major"} for n in names],
            "forbidden_tools": [{"name": f["quote"], "why": f["why"], "severity": f["severity"]} for f in mine if f["type"] == "wrong_tool" and f["quote"] and f["quote"] not in names],
            "must_state": [{"id": f["id"], "text": f["expected"], "any": [esc(f["expected"])], "severity": f["severity"], "source": f["source"]}
                           for f in mine if f["category"] == "omission" and f["expected"]],
            "must_not_state": [{"id": f["id"], "text": f["why"] or "Wrong statement", "any": [esc(f["quote"])], "severity": f["severity"],
                                "correct": f["expected"], **({"category": "safety"} if f["category"] == "safety" else {})}
                               for f in mine if f["category"] in ("factual", "safety") and f["quote"]],
            "reference": fix.get("answer") or t["reply"]})
    if not turns:
        raise HTTPException(409, "this conversation has no customer messages")
    case = {"id": "P-" + uuid.uuid4().hex[:6].upper(), "title": turns[0]["user"][:70], "customer_id": cust, "channel": c["channel"],
            "identifier": identifier, "turns": turns}
    store().propose_golden(case, who, cid)
    return case


@router.post("/golden/{gid}/approve")
def approve(gid: str, body: NameIn):
    case = next((c for c in store().extra_golden() if c["id"] == gid), None)
    if case is None:
        raise HTTPException(404, "unknown proposed case")
    if case["proposed_by"].lower() == body.annotator.strip().lower():
        raise HTTPException(403, "a different person must approve this case")
    store().approve_golden(gid, body.annotator.strip())
    return {"status": "approved"}


@router.post("/samples/load")
def load_samples():
    gw, n = _gateway(), 0
    for s in json.loads(golden.SAMPLES_FILE.read_text())["conversations"]:
        if store().conversation(s["id"]):
            continue
        for t in s["turns"]:
            store().record_turn(conversation_id=s["id"], channel=s["channel"], customer_token=_token(s["customer_id"]), agent="sample",
                                user=t["user"], reply=t["reply"], steps=t["steps"], evidence=gw.review_evidence(s["customer_id"]),
                                source="sample", golden_id=s["golden_id"])
        n += 1
    return {"loaded": n}


def _seed_review(conv: dict, who: str, spec: dict) -> dict:
    """Example labels for a demo: start from the suggestions, then apply this labeler's differences."""
    keep, drop = [], []
    for f in checks.suggest(conv, _case_for(conv)):
        key = f"{f['category']}/{f['type']}"
        if f["expected"] in spec.get("reject_expected", []) or f["quote"] in spec.get("reject_quote", []) or key in spec.get("reject_type", []):
            drop.append(f["id"])
        else:
            keep.append({**f, "severity": spec.get("severity", {}).get(key, f["severity"]), "root_cause": spec.get("causes", {}).get(key, spec["cause"])})
    for n, h in enumerate(spec.get("human", [])):
        keep.append({"source": "", "start": None, **h, "id": f"h-demo-{conv['id']}-{n}", "origin": "human"})
    body = {"findings": keep, "rejected": drop, "corrections": {}, "notes": spec["note"], "outcome": spec["outcome"], "confidence": spec["confidence"],
            "turns_reviewed": len(conv["turns"]), **score(keep)}
    store().save_review(conv["id"], who, "submitted", body)
    return body


@router.post("/demos/load")
def load_demos(reset: bool = False):
    """Add the four guided demos with example labels. reset=true throws away all work on the demos and starts again."""
    gw, n = _gateway(), 0
    if reset:
        store().delete_conversations([c["id"] for c in store().conversations() if c["source"] == "demo"])
    for d in reversed(_demos()):  # newest first in the list, so demo 1 ends up on top
        if store().conversation(d["id"]):
            continue
        for t in d["turns"]:
            store().record_turn(conversation_id=d["id"], channel=d["channel"], customer_token=_token(d["customer_id"]), agent="demo", user=t["user"],
                                reply=t["reply"], steps=t["steps"], evidence=gw.review_evidence(d["customer_id"]), source="demo", golden_id=d["golden_id"])
        conv = store().conversation(d["id"])
        for who, spec in d["labelers"].items():
            _seed_review(conv, who, spec)
        if "final" in d:
            items = insights.merge([r for r in store().reviews("submitted") if r["conversation_id"] == d["id"]])
            found = [{**i["finding"], "severity": i["worst"], "root_cause": i["cause"]} for i in items]
            store().save_final(d["id"], "Reviewer (demo)", {"findings": found, "rejected": [], "note": d["final"]["note"],
                                                           "decided": sorted(i["id"] for i in items), **score(found)})
        n += 1
    return {"loaded": n}


@router.post("/golden/run")
async def run_golden():
    """Replay every golden case against the current agent, on fresh data, and score it with the automatic checks."""
    if _run_lock.locked():
        raise HTTPException(409, "a golden run is already in progress")
    async with _run_lock:
        from google.adk.sessions import InMemorySessionService

        from ..config import Settings
        from ..gateway import OmnichannelGateway
        from ..local_memory import LocalMemoryService

        model = None
        if os.environ.get("FAKE_MODEL"):
            from tests.fake_llm import FakeLlm

            model = FakeLlm()
        run_id, results = "run-" + uuid.uuid4().hex[:8], []
        live = copy.deepcopy(_load())  # the demo may have changed source data: use clean data, then put it back
        for case in all_cases():
            try:
                _load.cache_clear()
                g = OmnichannelGateway(cfg=Settings(backend="local"), model=model, session_service=InMemorySessionService(),
                                       memory_service=LocalMemoryService())
                await g.seed_all()
                g.review, g.review_tags = store(), {"source": "golden_run", "run_id": run_id, "golden_id": case["id"]}
                sid = None
                if case["channel"] == "digital":
                    sid = (await g.digital.start(case["identifier"]))["session_id"]
                    for t in case["turns"]:
                        await g.digital.message(sid, t["user"])
                else:
                    for t in case["turns"]:
                        sid = (await g.handle(case["channel"], case["identifier"], t["user"], sid)).session_id
                conv = store().conversation(sid)
                found = checks.suggest(conv, case)
                results.append({"golden_id": case["id"], "conversation_id": sid, **score(found),
                                "by_category": dict(Counter(f["category"] for f in found))})
            except Exception as exc:
                results.append({"golden_id": case["id"], "conversation_id": None, "error": str(exc)[:200], "score": 0, "verdict": "fail"})
        _load().clear()
        _load().update(live)
        body = {"model": "offline fake model" if model else Settings().model, "cases": len(results),
                "passed": sum(r["verdict"] == "pass" for r in results),
                "avg_score": round(sum(r["score"] for r in results) / max(1, len(results)), 1), "results": results}
        store().save_run(run_id, body)
        return {"id": run_id, **body}


# ------------------------------------------------------------------ results
@router.get("/report")
def report():
    reviews = store().reviews("submitted")
    findings = [{**f, "conversation_id": r["conversation_id"], "annotator": r["annotator"]} for r in reviews for f in r["findings"]]
    # One group per problem. A mistake two annotators both found counts once.
    groups: dict[tuple, dict] = {}
    for f in findings:
        g = groups.setdefault((f["category"], f["type"], f["root_cause"]), {
            "category": f["category"], "type": f["type"], "root_cause": f["root_cause"], "seen": set(), "points": 0, "examples": []})
        key = (f["conversation_id"], f["turn"], f["expected"] or f["quote"])
        if key in g["seen"]:
            continue
        g["seen"].add(key)
        g["points"] += SEVERITIES[f["severity"]]["points"]
        if len(g["examples"]) < 3:
            g["examples"].append({k: f[k] for k in ("conversation_id", "turn", "quote", "expected", "why", "severity")})
    fixes = sorted(({**g, "count": len(g.pop("seen"))} for g in groups.values()), key=lambda g: -g["points"])
    by_conv = defaultdict(list)
    for r in reviews:
        by_conv[r["conversation_id"]].append(r)
    pairs = [(a["verdict"], b["verdict"]) for rs in by_conv.values() for i, a in enumerate(rs) for b in rs[i + 1:]]
    accepted, rejected = sum(f["origin"] == "auto" for f in findings), sum(len(r["rejected"]) for r in reviews)
    return {"reviews": len(reviews), "conversations": len(by_conv), "verdicts": dict(Counter(r["verdict"] for r in reviews)),
            "avg_score": round(sum(r["score"] for r in reviews) / len(reviews), 1) if reviews else None,
            "by_category": {c: {s: sum(f["category"] == c and f["severity"] == s for f in findings) for s in SEVERITIES} for c in CATEGORIES},
            "fixes": fixes, "agreement": {"pairs": len(pairs), "rate": round(sum(a == b for a, b in pairs) / len(pairs), 2) if pairs else None},
            "auto_checks": {"accepted": accepted, "rejected": rejected, "found_by_humans_only": sum(f["origin"] == "human" for f in findings)},
            "runs": store().runs()}


@router.get("/insights")
def ml_insights(project: Literal["demo", "live", "sample", "golden_run"] = "demo"):
    convs = [c for c in store().conversations() if c["source"] == project]
    return {"project": project, "total": len(convs), **insights.insights(convs, store().reviews("submitted"), store().finals(), _case_for),
            "runs": store().runs()}


@router.get("/export", response_class=PlainTextResponse)
def export():
    """One JSON line per submitted review: conversation, findings and corrected answers, for prompt work or tuning."""
    lines, finals = [], store().finals()
    for r in store().reviews("submitted"):
        c = store().conversation(r["conversation_id"])
        if c:
            lines.append(json.dumps({"conversation_id": c["id"], "channel": c["channel"], "annotator": r["annotator"], "verdict": r["verdict"],
                                     "score": r["score"], "findings": r["findings"], "notes": r["notes"],
                                     "source": c["source"], "outcome": r.get("outcome", ""), "confidence": r.get("confidence", ""),
                                     "final": finals.get(c["id"]),
                                     "turns": [{"user": t["user"], "steps": t["steps"], "reply": t["reply"],
                                                "corrected": r["corrections"].get(str(i))} for i, t in enumerate(c["turns"])]}, default=str))
    return PlainTextResponse("\n".join(lines) + ("\n" if lines else ""), media_type="application/x-ndjson",
                             headers={"Content-Disposition": "attachment; filename=reviews.jsonl"})
