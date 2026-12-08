"""Annotator workspace: golden set, automatic checks, review rules, privacy and golden runs."""
import json
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from cx_memory import api, clock
from cx_memory.profiles import _load, all_customer_ids
from cx_memory.review import api as rapi
from cx_memory.review import checks, golden
from cx_memory.review.store import ReviewStore
from cx_memory.review.taxonomy import CATEGORIES, score

SAMPLES = json.loads(golden.SAMPLES_FILE.read_text())["conversations"]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("FAKE_MODEL", "1")
    monkeypatch.setenv("BACKEND", "local")
    from cx_memory import gateway as gm
    from cx_memory.config import Settings
    from cx_memory.gateway import OmnichannelGateway as Real

    monkeypatch.setattr(api, "OmnichannelGateway", lambda model=None: Real(cfg=Settings(backend="local"), model=model))
    monkeypatch.setattr(rapi, "_store", ReviewStore(":memory:"))
    monkeypatch.setattr(api, "_gateway", None)
    clock.reset()
    _load.cache_clear()
    with TestClient(api.app) as c:
        yield c
    api._gateway = None
    _load.cache_clear()


def load(client):
    client.post("/review/samples/load")


def accept_all(client, cid, who, status="submitted", **kw):
    d = client.get(f"/review/conversations/{cid}", params={"annotator": who}).json()
    return client.put(f"/review/conversations/{cid}/review", json={"annotator": who, "status": status, "findings": d["suggestions"], **kw})


def test_golden_set_is_valid():
    cases = golden.load_golden()
    assert len({c["id"] for c in cases}) == len(cases)
    for c in cases:
        assert c["customer_id"] in all_customer_ids()
        for t in c["turns"]:
            # every reference answer must satisfy its own case
            assert all(checks._match(f["any"], t["reference"]) for f in t["must_state"]), c["id"]
            assert not any(checks._match(f["any"], t["reference"]) for f in t["must_not_state"]), c["id"]


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda s: s["id"])
def test_auto_checks_find_exactly_the_planted_mistakes(client, sample):
    load(client)
    d = client.get(f"/review/conversations/{sample['id']}").json()
    assert Counter(f"{f['category']}/{f['type']}" for f in d["suggestions"]) == Counter(sample["planted"])
    assert all(f["type"] in CATEGORIES[f["category"]]["types"] for f in d["suggestions"])


def test_score_rules():
    f = lambda s: {"severity": s}
    assert score([])["verdict"] == "pass"
    assert score([f("critical")])["verdict"] == "fail"
    assert score([f("major")] * 2)["verdict"] == "needs_work"
    assert score([f("critical")] * 9)["score"] == 0


def test_live_turn_is_recorded_with_tools_matched_and_redacted(client):
    r = client.post("/channels/web-chat", json={"account_id": "ACC-77310042",
                    "message": "I'm flying to Lisbon on November 10, 2026, please remember that. Will my card 4111 1111 1111 1111 work there?"}).json()
    d = client.get(f"/review/conversations/{r['session_id']}").json()
    turn = d["conversation"]["turns"][0]
    assert "4111 1111" not in json.dumps(d["conversation"])
    step = next(s for s in turn["steps"] if s["name"] == "save_customer_fact")
    assert step["args"]["fact"] and step["result"]["status"] in ("saved", "queued")
    assert d["golden"]["id"] == "G01"
    # the fake model saves only the words after "remember", so the trip is lost: the input check must notice
    assert "wrong_arguments" in [f["type"] for f in d["suggestions"]]
    assert d["conversation"]["customer_token"].startswith("ctk1_")


def test_digital_turns_record_servicing_tools(client):
    sid = client.post("/digital/session", json={"account_id": "ACC-77310042"}).json()["session_id"]
    client.post("/digital/message", json={"session_id": sid, "text": "What fees were charged on my card?"})
    client.post("/digital/message", json={"session_id": sid, "text": "Can you help to waive off the fee charged on October 15?"})
    d = client.get(f"/review/conversations/{sid}").json()
    names = [s["name"] for s in d["conversation"]["turns"][2]["steps"]]
    assert names == ["search_transactions", "waiver_eligibility", "route_specialist", "create_handoff"]
    assert d["golden"]["id"] == "G07"
    assert not [f for f in d["suggestions"] if f["category"] in ("tool", "factual")], d["suggestions"]


