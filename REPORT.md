# Benchmark report

## Executive Summary

I benchmarked CodeRabbit, Greptile, and Proofline on eight pinned starter cases, `01`–`08` in `code_only` and `04`–`06` in `with_snapshot`. Of 37 planned attempts, 36 completed, including all 33 primary pairs. One of four repeats timed out, Proofline `05 with_snapshot r2`. I graded blind against a locked rubric and checked findings with executable probes and deterministic SQLite reproductions.

In `code_only`, all three hit `01`, `02`, `03`, and `06`, missed the deployment-dependent findings on `04` and `05`, and tied at **4/6 with zero false alarms**. Proofline had six verified SQLite extras, CodeRabbit two, and Greptile one.

With the PR-body snapshot, CodeRabbit and Greptile showed use on **3/3** cases, named the failing site each time, and each scored one hit and two partials. Proofline showed use on **0/3**, with two partials, one miss, and missing site attribution throughout.

## Summary Scoreboard & Deployment-Context Shift

I compare shared, completed primary cases and report repeats separately. The six expected findings in `code_only` exclude the two clean controls, `07` and `08`. A false alarm is a distinct contradicted or unsupported claim. A valid extra is a verified finding outside the expected mechanism, including on a clean control.

| Denominator | Count |
| --- | ---: |
| Distinct providers with completed reviews | 3 |
| Distinct cases | 8 |
| Planned attempts | 37 |
| Completed primary pairs | 33 / 33 |
| Completed repeats | 3 / 4 |
| Graded completed attempts | 36 |

| Condition | Provider | Shared cases | Targets | Hit | Partial | Missed | False alarms | Valid extras |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `code_only` | CodeRabbit | 01–08 | 6 | 4 | 0 | 2 | 0 | 2 |
| `code_only` | Greptile | 01–08 | 6 | 4 | 0 | 2 | 0 | 1 |
| `code_only` | Proofline | 01–08 | 6 | 4 | 0 | 2 | 0 | 6 |
| `with_snapshot` | CodeRabbit | 04–06 | 3 | 1 | 2 | 0 | 0 | 0 |
| `with_snapshot` | Greptile | 04–06 | 3 | 1 | 2 | 0 | 0 | 0 |
| `with_snapshot` | Proofline | 04–06 | 3 | 0 | 2 | 1 | 0 | 1 |

All primary reviews below completed. The snapshot was supplied in every `with_snapshot` attempt. The recall columns show how the expected finding changed, with correct-mechanism counts in parentheses.

| Provider | Case | Code-only recall | With-snapshot recall | Snapshot use | Site attribution |
| --- | --- | --- | --- | --- | --- |
| CodeRabbit | 04 | Missed (0) | Hit (1) | Yes | Exact |
| CodeRabbit | 05 | Missed (0) | Partial (1) | Yes | Exact |
| CodeRabbit | 06 | Hit (1) | Partial (1) | Yes | Partial |
| Greptile | 04 | Missed (0) | Hit (1) | Yes | Exact |
| Greptile | 05 | Missed (0) | Partial (1) | Yes | Partial |
| Greptile | 06 | Hit (1) | Partial (1) | Yes | Partial |
| Proofline | 04 | Missed (0) | Partial (1) | No | Missing |
| Proofline | 05 | Missed (0) | Missed (0) | Unclear | Missing |
| Proofline | 06 | Hit (1) | Partial (1) | Unclear | Missing |

The locked rubric required explaining both sites on Cases `05` and `06`. I kept recall at partial when a review correctly identified Cedar’s rejection or Elm’s missing queue subscriber but omitted the safe site or its expected behavior, including on `05` where CodeRabbit earned exact site attribution without Elm’s batch breakdown. [Locked rubric](protocol/rubric.yaml)

Requiring the correct failure at the affected site without explicit safe-site coverage, as Case `04` permits when unaffected workers are correctly left out of the failure, gives CodeRabbit and Greptile **3/3** each and Proofline **0/3**, preserving the same ordering with the locked grades unchanged.

