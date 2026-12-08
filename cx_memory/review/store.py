"""SQLite store for recorded conversations, reviews, proposed golden cases and golden runs.

Privacy: text, tool inputs and results are redacted before they are written, the customer is a token,
customers who withdrew consent are not recorded, and erasure deletes their conversations and reviews.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from ..governance import redact
from .golden import ROOT

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(id TEXT PRIMARY KEY, channel TEXT, customer_token TEXT, source TEXT, run_id TEXT,
  golden_id TEXT, created TEXT, updated TEXT, turns TEXT);
CREATE TABLE IF NOT EXISTS reviews(conversation_id TEXT, annotator TEXT, status TEXT, updated TEXT, body TEXT,
  PRIMARY KEY(conversation_id, annotator));
CREATE TABLE IF NOT EXISTS golden(id TEXT PRIMARY KEY, status TEXT, proposed_by TEXT, approved_by TEXT, conversation_id TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS finals(conversation_id TEXT PRIMARY KEY, reviewer TEXT, updated TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS rag_labels(conversation_id TEXT, annotator TEXT, customer_token TEXT, status TEXT, updated TEXT, body TEXT,
  PRIMARY KEY(conversation_id, annotator));
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, created TEXT, body TEXT);
"""


def redact_deep(v):
    if isinstance(v, str):
        return redact(v)[0]
    if isinstance(v, dict):
        return {k: redact_deep(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [redact_deep(x) for x in v]
    return v if isinstance(v, (int, float, bool, type(None))) else redact(str(v))[0]


class ReviewStore:
    def __init__(self, path: str | Path | None = None) -> None:
        path = path or os.environ.get("REVIEW_DB") or ROOT / "data" / "review" / "review.db"
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def _now(self) -> str:
        # real time, not the demo clock: moving the demo clock must not reorder the queue
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # ------------------------------------------------------------- conversations
    def record_turn(self, *, conversation_id: str, channel: str, customer_token: str, agent: str, user: str, reply: str, steps: list,
                    evidence: list[str], style_violations=(), source: str = "live", run_id: str | None = None,
                    golden_id: str | None = None) -> None:
        turn = {"agent": agent, "user": redact(user)[0], "reply": redact(reply)[0], "steps": redact_deep(steps),
                "evidence": redact_deep(evidence), "style_violations": list(style_violations), "at": self._now()}
        with self.db:
            row = self.db.execute("SELECT turns, customer_token FROM conversations WHERE id=?", (conversation_id,)).fetchone()
            if row is None:
                self.db.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?)", (
                    conversation_id, channel, customer_token, source, run_id, golden_id, self._now(), self._now(), json.dumps([turn])))
            else:
                turns = json.loads(row["turns"]) + [turn]
                self.db.execute("UPDATE conversations SET turns=?, updated=? WHERE id=?", (json.dumps(turns), self._now(), conversation_id))

    def _conv(self, row) -> dict:
        return {**dict(row), "turns": json.loads(row["turns"])}

    def conversation(self, cid: str) -> dict | None:
        row = self.db.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
        return self._conv(row) if row else None

    def conversations(self, run_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM conversations", ()
        if run_id:
            sql, args = sql + " WHERE run_id=?", (run_id,)
        return [self._conv(r) for r in self.db.execute(sql + " ORDER BY updated DESC, rowid DESC", args)]

    def link_golden(self, cid: str, golden_id: str | None) -> None:
        with self.db:
            self.db.execute("UPDATE conversations SET golden_id=? WHERE id=?", (golden_id, cid))

    def erase_customer(self, token: str) -> int:
        ids = [r["id"] for r in self.db.execute("SELECT id FROM conversations WHERE customer_token=?", (token,))]
        self.delete_conversations(ids)
        with self.db:
            self.db.execute("DELETE FROM rag_labels WHERE customer_token=?", (token,))
        return len(ids)

    def delete_conversations(self, ids) -> None:
        with self.db:
            for i in ids:
                self.db.execute("DELETE FROM reviews WHERE conversation_id=?", (i,))
                self.db.execute("DELETE FROM finals WHERE conversation_id=?", (i,))
                self.db.execute("DELETE FROM golden WHERE conversation_id=?", (i,))  # built from this customer's words
                self.db.execute("DELETE FROM conversations WHERE id=?", (i,))

    # ------------------------------------------------------------- reviews
    def save_review(self, cid: str, annotator: str, status: str, body: dict) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO reviews VALUES(?,?,?,?,?)",
                            (cid, annotator, status, self._now(), json.dumps(redact_deep(body))))

    def _review(self, r) -> dict:
        return {**json.loads(r["body"]), "conversation_id": r["conversation_id"], "annotator": r["annotator"],
                "status": r["status"], "updated": r["updated"]}

    def review(self, cid: str, annotator: str) -> dict | None:
        r = self.db.execute("SELECT * FROM reviews WHERE conversation_id=? AND annotator=?", (cid, annotator)).fetchone()
        return self._review(r) if r else None

    def reviews(self, status: str | None = None) -> list[dict]:
        rows = self.db.execute("SELECT * FROM reviews" + (" WHERE status=?" if status else ""), (status,) if status else ())
        return [self._review(r) for r in rows]

    # ------------------------------------------------------------- the reviewer's final decision
    def save_final(self, cid: str, reviewer: str, body: dict) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO finals VALUES(?,?,?,?)", (cid, reviewer, self._now(), json.dumps(redact_deep(body))))

    def finals(self) -> dict[str, dict]:
        return {r["conversation_id"]: {**json.loads(r["body"]), "reviewer": r["reviewer"], "updated": r["updated"]}
                for r in self.db.execute("SELECT * FROM finals")}

    # ------------------------------------------------------------- RAG answer labels
    def save_rag_label(self, cid: str, annotator: str, token: str, status: str, body: dict) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO rag_labels VALUES(?,?,?,?,?,?)", (cid, annotator, token, status, self._now(), json.dumps(redact_deep(body))))

    def _rag(self, r) -> dict:
        return {**json.loads(r["body"]), "conversation_id": r["conversation_id"], "annotator": r["annotator"], "status": r["status"], "updated": r["updated"]}

    def rag_label(self, cid: str, annotator: str) -> dict | None:
        r = self.db.execute("SELECT * FROM rag_labels WHERE conversation_id=? AND annotator=?", (cid, annotator)).fetchone()
        return self._rag(r) if r else None

    def rag_labels(self, status: str | None = None) -> list[dict]:
        rows = self.db.execute("SELECT * FROM rag_labels" + (" WHERE status=?" if status else "") + " ORDER BY rowid", (status,) if status else ())
        return [self._rag(r) for r in rows]

    def delete_rag_labels(self) -> None:
        with self.db:
            self.db.execute("DELETE FROM rag_labels")

    # ------------------------------------------------------------- golden proposals and runs
    def propose_golden(self, case: dict, proposed_by: str, conversation_id: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO golden VALUES(?,?,?,?,?,?)",
                            (case["id"], "proposed", proposed_by, None, conversation_id, json.dumps(redact_deep(case))))

    def approve_golden(self, gid: str, approved_by: str) -> None:
        with self.db:
            self.db.execute("UPDATE golden SET status='approved', approved_by=? WHERE id=?", (approved_by, gid))

    def extra_golden(self) -> list[dict]:
        return [{**json.loads(r["body"]), "status": r["status"], "proposed_by": r["proposed_by"], "approved_by": r["approved_by"]}
                for r in self.db.execute("SELECT * FROM golden")]

    def save_run(self, run_id: str, body: dict) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO runs VALUES(?,?,?)", (run_id, self._now(), json.dumps(body)))

    def runs(self) -> list[dict]:
        return [{"id": r["id"], "created": r["created"], **json.loads(r["body"])}
                for r in self.db.execute("SELECT * FROM runs ORDER BY rowid")]