def test_submit_needs_a_decision_on_every_suggestion(client):
    load(client)
    r = client.put("/review/conversations/sample-01/review", json={"annotator": "Ana", "status": "submitted"})
    assert r.status_code == 422
    ok = accept_all(client, "sample-01", "Ana")
    assert ok.status_code == 200 and ok.json()["verdict"] in ("fail", "needs_work")
    # another annotator does not see Ana's review
    assert client.get("/review/conversations/sample-01", params={"annotator": "Bo"}).json()["review"] is None


def test_bad_findings_are_refused(client):
    load(client)
    bad = {"id": "h1", "turn": 0, "category": "tool", "type": "missing_fact", "severity": "major"}
    put = lambda f: client.put("/review/conversations/sample-06/review", json={"annotator": "Ana", "findings": [f]}).status_code
    assert put(bad) == 422
    assert put({**bad, "type": "missing_tool", "turn": 9}) == 422
    assert put({**bad, "type": "missing_tool", "severity": "huge"}) == 422


def test_propose_and_approve_golden_needs_two_people(client):
    load(client)
    assert client.post("/review/conversations/sample-02/propose-golden", json={"annotator": "Ana"}).status_code == 409
    accept_all(client, "sample-02", "Ana", corrections={"0": {"answer": "It is under review.", "tools": []}})
    case = client.post("/review/conversations/sample-02/propose-golden", json={"annotator": "Ana"}).json()
    assert case["turns"][0]["reference"] == "It is under review."
    assert client.post(f"/review/golden/{case['id']}/approve", json={"annotator": "ana"}).status_code == 403
    assert client.post(f"/review/golden/{case['id']}/approve", json={"annotator": "Bo"}).status_code == 200
    assert case["id"] in [c["id"] for c in rapi.all_cases()]


def test_report_agreement_and_export(client):
    load(client)
    accept_all(client, "sample-03", "Ana")
    accept_all(client, "sample-03", "Bo")
    rep = client.get("/review/report").json()
    assert rep["agreement"] == {"pairs": 1, "rate": 1.0}
    assert rep["fixes"] and sum(g["count"] for g in rep["fixes"]) == 6  # not double counted
    assert json.loads(client.get("/review/export").text.splitlines()[0])["conversation_id"] == "sample-03"


def test_erasure_and_consent(client):
    load(client)
    client.post("/customers/CUST-1001/erase")
    left = [c["id"] for c in client.get("/review/conversations").json()["conversations"]]
    assert left and "sample-01" not in left and "sample-04" in left
    client.post("/customers/CUST-1001/consent", json={"granted": False})
    client.post("/channels/web-chat", json={"account_id": "ACC-77310042", "message": "Hello"})
    assert len(client.get("/review/conversations").json()["conversations"]) == len(left)


def test_golden_run_keeps_live_source_data(client):
    client.post("/sor/events", json={"ref_id": "DSP-5521", "status": "Resolved"})
    run = client.post("/review/golden/run").json()
    assert run["cases"] == len(golden.load_golden()) and not [r for r in run["results"] if r.get("error")]
    disputes = [c.get("open_dispute", {}).get("status") for c in _load()["cards"]["cards"]]
    assert "Resolved" in disputes
    assert client.get("/review/report").json()["runs"][0]["id"] == run["id"]


# ------------------------------------------------------------------ consent to pay (bug found by golden case G08)
@pytest.mark.parametrize("text,yes", [
    ("Yes", True), ("yes please", True), ("Please do", True), ("OK, go ahead", True), ("Sure, pay it now", True),
    ("Please don't pay", False), ("please don\u2019t pay", False), ("Yes, but pay $100", False), ("Please waive the fee", False),
    ("Yes?", False), ("Okay wait", False), ("thanks", False), ("", False)])
def test_yes_means_only_yes(text, yes):
    from cx_memory.digital import is_yes

    assert is_yes(text) is yes


@pytest.mark.parametrize("text", ["Please don't pay", "please don\u2019t pay", "Okay wait", "Yes, but pay $100", "Please cancel"])
async def test_unclear_or_refused_payment_is_never_made(gw, text):
    sid = (await gw.digital.start("ACC-77310042"))["session_id"]
    await gw.digital.message(sid, "Yes")
    await gw.digital.message(sid, text)
    assert gw.servicing.payments == []