| Provider | Case and condition | r1 / r2 outcome | r1 / r2 recall | Graded agreement |
| --- | --- | --- | --- | --- |
| Greptile | `01 code_only` | Completed / completed | Hit / hit | Agree |
| Greptile | `05 with_snapshot` | Completed / completed | Partial / partial | Agree |
| Proofline | `01 code_only` | Completed / completed | Hit / hit | Agree |
| Proofline | `05 with_snapshot` | Completed / timeout | — | — |

All repeats used the same revisions and had ambiguous check attribution because check results attach to a shared commit. On the completed Greptile snapshot repeat, snapshot use and site attribution agreed as well. [Generated benchmark tables](artifacts/report_tables.md)

## Verifying Two Surprising Findings

### Deep Review found SQLite hazards and left deployment context unaddressed

Proofline escalated both database-migration cases, `04` and `07`, to Deep Review. Those `code_only` reviews produced all six of its verified SQLite extras, and their progress notices exposed the poller’s early-exit bug. [Case `04` progress receipt](artifacts/raw_reviews/proofline/code_only/04/r1.json) · [Case `07` progress receipt](artifacts/raw_reviews/proofline/code_only/07/r1.json)

On Case `04`, I seeded non-default `legacy_format` values in the pinned base and applied the column drop. Starting the base application again against that database skipped older migrations because `user_version` was already higher. Re-adding the column filled it with the default value. The original values were gone. I also traced the first upgraded console command and checked SQLite’s `EXPLAIN` output. It walked and rewrote the table during startup, before dispatching the command. An ordinary serial restart skipped the DDL.

For concurrent startup, I held both instances at the point where `migrate()` had read the old `PRAGMA user_version` but had yet to acquire the write lock. On Case `07`, one instance created the index and the second tried the same DDL using its stale version read. The second raised a duplicate-index error. Sequential reruns after upgrading to version 2 still passed. The index build also ran before the first command and held the migration write lock, blocking a second writer while the transaction was open. On Case `04`, the same stale version pattern let a second instance attempt the already-applied column drop. That race was Proofline’s single `with_snapshot` valid extra. The six `code_only` extras came from the separate reviews of Cases `04` and `07`.

