"""What every scripted case does when a person rejects an approval (XAIOS-325, shared with P2P by XAIOS-348).

``.claude/skills/step-protocol/SKILL.md`` section 6. What a rejection means for the process (the exception type and the
status of the case) is read from ``on_outcome.rejected`` of the step in ``config/processes/<process>/process.yaml``; a
step without one opens ``approval_rejected`` and leaves the case as it is. A rejection can only stop the case.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import yaml

from aios.console.mcp_agent import BOSS, REPO
from aios.console.mcp_p2p_agent import P2P_BOSS
from aios.console.script_mode import CaseContext, Outcome, Rejected, Rejection

ORCHESTRATORS = {"o2c": BOSS, "p2p": P2P_BOSS}
DEFAULT_EXCEPTION = "approval_rejected"
SUMMARY_MAX = 500  # the evidence server refuses a longer decision summary
CUT_MARK = "…（已截短，全文見核准單）"


def rejected_outcome(process_id: str, step_id: str) -> dict[str, Any]:
    """``on_outcome.rejected`` of the step in the process definition; empty when the step has none."""
    process = yaml.safe_load((REPO / "config" / "processes" / process_id / "process.yaml").read_text(encoding="utf-8"))
    step = next(s for s in process["steps"] if s["id"] == step_id)
    return dict(step.get("on_outcome", {}).get("rejected", {}))


def on_rejected(step_id: str, actor: str) -> Callable[[CaseContext, Rejection], Awaitable[Outcome]]:
    """The hook of a wait: the role agent takes the step again, opens the exception and blocks it.

    The person's reason is data: it is copied into the records and never decides what the script does.
    """

    async def hook(ctx: CaseContext, rejection: Rejection) -> Outcome:
        a, case_id = ctx.agent, ctx.case_id
        process_id = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]["process_id"]
        effect = rejected_outcome(process_id, step_id)
        approval = (await a.ok("tracker", "get_item", {"item_id": rejection.approval_id}))["item"]
        # The gateway looks the decision up here and records the request as denied; nothing is written to the ERP.
        answer = await a.call("gateway", "execute_action",
                              {"actor": actor, "run_id": a.run_id, "action_id": approval["action_id"]})
        assert answer.get("state") == "denied", answer
        reason = rejection.reason or "（未填）"
        note = f"核准單 {rejection.approval_id} 被退回。退回原因：{reason}"
        step = await a.step_of(case_id, step_id)
        await a.write("tracker", "transition_item", actor, item_id=step["id"], to_status="in_progress",
                      expected_version=step["version"], note="核准被退回，接回步驟")
        await a.write("tracker", "claim_item", actor, item_id=step["id"], lease_minutes=20)
        await a.write("tracker", "create_item", actor, type="exception", case_id=case_id,
                      fields={"exception_type": effect.get("open_exception", DEFAULT_EXCEPTION), "step_id": step_id,
                              "title": "核准被退回", "summary_md": f"{note}\n\n需要人決定如何處理此案件。"},
                      idempotency_key=f"{case_id}:{step_id}:approval-rejected")
        summary = f"核准人退回，原因：{reason}"
        if len(summary) > SUMMARY_MAX:
            summary = summary[:SUMMARY_MAX - len(CUT_MARK)] + CUT_MARK
        await a.write("evidence", "append_decision", actor, case_id=case_id, step_id=step_id, summary=summary)
        current = await a.step_of(case_id, step_id)
        await a.write("tracker", "transition_item", actor, item_id=step["id"], to_status="blocked",
                      expected_version=current["version"], outcome="rejected", note=note)
        if "case" in effect:  # the last write: no step of a case that is not open can be claimed or acted on
            case = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]
            await a.write("tracker", "set_case_status", ORCHESTRATORS[process_id], case_id=case_id,
                          to_status=effect["case"], expected_version=case["version"], note=note)
        return Rejected("核准被退回，已開例外工單")

    return hook
