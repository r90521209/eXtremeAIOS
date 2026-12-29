"""Lead inbox overdue limit of 20 minutes (XAIOS-245): one test per acceptance criterion AC2-AC4.

The tests run lead_inbox.main() (the CLI: scan, then record) with the production default limit; the repository, the events
and the out-of-repo ledger all live in a temporary directory.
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


def comment(cid: str, account: str, minute: int, text: str) -> dict:
    created = datetime.fromtimestamp(T0 + minute * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    return {"id": cid, "authorId": account, "author": account, "created": created, "text": text}


def request(cid: str) -> dict:
    return comment(cid, "acc-1", 0, "[m1/s1] lead, please reap the stale claim")


def ticket(*comments: dict) -> dict:
    return {"status": "In Progress", "labels": [], "comments": list(comments)}


class LeadInboxOverdueLimit(unittest.TestCase):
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

    def scan_and_record(self, minute: int, tickets: dict) -> dict:
        claims = {"ok": True, "lead": {"key": "_lead", "machine": "m2", "session": "s2"}, "claims": []}
        self.fixture.write_text(json.dumps({"tickets": tickets, "claims": claims}), encoding="utf-8")
        os.environ["LEAD_INBOX_NOW"] = str(T0 + minute * 60)
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["lead_inbox.py", "--repo", str(self.repo)]), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            inbox.main()
        res = json.loads(out.getvalue())
        self.assertIsNone(res["check_failed"])
        return res

    def lead_misses(self) -> list:
        lines = [ln for p in (self.repo / ".tmp" / "events").glob("*.jsonl") for ln in p.read_text(encoding="utf-8").splitlines()]
        return [e for e in map(json.loads, lines) if e["event"] == "lead_miss"]

    def test_ac2_acknowledged_in_time_is_neither_overdue_nor_a_miss(self) -> None:
        ack = comment("2", "acc-2", 15, "[m2/s2] 收到，查證後回覆")

        res = self.scan_and_record(25, {"XAIOS-1": ticket(request("1"), ack)})

        self.assertEqual(res["overdue"], [])
        self.assertEqual(self.lead_misses(), [])

    def test_ac3_unanswered_is_overdue_only_after_20_minutes_and_recorded_once(self) -> None:
        tickets = {"XAIOS-1": ticket(request("1"))}
        key = "XAIOS-1:1:worker_request"

        early = self.scan_and_record(15, tickets)

        self.assertEqual([i["key"] for i in early["items"]], [key])
        self.assertEqual(early["overdue"], [])
        self.assertEqual(self.lead_misses(), [])

        first = self.scan_and_record(21, tickets)
        second = self.scan_and_record(21, tickets)

        self.assertEqual(first["overdue"], [key])
        self.assertEqual(second["overdue"], [key])
        self.assertEqual([e["data"]["item"] for e in self.lead_misses()], [key])

    def test_ac4_two_misses_do_not_freeze_and_the_third_does(self) -> None:
        tickets = {"XAIOS-1": ticket(request("1")), "XAIOS-2": ticket(request("2"))}
        self.scan_and_record(21, tickets)

        two = inbox.freeze_status(str(self.repo), "s2")

        self.assertEqual((two["count"], two["frozen"]), (2, False))

        self.scan_and_record(21, dict(tickets, **{"XAIOS-3": ticket(request("3"))}))
        three = inbox.freeze_status(str(self.repo), "s2")

        self.assertEqual((three["count"], three["frozen"]), (3, True))


if __name__ == "__main__":
    unittest.main()
