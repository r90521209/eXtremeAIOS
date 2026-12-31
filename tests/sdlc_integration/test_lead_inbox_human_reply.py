"""Lead inbox human replies (XAIOS-247): one test per acceptance criterion.

The tests run lead_inbox.main() (the CLI: scan, then record); the repository, the events and the out-of-repo ledger all
live in a temporary directory.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import lead_inbox as inbox  # noqa: E402

T0 = 2000000000
REPLY_KEY = "XAIOS-1:1:human_reply"


def comment(cid: str, account: str, minute: int, text: str) -> dict:
    created = datetime.fromtimestamp(T0 + minute * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    return {"id": cid, "authorId": account, "author": account, "created": created, "text": text}


REPLY = comment("1", "acc-human", 0, "> [m2/s2] 請選 A 或 B\n選 A")   # quoting the lead does not make it a lead comment
WORKER = comment("2", "acc-1", 1, "[m1/s1] 收到人類回覆")
LEAD = comment("3", "acc-2", 2, "[m2/s2] 依回覆處理")


def ticket(*comments: dict) -> dict:
    return {"status": "In Progress", "labels": ["human-input"], "comments": list(comments)}


class LeadInboxHumanReply(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        (self.repo / "config").mkdir(parents=True)
        (self.repo / "config" / "agents.yaml").write_text(
            "agents:\n  - id: m1\n    jira_account_id: acc-1\n  - id: m2\n    jira_account_id: acc-2\n", encoding="utf-8")
        self.fixture = Path(tmp.name) / "fixture.json"
        env = mock.patch.dict(os.environ, {"AIOS_LEAD_FREEZE_DIR": str(Path(tmp.name) / "freeze"),
                                           "LEAD_INBOX_FIXTURE": str(self.fixture), "PYTHONDONTWRITEBYTECODE": "1"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("LEAD_INBOX_OVERDUE_MINUTES", None)

    def scan_and_record(self, minute: int, *comments: dict, fail_claims: bool = False) -> dict:
        claims = {"ok": True, "lead": {"key": "_lead", "machine": "m2", "session": "s2"}, "claims": []}
        self.fixture.write_text(json.dumps({"tickets": {"XAIOS-1": ticket(*comments)}, "claims": claims,
                                            "fail_claims": fail_claims}), encoding="utf-8")
        os.environ["LEAD_INBOX_NOW"] = str(T0 + minute * 60)
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["lead_inbox.py", "--repo", str(self.repo)]), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            inbox.main()
        return json.loads(out.getvalue())

    def lead_misses(self) -> list:
        lines = [ln for p in (self.repo / ".tmp" / "events").glob("*.jsonl") for ln in p.read_text(encoding="utf-8").splitlines()]
        return [e for e in map(json.loads, lines) if e["event"] == "lead_miss"]

    def test_ac1_only_a_lead_comment_answers_a_human_reply(self) -> None:
        after_worker = self.scan_and_record(5, REPLY, WORKER)

        self.assertIsNone(after_worker["check_failed"])
        self.assertEqual([i["key"] for i in after_worker["items"]], [REPLY_KEY])

        after_lead = self.scan_and_record(6, REPLY, WORKER, LEAD)

        self.assertIsNone(after_lead["check_failed"])
        self.assertEqual(after_lead["items"], [])

    def test_ac2_unreadable_claims_do_not_reopen_an_answered_reply(self) -> None:
        res = self.scan_and_record(30, REPLY, LEAD, fail_claims=True)

        self.assertIsNotNone(res["check_failed"])
        self.assertEqual(res["items"], [])
        self.assertEqual(self.lead_misses(), [])


if __name__ == "__main__":
    unittest.main()