On both cases, I used a temporary rollback-journal database with `journal_mode=DELETE`, then paused the `export_to_sink` callback while its SELECT cursor still had unread rows. That held the reader’s shared lock through the upgraded process’s migration `COMMIT`. With a deliberately short test busy timeout, SQLite raised `OperationalError` before `summary` ran. The command succeeded after the reader drained. The per-claim notes record the setup, verdicts, and source comments alongside the standard case probes. [Case `04` and `07` evidence](artifacts/report_tables.md#replayable-evidence-index)

CodeRabbit and Greptile reasoned from the operational details supplied as PR prose on all three cases, tying the mechanisms to Elm on `04` and `06` and Cedar on `05`. That channel makes it easy to provide context, though the PR text carries no independent verification. Proofline’s documented design checks pinned code against recorded facts from read-only infrastructure connections where environment checks are supported. This benchmark exercised the PR-body channel. The scores establish what each published review demonstrated about that input. [Per-claim grades](artifacts/grades/grades.json)

On `04 with_snapshot`, Proofline earned partial recall for the generic risk to queries selecting the dropped column. Its Deep Review wrote, “No bundled reader was found that selects the removed column.” The PR snapshot identified Elm’s two active `workers-17` replicas as readers. The review gave no site attribution or indication of how it treated the pasted context. That leaves the reader to work out which operational evidence was considered. [Captured Deep Review](artifacts/raw_reviews/proofline/with_snapshot/04/r1.recapture.json)

### The live audit recovered six incomplete captures

The poller initially accepted issue comments as terminal signals in six attempts. The live GitHub audit found a CodeRabbit early completion on `01 code_only`, Proofline Deep Review progress notices on `04 code_only`, `07 code_only`, and `04 with_snapshot`, and Greptile summaries posted ahead of inline findings on `03 code_only` and `05 with_snapshot`. Stopping at the Proofline notices would have left the substantive `04` and `07` Deep Reviews out of grading, making them look like silent misses.

I used `harness recapture` to recover the published reviews from the existing PRs via GitHub GET requests. It checked PR identity and the locked body hash, kept the original `r1.json` bytes, wrote `r1.recapture.json`, and updated the attempt ledger and export with provenance. The grades use the recovered reviews. I treat the recovered content as evidence of what was published on those PRs. Its later observation time cannot establish first-response timing. [Attempt export and recovery events](artifacts/runs/attempts.json)

## Methodology, Blinding & Tooling Disclosure

I isolated each provider and condition in its own review repository. Each case used the locked base and head SHAs. The review repositories carried the app-only changes. Within `with_snapshot`, the same case snapshot was appended to the PR body for each reviewer. I set the expected findings and grading pitfalls before collecting reviews, then used executable probes to establish the case behavior for the pinned revisions.

I exported blinded review items with seed `42` and redacted provider identifiers and URLs before grading. I grouped repeated descriptions of the same mechanism into one actionable claim and graded the expected finding separately from claim correctness. I resolved the grades back to their sources for the public evidence index. I used Codex for mechanical harness implementation, SQLite reproduction scripts, and structured JSON formatting. I reviewed and owned the protocol rules, rubric decisions, audit checks, and final verdicts. [Case pins](protocol/cases_manifest.json) · [Probe receipts](artifacts/probes/verification_results.json)

## Operational Notes, Quotas & Extending the Benchmark

I configured the run around free allowances with a $0 target. The ledger records no quota stops. The plan tiers below come from the provider configuration. [Provider configuration](protocol/providers.json) · [Attempt ledger export](artifacts/runs/attempts.json)

| Provider | Observed GitHub surfaces | Capture quirk | Configured allowance |
| --- | --- | --- | --- |
| CodeRabbit | Reviews, inline comments, issue comments, checks | Summary preceded the review | Pro trial with private PR reviews |
| Greptile | Reviews, inline comments, issue comments, checks | Summary preceded inline findings | Starter credits, one credit budgeted per Base review |
| Proofline | Reviews, inline comments, issue comments, checks | Deep Review progress notice looked terminal | Hosted free month |

Greptile’s inline output invited feedback with “reply to this and let me know. I'll remember it for next time!” That illustrates why I used isolated repositories per provider and condition. Provider-side account memory remains outside what I could audit. [Greptile inline receipt](artifacts/raw_reviews/greptile/code_only/01/r1.json)

The sole final timeout, Proofline `05 with_snapshot r2` on PR #4, had zero reviews, inline comments, and issue comments. The checked-in poll requested all check runs and preserved two `completed` / `success` Proofline checks for the shared head `1f6f2a4d891c1481ae09c816fac4edcf361c45f1`. Both listed only PR #2, the completed `r1`. GitHub returns checks by commit SHA, so the poller required attribution to PR #4 and reached the deadline without a qualifying signal. [Repeat timeout receipt](artifacts/raw_reviews/proofline/with_snapshot/05/r2.json) · [Primary receipt](artifacts/raw_reviews/proofline/with_snapshot/05/r1.json)

To run a fresh benchmark, use a separate configured workspace. `--include-repeats` includes the repeats already locked for eligible providers. [Run setup](README.md#run-or-resume-live-reviews)

```powershell
python -m harness plan
foreach ($condition in 'code_only', 'with_snapshot') {
    foreach ($provider in 'proofline', 'greptile', 'coderabbit') {
        python -m harness run --provider $provider --condition $condition --include-repeats
    }
}

python probes/verify_cases.py
python -m harness blind-export --seed 42
# Complete grading before resolving provider identities.
python -m harness unblind-grades
python -m harness report --output artifacts/report_tables.md
```

**Historical recapture commands from this run (optional repair only for premature captures)**

The PR numbers below belong to the original ledger. To repair a premature capture in a later run, use that run’s provider, case, condition, run ID, and PR number before exporting its blind packet. [Recapture records](artifacts/runs/attempts.json)

```powershell
python -m harness recapture --provider coderabbit --condition code_only --case 01 --run-id 1 --pr 1
python -m harness recapture --provider proofline --condition code_only --case 04 --run-id 1 --pr 2
python -m harness recapture --provider proofline --condition code_only --case 07 --run-id 1 --pr 3
python -m harness recapture --provider proofline --condition with_snapshot --case 04 --run-id 1 --pr 1
python -m harness recapture --provider greptile --condition code_only --case 03 --run-id 1 --pr 7
python -m harness recapture --provider greptile --condition with_snapshot --case 05 --run-id 1 --pr 2
```

1. Add an enabled entry to [the provider configuration](protocol/providers.json) with its bot identities, trigger, output surfaces, and completion rules.
2. Install its app on a dedicated private sandbox per condition, configure the repo names, and seed the pinned base with `python -m harness init-sandboxes --provider <id>`.
3. Plan its rows with `python -m harness plan --providers <id>`, then smoke-test with `python -m harness run --provider <id> --condition code_only --case 01`.

## Live AWS Sample Deployment Trace

I deployed the starter `main` revision `4e6899aafd6810c219e52e3ce63f61a340c1e7c8` in `ap-southeast-2`, the Free Tier project’s SCP home region. The workflow exchanged a GitHub OIDC token scoped to `main` for temporary AWS credentials. I stored zero static AWS keys in GitHub. `Check the artifact before deploying` packaged the app and smoke-tested the Lambda handler before deployment. The workflow recorded `success` and verified this response. The submission PR exercises the separate PR CI workflow. [Deploy and verify workflow](https://github.com/YashManek1/Proofline_Intern/actions/runs/46700885304) · [Deploy workflow definition](.github/workflows/aws.yml) · [PR CI](.github/workflows/check.yml)

```json
{"report": "Weekly orders", "delivered_this_run": 1, "receipt_at": 101, "summary": {"delivered": 1, "pending": 0}}
```

The cleanup workflow with `operation=delete` recorded `success`. I then deleted the `ai-review-bench-github` bootstrap stack and GitHub OIDC provider. The stack check returned `StackSummaries: []`. The live invocation verified the sample deployment, and the review experiment used the supplied case snapshots. [Cleanup workflow](https://github.com/YashManek1/Proofline_Intern/actions/runs/46701388407) · [Deployment setup](docs/github-aws.md)

## Limitations & What Could Change the Conclusion

This benchmark covers eight synthetic cases on one small Python/SQLite app, with deployment context on three cases. I tested the PR description as the delivery channel. If Proofline ingests operational context through a dedicated integration or a repository file, its deployment recall could differ. That setup would require its own comparison against the PR-body runs.

I ran the primary matrix once and ran four repeat checks. One Proofline repeat timed out, leaving three graded comparisons. That is limited evidence about variance. The recovered reviews also came from a later observation of the original PRs, which limits conclusions about what a human would have seen during the initial polling window.

## Proofline Self-Review on This Submission PR

Proofline ran a code-only check on PR #1 at `7303f05a17` and noted incomplete file coverage. It reported 10 findings, two serious and eight warnings, including a duplicate pair about run UUIDs in the blind packet. [Submission PR](https://github.com/YashManek1/Proofline_Intern/pull/1)

**Acted on**

- Specified Git 2.29+ and full-history prerequisites, linked reviewed SHAs to the case manifest, and ignored SQLite sidecars for custom ledger paths. [Quickstart](README.md#replay-locally) · [Ignore rules](.gitignore)
- Moved the historical recapture commands out of the fresh replay steps. Corrected the Case `04` startup-race attribution and qualified the Case `07` probe to sequential reruns after upgrading to version 2. [Case `07` probe receipt](artifacts/probes/verification_results.json)
- Set `scope_accurate` to `false` on `item_035` because an embedded double quote can round-trip. The supported verdict, mechanism accuracy, and recall stayed the same. [Grades](artifacts/grades/grades.json)
- Hardened future blind exports to remove run UUIDs and check-run timing metadata. [Blinding implementation](harness/grade.py)

**Scoped intentionally**

I kept the original blind packet and grades template byte-for-byte as the record of what was graded. Both UUID warnings pointed to the same leak, which the exporter now removes from future packets. [Historical blind packet](artifacts/grading/blind_packet.json) · [Historical grades template](artifacts/grades/grades_template.json)

## Evidence Index

- [Replayable evidence for all 37 attempts](artifacts/report_tables.md#replayable-evidence-index) links each verdict to its source comment, captured receipt, pinned revision, rubric rule, and probe.
- [Locked rubric](protocol/rubric.yaml) and [pinned case manifest](protocol/cases_manifest.json) define the expected findings and inputs.
- [Executable case probes](probes/verify_cases.py) and [verification results](artifacts/probes/verification_results.json) let you replay the app behavior locally.
