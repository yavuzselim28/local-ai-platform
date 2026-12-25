# How a change gets into a release

One builds, others review, a person decides. No step is skipped because a change looks small. Small changes only make the steps short.

1. **Question the need.** Before a new building block: is there finished software for it, and is its upkeep cheaper than ours?
   For a large change also a few sentences on the design first: which parts it touches, what can go wrong, what the way back is.
2. **Failing test first** for a bug: it has to fail for the reason that was reported. New behavior gets its tests with the change.
3. **Build** on a branch in a worktree. Commit only what works: `bash scripts/quality-check.sh`; after changes to backups or the
   restore also `python3 ops/cluster_test.py`, after changes to the gateway `python3 scripts/test_gateway.py --live TestLive`.
4. **Review** once the work is finished: `ai quality --release` (Codex and Claude, independent of each other, on the committed state).
   A second round covers the fixes of critical and real high findings. A fixed critical finding is always reviewed again.
5. **Risk list.** Only critical findings block. Everything else is kept in `ai quality --risks` and is fixed later or accepted
   by a person (`ai quality --decide`), never by an agent.
6. **Release** after a person has agreed: push to main, tag, then `ai ops patch` in the cluster that follows releases. It makes a
   backup first and goes back by itself if something does not come up again.

Local models write summaries and drafts. They do not review and do not decide.
