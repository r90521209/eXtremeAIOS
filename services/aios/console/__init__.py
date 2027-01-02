"""Ops console: the read-only data API and the guards of the demo write endpoints.

Spec: docs/specs/ops-console.md (sections 4, 5.1, 5.2, 5.6, 6) and D77. Start with :class:`ConsoleService`.

The service is imported on first use only: the demo launcher (``aios.console.demo_start``) must be able to say which
Python package is missing before anything imports one.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aios.console.server import ConsoleService, ConsoleStartError, DemoRequest

__all__ = ["ConsoleService", "ConsoleStartError", "DemoRequest"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from aios.console import server

        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
