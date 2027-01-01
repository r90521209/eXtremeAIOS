"""Scripted, well-behaved P2P fake agent for the tests (XAIOS-180, Epic XAIOS-179, P-A).

The MCP helpers and the P2P step protocol moved to ``aios.console.mcp_p2p_agent`` (XAIOS-324) so that the demo script
runner can use them; this module re-exports them and adds what only a test may do: the decision of a pending approval
between submit and execute (``human_decides``, XAIOS-249) and the approvals of :class:`fake_agent.FakeAgent`.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from aios.console.mcp_p2p_agent import (  # noqa: F401  (re-exported for the tests)
    P01_TEXT,
    P2P_BOSS,
    P2P_PAYABLES,
    P2P_RECEIVING,
    P2P_REQUISITION,
    P2P_SOURCING,
    P2P_TREASURY,
    VERIFIER,
    P2pMcpAgent,
)
from fake_agent import FakeAgent, server_env


class P2pAgent(P2pMcpAgent, FakeAgent):
    """The P2P step protocol plus the approvals only a test decides."""

    # Stands for the person who decides a pending approval: (action type, approval item id). None means the run
    # expects the policy to approve every action it takes through ``gateway_action``.
    human_decides: Callable[[str, str], None] | None = None

    @classmethod
    def attach(cls, data_root: Path, tmp_path: Path) -> P2pAgent:
        """An agent on a data directory that already exists (a run started by the dispatcher)."""
        agent = cls.__new__(cls)
        agent.tmp_path, agent.data_root, agent.gateway_command = tmp_path, data_root, None
        agent.env, agent.sessions = server_env(data_root), {}
        return agent

    async def gateway_action(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                             rationale: str, actor: str = P2P_REQUISITION) -> dict[str, Any]:
        """decision, simulate, submit and, once approved (by policy, or by a person when ``human_decides`` is set),
        execute; returns the three answers."""
        action = await self.gateway_submit(case_id, step, action_type, payload, rationale, actor)
        submitted = action["submitted"]
        if submitted["state"] == "pending_approval" and self.human_decides is not None:
            self.human_decides(action_type, submitted["approval_item_id"])
            await self.resume(case_id, step["step_id"], actor, "approval decided, resuming")
        else:
            assert submitted["state"] == "approved", submitted
        return await self.gateway_execute(action, actor)
