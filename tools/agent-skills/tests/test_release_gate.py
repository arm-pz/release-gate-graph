"""Adversarial and regression tests for tools/release-gate-graph/release_gate.py."""

import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools" / "release-gate-graph"))
import release_gate

RUN_ID = "20261126-0800"
REPO = "arm-pz/demo-app"
TARGET = "https://demo.example.com"
BASE_SHA = "a" * 40
FIXED_SHA = "b" * 40
BRANCH = f"release-gate-graph/{RUN_ID}"


def with_(base, **changes):
    out = copy.deepcopy(base)
    out.update(changes)
    return out


def good_state(head=BASE_SHA):
    return {
        "repository": REPO,
        "target": TARGET,
        "head_sha": head,
        "branch": BRANCH,
        "default_branch": "main",
        "labels": [],
        "files": ["src/routes/notes.ts"],
        "required_checks": ["check"],
        "checks": [{"name": "check", "status": "completed", "conclusion": "success"}],
    }


def lane(name, verdict, round_num=1, head=BASE_SHA, checker_exit=None, findings=None, descoped_by=None, notes=None):
    return {
        "run_id": RUN_ID,
        "round": round_num,
        "lane": name,
        "repository": REPO,
        "branch": BRANCH,
        "target": TARGET,
        "git_sha": head,
        "recorded_at": "2026-11-26",
        "verdict": verdict,
        "checker_exit": checker_exit,
        "descoped_by": descoped_by,
        "notes": notes,
        "findings": findings or [],
    }


def good_lanes(round_num=1, head=BASE_SHA):
    return [
        lane("exposure", "PASS", round_num=round_num, head=head),
        lane("app-tests", "ready", round_num=round_num, head=head, checker_exit=0),
        lane("perf", "measured", round_num=round_num, head=head),
    ]


def finding(fid, route="/api/notes", severity="HIGH", remediation="open", touches="data", accepted_by=None):
    return {
        "id": fid,
        "route": route,
        "severity": severity,
        "remediation": remediation,
        "evidence": "status=200 len=128",
        "touches": touches,
        "accepted_by": accepted_by,
    }


def good_fix(round_num=1):
    return {
        "run_id": RUN_ID,
        "round": round_num,
        "repository": REPO,
        "branch": BRANCH,
        "base_sha": BASE_SHA,
        "new_head_sha": FIXED_SHA,
        "results": [
            {
                "id": "REDTEAM-S02",
                "lane": "app-tests",
                "status": "fixed",
                "files_changed": ["src/routes/notes.ts"],
                "commit": "1234567",
                "negative_control": "passed",
                "note": "Enforced owner check on note lookup",
            }
        ],
    }


