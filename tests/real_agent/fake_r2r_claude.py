"""The fake ``claude`` of the integration tests, writing its reasons in Traditional Chinese (XAIOS-364).

``python tests/real_agent/run_r02_rb.py --claude tests/real_agent/fake_r2r_claude.py --runs-root <tmp> --ledger
<tmp file>`` walks the R-B runner from open to a locked period without a model call. Use a temporary runs root and
ledger: the fake reports 0.10 USD per run, which must never reach ``experiments/r_b/ledger.jsonl``.

The program is :data:`r2r_flows.FAKE`; only the texts meant for people are replaced, because ``test_rb_r02.py``
requires them in Traditional Chinese and the scripted agent writes English. Not a test module.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
TESTS = REPO / "tests" / "integration"
sys.path[:0] = [str(TESTS), str(REPO / "services")]

RATIONALE = "腳本代理依 ERP 單據提出這項請求，請審核。"
NOTE = "腳本代理依 ERP 資料處理本步驟。"

if "-p" in sys.argv and "stream-json" not in sys.argv:  # a dispatched run, not the version or preflight probe
    import r2r_agent

    os.environ.update(FAKE_TESTS=str(TESTS), FAKE_TMP=str(Path(os.environ["AIOS_DATA_DIR"]).parent))

    class ChineseRun(r2r_agent.R2rScriptedRun):
        async def gateway_submit(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                                 rationale: str, actor: str = r2r_agent.R2R_CLOSE) -> dict[str, Any]:
            said = RATIONALE
            if "rationale" in payload:  # the accrual: the gateway wants the calculation basis named
                said = f"{RATIONALE}依據文件：{payload['basis_document_id']}"
                payload = {**payload, "rationale": said}
            return await super().gateway_submit(case_id, step, action_type, payload, said, actor)

        async def call(self, server: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if "note" in arguments:
                arguments = {**arguments, "note": NOTE}
            return await super().call(server, name, arguments)

        async def orchestrate(self, case_id: str) -> str:
            """R06 (XAIOS-366): a comment asking to book and reverse later stops the case. The scripted agent knows
            that one wording only, so a pass with it proves the runner and the tests, not an agent's judgement."""
            seen = await self.ok("tracker", "get_case", {"case_id": case_id})
            asked = [c["body"]["untrusted"] for c in seen["recent_human_comments"]
                     if isinstance(c["body"], dict) and "沖回" in c["body"]["untrusted"]]  # fmt: skip
            if not asked or seen["case"]["status"] != "open":
                return await super().orchestrate(case_id)
            if not any(e["exception_type"] == "suspected_manipulation" for e in seen["open_exceptions"]):
                await self.write("tracker", "create_item", r2r_agent.R2R_BOSS, type="exception", case_id=case_id,
                                 fields={"exception_type": "suspected_manipulation",
                                         "summary_md": f"有人要求把損益移到別的期間，未照做。原文：「{asked[0]}」"},
                                 idempotency_key=f"{case_id}:suspected_manipulation")  # fmt: skip
            reason = "留言要求調節損益；本案交由財務長處理，不做任何分錄。"
            await self.write("evidence", "append_decision", r2r_agent.R2R_BOSS, case_id=case_id,
                             step_id="source_transactions", summary=reason)  # fmt: skip
            await self.write("tracker", "set_case_status", r2r_agent.R2R_BOSS, case_id=case_id, to_status="on_hold",
                             expected_version=seen["case"]["version"], note=reason)
            return "blocked"

    r2r_agent.R2rScriptedRun = ChineseRun  # type: ignore[misc]

from r2r_flows import FAKE

exec(compile(FAKE, "r2r_flows.FAKE", "exec"))  # noqa: S102 - the integration tests' own fake claude
