#!/usr/bin/env python3
"""The Release Gate Graph's deterministic gate: `ready` or `HOLD` in Python, never by the model.

    python tools/release-gate-graph/release_gate.py --run-dir .release-gate-graph/runs/<id> --state state.json

Implements Brew 3 (Espresso) release posture rules R1-R8 plus live-state, freshness,
branch, CI, and protected-path invariants:
  R1  Blocking lane verdict (BLOCK, INCONCLUSIVE, HOLD, fail, untested) -> HOLD
  R2  CRITICAL or HIGH finding with remediation `open` or `fixed-unproven` -> HOLD
  R3  `app-tests` lane (when applicable & non-blocking) without `checker_exit == 0` -> HOLD
  R4  Boundary finding (`touches` in data, money, role) with `open` or `fixed-unproven` -> HOLD
  R5  Missing or duplicate required lane (`exposure`, `app-tests`, `perf`) -> HOLD
  R6  Lane `git_sha` differs from live `head_sha` (unless `not-applicable`) -> HOLD
  R7  `accepted-risk` without non-empty `accepted_by` -> HOLD
  R8  CRITICAL or HIGH finding with `touches == "unknown"` -> HOLD

Additional graph invariants:
  - Strict 9-field live-state contract (no omitted checks).
  - Blocking labels (`hold`, `hands-off`, `needs-owner`) -> HOLD.
  - Protected paths (`.github/workflows/`, `.claude/`, gate tools, `CLAUDE.md`) -> HOLD.
  - Required CI checks must all complete with `success`.
  - Fix report (when present) must stay on `release-graph` dedicated branch (`release-gate-graph/<run_id>`),
    match triaged `(id, lane)` pairs without escalations or duplicate IDs, and prove `negative_control == "passed"`
    for `app-tests` fixes.

Prints one JSON verdict matching `schemas/gate-verdict.schema.json`.
Exit 0 = ready, 1 = HOLD, 2 = contract/CLI error.
"""
import argparse
import json
import re
import sys
from pathlib import Path

SHA = re.compile(r"^[0-9a-f]{40}$")
SHORT_SHA = re.compile(r"^[0-9a-f]{7,40}$")
REPO_NAME = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$")
RUN_ID = re.compile(r"^[0-9]{8}-[0-9]{4}(-[0-9]+)?$")
FINDING_ID = re.compile(r"^(PREFLIGHT-[0-9]+|REDTEAM-S[0-9]+|PERF-[0-9]+)$")

MAX_ROUNDS = 3
LANE_NAMES = ("exposure", "app-tests", "perf")
BLOCKING_VERDICTS = {"BLOCK", "INCONCLUSIVE", "HOLD", "fail", "untested"}
VERDICTS = {
    "exposure": {"PASS", "PASS WITH FIXES", "BLOCK", "INCONCLUSIVE", "HOLD", "fail", "untested", "not-applicable"},
    "app-tests": {"ready", "not-ready", "BLOCK", "INCONCLUSIVE", "HOLD", "fail", "untested", "not-applicable"},
    "perf": {"measured", "not-measured", "BLOCK", "INCONCLUSIVE", "HOLD", "fail", "untested", "not-applicable"},
}
LANE_ID_PREFIX = {
    "exposure": "PREFLIGHT-",
    "app-tests": "REDTEAM-S",
    "perf": "PERF-",
}
SEVERITIES = {"CRITICAL", "HIGH", "MEDIUM", "LOW"}
REMEDIATIONS = {"open", "fixed-verified", "fixed-unproven", "accepted-risk"}
TOUCHES = {"data", "money", "role", "none", "unknown"}
BOUNDARY_TOUCHES = {"data", "money", "role"}
BLOCKING_LABELS = {"hold", "hands-off", "needs-owner"}
OK_CHECK_CONCLUSIONS = {"success", "skipped", "neutral"}

PROTECTED_PREFIXES = (
    ".github/workflows/",
    ".claude/",
    "tools/release-gate-graph/",
    "tools/pr-graph/",
    "tools/descale-graph/",
)
PROTECTED_FILES = {"CLAUDE.md"}
REQUIRED_STATE_FIELDS = (
    "repository",
    "target",
    "head_sha",
    "branch",
    "default_branch",
    "labels",
    "files",
    "required_checks",
    "checks",
)


class GateError(Exception):
    pass


def is_protected(path):
    norm = str(path).replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    return norm in PROTECTED_FILES or norm.startswith(PROTECTED_PREFIXES)