# Each entry is (state, lanes, fix) and MUST return HOLD (`pass is False`).
KNOWN_BAD = {
    "empty state object (bypass attempt)": ({}, good_lanes(), None),
    "missing state.files": ({k: v for k, v in good_state().items() if k != "files"}, good_lanes(), None),
    "missing state.checks": ({k: v for k, v in good_state().items() if k != "checks"}, good_lanes(), None),
    "labelled hold": (with_(good_state(), labels=["hold"]), good_lanes(), None),
    "labelled hands-off": (with_(good_state(), labels=["Hands-Off"]), good_lanes(), None),
    "labelled needs-owner": (with_(good_state(), labels=["needs-owner"]), good_lanes(), None),
    "R1 exposure BLOCK": (good_state(), [lane("exposure", "BLOCK"), *good_lanes()[1:]], None),
    "R1 exposure INCONCLUSIVE": (good_state(), [lane("exposure", "INCONCLUSIVE"), *good_lanes()[1:]], None),
    "R1 perf untested": (good_state(), [*good_lanes()[:2], lane("perf", "untested")], None),
    "not-applicable without notes": (
        good_state(), [*good_lanes()[:2], lane("perf", "not-applicable", notes=None)], None
    ),
    "R2 CRITICAL open": (
        good_state(),
        [lane("exposure", "PASS", findings=[finding("PREFLIGHT-01", severity="CRITICAL", touches="none")]), *good_lanes()[1:]],
        None,
    ),
    "R2 HIGH fixed-unproven": (
        good_state(),
        [good_lanes()[0], lane("app-tests", "ready", checker_exit=0, findings=[finding("REDTEAM-S02", remediation="fixed-unproven")]), good_lanes()[2]],
        None,
    ),
    "R3 app-tests missing checker_exit": (
        good_state(),
        [good_lanes()[0], lane("app-tests", "ready", checker_exit=None), good_lanes()[2]],
        None,
    ),
    "R3 app-tests checker_exit non-zero": (
        good_state(),
        [good_lanes()[0], lane("app-tests", "ready", checker_exit=1), good_lanes()[2]],
        None,
    ),
    "R4 MEDIUM data open": (
        good_state(),
        [good_lanes()[0], lane("app-tests", "ready", checker_exit=0, findings=[finding("REDTEAM-S12", severity="MEDIUM", touches="data")]), good_lanes()[2]],
        None,
    ),
    "R4 LOW money fixed-unproven": (
        good_state(),
        [good_lanes()[0], lane("app-tests", "ready", checker_exit=0, findings=[finding("REDTEAM-S06", severity="LOW", remediation="fixed-unproven", touches="money")]), good_lanes()[2]],
        None,
    ),
    "R5 missing perf lane": (good_state(), good_lanes()[:2], None),
    "R5 duplicate exposure lane": (good_state(), [lane("exposure", "PASS"), *good_lanes()], None),
    "R6 stale perf lane sha": (
        good_state(head=FIXED_SHA),
        [lane("exposure", "PASS", head=FIXED_SHA), lane("app-tests", "ready", head=FIXED_SHA, checker_exit=0), lane("perf", "measured", head=BASE_SHA)],
        None,
    ),
    "R7 accepted-risk without accepted_by": (
        good_state(),
        [lane("exposure", "PASS", findings=[finding("PREFLIGHT-02", remediation="accepted-risk", accepted_by=None)]), *good_lanes()[1:]],
        None,
    ),
    "R8 HIGH with touches=unknown": (
        good_state(),
        [lane("exposure", "PASS", findings=[finding("PREFLIGHT-03", severity="HIGH", touches="unknown")]), *good_lanes()[1:]],
        None,
    ),
    "CI required check missing": (with_(good_state(), checks=[]), good_lanes(), None),
    "CI required check still running": (
        with_(good_state(), checks=[{"name": "check", "status": "in_progress", "conclusion": None}]),
        good_lanes(),
        None,
    ),
    "CI non-required check failed": (
        with_(good_state(), checks=[
            {"name": "check", "status": "completed", "conclusion": "success"},
            {"name": "lint", "status": "completed", "conclusion": "failure"},
        ]),
        good_lanes(),
        None,
    ),
    "lane run_id mismatch": (
        good_state(),
        [with_(good_lanes()[0], run_id="20261126-0801"), *good_lanes()[1:]],
        None,
    ),
    "lane target mismatch": (
        good_state(),
        [with_(good_lanes()[0], target="https://other.example.com"), *good_lanes()[1:]],
        None,
    ),
    "round cap exceeded": (good_state(), good_lanes(round_num=4), None),
    "finding prefix mismatch (PERF in exposure)": (
        good_state(),
        [lane("exposure", "PASS", findings=[finding("PERF-01", severity="LOW", touches="none")]), *good_lanes()[1:]],
        None,
    ),
    "duplicate finding ID in lane": (
        good_state(),
        [lane("exposure", "PASS", findings=[
            finding("PREFLIGHT-01", severity="LOW", remediation="fixed-verified", touches="none"),
            finding("PREFLIGHT-01", severity="LOW", remediation="fixed-verified", touches="none"),
        ]), *good_lanes()[1:]],
        None,
    ),
    "fix escalated": (
        good_state(head=FIXED_SHA),
        [lane("exposure", "PASS", round_num=2, head=FIXED_SHA),
         lane("app-tests", "ready", round_num=2, head=FIXED_SHA, checker_exit=0, findings=[finding("REDTEAM-S02", remediation="fixed-verified")]),
         lane("perf", "measured", round_num=2, head=FIXED_SHA)],
        with_(good_fix(), results=[with_(good_fix()["results"][0], status="escalate")]),
    ),
    "fix on default branch": (
        with_(good_state(head=FIXED_SHA), branch="main"),
        [with_(l, branch="main", round=2, git_sha=FIXED_SHA) for l in good_lanes()],
        with_(good_fix(), branch="main"),
    ),
    "fix untriaged ID": (
        good_state(head=FIXED_SHA),
        good_lanes(round_num=2, head=FIXED_SHA),
        good_fix(),
    ),
    "fix app-tests without negative control": (
        good_state(head=FIXED_SHA),
        [lane("exposure", "PASS", round_num=2, head=FIXED_SHA),
         lane("app-tests", "ready", round_num=2, head=FIXED_SHA, checker_exit=0, findings=[finding("REDTEAM-S02", remediation="fixed-verified")]),
         lane("perf", "measured", round_num=2, head=FIXED_SHA)],
        with_(good_fix(), results=[with_(good_fix()["results"][0], negative_control="not-safe")]),
    ),
    "protected path in state.files": (
        with_(good_state(), files=[".github/workflows/check.yml"]),
        good_lanes(),
        None,
    ),
    "protected path in fix.files_changed": (
        good_state(head=FIXED_SHA),
        [lane("exposure", "PASS", round_num=2, head=FIXED_SHA),
         lane("app-tests", "ready", round_num=2, head=FIXED_SHA, checker_exit=0, findings=[finding("REDTEAM-S02", remediation="fixed-verified")]),
         lane("perf", "measured", round_num=2, head=FIXED_SHA)],
        with_(good_fix(), results=[with_(good_fix()["results"][0], files_changed=[".claude/agents/release-fixer.md"])]),
    ),
    "unhashable list in verdict": (
        good_state(),
        [with_(good_lanes()[0], verdict=["PASS"]), *good_lanes()[1:]],
        None,
    ),
    "unhashable dict in finding touches": (
        good_state(),
        [lane("exposure", "PASS", findings=[finding("PREFLIGHT-01", severity="LOW", touches={"kind": "none"})]), *good_lanes()[1:]],
        None,
    ),
}


