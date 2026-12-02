# AI Review Benchmarks

## Benchmark Quickstart & Architecture

Start with the [benchmark report](REPORT.md) for the results and the [evidence index](artifacts/report_tables.md#replayable-evidence-index) to trace a verdict to its GitHub comment, captured receipt, rubric rule, and probe. The reviewed SHA links to the [case manifest](protocol/cases_manifest.json). Use that SHA with `git show` to inspect the exact change in a local checkout with the pilot refs.

### Replay locally

From the repository root, use Python 3.10+ and Git 2.29+ for the probe's `git init --initial-branch` and `--object-format=sha1` flags. Use a full-history clone with a local starter `main` ref and the pinned pilot commits and their parents. Fetch the starter repository's `pilot/*` branches if those revisions are missing. The tests and probes run without AWS or reviewer credentials. To check one case, run `python probes/verify_cases.py --case 07`.

```sh
python -m unittest discover -s tests -v
python probes/verify_cases.py
```

The [published tables](artifacts/report_tables.md) are ready to inspect in a fresh clone. To regenerate the graded tables, use a workspace with the original private blinding map or a resolved grades file. With the latter in a different location, pass `--grades` with its path.

```sh
python -m harness report --output artifacts/report_tables.md
```

### Run or resume live reviews

For a new run, use a separate working copy with a fresh ledger. Archive that copy’s published `artifacts/raw_reviews/` directory outside the working copy before starting. The harness reserves the same receipt paths for the new run and protects existing captures from overwrite.

Point [the provider configuration](protocol/providers.json) at your own private review repositories and install the reviewers there. Each provider entry defines the two condition repositories, bot identities, trigger, output surfaces, and completion signals. Authenticate Git for pushes and set `GITHUB_TOKEN` or authenticate with `gh auth login` for API access. To plan and start a single-case smoke run in your configured sandboxes, use the following commands.

```sh
python -m harness init-sandboxes --provider proofline --condition code_only --dry-run
python -m harness init-sandboxes --provider proofline --condition code_only
python -m harness plan
python -m harness run --provider proofline --condition code_only --case 01
```

The existing SQLite ledger records PRs and deadlines. Use `status` to inspect it and `resume` to continue attempts that already started. To retrieve a published review from an early receipt, use `python -m harness recapture --help` for the exact provider, case, condition, run, and PR arguments.

```sh
python -m harness status
python -m harness resume
```

### How the pieces fit

- The [case manifest](protocol/cases_manifest.json) pins revisions and run order. The harness pushes app-only changes to isolated provider and condition repositories and adds the snapshot to the PR body in `with_snapshot`.
- The harness polls the configured GitHub surfaces, saves capture receipts, and exports its ledger to [attempts.json](artifacts/runs/attempts.json). Recapture reads the same PR and writes a separate receipt.
- Blinded review items are scored against the [locked rubric](protocol/rubric.yaml) using the [probe receipts](artifacts/probes/verification_results.json). The report joins validated grades and review provenance into the evidence index.

## Starter Repository Overview

**Build a system for comparing AI pull request reviewers, then use it to run as many distinct reviewers as you can on the same changes.** We give you a Python application, eight review cases, and a way to deploy the application to AWS. You own the experiment: how to add a reviewer, what each reviewer sees, how to capture its first response, and how to decide whether a finding is right.

At Proofline, a useful review helps an engineer decide what to change before shipping. A reviewer might catch a real bug, warn about a problem the code already handles, or correctly say that it needs deployment information to tell. We want to see whether your benchmark can distinguish those outcomes. This challenge is especially suited to software engineering intern candidates. You can find our internship, founding engineering role, and application instructions on the [Proofline careers page](https://proofline.sh/careers/).

## What we look for

| What matters | What to show in your submission |
| --- | --- |
| **A benchmark another engineer can operate** | Show how to add the next provider, run the same cases, recover from an interrupted run, and trace a score back to the original review. Include the commands you actually used. |
| **Breadth of real reviews** | Start with two providers to prove the workflow, then add as many distinct reviewers as your free allowances permit. Show a provider-by-case table with completed reviews, quota stops, errors, and unattempted cases. An integration counts toward provider coverage once you have an actual review from it. |
| **A fair experiment** | Decide what earns credit before reading the output. Pin the code, settings, and deployment context. Explain how you kept answer keys, prior reviews, and other providers’ comments out of each run. Show how you checked one disputed or surprising finding. |
| **Working knowledge of the systems** | Trace one commit from a GitHub PR through CI, deployment to your AWS account, and a verified invocation. Link the evidence for each step. Explain which facts came from the live deployment and which came from a supplied case snapshot. |

## Run the experiment

1. **Make a private working copy.** Use **Use this template → Create a new repository → Private** and copy the default branch. Build the benchmark in that repository. Run the report service once, then inspect a proposed change and decide how you would establish its effect. [Application guide](docs/report-service.md) · [Eight review cases](cases/README.md)
2. **Set the protocol and isolate the inputs.** Choose the common batch, review window, and scoring rules before the first run. Keep each provider’s review repository separate from your harness, results, and graders’ notes. If a provider can search old PRs or learn across repositories, record what you could control. If you use some cases to tune the system, reserve fresh cases for evaluation and identify any you already used. [Experiment guide](docs/experiment.md)
3. **Run CI and deploy the sample.** The starter includes PR checks and a manually triggered GitHub Actions deployment. Deploy a known revision, verify the report it delivered, save the workflow link and receipt, then delete the stack. Use that experience to decide how your benchmark will pin, collect, and replay evidence. [AWS deployment](docs/aws.md) · [GitHub Actions setup](docs/github-aws.md)
4. **Expand coverage and report the denominators.** Five reviewers completing eight cases gives 40 provider–case observations on eight changes. Rerunning a pair measures variability. Report distinct providers, distinct cases, completed pairs, and repeats separately. Compare providers on their shared cases and show the whole table so readers can see what is missing.

## Aim for $0 out of pocket

Eligible new AWS customers get $100 in signup credits and can earn up to $100 more. Select the Free plan if eligible, check your balance and service availability, and tear down the deployment after collecting your receipt. Private GitHub repositories can use their plan’s included Actions allowance. Check the remaining allowance before scheduling a batch. [AWS Free Tier](https://aws.amazon.com/free/) · [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)

Many reviewers offer free reviews, credits, or trials. Greptile lists a free Starter credit allowance, CodeRabbit offers a trial, and Proofline offers hosted review credit. Look for other reviewers too. Verify that the offer covers full reviews on **private** PRs, check expiry and automatic billing, and stop at the free limit. A $0 run is achievable within eligible allowances. Record any limit you hit so the next person can plan their run. [Greptile plans](https://www.greptile.com/pricing) · [CodeRabbit plans](https://www.coderabbit.ai/pricing) · [Proofline plans](https://proofline.sh/pricing/)

## Submit your work

Open a PR in your private working repository with your benchmark code, rerun instructions, coverage table, and a short report. Pick one result and take us from the commit and original review comment to the behavior you verified and the score you assigned. Explain one limitation that could change your conclusion. Give the hiring team read access to the PR and its evidence, and share the link through the application route for your role. [Proofline careers](https://proofline.sh/careers/)
