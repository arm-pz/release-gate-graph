# Release Gate Graph

Pre-launch release gate workflow for web apps and sites in Claude Code. Fans out three isolated audit lanes in parallel (`web-preflight`, `pre-ship-security-red-team`, `pre-ship-performance-audit`), fixes blocking findings on a dedicated branch, selectively re-runs only failing or stale lanes for up to three rounds, and uses a deterministic Python gate to return `ready` or `HOLD`. **Espresso** is the codename for this workflow in the [Skillsmith by Caffeinity](https://skillsmith.tech/workflows/launch-safely/) catalog.

## Try the gate

From a checkout of this repository, run the gate test suite with Python 3:

```sh
git clone https://github.com/arm-pz/release-gate-graph.git
cd release-gate-graph
python -m unittest discover -s tools/agent-skills/tests -p test_release_gate.py -v
```

To evaluate a run directory against a live-state snapshot, see the [gate CLI guide](tools/release-gate-graph/README.md).

## Run the full workflow

Install the three audit skills (`web-preflight`, `pre-ship-security-red-team`, `pre-ship-performance-audit`) and optionally `ship-sentinel` or `release-gate-mod` to hold `git push` and deploy commands until the gate has run. Place `.claude/skills/release-gate-graph/`, `.claude/agents/release-*.md`, and `tools/release-gate-graph/` in your project (or add this directory with `--add-dir`), then invoke `/release-gate-graph <url> [repo]` in Claude Code.

See [graph.json](tools/release-gate-graph/graph.json) for the declarative workflow spec. For related workflows in the same family, see [PR Graph](https://github.com/arm-pz/pr-graph) and [Skill Maintenance Graph](https://github.com/arm-pz/skill-maintenance-graph).