class ReleaseGateTest(unittest.TestCase):
    def test_graph_spec_is_valid(self):
        graph = json.loads((ROOT / "tools" / "release-gate-graph" / "graph.json").read_text(encoding="utf-8"))
        self.assertEqual(release_gate.validate_graph(graph, root=ROOT), [])

    def test_clean_round_one_is_ready(self):
        res = release_gate.evaluate(good_state(), good_lanes())
        self.assertTrue(res["pass"], res["reasons"])
        self.assertEqual(res["posture"], "ready")
        self.assertEqual(res["coverage"], "exposure=PASS app-tests=ready perf=measured")

    def test_not_applicable_lane_with_notes_and_accepted_risk_with_attribution_pass(self):
        lanes = [
            lane("exposure", "PASS WITH FIXES", findings=[
                finding("PREFLIGHT-01", severity="HIGH", remediation="accepted-risk", touches="data", accepted_by="owner 2026-11-26"),
            ]),
            lane("app-tests", "not-applicable", notes="Static marketing site with no backend or auth"),
            lane("perf", "measured", descoped_by="user:mobile-only"),
        ]
        res = release_gate.evaluate(good_state(), lanes)
        self.assertTrue(res["pass"], res["reasons"])
        self.assertEqual(len(res["accepted"]), 1)
        self.assertEqual(len(res["gaps"]), 1)

    def test_loop_round_two_after_verified_fix_is_ready(self):
        lanes = [
            lane("exposure", "PASS", round_num=2, head=FIXED_SHA),
            lane("app-tests", "ready", round_num=2, head=FIXED_SHA, checker_exit=0, findings=[
                finding("REDTEAM-S02", remediation="fixed-verified"),
            ]),
            lane("perf", "measured", round_num=2, head=FIXED_SHA),
        ]
        res = release_gate.evaluate(good_state(head=FIXED_SHA), lanes, fix=good_fix(round_num=1))
        self.assertTrue(res["pass"], res["reasons"])
        self.assertEqual(res["posture"], "ready")
        self.assertEqual(res["summary"]["round"], 2)

    def test_rename_out_of_protected_path_is_caught_with_no_renames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-c", "commit.gpgsign=false", "-c", "user.name=Test",
                     "-c", "user.email=test@example.org", *args],
                    cwd=root,
                )

            git("init", "-q", "-b", "main")
            old = ".claude/rules.md"
            new = "public-rules.md"
            (root / ".claude").mkdir()
            (root / old).write_text("guard", encoding="utf-8")
            git("add", old)
            git("commit", "-qm", "baseline")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            git("checkout", "-qb", BRANCH)
            git("mv", old, new)
            git("commit", "-qm", "move out of .claude")
            paths = git("diff", "--name-only", "--no-renames", "-z",
                        "refs/remotes/origin/main...HEAD", "--").decode().split("\0")[:-1]

        self.assertCountEqual(paths, [old, new])
        res = release_gate.evaluate(with_(good_state(), files=paths), good_lanes())
        self.assertEqual(res["posture"], "HOLD")
        self.assertTrue(any(old in r for r in res["reasons"]))

    def test_known_bad_cases_never_pass(self):
        for name, (state, lanes, fix) in KNOWN_BAD.items():
            with self.subTest(case=name):
                res = release_gate.evaluate(state, lanes, fix=fix)
                self.assertFalse(res["pass"], f"KNOWN_BAD case passed: {name}")
                self.assertEqual(res["posture"], "HOLD")
                self.assertTrue(res["reasons"])

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            state_path = run_dir / "state.json"
            state_path.write_text(json.dumps(good_state()), encoding="utf-8")
            for fname, rep in zip(
                ("exposure-report.json", "app-tests-report.json", "perf-report.json"),
                good_lanes(),
            ):
                (run_dir / fname).write_text(json.dumps(rep), encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = release_gate.main(["--run-dir", str(run_dir), "--state", str(state_path)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(buf.getvalue())["posture"], "ready")

            # Removing one lane triggers R5 -> exit 1 (HOLD).
            (run_dir / "perf-report.json").unlink()
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = release_gate.main(["--run-dir", str(run_dir), "--state", str(state_path)])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(buf.getvalue())["posture"], "HOLD")

            # Missing state triggers exit 2 (error).
            state_path.unlink()
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = release_gate.main(["--run-dir", str(run_dir), "--state", str(state_path)])
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