def _is_sha(value):
    return isinstance(value, str) and bool(SHA.fullmatch(value))


def _is_nonempty_str(value):
    return isinstance(value, str) and bool(value.strip())


def _is_str_list(value):
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def check_state_shape(state):
    if not isinstance(state, dict):
        return ["live state must be a JSON object"]
    problems = []
    for key in REQUIRED_STATE_FIELDS:
        if key not in state:
            problems.append(f"live state missing `{key}`")
    if problems:
        return problems
    if not isinstance(state["repository"], str) or not REPO_NAME.fullmatch(state["repository"]):
        problems.append("live `repository` must be `owner/repo`")
    if not _is_nonempty_str(state["target"]):
        problems.append("live `target` must be a non-empty string")
    if not _is_sha(state["head_sha"]):
        problems.append("live `head_sha` must be a full 40-character SHA")
    if not _is_nonempty_str(state["branch"]):
        problems.append("live `branch` must be a non-empty string")
    if not _is_nonempty_str(state["default_branch"]):
        problems.append("live `default_branch` must be a non-empty string")
    for field in ("labels", "files", "required_checks"):
        if not _is_str_list(state[field]):
            problems.append(f"live `{field}` must be a list of strings")
    checks = state["checks"]
    if not isinstance(checks, list):
        problems.append("live `checks` must be a list")
    else:
        for i, c in enumerate(checks):
            if not isinstance(c, dict):
                problems.append(f"live check {i} must be an object")
                continue
            for k in ("name", "status", "conclusion"):
                if k not in c:
                    problems.append(f"live check {i} missing `{k}`")
            if "name" in c and not _is_nonempty_str(c["name"]):
                problems.append(f"live check {i} has invalid `name`")
            if "status" in c and not _is_nonempty_str(c["status"]):
                problems.append(f"live check {i} has invalid `status`")
            if "conclusion" in c and c["conclusion"] is not None and not isinstance(c["conclusion"], str):
                problems.append(f"live check {i} `conclusion` must be string or null")
    return problems


def check_lane_shape(report):
    problems = []
    if not isinstance(report, dict):
        return ["lane report is not a JSON object"]
    required = (
        "run_id", "round", "lane", "repository", "branch", "target", "git_sha",
        "recorded_at", "verdict", "checker_exit", "descoped_by", "notes", "findings",
    )
    for key in required:
        if key not in report:
            problems.append(f"lane report missing `{key}`")
    if problems:
        return problems
    if not isinstance(report["run_id"], str) or not RUN_ID.fullmatch(report["run_id"]):
        problems.append("lane `run_id` is invalid")
    if not _is_int(report["round"]) or report["round"] < 1:
        problems.append("lane `round` must be a positive integer")
    lane = report["lane"]
    if not isinstance(lane, str) or lane not in LANE_NAMES:
        problems.append(f"unknown lane {lane!r}")
        return problems
    if not isinstance(report["repository"], str) or not REPO_NAME.fullmatch(report["repository"]):
        problems.append(f"{lane} `repository` is invalid")
    if not _is_nonempty_str(report["branch"]):
        problems.append(f"{lane} `branch` is invalid")
    if not _is_nonempty_str(report["target"]):
        problems.append(f"{lane} `target` is invalid")
    if not _is_sha(report["git_sha"]):
        problems.append(f"{lane} `git_sha` is not a full 40-character SHA")
    if not _is_nonempty_str(report["recorded_at"]):
        problems.append(f"{lane} `recorded_at` is empty")
    verdict = report["verdict"]
    if not isinstance(verdict, str) or verdict not in VERDICTS[lane]:
        problems.append(f"{lane} `verdict` {verdict!r} is not recognised")
    elif verdict == "not-applicable" and not _is_nonempty_str(report["notes"]):
        problems.append(f"{lane} is `not-applicable` without `notes` explaining why")
    ce = report["checker_exit"]
    if ce is not None and not _is_int(ce):
        problems.append(f"{lane} `checker_exit` must be integer or null")
    if report["descoped_by"] is not None and not isinstance(report["descoped_by"], str):
        problems.append(f"{lane} `descoped_by` must be string or null")
    if report["notes"] is not None and not isinstance(report["notes"], str):
        problems.append(f"{lane} `notes` must be string or null")

    findings = report["findings"]
    if not isinstance(findings, list):
        problems.append(f"{lane} `findings` must be a list")
        return problems
    prefix = LANE_ID_PREFIX[lane]
    for i, f in enumerate(findings):
        if not isinstance(f, dict):
            problems.append(f"{lane} finding {i} is not an object")
            continue
        for k in ("id", "route", "severity", "remediation", "evidence", "touches", "accepted_by"):
            if k not in f:
                problems.append(f"{lane} finding {i} missing `{k}`")
        fid = f.get("id")
        if "id" in f and (not isinstance(fid, str) or not FINDING_ID.fullmatch(fid) or not fid.startswith(prefix)):
            problems.append(f"{lane} finding {i} `id` {fid!r} must start with `{prefix}`")
        if "route" in f and not _is_nonempty_str(f["route"]):
            problems.append(f"{lane} finding {i} has empty `route`")
        sev = f.get("severity")
        if "severity" in f and (not isinstance(sev, str) or sev not in SEVERITIES):
            problems.append(f"{lane} finding {i} has invalid `severity`")
        rem = f.get("remediation")
        if "remediation" in f and (not isinstance(rem, str) or rem not in REMEDIATIONS):
            problems.append(f"{lane} finding {i} has invalid `remediation`")
        if "evidence" in f and not _is_nonempty_str(f["evidence"]):
            problems.append(f"{lane} finding {i} has empty `evidence`")
        tch = f.get("touches")
        if "touches" in f and (not isinstance(tch, str) or tch not in TOUCHES):
            problems.append(f"{lane} finding {i} has invalid `touches`")
        if "accepted_by" in f and f["accepted_by"] is not None and not isinstance(f["accepted_by"], str):
            problems.append(f"{lane} finding {i} `accepted_by` must be string or null")
    return problems