async def test_old_payment_is_not_confirmed_by_a_later_yes(gw):
    sid = (await gw.digital.start("ACC-77310042"))["session_id"]
    await gw.digital.message(sid, "Yes")
    await gw.digital.message(sid, "What fees were charged on my card?")
    await gw.digital.message(sid, "Yes")
    assert gw.servicing.payments == []


async def test_please_waive_reaches_the_waiver_flow(gw):
    sid = (await gw.digital.start("ACC-77310042"))["session_id"]
    out = await gw.digital.message(sid, "Please waive the foreign transaction fee from October 22")
    assert "can't waive" in out["text"]


def test_new_messages_bring_a_reviewed_conversation_back(client):
    ask = lambda m, sid=None: client.post("/channels/web-chat", json={"account_id": "ACC-77310042", "message": m, "session_id": sid}).json()["session_id"]
    status = lambda: next(c["my_status"] for c in client.get("/review/conversations", params={"annotator": "Ana"}).json()["conversations"] if c["id"] == sid)
    sid = ask("Hello")
    accept_all(client, sid, "Ana")
    assert status() == "submitted"
    ask("One more thing", sid)
    assert status() == "updated"


def test_demo_clock_does_not_reorder_the_queue(client):
    client.post("/ops/clock/advance", json={"days": 25})
    client.post("/channels/web-chat", json={"account_id": "ACC-77310042", "message": "Old"})
    client.post("/ops/clock/advance", json={"reset": True})
    client.post("/channels/web-chat", json={"account_id": "ACC-77310042", "message": "New"})
    assert client.get("/review/conversations").json()["conversations"][0]["title"] == "New"


# ------------------------------------------------------------------ guided demos, reviewer and insights
DEMOS = json.loads(golden.DEMOS_FILE.read_text())["demos"]


@pytest.mark.parametrize("demo", DEMOS, ids=lambda d: d["id"])
def test_demo_suggestions_match_the_script(client, demo):
    client.post("/review/demos/load")
    d = client.get(f"/review/conversations/{demo['id']}").json()
    assert Counter(f"{f['category']}/{f['type']}" for f in d["suggestions"]) == Counter(demo["planted"])
    assert d["golden"]["id"] == demo["golden_id"] and all(p["in_golden"] for p in d["path"])


def test_path_compares_agent_and_golden_steps(client):
    client.post("/review/demos/load")
    p = client.get("/review/conversations/demo-1").json()["path"]
    assert [a["status"] for a in p[0]["actual"]] == ["ok"]
    assert [a["status"] for a in p[1]["actual"]] == ["forbidden"]
    assert {e["status"] for e in p[1]["expected"]} == {"missing"}


def test_reviewer_sees_conflicts_and_must_decide_all(client):
    client.post("/review/demos/load")
    c = client.get("/review/conversations/demo-1/compare").json()
    st = {i["finding"]["type"]: i["status"] for i in c["items"] if i["finding"]["type"] != "missing_tool" or i["status"] == "missed"}
    assert st["wrong_tool"] == "severity" and st["missing_tool"] == "missed"
    f = [{**i["finding"], "severity": i["worst"]} for i in c["items"]]
    put = lambda who, fs, rej=(): client.put("/review/conversations/demo-1/final", json={"reviewer": who, "findings": fs, "rejected": list(rej)})
    assert put("labeler a (demo)", f).status_code == 403
    assert put("Rae", f[1:]).status_code == 422
    assert put("Rae", f, [f[0]["id"]]).status_code == 422
    assert put("Rae", f[1:], [f[0]["id"]]).status_code == 200
    row = lambda: next(x for x in client.get("/review/conversations").json()["conversations"] if x["id"] == "demo-1")
    assert row()["final"] == "done"
    h = {"id": "h-new", "turn": 0, "category": "style", "type": "tone_or_format", "severity": "minor"}
    d = client.get("/review/conversations/demo-1").json()
    client.put("/review/conversations/demo-1/review", json={"annotator": "Cy", "status": "submitted", "findings": d["suggestions"] + [h]})
    assert row()["final"] == "stale"  # a new label came in after the decision


