"""Evidence command-line tool: ``python3 -m aios.tools.evidence show|verify|export`` (XAIOS-33).

Read-only (principle 3): it calls only ``chain.read`` and ``chain.verify``, never ``append``
or the spool, and never creates or changes a chain file or a blob. The tenant comes only
from the run context (``AIOS_TENANT``; principle 7), there is no ``--tenant`` option.

Exit codes (interface constants, principle 9):

- 0 success
- 1 an evidence integrity problem was detected (broken chain, unparsable chain)
- 2 usage error (argparse, invalid case id, ``export`` without ``--out``, ``--out`` inside
  the data directory); nothing on disk is touched
- 3 no chain file for this case (a missing chain is never reported as OK)
- 4 environment or operation error (``ContextError``, ``LockTimeout``, write failure)

Errors are one line on stderr, never a traceback. Text that came from the chain is untrusted
(CONSTITUTION section 5): the terminal output escapes control characters and the HTML report
escapes with ``html.escape(quote=True)`` and uses an allow-list of tags and attributes.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from aios.common.context import ContextError, get_context
from aios.common.filelock import LockTimeout
from aios.common.ids import canonical_json
from aios.evidence.chain import ChainBroken, ChainResult, read, verify

__all__ = ["main"]

EXIT_OK = 0
EXIT_INTEGRITY = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 3
EXIT_ENVIRONMENT = 4

_CASE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f  ]")
_CSP = "default-src 'none'; style-src 'unsafe-inline'"
_UNVERIFIED_TEXT = "未通過驗證"
_NO_TIMELINE_TEXT = "無法讀取時間軸"
_CSS = (
    "body{font-family:sans-serif;margin:1em}"
    "table{border-collapse:collapse}"
    "th,td{border:1px solid #888;padding:2px 6px;vertical-align:top;text-align:left}"
    "pre{margin:0;white-space:pre-wrap}"
    ".unverified{background:#fdd}"
    ".broken{color:#b00;font-weight:bold}"
)


def _escape_control(match: re.Match[str]) -> str:
    char = match.group()
    if char == "\n":
        return "\\n"
    if char == "\r":
        return "\\r"
    code = ord(char)
    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


def _safe(value: Any) -> str:
    """Text for a terminal or a single line: control characters are written out."""
    return _CONTROL_RE.sub(_escape_control, value if isinstance(value, str) else str(value))


def _html(value: Any) -> str:
    return html.escape(_safe(value), quote=True)


class _Exit(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _fail(message: str, code: int) -> NoReturn:
    sys.stderr.write(_safe(message) + "\n")
    sys.stderr.flush()
    raise _Exit(code)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        _fail(f"usage error: {message}", EXIT_USAGE)


def _case_id(value: str) -> str:
    if _CASE_RE.fullmatch(value) is None:
        raise argparse.ArgumentTypeError(
            f"invalid case id {value!r}; allowed format: {_CASE_RE.pattern}"
        )
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python3 -m aios.tools.evidence", description="Read-only evidence tool.")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    show = sub.add_parser("show", help="print the case timeline as plain text")
    show.add_argument("case_id", type=_case_id)
    show.add_argument("--step", default=None, help="only records whose step_id equals STEP")
    check = sub.add_parser("verify", help="verify the hash chain")
    check.add_argument("case_id", type=_case_id)
    export = sub.add_parser("export", help="write a single-file HTML report")
    export.add_argument("case_id", type=_case_id)
    export.add_argument("--out", required=True, help="path of the HTML file to write")
    return parser


def _configure_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(  # type: ignore[union-attr]
                encoding="utf-8", errors="backslashreplace", newline="\n"
            )
        except (AttributeError, ValueError, OSError):
            pass


def _chain_file(case_id: str) -> Path:
    return get_context().data_dir / "evidence" / f"{case_id}.jsonl"


def _require_chain(case_id: str) -> None:
    if not _chain_file(case_id).is_file():
        _fail(f"no evidence for case {case_id} in tenant {get_context().tenant}", EXIT_NOT_FOUND)


def _field(record: dict[str, Any], key: str) -> str:
    value = record.get(key)
    return "-" if value is None else _safe(value)


def _actor(record: dict[str, Any]) -> str:
    actor = record.get("actor")
    if isinstance(actor, dict):
        return f"{_safe(actor.get('type', '-'))}:{_safe(actor.get('id', '-'))}"
    return _safe(actor)


def _refs(record: dict[str, Any]) -> str:
    refs = record.get("refs")
    if not isinstance(refs, list) or not refs:
        return "-"
    parts = []
    for ref in refs:
        if isinstance(ref, dict):
            parts.append(f"{_safe(ref.get('type', '-'))}:{_safe(ref.get('id', '-'))}")
        else:
            parts.append(_safe(ref))
    return ",".join(parts)


def _data(record: dict[str, Any]) -> str:
    try:
        return _safe(canonical_json(record.get("data")))
    except (TypeError, ValueError, RecursionError):
        return "<unrenderable>"


def _cmd_show(case_id: str, step: str | None) -> int:
    _require_chain(case_id)
    try:
        records = read(case_id, step_id=step)
    except ChainBroken as exc:
        _fail(f"{exc.message}; the chain cannot be read, run verify for details", EXIT_INTEGRITY)
    lines = [f"case={_safe(case_id)} tenant={get_context().tenant} records={len(records)}"]
    for rec in records:
        lines.append(
            f"{_field(rec, 'ts')} {_field(rec, 'kind')} {_actor(rec)} "
            f"step={_field(rec, 'step_id')} action={_field(rec, 'action_id')} "
            f"id={_field(rec, 'record_id')}"
        )
        lines.append(f"  summary: {_field(rec, 'summary')}")
        lines.append(f"  refs: {_refs(rec)}")
        lines.append(f"  data: {_data(rec)}")
    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.flush()
    return EXIT_OK


def _last_record(case_id: str) -> str:
    try:
        records = read(case_id, limit=1)
    except ChainBroken:
        return "-"
    return _field(records[-1], "record_id") if records else "-"


def _verify_line(case_id: str, result: ChainResult) -> str:
    if result.ok:
        return (
            f"OK case={_safe(case_id)} records={result.records} "
            f"last_record={_last_record(case_id)}"
        )
    return (
        f"BROKEN case={_safe(case_id)} line={result.break_line} "
        f"record={_safe(result.first_break_at)} reason={_safe(result.reason)} "
        f"valid_before={result.records}"
    )


def _cmd_verify(case_id: str) -> int:
    _require_chain(case_id)
    result = verify(case_id)
    sys.stdout.write(_verify_line(case_id, result) + "\n")
    sys.stdout.flush()
    return EXIT_OK if result.ok else EXIT_INTEGRITY


def _render_report(
    case_id: str,
    tenant: str,
    result: ChainResult,
    records: list[dict[str, Any]] | None,
    reason: str,
) -> str:
    out: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">',
        f"<title>Evidence report {_html(case_id)}</title>",
        f"<style>{_CSS}</style></head><body>",
        "<h1>Evidence report</h1>",
        f"<p>case: {_html(case_id)}</p>",
        f"<p>tenant: {_html(tenant)}</p>",
    ]
    if records is None:
        out.append("<p>records: unknown</p>")
        out.append("<p>last_record: -</p>")
    else:
        last = _field(records[-1], "record_id") if records else "-"
        out.append(f"<p>records: {len(records)}</p>")
        out.append(f"<p>last_record: {_html(last)}</p>")
    out.append("<h2>Chain verification</h2>")
    if result.ok:
        out.append(f"<p>result: OK records={result.records}</p>")
    else:
        out.append(
            '<p class="broken">result: BROKEN '
            f"line={result.break_line} record={_html(result.first_break_at)} "
            f"reason={_html(result.reason)} valid_before={result.records}</p>"
        )
    out.append("<h2>Timeline</h2>")
    if records is None:
        out.append(f"<p>{_NO_TIMELINE_TEXT}: {_html(reason)}</p>")
    else:
        out.append(
            "<table><thead><tr><th>line</th><th>ts</th><th>kind</th><th>actor</th>"
            "<th>step</th><th>action</th><th>summary</th><th>refs</th><th>data</th>"
            "</tr></thead><tbody>"
        )
        for number, rec in enumerate(records, start=1):
            bad = not result.ok and result.break_line is not None and number >= result.break_line
            row = '<tr class="unverified">' if bad else "<tr>"
            mark = f' <span class="unverified">{_UNVERIFIED_TEXT}</span>' if bad else ""
            out.append(
                f"{row}<td>{number}{mark}</td><td>{_html(_field(rec, 'ts'))}</td>"
                f"<td>{_html(_field(rec, 'kind'))}</td><td>{_html(_actor(rec))}</td>"
                f"<td>{_html(_field(rec, 'step_id'))}</td>"
                f"<td>{_html(_field(rec, 'action_id'))}</td>"
                f"<td>{_html(_field(rec, 'summary'))}</td><td>{_html(_refs(rec))}</td>"
                f"<td><pre>{_html(_data(rec))}</pre></td></tr>"
            )
        out.append("</tbody></table>")
    out.append("</body></html>")
    return "\n".join(out) + "\n"


def _write_atomic(target: Path, content: bytes) -> None:
    """Temp file in the target directory, write, flush, fsync, os.replace; no leftovers."""
    if target.is_dir():
        raise OSError(f"{target} is a directory")
    fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".evidence-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _check_out(out: str) -> Path:
    target = Path(out).resolve()
    data_dir = get_context().data_dir.resolve()
    if target == data_dir or target.is_relative_to(data_dir):
        _fail(f"usage error: --out {out!r} is inside the data directory", EXIT_USAGE)
    return target


def _cmd_export(case_id: str, out: str) -> int:
    target = _check_out(out)
    _require_chain(case_id)
    result = verify(case_id)
    records: list[dict[str, Any]] | None
    reason = ""
    try:
        records = read(case_id)
    except ChainBroken as exc:
        records, reason = None, exc.message
    report = _render_report(case_id, get_context().tenant, result, records, reason)
    try:
        _write_atomic(target, report.encode("utf-8", errors="backslashreplace"))
    except OSError as exc:
        _fail(f"cannot write {out}: {exc}", EXIT_ENVIRONMENT)
    return EXIT_OK if result.ok and records is not None else EXIT_INTEGRITY


def main(argv: Sequence[str] | None = None) -> int:
    """Run the tool; return the exit code (see the module docstring)."""
    _configure_streams()
    try:
        args = _build_parser().parse_args(argv)
        try:
            get_context()
        except ContextError as exc:
            _fail(f"context error: {exc}", EXIT_ENVIRONMENT)
        try:
            if args.command == "show":
                return _cmd_show(args.case_id, args.step)
            if args.command == "verify":
                return _cmd_verify(args.case_id)
            return _cmd_export(args.case_id, args.out)
        except LockTimeout as exc:
            _fail(str(exc), EXIT_ENVIRONMENT)
        except OSError as exc:
            _fail(f"operation failed: {exc}", EXIT_ENVIRONMENT)
    except _Exit as stop:
        return stop.code


if __name__ == "__main__":
    sys.exit(main())