def check_fix_shape(fix):
    problems = []
    if not isinstance(fix, dict):
        return ["fix report is not a JSON object"]
    for key in ("run_id", "round", "repository", "branch", "base_sha", "new_head_sha", "results"):
        if key not in fix:
            problems.append(f"fix report missing `{key}`")
    if problems:
        return problems
    if not isinstance(fix["run_id"], str) or not RUN_ID.fullmatch(fix["run_id"]):
        problems.append("fix `run_id` is invalid")
    if not _is_int(fix["round"]) or fix["round"] < 1:
        problems.append("fix `round` must be a positive integer")
    if not isinstance(fix["repository"], str) or not REPO_NAME.fullmatch(fix["repository"]):
        problems.append("fix `repository` is invalid")
    if not _is_nonempty_str(fix["branch"]):
        problems.append("fix `branch` is invalid")
    if not _is_sha(fix["base_sha"]):
        problems.append("fix `base_sha` is not a full 40-character SHA")
    if not _is_sha(fix["new_head_sha"]):
        problems.append("fix `new_head_sha` is not a full 40-character SHA")
    results = fix["results"]
    if not isinstance(results, list) or not results:
        problems.append("fix `results` must be a non-empty list")
        return problems
    for i, item in enumerate(results):
        if not isinstance(item, dict):
            problems.append(f"fix result {i} is not an object")
            continue
        for k in ("id", "lane", "status", "files_changed", "commit", "negative_control", "note"):
            if k not in item:
                problems.append(f"fix result {i} missing `{k}`")
        fid = item.get("id")
        if "id" in item and (not isinstance(fid, str) or not FINDING_ID.fullmatch(fid)):
            problems.append(f"fix result {i} has invalid `id`")
        ln = item.get("lane")
        if "lane" in item and (not isinstance(ln, str) or ln not in LANE_NAMES):
            problems.append(f"fix result {i} has invalid `lane`")
        st = item.get("status")
        if "status" in item and (not isinstance(st, str) or st not in ("fixed", "wont_fix", "escalate")):
            problems.append(f"fix result {i} has invalid `status`")
        if "files_changed" in item and not _is_str_list(item["files_changed"]):
            problems.append(f"fix result {i} `files_changed` must be a list of strings")
        if "commit" in item and item["commit"] is not None and (
            not isinstance(item["commit"], str) or not SHORT_SHA.fullmatch(item["commit"])
        ):
            problems.append(f"fix result {i} has invalid `commit`")
        nc = item.get("negative_control")
        if "negative_control" in item and (
            not isinstance(nc, str) or nc not in ("passed", "not-safe", "not-applicable")
        ):
            problems.append(f"fix result {i} has invalid `negative_control`")
        if "note" in item and not _is_nonempty_str(item["note"]):
            problems.append(f"fix result {i} has empty `note`")
    return problems


