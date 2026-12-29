"""Lead inbox false positives (XAIOS-138): one test per problem in the ticket."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / ".claude" / "hooks"))
sys.path.insert(0, str(REPO / "scripts"))

import lead_inbox as inbox  # noqa: E402
import lead_inbox_hook as hook  # noqa: E402
import lead_inbox_shell as sh  # noqa: E402


class LeadInboxFalsePositives(unittest.TestCase):
    def test_stale_claim_wait_starts_when_the_claim_went_stale(self) -> None:
        # a claim 61 minutes past its last heartbeat went stale 1 minute ago (claim_stale_minutes 60): not overdue yet
        fixture = {
            "tickets": {"XAIOS-1": {"status": "Done", "labels": [], "comments": []}},
            "claims": {"ok": True, "lead": {"key": "_lead", "machine": "m2", "session": "s2"},
                       "claims": [{"key": "XAIOS-1", "machine": "m1", "session": "s1", "sha": "abc", "age_min": 61.0, "stale": True}]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            fx = Path(tmp) / "fx.json"
            fx.write_text(json.dumps(fixture), encoding="utf-8")
            env = dict(os.environ, LEAD_INBOX_FIXTURE=str(fx), LEAD_INBOX_NOW="2000000000")
            out = subprocess.run([sys.executable, str(REPO / "scripts" / "lead_inbox.py"), "--no-record"],
                                 capture_output=True, text=True, env=env, check=False)
        res = json.loads(out.stdout)
        item = next(i for i in res["items"] if i["kind"] == "stale_claim_done")
        self.assertEqual(item["minutes"], 1.0)
        self.assertEqual(res["overdue"], [])

    def test_stop_rescans_before_blocking(self) -> None:
        stale = {"lead": {"machine": "m2"}, "overdue": ["XAIOS-1:c:ready_for_gate"], "overdue_minutes": 10, "items": []}
        fresh = {"lead": {"machine": "m2"}, "overdue": [], "overdue_minutes": 10, "items": []}
        with mock.patch.dict(os.environ, {"SDLC_MACHINE_ID": "m2"}), \
                mock.patch.object(hook.inbox, "get_result", side_effect=lambda repo, force=False: fresh if force else stale):
            code, out, _ = hook.handle_stop({})
        self.assertEqual((code, out), (0, ""))

    def test_read_only_commands_and_prose_are_not_inbox_writes(self) -> None:
        project = str(REPO)
        freeze = os.path.join(project, ".claude", "aios-lead-freeze")
        prose = "(lead_miss) events > metrics/events are append-only; rm is denied\n"
        allowed = [
            "python -c \"import json; print(json.load(open('.tmp/m3/result.json')))\"",
            "python ~/.ai-skills/jira/scripts/jira.py comment XAIOS-1 --body-file - <<'EOF'\n" + prose + "EOF",
        ]
        denied = [
            "cat <<'EOF' | python\nimport os; os.remove('metrics/events/x.jsonl')\nEOF",
            "python -c \"import os; os.remove('.tmp/lead_inbox/state.json')\"",
        ]
        for cmd in allowed:
            self.assertIsNone(sh.protect_denial(cmd, project, project, freeze, True), cmd)
        for cmd in denied:
            self.assertEqual(sh.protect_denial(cmd, project, project, freeze, True), "record", cmd)

    def test_backlog_ticket_worker_request_is_listed(self) -> None:
        ticket = {"status": "Backlog", "labels": [], "comments": [
            {"id": "1", "authorId": "acc-1", "author": "worker", "created": "2033-05-18T03:00:00+0000",
             "text": "[m1/s1] lead, please reap the stale claim"}]}

        class Jira:
            def search(self, jql):
                # honours the status and label conditions of the JQL, as Jira would
                if ticket["status"] in re.findall(r"\bstatus\s*!=\s*(\w+)", jql) or ("labels in" in jql and not ticket["labels"]):
                    return []
                return [{"key": "XAIOS-1", "status": ticket["status"]}]

            def get(self, key):
                return dict(ticket, key=key)

        def claims():
            return {"ok": True, "lead": {"machine": "m2", "session": "s2", "started": 1.0}, "claims": []}

        res = inbox.scan(Jira(), claims, {"acc-1"}, {"Done"}, 2000000000.0)
        self.assertIsNone(res["check_failed"])
        self.assertEqual([(i["ticket"], i["kind"]) for i in res["items"]], [("XAIOS-1", "worker_request")])


if __name__ == "__main__":
    unittest.main()
