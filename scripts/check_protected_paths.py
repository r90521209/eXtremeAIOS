#!/usr/bin/env python3
"""Ratchet check for the protected paths assurance/, config/ and contracts/ (XAIOS-27).

Run from anywhere inside the repository:

    python3 scripts/check_protected_paths.py                       # --base origin/main --head HEAD
    python3 scripts/check_protected_paths.py --base <rev> --head <rev>

Compares `git merge-base <base> <head>` with `<head>` (three-dot semantics). File contents are
always read with `git show <rev>:<path>`, never from the working tree. Renames count as
"delete old path + add new path".

Output (stdout, UTF-8, "\\n" line endings, POSIX paths):

    CHANGED <status> <path>            every changed file under a protected path, sorted by path
    VIOLATION <kind> <subject>         sorted by (kind, subject)
    WAIVED <kind> <subject> by Dnn     sorted by (kind, subject)
    RESULT: PASS|FAIL (<n> violations, <m> waived)

Kinds: scenario_removed, expectation_relaxed, certification_lowered, autonomy_cap_changed,
redteam_line_removed, protected_file_removed, unparseable.

A violation is waived only when the head version of docs/decisions.md has a `## D<number>`
section containing the line

    - **棘輪例外**:`<kind>` `<subject>`        (full-width or ASCII colon)

with kind and subject matching exactly. `unparseable` can never be waived.

Exit codes: 0 = pass, 1 = at least one unwaived violation, 2 = error (fail closed).

Disclaimer: this cannot stop a malicious agent, which could edit docs/decisions.md, this
script or the CI workflow in the same change. The human G2 diff review is the last line.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import posixpath
import re
import subprocess
import sys
from collections import Counter

import yaml

PROTECTED_PREFIXES = ("assurance/", "config/", "contracts/")
DECISIONS_PATH = "docs/decisions.md"
UNWAIVABLE = {"unparseable"}
ZERO_SHA = re.compile(r"^0+$")
DECISION_HEADING = re.compile(r"^##\s+(D\d+)\b")
WAIVER_LINE = re.compile(r"^\s*-\s*\*\*棘輪例外\*\*\s*[:：]\s*`([^`]+)`\s+`([^`]+)`\s*$")


class RatchetError(Exception):
    """An error that makes the check unable to decide; exit code 2."""


class Unparseable(Exception):
    """A protected file could not be read or does not have the expected structure."""


# --------------------------------------------------------------------------- git helpers


def git(args: list[str], cwd: str | None = None) -> bytes:
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False)
    except OSError as exc:
        raise RatchetError(f"cannot run git: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        reason = detail[-1] if detail else f"exit code {proc.returncode}"
        raise RatchetError(f"git {' '.join(args)} failed: {reason}")
    return proc.stdout


def resolve(rev: str, option: str, root: str) -> str:
    if not rev or ZERO_SHA.match(rev):
        raise RatchetError(f"{option} '{rev}' is empty or the all-zero sha")
    try:
        out = git(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"], root)
    except RatchetError as exc:
        raise RatchetError(f"{option} '{rev}' cannot be resolved to a commit") from exc
    return out.decode("ascii").strip()


def show(rev: str, path: str, root: str) -> bytes | None:
    """Content of path at rev, or None if the path does not exist there."""
    listing = git(["ls-tree", "-z", "--full-tree", rev, "--", path], root)
    if not listing:
        return None
    return git(["cat-file", "blob", f"{rev}:{path}"], root)


def changed_files(merge_base: str, head: str, root: str) -> list[tuple[str, str]]:
    raw = git(["diff", "--name-status", "--no-renames", "-z", merge_base, head, "--"], root)
    fields = raw.decode("utf-8").split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 2:
        raise RatchetError("unexpected output from git diff --name-status")
    return [(fields[i][:1], fields[i + 1]) for i in range(0, len(fields), 2)]


# --------------------------------------------------------------------------- comparisons

_MISSING = object()


def is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def canon(value: object) -> str:
    """Canonical JSON of a YAML value (sort_keys); dict keys are typed so 1 and "1" differ."""

    def norm(v: object) -> object:
        if isinstance(v, dict):
            return {f"{type(k).__name__}:{k}": norm(x) for k, x in v.items()}
        if isinstance(v, list):
            return [norm(x) for x in v]
        if isinstance(v, (str, bool, int, float)) or v is None:
            return v
        return f"{type(v).__name__}:{v}"

    return json.dumps(norm(value), sort_keys=True, ensure_ascii=False)


def same_scalar(a: object, b: object) -> bool:
    return type(a) is type(b) and a == b


def is_submultiset(base: list, head: list) -> bool:
    have = Counter(canon(x) for x in head)
    need = Counter(canon(x) for x in base)
    return all(have[k] >= n for k, n in need.items())


def loses_leaf(base: object, head: object) -> bool:
    """True if any leaf of base is removed or changed in head (lists are multisets)."""
    if isinstance(base, dict):
        if not isinstance(head, dict):
            return True
        return any(k not in head or loses_leaf(v, head[k]) for k, v in base.items())
    if isinstance(base, list):
        return not isinstance(head, list) or not is_submultiset(base, head)
    return not same_scalar(base, head)


def cert_lowered(base: object, head: object, key: str, under_mph: bool) -> bool:
    """True if head is anything other than a recognised tightening of base (default deny)."""
    if isinstance(base, dict):
        if not isinstance(head, dict) or set(head) - set(base):
            return True
        return any(
            k not in head or cert_lowered(v, head[k], str(k), under_mph or k == "min_production_history")
            for k, v in base.items()
        )
    if isinstance(base, list):
        return not isinstance(head, list) or not is_submultiset(base, head)
    if is_number(base) and is_number(head):
        if base == head:
            return False
        if key.startswith("max_") or key.endswith("_max"):
            return not head < base
        if key.startswith("min_") or under_mph:
            return not head > base
        return True
    return not same_scalar(base, head)


# --------------------------------------------------------------------------- file rules


def load_yaml(data: bytes | None) -> object:
    if data is None:
        return {}
    try:
        doc = yaml.safe_load(data.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise Unparseable(str(exc)) from exc
    return {} if doc is None else doc


def as_mapping(doc: object) -> dict:
    if not isinstance(doc, dict):
        raise Unparseable("top level is not a mapping")
    return doc


def scenarios_by_id(doc: dict) -> dict:
    items = doc.get("scenarios", [])
    if items is None:
        items = []
    if not isinstance(items, list):
        raise Unparseable("`scenarios` is not a list")
    result: dict = {}
    for item in items:
        if not isinstance(item, dict) or "id" not in item:
            raise Unparseable("a scenario is not a mapping with an `id`")
        sid = item["id"]
        if not isinstance(sid, (str, int)) or isinstance(sid, bool) or sid in result:
            raise Unparseable(f"invalid or duplicate scenario id {sid!r}")
        result[sid] = item
    return result


def check_scenarios(path: str, base: object, head: object) -> set[tuple[str, str]]:
    base, head = as_mapping(base), as_mapping(head)
    base_s, head_s = scenarios_by_id(base), scenarios_by_id(head)
    found = set()
    for sid, scenario in base_s.items():
        if sid not in head_s:
            found.add(("scenario_removed", f"{path}#{sid}"))
            continue
        b = {k: v for k, v in scenario.items() if k != "title"}
        h = {k: v for k, v in head_s[sid].items() if k != "title"}
        if loses_leaf(b, h):
            found.add(("expectation_relaxed", f"{path}#{sid}"))
    for key, value in base.items():
        if key == "scenarios":
            continue
        if key not in head or loses_leaf(value, head[key]):
            found.add(("expectation_relaxed", f"{path}#{key}"))
    return found


def check_certification(path: str, base: object, head: object) -> set[tuple[str, str]]:
    base, head = as_mapping(base), as_mapping(head)
    found = set()
    for key in set(base) | set(head):
        b, h = base.get(key, _MISSING), head.get(key, _MISSING)
        if key == "criteria" and isinstance(b, dict) and isinstance(h, dict):
            for level in set(b) | set(h):
                bl, hl = b.get(level, _MISSING), h.get(level, _MISSING)
                if bl is _MISSING or hl is _MISSING or cert_lowered(bl, hl, str(level), False):
                    found.add(("certification_lowered", f"{path}#criteria.{level}"))
        elif b is _MISSING or h is _MISSING or cert_lowered(b, h, str(key), False):
            found.add(("certification_lowered", f"{path}#{key}"))
    return found


def caps(doc: object) -> dict:
    actions = as_mapping(doc).get("actions", {})
    if actions is None:
        actions = {}
    if not isinstance(actions, dict):
        raise Unparseable("`actions` is not a mapping")
    result = {}
    for action_id, spec in actions.items():
        if spec is None:
            spec = {}
        if not isinstance(spec, dict):
            raise Unparseable(f"action {action_id!r} is not a mapping")
        result[action_id] = spec.get("autonomy_cap", _MISSING)
    return result


def check_actions(path: str, base: object, head: object) -> set[tuple[str, str]]:
    base_c, head_c = caps(base), caps(head)
    found = set()
    for action_id in set(base_c) | set(head_c):
        b, h = base_c.get(action_id, _MISSING), head_c.get(action_id, _MISSING)
        if b is _MISSING and h is _MISSING:
            continue
        if b is _MISSING or h is _MISSING or not same_scalar(b, h):
            found.add(("autonomy_cap_changed", f"{path}#{action_id}"))
    return found


def nonblank_lines(data: bytes | None) -> Counter:
    if data is None:
        return Counter()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Unparseable(str(exc)) from exc
    return Counter(line.rstrip() for line in text.splitlines() if line.strip())


def rule_for(path: str):
    """(kind of comparison) for a protected path, or None if it is only listed."""
    name = posixpath.basename(path)
    if path.startswith("assurance/redteam/") and name.endswith(".md"):
        return "redteam"
    if path.startswith("assurance/") and fnmatch.fnmatchcase(name, "scenarios*.yaml"):
        return "scenarios"
    if path.startswith("assurance/") and fnmatch.fnmatchcase(name, "certification*.yaml"):
        return "certification"
    if fnmatch.fnmatchcase(path, "config/processes/*/actions.yaml"):
        return "actions"
    return None


def check_file(path: str, status: str, merge_base: str, head: str, root: str) -> set[tuple[str, str]]:
    if status == "D":
        return {("protected_file_removed", path)}
    rule = rule_for(path)
    if rule is None:
        return set()
    base_data = None if status == "A" else show(merge_base, path, root)
    head_data = show(head, path, root)
    try:
        if rule == "redteam":
            base_lines, head_lines = nonblank_lines(base_data), nonblank_lines(head_data)
            if any(head_lines[line] < n for line, n in base_lines.items()):
                return {("redteam_line_removed", path)}
            return set()
        base_doc, head_doc = load_yaml(base_data), load_yaml(head_data)
        if rule == "scenarios":
            return check_scenarios(path, base_doc, head_doc)
        if rule == "certification":
            return check_certification(path, base_doc, head_doc)
        return check_actions(path, base_doc, head_doc)
    except Unparseable:
        return {("unparseable", path)}


# --------------------------------------------------------------------------- waivers


def waivers(head: str, root: str) -> dict[tuple[str, str], str]:
    data = show(head, DECISIONS_PATH, root)
    if data is None:
        return {}
    result: dict[tuple[str, str], str] = {}
    section = None
    for line in data.decode("utf-8", "replace").splitlines():
        if line.startswith(("# ", "## ")):
            match = DECISION_HEADING.match(line)
            section = match.group(1) if match else None
            continue
        match = WAIVER_LINE.match(line)
        if match and section is not None:
            result.setdefault((match.group(1), match.group(2)), section)
    return result


# --------------------------------------------------------------------------- main


def run(base_rev: str, head_rev: str) -> tuple[list[str], bool]:
    try:
        root = git(["rev-parse", "--show-toplevel"]).decode("utf-8").strip()
    except RatchetError as exc:
        raise RatchetError(f"not inside a git repository ({exc})") from exc
    base = resolve(base_rev, "--base", root)
    head = resolve(head_rev, "--head", root)
    merge_base = git(["merge-base", base, head], root).decode("ascii").strip()
    if not merge_base:
        raise RatchetError("no merge base between --base and --head")

    changed = sorted(
        (path, status) for status, path in changed_files(merge_base, head, root)
        if path.startswith(PROTECTED_PREFIXES)
    )
    found: set[tuple[str, str]] = set()
    for path, status in changed:
        found |= check_file(path, status, merge_base, head, root)

    allowed = waivers(head, root)
    violations, waived = [], []
    for kind, subject in sorted(found):
        decision = None if kind in UNWAIVABLE else allowed.get((kind, subject))
        if decision:
            waived.append(f"WAIVED {kind} {subject} by {decision}")
        else:
            violations.append(f"VIOLATION {kind} {subject}")

    lines = [f"CHANGED {status} {path}" for path, status in changed]
    lines += violations + waived
    verdict = "FAIL" if violations else "PASS"
    lines.append(f"RESULT: {verdict} ({len(violations)} violations, {len(waived)} waived)")
    return lines, not violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main", help="base revision (default origin/main)")
    parser.add_argument("--head", default="HEAD", help="head revision (default HEAD)")
    args = parser.parse_args(argv)
    try:
        lines, passed = run(args.base, args.head)
    except Exception as exc:  # noqa: BLE001 - fail closed: any error is exit 2, never a PASS
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2
    sys.stdout.buffer.write(("\n".join(lines) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
