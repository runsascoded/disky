# Admin channel: open issues only; the month thread: OP + weekly replies

Ryan, 2026-11-29, over #cw-admin screenshots ("I'm struggling to make sense of the channel feed, and the monthly thread is also a mess … cw seems to be stable/green atm but admin channel and thread don't convey that"), then "Yes all sg go".

## Why

Through 2026-11-29 every failing run reached `#<deploy>-admin` twice: its steps' alerts (top-level, posted mid-run by `scan_runs.post_alert`), later edited into `↪ … in the month thread` pointers, and its own failure reply in the month thread, sent to the channel (`reply_broadcast`). Slack can't take a broadcast back out of the channel: `chat.update` with `reply_broadcast: false` answers `ok` and leaves it there (tested in the cw bot's DM, 2026-11-29), and the docs document no other way. So resolved failures lingered in the channel, and the thread interleaved weekly rollups with per-failure replies.

## Contract

**The channel holds only what is broken now** (`converge_monthly`'s issues pass, `open_issues`):
- One top-level message per open issue, keyed by phase (`issue_keys`: the phase a run failed in, and each phase with issues that no `recovery` or `passing` run has cleared).
- Opened by the first run with it. That run's own mid-run alert becomes the issue's message when it has one (its text edited), so the channel gets no second post; else nominal posts one.
- Edited as later runs repeat it: since when, how many runs, the latest run and its detail lines, a link to its week's reply.
- Deleted once it resolves: a later clean run, or a later run that succeeded without it. A run that failed outright leaves the issues it didn't reach open. One with replies of its own (a discussion) is struck through instead.
- The run's other mid-run alerts are deleted once their lines are in its week's reply (one with replies: a pointer to the issue).
- No broadcasts anywhere.

**The month thread is its OP plus one reply per ISO week:**
- The OP: the site's render, with the open issues listed above it while any are (`op_issues`), linking their channel messages.
- Each week's reply: a line per run of alike runs (`week_text`, `line_key`: a UTC day's runs in a row with the same outcome, trigger and reason; each run's time linked, with its duration), their detail lines (their folded alerts: each step's message and task-logs link) under it, each once (`same_line`: links and numbers aside; a later run's marked with its time). A clean line after an unclean run ends `cleared`; a clean line's detail lines are notes (ℹ️, `NOTE`), not warnings (Ryan, 2026-11-30: cw's week of 11/23 read 13 ⚠️ lines for 4 issues). A run that counted clean can carry some: a step's warning that recorded no phase issue (cw's 2026-11-26T1203, the static index's `runs lag`), whose alert then leaves the channel like any other.
- No per-failure replies.

**Migration** (`cleanup`, below; each month the state still lists `failures`): each failure reply's detail lines are read back into the week's reply (`reply_lines`), then the reply is deleted (and with it its channel copy). Once per channel, the old `↪` pointers without replies are deleted (`Slack.folded_pointers`, `folded_swept`).

## Toggle

The monthly mode only (`Config.monthly`); the status threads (`converge`) are unchanged. The new contract (issue messages, no failure replies, no broadcasts) reaches every monthly deployment on its next report. The migration's deletes are irreversible, so they're opt-in per deployment: `cleanup: true` in its nominal config (cw's `job/scan-runs.json`, Ryan's go for cw, 2026-11-29). Without it the old failure replies and `↪` pointers stay, each old reply still linked from its run's line.
