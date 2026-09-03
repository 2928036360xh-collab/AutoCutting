# Repository audit and validation

Audit date: 2026-09-04. Baseline: `main` at `f500b265e1f57d4d12850d91743b3adf130eeb2b`, matched to the public GitHub branch through its API. This file records evidence and validation boundaries for the README rewrite.

## Phase 1: read-only findings

The audit covered the root README, all seven tracked documentation files, source/module and test inventory, CLI/parser and execution paths, all 18 tracked utility scripts, package metadata, Git history, selected telemetry, candidate/noise payloads, the local replay archive, and the author's 10-page PDF. The 107 tracked Python files parse successfully. This is a documentation/evidence audit, not a formal correctness proof of every oracle.

The original README was a GSlicer++ migration note rather than a research overview. Its claimed retained `bug_reports/` directory is not tracked in this checkout and is ignored. Older docs contain outdated module paths and a broken `gliscer-upgrade-plan.md` link. Source comments sometimes overstate what an oracle violation proves; the README now states the prerequisites and manual-review boundary rather than repeating those claims.

There are seven adapter implementations, but the evidence supports different levels of confidence. NetworkX's subset demo executes locally; Neo4j, Memgraph and Kuzu have historical runtime evidence and code paths; FalkorDB has adapter code and author-reported reproductions. NeuG/LadybugDB are experimental and not certified by this audit. Harmonic centrality appears in historical discussion but is intentionally absent from the registered partition specs.

The PDF supports 14 distinct described entries and an 11-item internal tracking group. It does not establish 11 independent new root causes or upstream confirmations. Raw archive evidence strengthens GDBMS-09; most other entries remain PDF-reported. The [triage summary](bug-triage-summary.md) separates this inventory from unrelated replay and telemetry totals.

Before edits, the module CLI help and a NetworkX source-tree demo ran successfully. The package has no console-script entry point, so documentation uses `python -m autocutting`. Clean installation/test validation is recorded below.

## Contribution provenance

Only three commits are on the audited `main` ancestry:

| Commit | Recorded author | What can be verified |
| --- | --- | --- |
| [`0b55a4b`](https://github.com/2928036360xh-collab/AutoCutting/commit/0b55a4b) | `tingfeng-6` | Initial release importing the core system, adapters, tests and docs |
| [`e2fb202`](https://github.com/2928036360xh-collab/AutoCutting/commit/e2fb202) | `xihe` | Oracle-discovery and stateful-lane changes, CLI/replay updates and tests |
| [`f500b26`](https://github.com/2928036360xh-collab/AutoCutting/commit/f500b26) | `xihe` | Schema-aware Cypher generator changes, campaign integration, tests and historical run materials |

A local branch contains an additional baseline-freeze commit, and the shared workspace contains untracked `pairwise/` modules/tests and other research artifacts. They were left intact and excluded from the public baseline's support/results claims. Counting commits across all refs would mix that local branch with `main`.

The identity relationship between author handles, ownership of research ideas, work before the initial import, and division of implementation/experiment work cannot be established from these commits. The user supplied the manual triage document, but that alone does not identify every person's role in its experiments. README contribution statements therefore retain `[NEEDS CONFIRMATION]` placeholders. Existing AI/Copilot materials and Git history are preserved.

## Phase 2: verification record

Validation uses a separate tracked checkout and a newly created virtual environment, excluding the working directory's uncommitted research code. The public repository metadata/branch read succeeded. HTTPS Git clone attempts failed with connection resets, including a shallow HTTP/1.1 retry. A local `git clone --no-hardlinks --single-branch --branch main` produced the same verified public SHA; documentation/packaging changes are applied to that checkout for validation.

The remote clone command is valid but **was not successfully executed in this network environment**. An additional OpenSSL-backend attempt was unsupported by the installed Git build (Schannel only). This limitation must not be reported as a successful public-clone test. No Git history was rewritten.

| Check | Result |
| --- | --- |
| Clean venv creation and PowerShell activation | Passed; Python 3.13.2 |
| Editable installation with `[dev,networkx]` | Passed with final package metadata; `pip check` reports no broken requirements |
| Default tracked unit/regression suite | **226 passed, 3 deselected**, 1.85 s; the three integration tests were excluded, not passed |
| README NetworkX demo | Passed: two 4-node blocks, 1 cut edge, full rows 25, block rows 6/6, no oracle/performance violation |
| Local five-iteration campaign and coverage | Passed: 5 executions, 0 candidate bugs, 0 errors; coverage output readable |
| CLI help | Root and all 9 subcommands return exit code 0 |
| Documentation/evidence checks | 64 local links/anchors resolve; 14 sequential candidate IDs; replay counts and archived comparison SHA-256 agree; `git diff --check` passes |
| Live DBMS integration / 14 historical cases | Not rerun; historical evidence only |
| Linux/macOS shell route | Not executed on this Windows host |

Environment: Windows, Python 3.13.2, pip 24.3.1, NetworkX 3.6.1, pytest 9.1.1, py2neo 2021.2.4, AutoCutting 0.1.0. The new venv has `include-system-site-packages = false`. No external DBMS driver/daemon was required for these checks. Installation needed network access outside the initial sandbox; no dependency change was necessary. The only package metadata change is its research-prototype description.

The README commands for editable installation, pytest, module help, `detect`, `fuzz`, and `coverage` were executed as written after environment activation. The validation excludes pre-existing untracked `pairwise` work. The test count is a software validation result, not a count of DBMS findings.

An independent document reader correctly identified the method, attribution limits, local run path, and lack of upstream confirmation. Its ambiguity finding led to the explicit 7 implementation / 3 conformance / 1 unresolved breakdown, and its support-scope finding led to explicit historical-evidence labels in the backend table.

## GitHub metadata

The public repository had no description, no topics, and no detected license at audit time. No license is chosen here on the author's behalf. Description/topics were **not changed**: `gh` is not installed in this environment and no repository-metadata write API is available through the connected tool set.

Recommended description: **Automated testing and bug detection research prototype for graph database management systems**.

The following command is for an authorized maintainer with GitHub CLI installed and authenticated; it was not executed here. The options are documented by [GitHub CLI](https://cli.github.com/manual/gh_repo_edit).

```sh
gh repo edit 2928036360xh-collab/AutoCutting --description "Automated testing and bug detection research prototype for graph database management systems" --add-topic software-testing --add-topic graph-database --add-topic database-testing --add-topic differential-testing --add-topic fuzzing --add-topic cypher --add-topic automated-testing
```

These topics match the implemented scope; no publication, security-advisory, or production-readiness metadata is suggested.