def validate_graph(graph, root=None):
    """Validate declarative release-gate-graph/graph.json structure."""
    problems = []
    if not isinstance(graph, dict):
        return ["graph is not a JSON object"]
    for key in ("id", "nodes", "edges", "limits", "protected_paths", "live_state"):
        if key not in graph:
            problems.append(f"graph missing `{key}`")
    if problems:
        return problems
    if graph["limits"].get("max_rounds") != MAX_ROUNDS:
        problems.append(f"graph `limits.max_rounds` must be {MAX_ROUNDS}")
    if tuple(graph["live_state"].get("required", ())) != REQUIRED_STATE_FIELDS:
        problems.append("graph `live_state.required` does not match REQUIRED_STATE_FIELDS")
    node_ids = set()
    for node in graph["nodes"]:
        nid = node.get("id")
        if not nid or nid in node_ids:
            problems.append(f"duplicate or missing node id: {nid!r}")
        else:
            node_ids.add(nid)
        out = node.get("output")
        if out and root is not None:
            schema = Path(root) / out["schema"]
            if not schema.is_file():
                problems.append(f"missing schema file: {out['schema']}")
    valid_sources = node_ids | {"start"}
    valid_targets = node_ids | {"halt_needs_owner"}
    has_parallel = False
    has_fan_in = False
    has_loop = False
    for edge in graph["edges"]:
        srcs = edge.get("from") if isinstance(edge.get("from"), list) else [edge.get("from")]
        dsts = edge.get("to") if isinstance(edge.get("to"), list) else [edge.get("to")]
        for s in srcs:
            if s not in valid_sources:
                problems.append(f"edge `from` unknown source: {s!r}")
        for d in dsts:
            if d not in valid_targets:
                problems.append(f"edge `to` unknown target: {d!r}")
        if edge.get("mode") == "parallel":
            has_parallel = True
        if edge.get("mode") == "fan_in":
            has_fan_in = True
        if edge.get("loop_back"):
            has_loop = True
    if not has_parallel:
        problems.append("graph must have a `parallel` fan-out edge")
    if not has_fan_in:
        problems.append("graph must have a `fan_in` edge")
    if not has_loop:
        problems.append("graph must have a `loop_back` edge")
    if "gate" not in node_ids:
        problems.append("graph must include a `gate` node")
    return problems


def _coverage_line(lanes_by_name):
    parts = []
    for name in LANE_NAMES:
        row = lanes_by_name.get(name)
        if row is None:
            parts.append(f"{name}=MISSING")
        elif row["descoped_by"]:
            parts.append(f"{name}=DESCOPED({row['descoped_by']})")
        else:
            parts.append(f"{name}={row['verdict']}")
    return " ".join(parts)


