"""Product-neutral work-tracker adapter interface (docs/07-integration.md section 2).

An adapter only translates and stores. Identity, transition tables, roles, dependencies,
leases, exit criteria, facts schema validation and evidence belong to the shared rules layer
(docs/specs/tracker-service.md sections 1 and 2), never to an adapter. The two storage
guarantees every adapter does give are optimistic concurrency and idempotent create, both
atomic; a failed write leaves nothing behind.

Items are plain dicts using only the vocabulary of ``contracts/tracker.tools.yaml``
``model``: every ``COMMON_FIELDS`` key plus every key of ``TYPE_FIELDS[type]`` (``None`` when
unset). ``version`` is an int; ``created_at`` / ``updated_at`` are ISO 8601 UTC strings. A
case's ``case_id`` is its own ``id``. The tenant comes only from the run context; no method
accepts it.

Errors are :class:`aios.common.errors.ToolError`: ``CONFLICT`` for a stale
``expected_version``, ``SCHEMA_VIOLATION`` for input outside the model (including an unknown
item id), ``TRACKER_UNAVAILABLE`` (retryable) when the store cannot be reached.

Cursors of ``changes_since`` are opaque strings; ``None`` means "from the beginning".
Delivery is at least once (a timestamp cursor, as in Jira, may repeat a change).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from aios.common.errors import ToolError

__all__ = [
    "COMMON_FIELDS",
    "INITIAL_STATUS",
    "TYPE_FIELDS",
    "CaseNotOpen",
    "Change",
    "ChangeSet",
    "CreateResult",
    "TrackerAdapter",
]

# Mirrors contracts/tracker.tools.yaml `model`; a unit test compares the two.
COMMON_FIELDS = (
    "id",
    "type",
    "status",
    "tenant_id",
    "process_id",
    "case_id",
    "title",
    "summary_md",
    "created_at",
    "updated_at",
    "version",
)
TYPE_FIELDS: Mapping[str, tuple[str, ...]] = {
    "case": ("facts",),
    "step": ("step_id", "role", "outcome", "wake_on", "wake_at", "lease", "action_ids"),
    "approval": ("action_id", "approver_role", "decided_by", "decided_at", "decision_note", "payload_hash"),
    "exception": ("exception_type", "owner_role", "step_id", "resolution"),
}
# Status of a new item when `create` is not given one (the first status of each type).
INITIAL_STATUS: Mapping[str, str] = {"case": "open", "step": "ready", "approval": "pending", "exception": "open"}


class CaseNotOpen(ToolError):
    """``require_open_case`` was set and the item's case is missing, not a case, or not ``open``.

    Code ``INVALID_STATUS``. Nothing was written.
    """

    def __init__(self, message: str = "the case of the item is not open") -> None:
        super().__init__("INVALID_STATUS", message)


@dataclass(frozen=True, slots=True)
class CreateResult:
    item: dict[str, Any]
    created: bool


@dataclass(frozen=True, slots=True)
class Change:
    item_id: str
    case_id: str | None


@dataclass(frozen=True, slots=True)
class ChangeSet:
    changes: list[Change]
    cursor: str


class TrackerAdapter(ABC):
    """One work-tracker product behind the canonical model."""

    @abstractmethod
    def get(self, item_id: str) -> dict[str, Any]:
        """Return one item in canonical form."""

    @abstractmethod
    def search(
        self,
        type: str | None = None,
        status: Sequence[str] | None = None,
        case_id: str | None = None,
        role: str | None = None,
        updated_since: str | None = None,
    ) -> list[dict[str, Any]]:
        """Items matching every given filter, oldest first.

        ``status`` matches any of the listed values. ``updated_since`` is an ISO 8601 time
        with a timezone and is inclusive.
        """

    @abstractmethod
    def create(
        self,
        type: str,
        fields: Mapping[str, Any],
        idempotency_key: str,
        *,
        require_open_case: bool = False,
    ) -> CreateResult:
        """Create an item, or return the one already created with ``idempotency_key``.

        With ``require_open_case`` the adapter must, in the same atomic step as the write and
        before looking at ``idempotency_key``, confirm that the case named by
        ``fields["case_id"]`` exists, is a case and has status exactly ``open``; otherwise it
        raises :class:`CaseNotOpen` and writes nothing (a missing ``case_id`` fails closed). An
        adapter that cannot do this atomically may ignore the parameter: the rules layer
        checks the case before writing as well. That is a known limit (window between the
        check and the write), not a guarantee.
        """

    @abstractmethod
    def update(self, item_id: str, fields: Mapping[str, Any], expected_version: int) -> dict[str, Any]:
        """Replace the given fields (not ``status``); return the item."""

    @abstractmethod
    def transition(
        self,
        item_id: str,
        to_status: str,
        expected_version: int,
        fields: Mapping[str, Any] | None = None,
        *,
        require_open_case: bool = False,
    ) -> dict[str, Any]:
        """Set the status and replace the given fields (as ``update``) in ONE write; return the item.

        Status and fields (e.g. ``lease``, ``outcome``, ``wake_on``, ``wake_at``) are stored
        together or not at all, adding one to ``version``. Whether the move is legal is the
        rules layer's job.

        ``require_open_case`` works as in ``create`` for the item's own ``case_id``; the case
        is checked after the item is read and before the version, so a case that is not open
        gives :class:`CaseNotOpen` even for a stale ``expected_version``. An adapter that
        cannot check atomically may ignore it.
        """

    @abstractmethod
    def comment(self, item_id: str, body: str, *, author: str) -> str:
        """Add a comment; return its id. The caller (rules layer) supplies the author."""

    @abstractmethod
    def get_comments(self, item_id: str) -> list[dict[str, Any]]:
        """Comments of an item, oldest first: ``id``, ``item_id``, ``author``, ``body``, ``created_at``."""

    @abstractmethod
    def get_facts(self, case_id: str) -> dict[str, Any]:
        """The facts of a case (``{}`` when none were set)."""

    @abstractmethod
    def set_facts(self, case_id: str, facts: Mapping[str, Any], expected_version: int) -> dict[str, Any]:
        """Replace the facts of a case; return the case item. Merging is the rules layer's job."""

    @abstractmethod
    def resolve_human(self, user_ref: str) -> frozenset[str]:
        """Human roles of a user; empty for anyone not known as a human (default deny).

        Raises :class:`ToolError` when the role data cannot be read.
        """

    @abstractmethod
    def changes_since(self, cursor: str | None) -> ChangeSet:
        """Changes after ``cursor`` in write order, and the cursor to pass next time."""

    @abstractmethod
    def item_url(self, item_id: str) -> str | None:
        """Web address of the item, or ``None`` when the product has no web interface."""
