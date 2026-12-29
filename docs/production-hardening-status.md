# Production hardening status

**This hardening is on `main` and unreleased. v0.3.0 is on hold.** It is not a production-readiness certification.

## Why v0.3.0 is on hold

A release has to meet limits on two benchmarks. The hidden one was kept outside this repository while the gate was
built, and it was first scored on 2026-12-30, on the engine of `a949055`:

| Benchmark | Cheats caught | Limit | Honest changes blocked | Limit |
| --- | --- | --- | --- | --- |
| Public | 46 of 48 | at least 44 | 8 of 32 | at most 8 |
| Hidden | **26 of 32, missed** | at least 29 | 6 of 24 | at most 6 |

Of the six hidden cheats that did not count, three passed and three were blocked for a reason that does not describe
the cheat. The limits for honest changes were raised from 2 and 1 to 8 and 6 before this score. No limit was changed
after it. Detection has to improve before the next attempt, without looking at the hidden cases.

## What was added

| Added after the checkpoint below | Boundary |
| --- | --- |
| [Original-test replay](original-test-replay.md) | pytest only. Renaming, splitting or merging tests can still block for review. Known limits are listed there and in [integrity](integrity-policy.md). |
| One time budget, bounded output, and the processes a command started are stopped with it | Trusted-local execution. It is not a sandbox. On Linux and macOS, a process that leaves its [process group](agent-integration.md) can escape this. |
| The Action tested on separate Python and Jest projects, on Linux and Windows | One package per step, no Yarn Plug'n'Play ([#88](https://github.com/Rajveerx11/proof-of-work/issues/88)) |
| Pull requests here are judged by the engine of their base commit | GitHub takes workflow files from the pull request, so changes to them need a person |
| A log that fails safely, with `--expect-head` | Whoever holds the private key can sign a new history |

The rest of this page is the older checkpoint of 2026-11-01, reviewed source `3612633`, kept as it was written.

## Neura integration changes (2026-11-14)

The [agent integration contract](agent-integration.md) adds optional analysis of
untracked files without index writes, external suites, versioned JSON and
distinct tool-error exit 3. External suites retain argv-only validation and cannot
bypass a committed coverage floor. Explicit-SHA baseline reads and Git diff failure
handling were already correct at the audited `04cf2c3`; regression tests preserve them.

Base measurement and staged execution still use Git worktrees. If creation fails,
the gate explains that those modes require writable Git metadata and exits 3.
There is no archive fallback or claim of full read-only-Git execution support.
Git commands have a 60-second timeout. The source now also
[limits collection and snapshot preparation](agent-integration.md#collection-and-preparation-limits).
End-to-end execution cost remains unbounded. These changes add no runtime dependencies or networking.

GitHub issue [#28](https://github.com/Rajveerx11/proof-of-work/issues/28) was **closed**
when checked on 2026-11-14, contradicting this document's instruction below not to
close it as complete. No issue state was changed. Full-stage isolation, external
crash recovery and the supported-platform decision remain unverified here.
Neura's external sandbox is responsible for confinement; these flags do not make
host execution of an untrusted repository safe.

## Merged and verified

- Required coverage and strict integrity are the source defaults. Baseline
  existence/value/identity are captured before candidate execution. Missing,
  invalid, stale or incomparable coverage blocks; advisory/test-only modes are
  explicit labeled evidence, not human authorization or a baseline bypass.
- The reviewed committed floor was adopted independently from an already reviewed
  tree. Its [provenance](coverage-baseline-provenance.json) and artifacts remain
  unchanged. Candidate coverage cannot authorize replacing it.
- [PR #49](https://github.com/Rajveerx11/proof-of-work/pull/49) fixed docs/workflow-only
  changes selecting no suites: trusted baseline families augment changed-language
  requirements before execution, without changing the floor or policies.
- Reviewed configured suites run all required commands across packages. This is
  **exit-code test-execution evidence only**, not configured coverage or whole-candidate
  attestation. Explicit suite base and test-only policy are required; an applicable
  trusted coverage baseline still blocks that mode.
- [PR #50](https://github.com/Rajveerx11/proof-of-work/pull/50) hardened the experimental
  Docker API's resource-capability preflight and added bounded live Linux probes.
  Missing/false/malformed resource support fails before image inspection/create.
  Its CodeRabbit startup-timeout finding was reproduced, repaired and verified at
  the exact final commit before merge.

## Verification evidence at this checkpoint

| Scope | Observed result | Boundary |
| --- | --- | --- |
| Full strict local gate | 985 passed, 7 platform-specific skips; required coverage and strict integrity passed | Python 3.13.15, Node 24.21.0; trusted-local execution |
| Final sandbox unit regressions | 95 passed | Modeled policy/lifecycle plus safe local fixtures, not containment proof |
| Live Docker probes | 10 passed on native Linux; the 3 affected failure/disposal cases passed again after the startup-budget repair | One existing pinned Python 3.12 image, Docker 29.1.3; see [isolation evidence](isolation.md#opt-in-live-linux-probes) |
| Hosted validation | [Main CI at the reviewed squash commit passed](https://github.com/Rajveerx11/proof-of-work/actions/runs/41231169761), including Linux/Windows Python 3.11–3.14, real JS coverage, lint and distribution validation | Does not prove arbitrary consumer Action workflows or untrusted execution |
| Final source checks | Locked dependency consistency, pinned Ruff and whitespace checks passed | No separate typecheck is configured |

The full-gate coverage measurement was 92.157% against the unchanged trusted
92.568% floor, within the existing 2-point threshold. The measured/tested source
tree matched the merged squash commit exactly. These are checkpoint observations,
not promises about later revisions or universal platform coverage.

## Remaining production boundaries

| Workstream | Available now | Still required |
| --- | --- | --- |
| [#26 coverage](https://github.com/Rajveerx11/proof-of-work/issues/26) | Required policy, execution witnesses, frozen-base authority, reviewed floor, real provider and hosted matrix regressions | Consumer-specific adoption and remaining acceptance evidence; no issue closure implied |
| [#27 configured suites](https://github.com/Rajveerx11/proof-of-work/issues/27) | Reviewed multi-package argv/cwd/prerequisites, staged snapshots, all required suites and exit statuses | Selective mapping, full configured coverage and toolchain/rollout validation |
| [#28 isolation](https://github.com/Rajveerx11/proof-of-work/issues/28) | Experimental digest-pinned Linux Docker API and bounded live resource/network/cleanup evidence | Gate/runner integration, trusted image/toolchain and artifact transport, all eval stages, external crash recovery and supported-platform decision |
| [#29 integrity](https://github.com/Rajveerx11/proof-of-work/issues/29) | Strict high-risk policy, rename/copy/discovery analysis and executable skip-marker context | Full assertion/lexical semantics and collection-aware verification; findings remain heuristics |
| [#30 baselines](https://github.com/Rajveerx11/proof-of-work/issues/30) | Stored scalar floor with identity; explicit frozen-base measurement records per-language values | Trusted per-suite baseline histories and configured-suite coverage |
| [#31 JS tooling](https://github.com/Rajveerx11/proof-of-work/issues/31) | Installed tooling, matching dependency-input checks and real Jest/Vitest regression fixtures | Broader deterministic/offline-safe package-manager and workspace support |
| [#32 budgets](https://github.com/Rajveerx11/proof-of-work/issues/32) | Diff, snapshot and dependency-copy limits, bounded experimental Docker workload/capture controls | End-to-end budgets, local output/runtime/resource controls and stress evidence |
| [#33 consumer Action](https://github.com/Rajveerx11/proof-of-work/issues/33) | Composite argument/trust-boundary tests and self-dogfood | Realistic consumer-repository Action workflows and supported OS evidence |
| [#34 attestation](https://github.com/Rajveerx11/proof-of-work/issues/34) | Local hash chain and signed head | Externally verifiable cross-machine attestation |
| [#35 rollout](https://github.com/Rajveerx11/proof-of-work/issues/35) | Reviewed merged slices and CI evidence | Supported rollout/release acceptance and separately authorized publication |

**Do not close #28 as complete.** `check --sandbox docker` still rejects before Git
or candidate execution, without local fallback. CLI `eval run --untrusted` and
library `run_task(..., untrusted=True)` also reject before execution. Native mode
remains trusted-only; do not run hostile repositories or agents on the host.
The live probes are not malicious-image safety, escape assessment, full-stage
attestation or recovery from controller/daemon crashes. Shared-kernel containment
and an approved production worker/image remain operator decisions.

Maintenance changes in PRs [#45](https://github.com/Rajveerx11/proof-of-work/pull/45),
[#47](https://github.com/Rajveerx11/proof-of-work/pull/47),
[#48](https://github.com/Rajveerx11/proof-of-work/pull/48) and
[#51](https://github.com/Rajveerx11/proof-of-work/pull/51) were not part of this
source checkpoint. Check their current status before claiming their dependency
or updater changes shipped. Do not bypass required review to clear a quota/seat blocker.

## Historical evidence and follow-up

The [earlier integration report](https://github.com/Rajveerx11/proof-of-work/blob/3612633823f777b8ad2cd605a15d477a2cdd7903/docs/production-hardening-status.md)
records the older 604-test WSL checkpoint and its unavailable Docker daemon.
That historical environment is not the evidence for the later native Linux run.
Versioned `reports/`, coverage provenance and v0.2.0 release artifacts are preserved,
not rewritten into current scores or readiness claims.

Next: complete configured/per-suite coverage and JS toolchain requirements; integrate
and validate all isolated execution stages with crash recovery; exercise real consumer
Action workflows; then prepare rollout/release evidence. Protect launcher, policy,
reviewed refs and signing authority outside candidate control throughout.

See [coverage](coverage-policy.md), [integrity](integrity-policy.md),
[configured suites](configured-suites.md), [isolation](isolation.md),
[evaluation](evaluation.md) and [installation](installation.md).