def evaluate(state, lanes, fix=None):
    """Decide `ready` or `HOLD` from plain data so tests run without network or subagents.

    Returns {"pass": bool, "posture": "ready"|"HOLD", "rules": [{"code", "text"}],
             "reasons": [str], "gaps": [str], "accepted": [str], "coverage": str, "summary": dict}.
    """
    state_problems = check_state_shape(state)
    if state_problems:
        return {
            "pass": False,
            "posture": "HOLD",
            "rules": [{"code": "CONTRACT", "text": p} for p in state_problems],
            "reasons": state_problems,
            "gaps": [],
            "accepted": [],
            "coverage": "exposure=MISSING app-tests=MISSING perf=MISSING",
            "summary": {},
        }

    rules = []
    reasons = []
    gaps = []
    accepted = []

    def add_rule(code, text):
        reasons.append(text)
        if not any(r["code"] == code and r["text"] == text for r in rules):
            rules.append({"code": code, "text": text})

    for label in sorted(BLOCKING_LABELS & {x.casefold() for x in state["labels"]}):
        add_rule("LABEL", f"labelled `{label}`")

    for path in state["files"]:
        if is_protected(path):
            add_rule("PROTECTED", f"touches protected path `{path}` (human merge only)")

    # CI checks from live state.
    checks = state["checks"]
    for req_name in state["required_checks"]:
        matching = [c for c in checks if c["name"] == req_name]
        if not matching:
            add_rule("CI", f"required check `{req_name}` has not run on the head")
        else:
            for c in matching:
                if c["status"] != "completed":
                    add_rule("CI", f"required check `{req_name}` still {c['status']}")
                elif c["conclusion"] != "success":
                    add_rule("CI", f"required check `{req_name}` was {c['conclusion']}, not success")
    for c in checks:
        if c["status"] != "completed":
            add_rule("CI", f"check `{c['name']}` still {c['status']}")
        elif c["conclusion"] not in OK_CHECK_CONCLUSIONS:
            add_rule("CI", f"check `{c['name']}` {c['conclusion']}")

    if not isinstance(lanes, list):
        add_rule("CONTRACT", "lanes must be a list of lane reports")
        return {
            "pass": False,
            "posture": "HOLD",
            "rules": rules,
            "reasons": reasons,
            "gaps": gaps,
            "accepted": accepted,
            "coverage": "exposure=MISSING app-tests=MISSING perf=MISSING",
            "summary": {},
        }

    lanes_by_name = {}
    shape_errors = False
    for idx, lane_rep in enumerate(lanes):
        probs = check_lane_shape(lane_rep)
        if probs:
            shape_errors = True
            for p in probs:
                add_rule("CONTRACT", p)
            continue
        lname = lane_rep["lane"]
        if lname in lanes_by_name:
            add_rule("R5", f"duplicate lane report for `{lname}`")
            continue
        lanes_by_name[lname] = lane_rep

    for name in LANE_NAMES:
        if name not in lanes_by_name:
            add_rule("R5", f"required lane `{name}` has no record")

    if shape_errors:
        return {
            "pass": False,
            "posture": "HOLD",
            "rules": rules,
            "reasons": reasons,
            "gaps": gaps,
            "accepted": accepted,
            "coverage": _coverage_line(lanes_by_name),
            "summary": {},
        }

    run_ids = {r["run_id"] for r in lanes_by_name.values()}
    if len(run_ids) > 1:
        add_rule("PIN", "lane reports disagree on `run_id`")
    run_id = next(iter(run_ids)) if len(run_ids) == 1 else None

    rounds = [r["round"] for r in lanes_by_name.values()]
    current_round = max(rounds) if rounds else 0
    if current_round > MAX_ROUNDS:
        add_rule("CAP", f"round cap exceeded: round {current_round} > {MAX_ROUNDS}")

    all_findings = {}
    for lname in LANE_NAMES:
        lane = lanes_by_name.get(lname)
        if lane is None:
            continue
        if lane["repository"] != state["repository"]:
            add_rule("PIN", f"lane `{lname}` repository `{lane['repository']}` != `{state['repository']}`")
        if lane["target"] != state["target"]:
            add_rule("PIN", f"lane `{lname}` target `{lane['target']}` != `{state['target']}`")
        if lane["branch"] != state["branch"]:
            add_rule("PIN", f"lane `{lname}` branch `{lane['branch']}` != `{state['branch']}`")

        if lane["descoped_by"]:
            gaps.append(f"lane={lname} target={lane['target']} de-scoped by {lane['descoped_by']}")

        if lane["verdict"] == "not-applicable":
            continue

        if lane["verdict"] in BLOCKING_VERDICTS:
            add_rule("R1", f"lane `{lname}` ({lane['target']}) verdict {lane['verdict']}")
        if lname == "app-tests" and lane["verdict"] not in BLOCKING_VERDICTS:
            if lane["checker_exit"] is None:
                add_rule("R3", "app-tests lane ran without check_results.mjs")
            elif lane["checker_exit"] != 0:
                add_rule("R3", f"app-tests check_results.mjs exited {lane['checker_exit']}")
        if lane["git_sha"] != state["head_sha"]:
            add_rule("R6", f"stale lane `{lname}` at {lane['git_sha'][:7]}, head is {state['head_sha'][:7]}")

        for f in lane["findings"]:
            fid = f["id"]
            if fid in all_findings:
                add_rule("CONTRACT", f"duplicate finding ID `{fid}` across/within lanes")
                continue
            all_findings[fid] = (lname, f)
            high = f["severity"] in ("CRITICAL", "HIGH")
            unresolved = f["remediation"] in ("open", "fixed-unproven")
            boundary = f["touches"] in BOUNDARY_TOUCHES
            if high and unresolved:
                add_rule("R2", f"{fid} {f['severity']} {f['remediation']} on {f['route']}")
            if boundary and unresolved:
                add_rule("R4", f"{fid} touches {f['touches']} and is {f['remediation']}")
            if high and f["touches"] == "unknown":
                add_rule("R8", f"{fid} {f['severity']} has touches=unknown")
            if f["remediation"] == "accepted-risk":
                if not _is_nonempty_str(f["accepted_by"]):
                    add_rule("R7", f"{fid} is accepted-risk without `accepted_by` attribution")
                else:
                    accepted.append(f"{fid} {f['severity']} on {f['route']} — accepted by {f['accepted_by']}")

    if fix is not None:
        fix_probs = check_fix_shape(fix)
        if fix_probs:
            for p in fix_probs:
                add_rule("CONTRACT", p)
        else:
            if run_id and fix["run_id"] != run_id:
                add_rule("PIN", f"fix run_id `{fix['run_id']}` != `{run_id}`")
            if fix["repository"] != state["repository"]:
                add_rule("PIN", f"fix repository `{fix['repository']}` != `{state['repository']}`")
            if fix["round"] > MAX_ROUNDS:
                add_rule("CAP", f"fix round {fix['round']} > {MAX_ROUNDS}")
            if current_round and fix["round"] > current_round:
                add_rule("PIN", f"fix round {fix['round']} exceeds lane round {current_round}")
            expected_branch = f"release-gate-graph/{fix['run_id']}"
            if fix["branch"] != state["branch"] or fix["branch"] != expected_branch:
                add_rule("PIN", f"fix must stay on dedicated branch `{expected_branch}`")
            if state["branch"] == state["default_branch"]:
                add_rule("PIN", "fixes cannot run on the default branch")
            if fix["new_head_sha"] != state["head_sha"]:
                add_rule("R6", f"fix new_head_sha {fix['new_head_sha'][:7]} != live head {state['head_sha'][:7]}")

            seen_fix_ids = set()
            for r in fix["results"]:
                rid = r["id"]
                if rid in seen_fix_ids:
                    add_rule("CONTRACT", f"duplicate finding ID `{rid}` in fix report")
                    continue
                seen_fix_ids.add(rid)
                target = all_findings.get(rid)
                if target is None or target[0] != r["lane"]:
                    add_rule("PIN", f"fix `{rid}` does not match a finding in lane `{r['lane']}`")
                if r["status"] == "escalate":
                    add_rule("ESCALATE", f"{rid} escalated to owner")
                if r["status"] == "fixed":
                    if r["commit"] is None:
                        add_rule("FIX", f"{rid} marked fixed without a commit")
                    if r["lane"] == "app-tests" and r["negative_control"] != "passed":
                        add_rule("FIX", f"{rid} fixed without a passing negative control")
                for path in r["files_changed"]:
                    if is_protected(path):
                        add_rule("PROTECTED", f"{rid} touches protected path `{path}` (human merge only)")

    passed = not rules
    return {
        "pass": passed,
        "posture": "ready" if passed else "HOLD",
        "rules": rules,
        "reasons": reasons,
        "gaps": gaps,
        "accepted": accepted,
        "coverage": _coverage_line(lanes_by_name),
        "summary": {
            "run_id": run_id,
            "round": current_round,
            "repository": state["repository"],
            "target": state["target"],
            "head_sha": state["head_sha"],
            "findings_total": len(all_findings),
            "accepted_risk": len(accepted),
        },
    }


