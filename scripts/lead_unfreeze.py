#!/usr/bin/env python3
"""lead_unfreeze.py -- the USER releases a frozen lead session (XAIOS-132).

  ! python scripts/lead_unfreeze.py <session-id>        (typed by the user in the conversation with the ! prefix)

After 3 lead_miss events in one session the lead inbox hook denies every tool call of the lead except inbox handling. This script
writes the release marker  ~/.claude/aios-lead-freeze/<session-id>.released  (outside the repository and outside git). The hook
denies every lead tool call that mentions that directory or this script, and a command typed by the user with `!` does not pass
through PreToolUse; that is why only the user can run it. After a release the freeze comes back only when the session misses
the limit again (3 further lead_miss events dated after the release).

Never run this from an agent. Stdlib only.
"""
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lead_inbox  # noqa: E402


def main():
    if len(sys.argv) != 2 or not re.fullmatch(r"[A-Za-z0-9._-]+", sys.argv[1]):
        sys.exit("usage: lead_unfreeze.py <session-id>   (letters, digits . _ - only; e.g. orch-20261209-3ec8)")
    session = sys.argv[1]
    path = lead_inbox.marker_path(session)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"session": session, "released_at": time.time()}, f)
    now = time.time()
    os.utime(path, (now, now))                       # no clock override is honoured here; the hook compares the file mtime with the start of the freeze
    print(json.dumps({"ok": True, "released": session, "marker": path}))


if __name__ == "__main__":
    main()
