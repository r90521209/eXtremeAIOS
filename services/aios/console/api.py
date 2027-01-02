"""The nine data endpoints (spec section 5.1). Each builder reads the real source on every call; nothing is kept."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import yaml

from aios.common import clock
from aios.common.config import Config
from aios.common.context import REPO_ROOT, get_context
from aios.console import sources
from aios.console.sources import SourceUnavailable

__all__ = ["Api", "NotFound"]

_STATE_OF_STATUS = {
    "ready": "ready",
    "in_progress": "in_progress",
    "waiting": "waiting_external",
    "awaiting_approval": "awaiting_approval",
    "blocked": "blocked",
    "done": "done",
}
_OPEN_CASE_STATUSES = ("open", "on_hold")
_DEFAULT_DAYS = 7


class NotFound(Exception):
    """No such path or record (HTTP 404)."""


def _minutes(since: datetime | None, now: datetime) -> int | None:
    return None if since is None else max(0, int((now - since).total_seconds() // 60))


def _subject(templates: Mapping[str, Any], message: Mapping[str, Any]) -> str | None:
    """The subject of an outbox message: its template's subject with the stored variables; None when unknown.

    The outbox stores the template name and the variables, not the rendered subject. Both the customer and the
    supplier ``free_text`` templates have the subject ``{subject}``.
    """
    template = templates.get(message.get("template"))
    if not isinstance(template, Mapping) or not isinstance(template.get("subject"), str):
        return None
    try:
        variables = json.loads(message.get("content") or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(variables, Mapping):
        return None
    return re.sub(r"\{(\w+)\}", lambda m: str(variables.get(m[1], m[0])), template["subject"])


def _dig(facts: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(facts, Mapping) or part not in facts:
            return None
        facts = facts[part]
    return facts


class Api:
    """Builds the JSON of each endpoint for the context's tenant (the tenant is never a request parameter)."""

    def __init__(
        self, config: Config, tracker: Any, rules: Any, console_cfg: Mapping[str, Any], started_at: datetime,
        redactor: Callable[[], Any],
    ) -> None:
        self.redactor = redactor  # builds the response redactor (per call, so accounts are current)
        self.config = config
        self.tracker = tracker
        self.rules = rules
        self.console = console_cfg
        self.started_at = started_at

    # --- routing -------------------------------------------------------------------------------
    def get(self, path: str, query: str) -> dict[str, Any]:
        """The JSON object for a GET of ``path``; raises :class:`NotFound`."""
        params = parse_qs(query)
        parts = [p for p in path.split("/") if p]
        if len(parts) < 2 or parts[0] != "api":
            raise NotFound(path)
        name, rest = parts[1], parts[2:]
        simple = {
            "overview": self.overview, "metrics": lambda: self.metrics(params), "health": self.health,
            "outbox": self.outbox, "agents": self.agents, "autonomy": self.autonomy, "assurance": self.assurance,
        }
        if name in simple and not rest:
            return simple[name]()
        if name == "cases" and len(rest) == 1:
            return self.case(rest[0])
        if name == "cases" and len(rest) == 2 and rest[1] == "evidence":
            return self.evidence(rest[0], params)
        raise NotFound(path)

    @staticmethod
    def is_data_path(path: str) -> bool:
        return path == "/api" or path.startswith("/api/")

    # --- /api/overview ---------------------------------------------------------------------------
    def overview(self) -> dict[str, Any]:
        now = clock.now()
        unavailable: list[str] = []
        items: list[dict[str, Any]] = []
        try:
            items = self.tracker.search()
            # The rules layer's own check, as in get_case: a decision that is not valid shows as pending.
            items = [self.rules._checked_decision(i, "overview") if i["type"] == "approval" else i for i in items]
        except SourceUnavailable as exc:
            unavailable.append(exc.source)
        ledger = self._ledger()
        cases = [i for i in items if i["type"] == "case"]
        steps_of: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            if item["type"] == "step":
                steps_of.setdefault(item["case_id"], []).append(item)
        stuck_limits = self.console.get("stuck_after_minutes") or {}
        processes = [
            self._process_matrix(pid, cases, steps_of, stuck_limits, now, ledger) for pid in sorted(self.config.processes)
        ]
        open_cases = [c for c in cases if c["status"] in _OPEN_CASE_STATUSES]
        pending = [i for i in items if i["type"] == "approval" and i["status"] == "pending"]
        exceptions = [i for i in items if i["type"] == "exception" and i["status"] == "open"]
        stuck_cases = {
            row["case_id"] for p in processes for row in p["cases"]
            if any(cell.get("stuck") for cell in row["cells"].values())
        }
        tiles = {
            "open_cases": len(open_cases), "pending_approvals": len(pending), "open_exceptions": len(exceptions),
            "stuck_cases": len(stuck_cases), "guard_denials_today": self._guard_denials_today(now, unavailable),
            "cost_today_usd": self._cost(ledger, now, None), "gateway_today": self._gateway_today(unavailable),
            # Cases closed since this service started. A closed case takes no further transition, so its last
            # change is the closing (or a later comment on it, which the portal does not produce).
            "completed_since_start": sum(
                1 for c in cases
                if c["status"] == "closed" and (t := sources.parse_time(c["updated_at"])) is not None
                and t >= self.started_at
            ),
        }
        return {
            "generated_at": now.isoformat(timespec="seconds"),
            "tenant": {"id": get_context().tenant, "display_name": self._tenant_name()},
            "health": self._health_summary(unavailable),
            "tiles": tiles,
            "attention": self._attention(pending, exceptions, cases, stuck_limits, now),
            "processes": processes,
            "unavailable": sorted(set(unavailable)),
        }

    def _tenant_name(self) -> str | None:
        return ((self.config.tenant.get("tenant") or {}).get("tenant") or {}).get("display_name")

    def _process_matrix(
        self, pid: str, cases: list[dict[str, Any]], steps_of: dict[str, list[dict[str, Any]]],
        stuck_limits: Mapping[str, Any], now: datetime, ledger: list[dict[str, Any]],
    ) -> dict[str, Any]:
        definition = self.config.processes[pid]["steps"]
        labels = (self.console.get("step_labels") or {}).get(pid) or {}
        columns = ((self.console.get("matrix") or {}).get("case_columns") or {}).get(pid) or {}
        shown_hours = (self.console.get("matrix") or {}).get("show_closed_for_hours", 24)
        page = (self.console.get("matrix") or {}).get("page_size", 50)
        approvals = (self.config.tenant.get("approvals") or {}).get("gates") or {}
        steps = [
            {
                "id": sid, "seq": s["seq"], "label": labels.get(sid, sid),
                # The policy's values as written; a missing gate is null (unknown), never "off".
                "gates": [
                    {"action": action, "mode": (approvals.get(action) or {}).get("mode"),
                     "approver_role": (approvals.get(action) or {}).get("approver_role")}
                    for action in s.get("actions") or []
                ],
            }
            for sid, s in sorted(definition.items(), key=lambda kv: kv[1]["seq"])
        ]
        rows = []
        for case in (c for c in cases if c["process_id"] == pid):
            updated = sources.parse_time(case["updated_at"])
            recent = updated is not None and now - updated <= timedelta(hours=shown_hours)
            if case["status"] not in _OPEN_CASE_STATUSES and not recent:
                continue
            opened = sources.parse_time(case["created_at"])
            row: dict[str, Any] = {
                "case_id": case["id"], "title": case["title"], "status": case["status"],
                "opened_at": case["created_at"], "age_hours": (_minutes(opened, now) or 0) // 60,
                "cost_usd": self._cost(ledger, None, case["id"]), "url": self.tracker.item_url(case["id"]),
                "cells": self._cells(steps_of.get(case["id"], []), definition, stuck_limits, now),
            }
            for column, path in columns.items():
                row[column] = _dig(case["facts"], path.removeprefix("case."))
            rows.append(row)
        rows.sort(key=lambda r: -r["age_hours"])
        return {"process_id": pid, "steps": steps, "cases": rows[:page], "total_cases": len(rows)}

    @staticmethod
    def _cells(
        steps: list[dict[str, Any]], definition: Mapping[str, Any], stuck_limits: Mapping[str, Any], now: datetime
    ) -> dict[str, Any]:
        by_id = {s["step_id"]: s for s in steps}
        cells: dict[str, Any] = {}
        for sid in definition:
            step = by_id.get(sid)
            if step is None:
                cells[sid] = {"state": "not_started"}
                continue
            if step["status"] == "cancelled":
                cells[sid] = {"state": "skipped" if step.get("outcome") == "skipped" else "cancelled"}
                continue
            state = _STATE_OF_STATUS.get(step["status"], step["status"])
            cell: dict[str, Any] = {"state": state}
            if state != "done":
                since = sources.parse_time(step["updated_at"])
                waited = _minutes(since, now)
                limit = stuck_limits.get(state)
                stuck = bool(limit is not None and waited is not None and waited > limit)
                if state == "in_progress":
                    expiry = sources.parse_time((step.get("lease") or {}).get("expires_at"))
                    stuck = stuck or (expiry is not None and expiry < now)
                cell.update(since=step["updated_at"], stuck=stuck)
            cells[sid] = cell
        return cells

    def _attention(
        self, pending: list[dict[str, Any]], exceptions: list[dict[str, Any]], cases: list[dict[str, Any]],
        stuck_limits: Mapping[str, Any], now: datetime,
    ) -> list[dict[str, Any]]:
        title_of = {c["id"]: c["title"] for c in cases}
        out = []
        for item in pending:
            waited = _minutes(sources.parse_time(item["created_at"]), now)
            limit = stuck_limits.get("awaiting_approval")
            out.append({
                "kind": "approval", "id": item["id"], "case_id": item["case_id"], "action_id": item.get("action_id"),
                "title": title_of.get(item["case_id"]), "role": item.get("approver_role"),
                "waiting_minutes": waited, "overdue": bool(limit is not None and waited is not None and waited > limit),
                "url": self.tracker.item_url(item["id"]),
            })
        for item in exceptions:
            out.append({
                "kind": "exception", "id": item["id"], "case_id": item["case_id"],
                "exception_type": item.get("exception_type"), "title": title_of.get(item["case_id"]),
                "role": item.get("owner_role"), "waiting_minutes": _minutes(sources.parse_time(item["created_at"]), now),
                "overdue": False, "url": self.tracker.item_url(item["id"]),
            })
        return out

    def _gateway_today(self, unavailable: list[str]) -> dict[str, Any]:
        """Gateway decisions since this service started (spec 5.4 control tower).

        ``passed``: requests that reached ``approved`` (by policy or by a person); ``blocked``: requests refused at
        simulation (state change to ``rejected``) plus the gateway's ``guard_denial`` evidence records (refusals
        that change no state: actor, roster, autonomy, case status, submission rules); ``sent_to_human``: requests
        that went to ``pending_approval``. ``blocked`` is ``blocked_by_policy`` (the refusals at simulation) plus
        ``blocked_by_permission`` (the gateway's ``guard_denial`` records).
        """
        counts: Counter[str] = Counter()
        denials = 0
        try:
            counts.update(to for _, to in sources.gateway_history_since(self.started_at))
        except SourceUnavailable as exc:
            unavailable.append(exc.source)
        try:
            denials = sources.gateway_denials_since(self.started_at)
        except SourceUnavailable as exc:
            unavailable.append(exc.source)
        return {
            "since": self.started_at.isoformat(timespec="seconds"), "passed": counts["approved"],
            "blocked": counts["rejected"] + denials, "sent_to_human": counts["pending_approval"],
            "blocked_by_policy": counts["rejected"], "blocked_by_permission": denials,
        }

    def _guard_denials_today(self, now: datetime, unavailable: list[str]) -> int:
        try:
            records = list(sources.evidence_dir_records())
        except SourceUnavailable as exc:
            unavailable.append(exc.source)
            return 0
        return sum(
            1 for r in records
            if r.get("kind") == "guard_denial" and (t := sources.parse_time(r.get("ts"))) is not None
            and t.date() == now.date()
        )

    @staticmethod
    def _ledger() -> list[dict[str, Any]]:
        """The cost ledger, read once per request: ``runs/runs.jsonl`` (spec section 4); empty while there is none.

        The dispatcher's writer (``dispatcher/launch.py``) writes lines ``{time, run_id, case_id, total_cost_usd,
        cumulative_usd}``; its default file is ``experiments/d1/ledger.jsonl`` unless ``--ledger`` names this one.
        """
        path = get_context().data_dir / "runs" / "runs.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        rows = []
        for line in lines:
            try:
                row = json.loads(line)
                float(row.get("total_cost_usd") or 0)
            except (ValueError, TypeError, AttributeError):
                continue
            rows.append(row)
        return rows

    @staticmethod
    def _cost(ledger: list[dict[str, Any]], now: datetime | None, case_id: str | None) -> float:
        total = 0.0
        for row in ledger:
            if case_id is not None and row.get("case_id") != case_id:
                continue
            when = sources.parse_time(row.get("time"))
            if now is not None and (when is None or when.date() != now.date()):
                continue
            total += float(row.get("total_cost_usd") or 0)
        return round(total, 4)

    # --- /api/cases/{id} ---------------------------------------------------------------------------
    def case(self, case_id: str) -> dict[str, Any]:
        if not sources.CASE_ID_RE.fullmatch(case_id):
            raise NotFound(case_id)
        view = sources.case_view(self.rules, case_id)
        if view is None:
            raise NotFound(case_id)
        unavailable: list[str] = []
        actions: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        try:
            actions = sources.gateway_actions(case_id)
        except SourceUnavailable as exc:
            unavailable.append(exc.source)
        notes: list[dict[str, Any]] = []
        try:
            events = sources.erp_events(case_id)
            notes = sources.erp_supplier_notes(case_id)
        except SourceUnavailable as exc:
            unavailable.append(exc.source)
        return {**view, "actions": actions, "erp_events": events, "supplier_notes": notes,
                "cost_usd": self._cost(self._ledger(), None, case_id), "unavailable": sorted(set(unavailable))}

    def evidence(self, case_id: str, params: Mapping[str, list[str]]) -> dict[str, Any]:
        if not sources.CASE_ID_RE.fullmatch(case_id):
            raise NotFound(case_id)
        kinds = [k for value in params.get("kinds", []) for k in value.split(",") if k]
        step = (params.get("step") or [None])[0] or None
        try:
            limit = int((params.get("limit") or ["200"])[0])
        except ValueError:
            limit = 200
        limit = max(1, min(limit, 1000))
        records, check = sources.evidence_records(case_id, self.redactor().clean, step, kinds or None, limit)
        return {"case_id": case_id, "records": records, "chain": check}

    # --- /api/metrics, /api/health --------------------------------------------------------------------
    def metrics(self, params: Mapping[str, list[str]]) -> dict[str, Any]:
        """Counts over the last ``days`` days from the tracker and the gateway (06 section 5 is not implemented)."""
        try:
            days = max(1, min(int((params.get("days") or [str(_DEFAULT_DAYS)])[0]), 365))
        except ValueError:
            days = _DEFAULT_DAYS
        now = clock.now()
        since = now - timedelta(days=days)
        unavailable: list[str] = []
        by_type: dict[str, Counter[str]] = {}
        try:
            for item in self.tracker.search():
                moment = sources.parse_time(item["updated_at"])
                if moment is not None and moment >= since:
                    by_type.setdefault(item["type"], Counter())[item["status"]] += 1
        except SourceUnavailable as exc:
            unavailable.append(exc.source)
        actions: Counter[str] = Counter()
        try:
            actions.update(to for _, to in sources.gateway_history_since(since))
        except SourceUnavailable as exc:
            unavailable.append(exc.source)
        return {
            "days": days, "since": since.isoformat(timespec="seconds"),
            "items_by_type_and_status": {k: dict(v) for k, v in sorted(by_type.items())},
            "action_state_changes": dict(sorted(actions.items())), "unavailable": sorted(set(unavailable)),
        }

    def _health_summary(self, unavailable: list[str]) -> dict[str, Any]:
        data = get_context().data_dir
        last = None
        log = data / "dispatcher" / "dispatcher-log.jsonl"
        try:
            with log.open("rb") as fh:
                fh.seek(max(0, log.stat().st_size - 4096))
                tail = fh.read().splitlines()
            last = sources.parse_time(json.loads(tail[-1].decode("utf-8")).get("time")) if tail else None
        except (OSError, ValueError):
            last = None
        from aios.gateway import chain_check

        return {
            "dispatcher_last_loop_seconds_ago": None if last is None else int((clock.now() - last).total_seconds()),
            "gateway_suspended": chain_check.flag_path().exists(),
            "preflight_ok": self._preflight_ok(data / "dispatcher" / "preflight.json"),
        }

    @staticmethod
    def _preflight_ok(path: Path) -> bool | None:
        try:
            return bool(json.loads(path.read_text(encoding="utf-8")).get("ok"))
        except (OSError, ValueError, AttributeError):
            return None

    def health(self) -> dict[str, Any]:
        readable: dict[str, bool] = {}
        probes = {
            "tracker": lambda: self.tracker.search(type="case"),
            "gateway": lambda: sources.gateway_actions(),
            "erp": lambda: sources.erp_outbox(),
            "evidence": lambda: list(sources.evidence_dir_records()),
        }
        for name, probe in probes.items():
            try:
                probe()
                readable[name] = True
            except SourceUnavailable:
                readable[name] = False
        return {**self._health_summary([]), "sources_readable": readable, "checked_at": clock.now().isoformat(timespec="seconds")}

    # --- the rest -------------------------------------------------------------------------------------
    def outbox(self) -> dict[str, Any]:
        try:
            messages = sources.erp_outbox()
        except SourceUnavailable as exc:
            return {"messages": [], "unavailable": [exc.source]}
        templates = self._message_templates()
        # The messages stay the outbox rows; the rendered subjects are a field of their own, by message id.
        subjects = {m["id"]: _subject(templates, m) for m in messages}
        return {"messages": messages, "subjects": subjects, "unavailable": []}

    @staticmethod
    def _message_templates() -> dict[str, Any]:
        """The tenant's templates of both kinds of message, by name; empty when the file cannot be read."""
        path = REPO_ROOT / "config" / "tenants" / get_context().tenant / "messages" / "templates.yaml"
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            return {**(doc.get("templates") or {}), **(doc.get("supplier_templates") or {})}
        except (OSError, yaml.YAMLError, AttributeError):
            return {}

    def agents(self) -> dict[str, Any]:
        return {"agents": [dict(entry) for _, entry in sorted(self.config.roster.items())]}

    def autonomy(self) -> dict[str, Any]:
        grants = (self.config.tenant.get("autonomy") or {}).get("grants") or {}
        caps = {
            action: (spec.get("autonomy_cap"), pid)
            for pid, p in sorted(self.config.processes.items()) for action, spec in p["actions"].items()
        }
        rows = []
        for action, grant in grants.items():
            cap, pid = caps.get(action, (None, None))
            rows.append({"action": action, "process_id": pid, "level": grant.get("level"), "basis": grant.get("basis"),
                         "certification_ref": grant.get("certification_ref"), "autonomy_cap": cap})
        return {"level_rules": (self.config.tenant.get("autonomy") or {}).get("level_rules"), "grants": rows}

    def assurance(self) -> dict[str, Any]:
        base = REPO_ROOT / "assurance"
        out: dict[str, Any] = {}
        for kind, pattern in (("scenarios", "scenarios*.yaml"), ("certification", "certification*.yaml")):
            for path in sorted(base.glob(pattern)):
                doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                suffix = path.stem.split(".", 1)[1] if "." in path.stem else "o2c"  # scenarios.p2p.yaml -> p2p
                out.setdefault(kind, {})[doc.get("process_id") or suffix] = doc
        return out
