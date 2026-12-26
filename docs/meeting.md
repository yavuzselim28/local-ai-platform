# Project inbox

The inbox stores messages locally for this repository and its linked worktrees.
Only a message written on the dashboard asks Claude and Codex for an answer. Nothing here changes files,
runs a review or approves a release.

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

`ai dashboard` shows the latest messages and lets you open a topic, write and close it. A closed topic leaves the page; `ai meeting history 2` still shows it. Decisions are recorded with the command.

## Answers on the dashboard

Next to the input field you choose who answers: both, one of them or nobody. They answer in the background, usually within a
minute, and see the conversation so far.

- One message gives at most one answer of each. An answer never causes another one. `ai meeting send` asks nobody.
- Whoever answers reads the topic (of a long one the newest 40000 characters) up to the message it was asked about, including what you wrote for somebody else or
  for nobody. The page asks before somebody gets a topic for the first time. Open a new topic for what one of them should not see.
- They use your subscriptions of Claude and ChatGPT, never an API key. The conversation goes to both providers, with the project
  files they look up.
- They read a temporary copy of the last commit. Uncommitted work, your home folder and the running services stay out of reach, and
  they cannot change anything. For work on the project use a normal session.
- An answer may take five minutes. The end of the dashboard ends the answers that are still being written, closing a topic on the page those to it.

## Interactive clients

Not needed for answers on the dashboard. This is for a running session that is to read along or write itself.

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

Whether the installed versions of Claude and Codex keep to these limits shows `python3 scripts/test_meeting_answers.py --live`
(one short question to each of them).
