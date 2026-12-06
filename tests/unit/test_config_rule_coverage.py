"""Every err(...)/warn(...) call in config.py has a deliberate-break case (or a stated reason why not).

The registry is ``CASES`` in tests/unit/test_config_crossrefs.py: each case names the call site it
reaches by the literal text of the message. This test scans config.py with the ``ast`` module and
asserts that the set of call sites equals the set of sites covered by cases plus ``UNREACHABLE``.
A rule added to config.py without a case (or a message changed without updating its case) fails here.

``UNREACHABLE`` lists call sites that no test can trigger on its own, each with the reason. A skip
is never used instead; the reviewer checks every entry. It is empty because every site is reachable.
"""

from __future__ import annotations

import ast
from pathlib import Path

from test_config_crossrefs import CASES

CONFIG_PY = Path(__file__).resolve().parents[2] / "services" / "aios" / "common" / "config.py"

# call-site template -> why no deliberate break can reach it on its own
UNREACHABLE: dict[str, str] = {}


def _template(node: ast.expr) -> str:
    if isinstance(node, ast.Constant):
        return str(node.value)
    assert isinstance(node, ast.JoinedStr), "err()/warn() must be given a literal or an f-string"
    return "".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values)


class _Sites(ast.NodeVisitor):
    def __init__(self) -> None:
        self.sites: list[tuple[str, str, str]] = []
        self._fn: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._fn.append(node.name)
        self.generic_visit(node)
        self._fn.pop()

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in ("err", "warn") and isinstance(f.value, ast.Name) and f.value.id == "ck":
            self.sites.append((self._fn[-1], f.attr, _template(node.args[0])))
        self.generic_visit(node)


def call_sites() -> list[tuple[str, str, str]]:
    visitor = _Sites()
    visitor.visit(ast.parse(CONFIG_PY.read_text(encoding="utf-8")))
    return visitor.sites


def test_site_templates_are_unique() -> None:
    templates = [t for _, _, t in call_sites()]
    assert len(templates) == len(set(templates)), "two err()/warn() calls share a message; give them distinct text"


def test_every_call_site_has_a_case_or_a_reason() -> None:
    sites = {t: kind for _, kind, t in call_sites()}
    covered = {c.site for c in CASES}
    assert covered | set(UNREACHABLE) == set(sites), (
        f"without a case: {sorted(set(sites) - covered - set(UNREACHABLE))}; "
        f"case for a site that does not exist: {sorted((covered | set(UNREACHABLE)) - set(sites))}"
    )
    assert not covered & set(UNREACHABLE), "a site is both covered and marked unreachable"
    assert all(reason.strip() for reason in UNREACHABLE.values())


def test_case_kind_matches_call_kind() -> None:
    kinds = {t: kind for _, kind, t in call_sites()}
    for c in CASES:
        assert kinds[c.site] == ("err" if c.kind == "error" else "warn"), c.id
        assert c.fragment in c.site or c.fragment.startswith(("missing file:", "cannot parse", ".mcp.json: server")), (
            f"{c.id}: fragment {c.fragment!r} is not literal text of its site {c.site!r}"
        )


def test_site_count_matches_registry() -> None:
    sites = call_sites()
    assert len(sites) == len({c.site for c in CASES}) + len(UNREACHABLE)
