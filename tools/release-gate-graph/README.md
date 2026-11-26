# Release Gate Graph (Brew 3 · Espresso)

A parallel fan-out, fan-in, bounded-loop, code-gated workflow that decides whether a web app or site is safe to launch (`ready` or `HOLD`).

## Graph

```
target + repo
  │
  ├─[parallel, round 1]────────────────────────────────────────┐
  │   ├─▶ exposure   (web-preflight)        ─▶ exposure-report.json
  │   ├─▶ app-tests  (security red team)    ─▶ app-tests-report.json
  │   └─▶ perf       (performance audit)    ─▶ perf-report.json
  └────────────────────────────────────────────────────────────┘
  │
  ▼ (fan-in)
triage_lanes (release_gate.py)
  ├─ ready ──────────────────────────────────────────────────▶ gate ─▶ ready
  └─ HOLD ──▶ round >= 3 or escalate? ─▶ needs-owner, stop ──▶ gate ─▶ HOLD
                │ round < 3
                ▼
              fix (dedicated branch release-gate-graph/<run_id>) ─▶ fix-report.json
                │
                └─[selective parallel: failing or stale-SHA lanes, round + 1]─▶ fan-in
```

## Live-state contract

`release_gate.py` requires a fresh live-state JSON snapshot (`--state`) with all nine fields:

- `repository` (`owner/repo`)
- `target` (canonical URL or host audited)
- `head_sha` (40-character commit SHA)
- `branch` (checked-out branch; fixes must stay on `release-gate-graph/<run_id>`)
- `default_branch` (remote default branch name, e.g. `main`)
- `labels` (live labels on target PR/issue; `hold`, `hands-off`, `needs-owner` block `ready`)
- `files` (full-range changed paths via `git diff --name-only --no-renames -z "refs/remotes/origin/${default_branch}...HEAD" --`)
- `required_checks` (list of required CI check names, e.g. `["check"]`)
- `checks` (`[{"name", "status", "conclusion"}]` from the current head)

## Running the gate

```sh
python tools/release-gate-graph/release_gate.py \
  --run-dir .release-gate-graph/runs/<run-id> \
  --state .release-gate-graph/runs/<run-id>/state.json
```

Exit codes:
- `0` — `ready` (R1–R8, CI checks, freshness, and protected-path checks passed)
- `1` — `HOLD` (a deterministic rule fired; `rules` and `reasons` explain why)
- `2` — contract/CLI error (missing `--state`, unreadable JSON)

## Posture rules enforced

| Code | Condition |
| --- | --- |
| `R1` | Any lane verdict in `BLOCK`, `INCONCLUSIVE`, `HOLD`, `fail`, `untested` |
| `R2` | `CRITICAL` or `HIGH` finding with `remediation` `open` or `fixed-unproven` |
| `R3` | `app-tests` lane (when applicable and non-blocking) missing `checker_exit == 0` |
| `R4` | Boundary finding (`touches` in `data`, `money`, `role`) with `open` or `fixed-unproven` |
| `R5` | Missing or duplicate required lane (`exposure`, `app-tests`, `perf`) |
| `R6` | Lane `git_sha` or fix `new_head_sha` differs from live `head_sha` |
| `R7` | `accepted-risk` without `accepted_by` attribution |
| `R8` | `CRITICAL` or `HIGH` finding with `touches == "unknown"` |
| `CI` / `PROTECTED` / `LABEL` / `PIN` / `CAP` | Missing/failing required checks, protected paths, blocking labels, branch/target/ID mismatches, round > 3 |

## Tests

```sh
python -m unittest discover -s tools/agent-skills/tests -v
```
