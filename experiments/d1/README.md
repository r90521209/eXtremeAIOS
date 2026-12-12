# D1: real Claude agent trial

Infrastructure for launching one real orchestrator run: `python -m aios.dispatcher.launch`
(`services/aios/dispatcher/launch.py`). It builds the `claude -p` command from
`config/runtime/dispatcher.yaml` `launch`.

- `ledger.jsonl`: one line per run, `{time, run_id, case_id, total_cost_usd, cumulative_usd}`.
  Created on the first run (it is not committed empty). Errored or budget-interrupted runs are
  recorded too; when the cost is unavailable 5.0 is recorded. A run is refused (exit code 3)
  when the cumulative cost is >= 40 USD or cumulative + the per-run budget would exceed 50 USD;
  the lead then opens a HUMAN-INPUT ticket.
- `runs/<UTC timestamp>/record.json`: run_id, case_id, wake_reason, claude_code_version, model,
  num_turns, total_cost_usd, is_error, subtype, outcome, guard_denials, adjustments.
  `runs/` is git-ignored; tests marked `real_agent` read a recorded run via `pytest --real-run-dir experiments/d1/runs/<stamp>`
  and skip without it.
