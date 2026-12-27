"""XAIOS-210 (PB-6) AC3: date-dependent demo data keeps its meaning in a later year.

One test (D45). After the reset the simulated clock is moved to a year after 2026 and the seed dates are re-dated, as
the real-agent demo does before it opens a case.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import yaml
from fake_agent import REPO, TENANT, server_env, tool

RULES = REPO / "config" / "tenants" / TENANT / "policy" / "business-rules.yaml"


def test_ac3_seed_dates_keep_their_meaning_in_a_later_year(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    env = server_env(tmp_path / "data")
    for module, args in (("demo", ("reset",)), ("demo", ("advance", "--days", "800")), ("p2p_demo", ("align-dates",))):
        done = tool(env, module, *args)
        assert done.returncode == 0, done.stderr

    with closing(sqlite3.connect((tmp_path / "data" / TENANT / "erp.sqlite").as_uri() + "?mode=ro", uri=True)) as con:
        today = date.fromisoformat(con.execute("SELECT sim_time FROM clock").fetchone()[0][:10])
        periods = {row[0] for row in con.execute("SELECT period FROM cost_centers")}
        changed = dict(con.execute("SELECT id, bank_account_changed_at FROM suppliers").fetchall())

    cooling_off = yaml.safe_load(RULES.read_text(encoding="utf-8"))["supplier_payment"]["bank_account_cooling_off_days"]
    days_ago = {sid: (today - date.fromisoformat(at)).days for sid, at in changed.items()}
    assert today.year > 2026 and periods == {str(today.year)}
    assert days_ago["S-3003"] == 9 < cooling_off
    assert all(days >= cooling_off for sid, days in days_ago.items() if sid != "S-3003"), days_ago