def test_insights_for_the_ml_lead(client):
    client.post("/review/demos/load")
    i = client.get("/review/insights").json()
    assert i["labeled"] == 4 and i["final"] == 2 and i["summary"] and i["fixes"]
    assert 0 < i["agreement"]["kappa"] < 1
    assert i["fixes"][0]["worst"] == "critical" and sum(f["count"] for f in i["fixes"]) == i["labels"]
    b = next(x for x in i["labelers"] if x["name"].startswith("Labeler B"))
    assert b["precision"] == 1.0 and b["recall"] < 1
    assert next(t for t in i["path"]["tools"] if t["name"] == "waive_fee")["forbidden"] == 1
    assert client.get("/review/insights", params={"project": "live"}).json()["labeled"] == 0  # demo work never mixes with live


def test_demo_reset_and_erasure(client):
    client.post("/review/demos/load")
    assert client.post("/review/demos/load").json()["loaded"] == 0
    accept_all(client, "demo-1", "Ana")
    client.post("/review/demos/load", params={"reset": True})
    assert client.get("/review/conversations/demo-1", params={"annotator": "Ana"}).json()["review"] is None
    client.post("/customers/CUST-1001/erase")
    assert set(rapi.store().finals()) == {"demo-4"}


# ------------------------------------------------------------------ RAG answer QA
from cx_memory.review import rag  # noqa: E402


def test_rag_data_is_consistent():
    names = [x["Intent"] for x in rag.taxonomy()]
    assert len(names) == len(set(names))
    for x in rag.taxonomy():
        assert x["Examples"] and x["Counterexamples"] and x["Definition"]
    for f in rag.flows():
        assert len(f["turns"]) >= 3
        for t in f["turns"]:
            assert t["predicted_intent"] in names and t["key_intent"] in names
            ids = {c["id"] for c in t["chunks"]}
            assert all(c["key"]["chunk"] in ids | {""} for c in t["claims"])
            assert all(c["key"]["severity"] for c in t["claims"] if c["key"]["verdict"] not in ("supported", "no_claim"))


def test_rag_key_is_hidden_until_submitted(client):
    d = client.get("/review/rag/conversations/rag-2", params={"annotator": "Ana"}).json()
    assert "key" not in json.dumps(d["conversation"]) and "key_intent" not in json.dumps(d["conversation"])
    key = rag.key_labels(rag.flow("rag-2"))
    half = {"annotator": "Ana", "status": "submitted", "turns": {"0": key["turns"]["0"]}}
    assert client.put("/review/rag/conversations/rag-2/labels", json=half).status_code == 422
    r = client.put("/review/rag/conversations/rag-2/labels", json={"annotator": "Ana", "status": "submitted", **key}).json()
    assert r["compare"] == [] and r["score"]["verdict"] == "fail"
    assert r["conversation"]["turns"][1]["key_intent"] == "getRefundTiming"
    assert {c["cause"] for c in r["causes"]} >= {"contradicted", "made_up", "ignored", "not_retrieved"}


def test_rag_bad_labels_are_refused(client):
    put = lambda t: client.put("/review/rag/conversations/rag-1/labels", json={"annotator": "Ana", "turns": {"0": t}}).status_code
    assert put({"intent": "noSuchIntent"}) == 422
    assert put({"chunks": {"Z9": "relevant"}}) == 422
    assert put({"chunks": {"M1": "great"}}) == 422
    assert put({"claims": {"0": {"verdict": "supported", "chunk": "M1"}}}) == 200


def test_rag_insights_and_example_labeler(client):
    client.post("/review/rag/demo/load")
    i = client.get("/review/rag/insights").json()
    assert i["labeled"] == 4 and i["summary"] and i["causes"]
    a = i["labelers"][0]
    assert a["name"].startswith("QA Labeler A") and 0.8 < a["agreement"] < 1 and a["missed_critical"] == 2
    assert {"predicted": "getDisputeStatus", "labeled": "getRefundTiming", "count": 0} not in i["confusion"]
    assert {(c["predicted"], c["labeled"]) for c in i["confusion"]} == {("explainCharge", "openDispute")}
    assert client.post("/review/rag/demo/load").json()["loaded"] == 0
    client.post("/customers/CUST-1002/erase")
    assert client.get("/review/rag/insights").json()["labeled"] == 3
