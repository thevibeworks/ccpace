---
name: ccpace
description: Check Claude and Codex subscription usage, quota pace, and account budgets. Use when the user asks how much quota is left, whether they are burning too fast, or when limits reset.
---

# ccpace

Run the monitor and interpret its output for the user.

```
"${CLAUDE_PLUGIN_ROOT}/bin/ccpace" --once   # the bars: one block per account
"${CLAUDE_PLUGIN_ROOT}/bin/ccpace" --json   # structured account snapshots
"${CLAUDE_PLUGIN_ROOT}/bin/ccpace" --raw    # legacy Claude-only payload
```

`--once` prints the same blocks bare `ccpace` prints. `--json` has
`schema: 1` and an `accounts` array with limits, freshness, reset
inventory, and balance. Keep provider/account identities separate.
For managed Codex accounts use `--provider sub2api --json`. Report
banked reset counts, known expiries and paid credits separately. A missing
reset leaves capacity unknown. Only the interactive Sub2API confirmation
can spend a reset.

Reading the `--once` blocks:

- Each Claude block: header rule with tier + alias + subscription period
  end; one row per rate-limit window (5h, 7d, per-model). A plan without
  a 5h cap has no 5h row; `no session` means an idle 5h window.
- Each Codex block: header rule `[codex <plan>] <account>`, then the same
  rows for each reported window (an extra limit's rows are tagged name
  plus span, `gpt5h`, `gpt7d`), and the source error (for example an
  expired sign-in) on its own line. No ledger or budget for Codex.
- `(idle <age>)` on a Claude rule: no Claude Code session has heard from the
  API since, so the rows are that old; say so when you quote them. `~<age>` at
  the end of a per-model row is that row's own age. `(stale <age> · !...)` on a
  Codex rule: its last request failed. A window whose reset has passed reads
  `no session`.
- If the answer turns on an old per-model limit, or ccpace says `no usage
  recorded yet`, run it once with `--refresh`: Claude Code takes a fresh reading
  itself, with no model call. It refuses a second ask within 5 minutes; do not
  loop on it, and never call Anthropic's usage endpoint yourself.
- Bars: `█` both usage and time passed, `▓` usage ahead of time (hot),
  `▒` time ahead of usage (headroom), `░` untouched.
- The ledger strip under the 7d row: one cell per 5h slot of the period;
  `▂`..`█` what a slot burned, `▁` the baseline (ran, cost nothing),
  `░` unknown, `▮` = now, `▯` = a slot ahead (dim: one the user likely
  sleeps through), `┤` = access ends there. A dry projection never
  overwrites a cell — the `7d dry` advice row states the wall. It is a
  grid on the period start,
  so read it for SHAPE — the budget line's count comes from the clocks
  and is the number to quote.
- `!` lines are walls: a pace or learned-forecast projection of when the
  pool runs out, with the date and the gap before reset.
- The budget line is the week in one breath: windows left, the RATION
  (`N%/window stays even` — spend that and you land exactly on 100), and
  the PREDICTION (`lands ~N%`, tagged `on your pattern` when it comes
  from the learned weekday profile and `at this pace` when it is linear).
  Two different futures; do not blur them when you report.
- `~N awake` between the two is the runway with the hours this account
  rests taken out, and it is the RATION's denominator when present. Quote
  both counts. No ration at all means nothing ahead is awake.
- A row directly above the budget (`fable: ~15% of its 37% left reachable
  at this mix`) means the account's 7d cap will end the week before that
  model's own pool empties. The number is what the CURRENT mix reaches;
  the rest of the pool expires unless that model runs heavier.

Answer with the numbers, not the raw dump: utilization, time to reset,
windows left, where it lands and by which model, and whether a wall
fired. From an agent tool call, pass `--once` explicitly. Never run
`--watch`, `--calendar`, or `--accounts` there; they need a real
interactive terminal. For users who want live bars, provide
`uvx ccpace --watch`; for the calendar, `uvx ccpace --calendar`
(`--calendar --demo` previews it without account access). Spectrum, Quiet,
and Paper are selected with `--theme`.

Calendar custom-notifier events carry observation and forecast provenance,
condition IDs, and transition IDs. They report provider limits; they are
not instructions to pause, switch models, or spend remaining credits.
