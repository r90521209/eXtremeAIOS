"""Ops console: the read-only data API and the guards of the demo write endpoints.

Spec: docs/specs/ops-console.md (sections 4, 5.1, 5.2, 5.6, 6) and D77. Start with :class:`ConsoleService`.
"""

from aios.console.server import ConsoleService, ConsoleStartError, DemoRequest

__all__ = ["ConsoleService", "ConsoleStartError", "DemoRequest"]
