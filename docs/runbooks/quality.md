# Local quality gate

Dev and Prod use separate checkouts under the same macOS account. The release channel requires the approval
for the exact target commit before backup, ArgoCD changes, component updates or checkout. Reviews do not publish
tags or deploy software. Local hooks and files are a workflow guard for a trusted personal Mac. Anyone with
write access to the account can modify them. Direct ArgoCD operations and other machines are outside this gate.

## Setup

Use Python 3.13, Git, Helm, Ruff, Codex CLI and Claude Code. The local reviewer expects the project's gateway
on loopback port 8083. Install the hooks with `git config core.hooksPath scripts/git-hooks` in the Dev checkout.
Keep the review role in `.codex/agents/quality-reviewer.toml` under version control.

Use the ChatGPT sign-in in Codex and a personal Claude Code subscription. Check with
`codex login status` and `claude auth status`. For login use `codex login` or `claude auth login`.
The adapters remove API environment variables, check login type and stop on unconfirmed credentials.
Disable paid extra usage, automatic credit purchases and overages in each provider account if you want a
strict spending cap. The CLI cannot enforce account billing settings. Subscription reviews consume quota.

## Daily development

- Scheduled GitOps updates wait for unpublished local main commits to be pushed manually.
- The pre-commit hook checks staged whitespace, Python with Ruff, and Bash syntax.
- The pre-push hook checks a temporary checkout of the outgoing branch tip using `scripts/quality-check.sh`.
  The script and the reviewer role come from that commit, not from the working tree.
  No model is asked, so an outage cannot delay emergency GitOps reversions. Failed offline tests block a push.
- `ai quality` and `ai quality --local` review HEAD against its first parent. Choose `--claude` or `--codex` for a
  subscription review. The local review works in parts of about 10,000 characters and reports the status of each; parts that are
  done are kept, so running it again continues with the open ones. An incomplete review is never shown as passed. These commands do not inspect uncommitted changes.
- `ai quality --full` reviews committed source with Codex. Combine with `--local` or `--claude` to change provider.
  `ops/install-quality.sh` schedules this on Sundays at 14:00 local time. Remove with `ops/install-quality.sh --remove`.
  Check the job with `launchctl print "gui/$(id -u)/local-ai-platform.quality-weekly"`.
- Every review shows who is at work. `ai quality --watch` follows the reviews of all checkouts, with an estimated percentage based
  on how long each step took last time. A release review that does not run in a terminal opens it in a Terminal window by itself, unless one is open,
  and a notification tells when it is done. Neither uses a model.
- `ai quality --status` shows the HEAD approval and the most recent report, which may be for another commit.
  Reports and approvals are local JSON under `~/Library/Application Support/local-ai-platform/quality/`.
  Review exit codes are 0 for pass, 1 for blocking findings or incomplete analysis, and 2 for an execution error.

## Release

1. Commit all intended changes, including new files. Run `ai quality --release` on the intended HEAD.
   A manual rerun invalidates the previous approval first. No staged or unstaged edits to tracked files are allowed.
2. The review covers the changes since the nearest approved first-parent ancestor within 500 commits, or since `BASELINE`
   in `ops/agents/quality.py` (v1.5.0) if nothing newer is approved. Without either it covers the whole tracked source.
   Defects in code that has not changed since then do not block a release. The weekly `--full` review reports them. Codex is required. Claude is also required for critical paths in
   `ops/agents/quality.py`, including deployments, credentials, ops agents, CI, hooks and version pins.
   Reviewers run one after the other. A blocking result does not stop the second one, so all findings are known at once.
   Before that, the release agent of the commit is tried out: it has to refuse a release without approval.
   `POLICY` in `ops/agents/quality.py` is part of every approval. After raising it, update the Prod checkout as well, its agent
   compares the number.
3. Only critical findings block: data loss, exposed credentials or private data, access without permission, a way around this gate,
   or production down without a way back. The prompt in `ops/agents/quality_models.py` defines it for the reviewers.
   Fix critical findings, commit and repeat. Missing tools, failed tests, timeouts, malformed JSON and
   incomplete reviews block release. If a reviewer is not available (e.g. usage limit), the run ends right away and names the
   reason; local Qwen does not step in. Run the same command again later: parts without a blocking finding are kept. High, medium and low findings are advisory; high ones are listed at the end
   of the run and stay in the report, plan their fix.
   A critical finding that was checked in the code and is a tolerable risk can be accepted: `ai quality --accept` shows each one
   and asks for a reason. It needs a terminal and a complete review by all required reviewers, and it counts only for exactly this
   commit and these findings. A new review of the same commit discards it. Reasons are kept in the approval record.
4. Push a new immutable `vX.Y.Z` tag pointing at the reviewed commit. The hook reuses an existing approval or
   checks the actual tag target. The Prod agent independently verifies the remote tag and approval before deployment.
   Old tags without the gate cannot be approved by this workflow. Installing the gate does not redeploy an existing tag.

## Known risks

Findings of Codex and Claude also go into one list for all checkouts of this Mac (`risks.json` next to the reports). It never blocks.

- `ai quality --risks` shows what is open and what was accepted, when, at which commit and why.
- `ai quality --decide` goes through the open ones: accept with a reason, mark as fixed, or leave for later. It needs a terminal.
  `ai quality --fixed 3 5` marks entries as fixed at HEAD. What `ai quality --accept` accepted is entered as well.
- An acceptance has to be looked at again after 30 days, or as soon as one of the files it names has changed.
  A more severe finding about the same defect, or one found again after it was fixed, opens the entry again.
- The daily run only reminds: number of open risks and of those to look at again.
- The same defect found twice is one entry if file, function and enough words of the reason match. In doubt there are two entries, so
  that a new defect cannot vanish behind an old decision.

## Data handling

Codex and Claude receive tracked text or diffs through their CLIs in temporary working directories.
The reviewer skips known secret paths, encrypted files, local environment files, Terraform state and binary content.
It cannot detect every credential accidentally embedded in ordinary source. Keep private data out of Git.
Large inputs are reviewed in several parts, cut between files and hunks. The static reviewers do not execute tests themselves.
No account token or review report belongs in Git or a GitHub Actions secret.
