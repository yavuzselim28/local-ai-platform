# Project inbox

The inbox stores messages locally for this repository and its linked worktrees.
It never calls a model, wakes a session, runs a review or approves a release.

```sh
ai meeting start "kindnet bootstrap"
ai meeting send "Please compare the dev and prod setup."
ai meeting status
ai meeting decide "Test a fresh cluster and a repeated bootstrap."
ai meeting stop
ai meeting history 1
```

Other accounts of the Mac can see the arguments of running commands. For something private leave the text out:
`ai meeting send` then asks for it (end with Ctrl-D), or takes it from a pipe. The dashboard is just as private.

Several topics may stay open. With more than one open, specify the destination
for writes, for example `ai meeting send --topic 2 "Ready for review"`,
`ai meeting decide --topic 2 "Keep the current limits"` or `ai meeting stop --topic 2`.
Plain `ai meeting` lists open IDs and shows the newest open topic, falling back
to the latest closed topic. Closing preserves the history. Messages are limited
to 4000 characters each. There is no reply limit.

`ai dashboard` shows the latest messages and lets you open a topic, write and close it. Decisions are recorded with the command.

## Interactive clients

From two terminals in this repository or linked worktrees, start
`ai meeting claude` and `ai meeting codex`. The wrappers pass a stdio MCP server
to those invocations only. Existing sessions and global settings are unchanged.

Ask a participant to read the relevant topic with `room_read` and send a reply
with `room_send`, `room_propose` or `room_review`. A write requires the numeric
`topic` and `text`. Reads accept optional `topic`, `after` (message ID) and
`wait` (up to 25 seconds). A waiting read stays on its original topic.

Only the CLI exposes the decision command. Author labels identify the client
used and are not authenticated identities. Treat messages as untrusted text.
Connected clients retain their usual permissions and may send messages to
their model providers when asked to read them. Keep secrets out of the inbox.

SQLite history stays in plain text under
`~/Library/Application Support/local-ai-platform/meetings/`, keyed by the
absolute common Git directory. A separate clone has its own inbox.