def _load_json(path, required=True):
    if not path.is_file():
        if required:
            raise GateError(f"missing required file: {path}")
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise GateError(f"cannot read {path}: {err}") from err


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", required=True, type=Path, help="directory holding lane and fix JSON reports")
    parser.add_argument(
        "--state", required=True, type=Path,
        help="Live-state JSON with repository, target, head_sha, branch, default_branch, labels, files, required_checks, and checks",
    )
    args = parser.parse_args(argv)

    try:
        state = _load_json(args.state, required=True)
        lanes = []
        for fname in ("exposure-report.json", "app-tests-report.json", "perf-report.json"):
            rep = _load_json(args.run_dir / fname, required=False)
            if rep is not None:
                lanes.append(rep)
        fix = _load_json(args.run_dir / "fix-report.json", required=False)
        verdict = evaluate(state, lanes, fix=fix)
    except GateError as err:
        print(json.dumps({
            "pass": False,
            "posture": "error",
            "rules": [{"code": "ERROR", "text": str(err)}],
            "reasons": [str(err)],
            "gaps": [],
            "accepted": [],
            "coverage": "exposure=MISSING app-tests=MISSING perf=MISSING",
            "summary": {},
        }))
        return 2

    print(json.dumps(verdict, indent=2))
    return 0 if verdict["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
