# ccpace

Claude and Codex usage in your terminal: one bar per quota window, a ledger
of the week, and forecasts from your own usage. An interactive calendar
adds history and alerts.

[![PyPI](https://img.shields.io/pypi/v/ccpace)](https://pypi.org/project/ccpace/)
[![Tests](https://github.com/thevibeworks/ccpace/actions/workflows/check.yml/badge.svg)](https://github.com/thevibeworks/ccpace/actions/workflows/check.yml)
[![MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[Website](https://thevibeworks.github.io/ccpace/) · [Install](#start) ·
[Calendar](#calendar) · [Data contract](docs/data.md) · [Changelog](CHANGELOG.md) ·
[For agents](llms.txt)

![ccpace usage calendar in Spectrum](https://raw.githubusercontent.com/thevibeworks/ccpace/main/docs/calendar-previews/calendar-120.png)

Synthetic demo: the 5h allowance is 88% used while the weekly forecast
leaves about 39% unused. The calendar keeps both conditions visible.
Run the same scenario with `uvx ccpace --calendar --demo`.

## Start

Requires [uv](https://docs.astral.sh/uv/), macOS or Linux, and a terminal.
Python 3.11 or later is resolved by uv.

```sh
uvx ccpace --demo             # synthetic accounts as bars; no login needed
uvx ccpace                    # your accounts as bars, then exit
uvx ccpace --watch            # the same bars, live; r refreshes, q quits
uvx ccpace --calendar         # interactive calendar (--accounts: overview)
uvx ccpace --json             # provider-aware JSON for scripts
uvx ccpace --refresh          # have Claude Code take a fresh reading first
```

**ccpace makes no request to Anthropic and uses no Claude token.** It shows what
Claude Code already has on this machine. For live 5h and 7d numbers, install
[claude-code-statusline](https://github.com/thevibeworks/claude-code-statusline),
which records what Claude Code hears with every response. Without it, ccpace
shows the last `/usage` you ran. See [Where Claude's numbers come
from](#where-claudes-numbers-come-from).

```text
── [20x] work ────────────────────────────────────────────────────────────────
5h     88% ████▓▓▓▓░░  2h 40m   @10:00              1.9x
7d     38% ███▒▒▒▒▒░░  18h 40m  @Wed 9 02:00        0.4x
fable  57% █████▒▒▒░░  18h 40m  @Wed 9 02:00        0.6x
$$      0% ░░░░░░░░░░  12.40/100.00 USD extra
           ▂▂▁▂▂ ▂▂▁▂▂ ▂▂▂▁ ▁▂▁▂▂ ▂▂▁▂▂ ▂▂▁▂▂▮▯▯▯▯
 !  5h pace 1.9x - cap ~07:39, 2h 20m before reset
           budget: ~4 windows left · 15.5%/window stays even · lands ~61% on your pattern

── [codex pro] work ──────────────────────────────────────────────────────────
5h     31% ███▒░░░░░░  2h 40m   @10:00              0.7x
7d     64% ██████▒▒░░  18h 40m  @Wed 9 02:00        0.7x
```

That is part of `ccpace --demo` (synthetic accounts, pinned clock) with
times in US Pacific; yours print in your local zone or `CCPACE_TZ`. Bare
`ccpace` prints one block per account and exits, the same text as `--once`
and as piped output. `--watch` redraws it on each check; an 80x24 terminal
holds about two accounts, so for more use a taller one or `--accounts`. A bar
merges usage with elapsed time: `█` both passed, `▓` usage ahead of time,
`▒` time ahead of usage, `░` untouched; then remaining time, reset clock,
and pace. The row under 7d is the week, one cell per 5h slot; the lines
below it are walls and the budget. [DESIGN.md](DESIGN.md) has the grammar.
Codex accounts get the same rows. A plan without a 5h cap has no 5h row.

`--calendar` opens the interactive calendar and `--accounts` opens it on
the accounts overview. `--raw` retains the legacy Claude JSON response;
`--json` returns schema 1 with an `accounts` array. Upgrade an existing
uv installation with `uv tool upgrade ccpace`, or run `uvx --refresh ccpace`.

Default discovery uses only Claude's active `.credentials.json` under
`CLAUDE_CONFIG_DIR` (default `~/.claude`) and Codex's active `auth.json`
under `CODEX_HOME` (default `~/.codex`). Named/private account files are
never scanned automatically. On macOS, where the login is in the Keychain,
Claude Code's own state file says which account is signed in; ccpace does not
open the Keychain.

Missing, unreadable, malformed, or API-key-only default Codex auth is
ignored. Local validation requires an OAuth access token and account ID;
provider authentication failures for an otherwise configured account remain
visible with a sign-in error.

`-f PATH` selects either Claude or Codex files, detecting the provider from
the JSON contents. Repeat `-f`, pass several paths after it, or use globs
to select accounts across both providers. `--codex-file` remains available
as an explicitly typed Codex option.
**Either option disables all automatic discovery**, including the other
provider. Both `.credentials.work.json` and `work.credentials.json` name a
Claude account. Explicitly selected invalid files
report errors instead of falling back to unrelated accounts.
Use `--provider claude` or `--provider codex` to filter collection.

```sh
ccpace --provider codex --codex-file ~/.codex/auth.work.json
ccpace --provider claude
ccpace -f ~/.claude/.credentials.work.json
ccpace -f ~/.claude/work.credentials.json -f ~/.codex/auth.team.json
```

Local Codex collection uses account-scoped, read-only usage requests. It does not
switch the active Codex account, rewrite auth files, redeem resets, or buy
credits. Expired tokens require signing in through the CLI or account
manager that owns the auth file. Banked-reset counts and expiries are
shown separately from paid credit balances when available.

### Managed Codex accounts on Sub2API

```sh
./bin/ccpace --accounts --demo fleet       # eight synthetic accounts
./bin/ccpace --accounts --provider sub2api # managed accounts only
./bin/ccpace --accounts --sub2api          # include local accounts
./bin/ccpace --provider sub2api --json     # one record per account
```

Configure `SUB2API_BASE_URL` with the HTTPS origin and `SUB2API_ADMSC` with a
scoped key in the ignored `.env` beside `ccpace.py`. Use `SUB2API_LABEL` for
the display name. Installed packages can use `CCPACE_ENV_FILE` to point at a
private file. Exported variables take precedence. Keep the file owner-only
with `chmod 600 .env`. ccpace reads only the names above: an
administrator key kept in the same file is never sent.

For monitoring, grant `accounts.read` and `openai.quota.read` for platform
`openai`, type `oauth`, and the intended groups. **An empty account type
list matches no accounts.** Add `openai.quota.reset` only for operators who
can spend a banked reset. Server access is opt-in. Both `--once` and
`--watch` support the same provider flags.

Press **s** in Accounts to cycle through source order, the next scheduled
reset, and the earliest expiring banked reset. **b** shows the selected
account's inventory and local expiry times. For an eligible Sub2API account,
type its numeric ID and press Enter to spend one reset. Escape cancels.
The action is irreversible. ccpace checks the account and quota again,
submits once and refreshes. If the result is uncertain, verify the inventory
before trying again. Local accounts and demos have no spend action.

![Synthetic managed Codex accounts](docs/calendar-previews/fleet-120.png)

## Accounts

All accounts' current usage appears together at the top. Every reported
limit has its percentage and reset visible, including scoped allowances
that have not reached a warning threshold. Rows also show observation age,
weekly outlook, paid credits, and banked resets when available. You do not
need to select an account to see its usage.

`ccpace --accounts` opens this overview with details closed;
`ccpace --calendar` opens the calendar below the same live table, and `0`
returns to the overview. The live table stays above Calendar, History, and
Alerts. Selecting a row changes only the detail below; the other accounts'
usage remains in place. Summary counts describe accounts with caps,
pressure, stale data, or pending reset confirmation; percentages are never
added across accounts. Selection does not change any agent's login.

Press `/` to filter by provider, account, managed ID, or plan. Enter finishes filtering.
Enter on a row opens its calendar. Escape clears the filter or returns from
the calendar to Overview. Narrow terminals stack all of an account's limits
within its row. The live table scrolls independently when space is limited.
Unknown usage is `—`; `idle` means no active window.

![Claude and Codex accounts](https://raw.githubusercontent.com/thevibeworks/ccpace/main/docs/calendar-previews/accounts-120.png)

Stable provider/account identity keeps same-named accounts separate.
Verified duplicate sources for the same account share a row. Failed
refreshes retain only that account's prior observations and timestamp.
Completed accounts update immediately while other requests are still in
flight. Refresh preserves the selected account and scroll position.

## Calendar

- **Current limits stay visible.** 5h, aggregate 7d, and scoped weekly
  allowances are separate counters with their own reset times.
- **Inactive is explicit.** A reported window without an active reset is
  shown as `No active window` or `Unavailable`. Calendar clock ticks stay
  independent of it; a missing reset never implies unlimited usage.
- **Browse the week.** Interval totals and hourly patterns show where usage
  accumulated. Enter opens hourly detail; History lists quota periods.
- **Forecast from your history.** The same model as claude-code-statusline
  learns weekday and hourly burn. A short history uses a labeled linear
  fallback; the learned forecast requires at least 14 days of history.
- **Warnings without execution control.** Alerts record condition changes,
  and existing notification channels can carry them elsewhere. ccpace never
  pauses, launches, switches models, or steers an agent.

Unavailable cells stay blank. Selecting one explains whether observations
are missing, a forecast is unavailable, or the next quota period has yet
to begin. Observed zero is `0.0`; `+` means a partial observed amount;
`~` marks a forecast; `|` marks a quota reset. Long gaps are not assigned
to individual hours, and forecasts end at the current pool or access boundary.

Spectrum uses mint for usage, cyan for forecasts, and rose for model
identity. Amber and red remain pressure signals. Quiet and Paper are also
available; `NO_COLOR` is honored.

```sh
ccpace --calendar --theme spectrum
ccpace --calendar --theme quiet
ccpace --calendar --theme paper
```

The theme picker and `Ctrl+t` change palettes during a run.
`CCPACE_THEME` sets the default. Light terminal backgrounds are detected
through `COLORFGBG` when it is available.

| Action | Key |
| --- | --- |
| Select an interval | Arrow keys |
| Accounts | `0` |
| Filter accounts / clear filter | `/` / Escape |
| Cycle reset sort order in Accounts | `s` |
| Inspect banked resets | `b` |
| Hourly detail / back | Enter / Escape |
| Previous / next week | `[` / `]` |
| Today | `t` |
| Calendar / History / Alerts | `1` / `2` / `3` |
| Previous / next view | `Ctrl+PageUp` / `Ctrl+PageDown` |
| Next account / meter | `a` / `m` |
| Acknowledge selected alert | `x` |
| Refresh / quit | `r` / `q` |

Single click selects; double-click opens hourly detail. Date headings select
a whole day. Vertical scrolling stays within the pane under the pointer;
horizontal wheel events or Shift+wheel pan weeks with momentum coalescing.
Gesture availability depends on the terminal. Compact terminals keep the calendar
and move details below it; narrow terminals use a daily agenda.

Demo scenarios include `mixed`, `weekly`, `scoped`, `stale`, `cold`, `reset`,
`credits`, `rebase`, `weekly-only`, and `fleet`. `d` cycles scenarios. `r` advances
the synthetic clock five minutes. Demo mode reads no credentials, makes
no provider requests, writes no usage or alert state, and sends no notifications.

## Notifications

```sh
ccpace --calendar --ntfy https://ntfy.sh/your-topic
ccpace --calendar --bark https://api.day.app/YOUR_KEY
ccpace --calendar --notifier ./notify-usage.sh
```

These options also work with `--watch`, which notifies for Claude accounts;
Codex alerts come from the calendar. Bare `--bark` uses `BARK_KEY` and
`BARK_SERVER`. Environment equivalents: `CCPACE_NTFY`, `CCPACE_BARK`,
`CCPACE_NOTIFIER`, `CCPACE_INTERVAL`, `CCPACE_THRESHOLD`, and `CCPACE_TZ`.

`--watch` also sends a `grant` event when a Claude limit reset nears its
end unused: once inside 48 hours, again inside 12. Its `data` carries
`grant_id`, `grant_label`, `stage` (`warn`/`urgent`), `resets_left` and
`clears`. Spend Claude resets on claude.ai/settings/usage.

Custom notifiers receive JSON on stdin with `id`, `event`, `account`, and
`data`. Calendar events add stable condition and transition IDs, provider,
meter, observation time, and forecast provenance. Forecast notices require
two distinct observations; cap notices are immediate. A reset clock passing
does not establish recovery: a fresh observation must confirm it.

Calendar alert state is bounded to 200 events in `calendar-alerts.json`.
Acknowledgement marks a reviewed event without clearing its condition.
Delivery marked `attempted` does not prove receipt by an agent or device.
Weekly underuse thresholds are experimental: 20 points to enter, 15 to clear.

## Data and limits

### Where Claude's numbers come from

| Numbers | Source | Fresh when |
| --- | --- | --- |
| 5h and 7d | the store claude-code-statusline keeps from what Claude Code hands it | any session on the account gets a response |
| Per-model weekly limits, extra usage | the reading Claude Code keeps in `.claude.json` | someone runs `/usage` |
| Account, plan, subscription date | the login Claude Code keeps on disk | you sign in |

The store is `~/.claude/statusline`, shared with
[claude-code-statusline](https://github.com/thevibeworks/claude-code-statusline).
History is partitioned by account UUID, and the newest reading for an account is
used whichever session or container left it. A file that names another account
is never shown as yours.

A reading older than 30 minutes says so: `(idle 2h 5m)` on the account, or
`~2d 7h` on a per-model row. Send a message in Claude Code to move 5h and 7d; run
`/usage` there to move the rest. `ccpace --refresh` does that for you. It runs
Claude Code's own `/usage` (`claude -p "/usage"`: no model call, no tokens), so
Claude Code makes the request with its own login and limits. It works for the
account signed in here, needs Claude Code 2.1.273 or newer, and asks at most once
per 5 minutes per account, across every ccpace that shares the store. Nothing
runs it on a timer.

What this gives up: usage from claude.ai or another machine shows only once
Claude Code hears about it here.

Up to v0.10 ccpace called Anthropic's usage endpoints with Claude Code's token,
and refreshed that token itself. That could sign you out of Claude Code: the
refresh token changes on every use, so a second program that spends it can leave
Claude Code with a dead one. Anthropic also
[does not permit](https://code.claude.com/docs/en/legal-and-compliance)
third-party tools to route requests through plan credentials. **Upgrade every
machine that still runs an older ccpace.**

Codex observations use `providers/codex/accounts/<opaque-id>/` beneath the
same data root, with separate usage caches and history. The key includes
workspace and user identity when supplied, otherwise the configured source
identity. Tokens, email addresses, and raw auth payloads are not written
to these files. Codex forecasts train only on that account's quota samples;
transcript cost is not converted to subscription usage.

`CCPACE_DATA_DIR` relocates the store; `--no-log` writes no usage data at all.
Claude's files are read again every minute. Codex and Sub2API are asked every
15 minutes by default (`--interval`, 60-second minimum), shared between ccpace
processes, and five seconds after a window resets. Redrawing never makes a
request. `r` asks them now. Errors and `Retry-After` keep the last observation
with its age; passing a reset never fabricates a fresh allowance.

Subscription percentages are not interchangeable credit balances. A model
can consume both its scoped allowance and the shared limits. A 5h cap does
not imply a depleted week, and a scoped cap does not imply every model is
blocked. Paid continuation and session-specific modes require their own
evidence. ccpace does not promise capacity or a particular continuation path.

Provider endpoints can change. Forecasts are estimates. Monitoring uses
read-only requests to Codex and Sub2API, and none to Anthropic. The interactive Sub2API reset is a separate, confirmed write.
Local usage data stays local. Enabled
notifications send messages to the destinations you configure.

## Claude Code plugin

```text
/plugin marketplace add thevibeworks/ccpace
/plugin install ccpace@ccpace
```

The `/ccpace` skill reads `--once` (the bars) or `--json` in a conversation.
`--watch`, `--calendar`, and `--accounts` run in a separate terminal. Use the
full package or checkout for the account/provider experience.

## Verify and contribute

```sh
git clone https://github.com/thevibeworks/ccpace
cd ccpace
make check
make demo
make build
```

Tests cover quota accounting, forecast boundaries, account isolation,
notification transitions, and calendar navigation at 50, 80, 120, and 160
columns. Test data is synthetic and isolated from the real usage store.
These checks validate behavior, not forecast accuracy on every workload.

The terminal UI uses [Textual](https://textual.textualize.io/). Collection
uses [HTTPX](https://www.python-httpx.org/). The shared store and forecast
contract are developed alongside claude-code-statusline.

[CodexBar](https://github.com/steipete/CodexBar) provided a useful reference
for Codex OAuth sources, window normalization, account isolation, and
read-only reset inventory. Its MIT source was studied; this provider
adapter is implemented in Python for ccpace.

[Contributing](CONTRIBUTING.md) · [Calendar design](docs/calendar-tui.md) ·
[Theme previews](docs/calendar-previews/README.md) · [Data contract](docs/data.md)

MIT. Unofficial; not affiliated with Anthropic.
