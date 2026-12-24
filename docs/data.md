# ccpace data contract (store v1)

The store is the product's foundation: every forecast, ledger cell, and
notification derives from it. This file is the contract; code that
disagrees with it is wrong.

## Design rulings

- One shared store, two writers. ccpace adopts the record shape that
  thevibeworks/claude-code-statusline already writes (typed JSONL,
  epoch timestamps, top-level window sections). No second dialect:
  claudex's old `{ts,label,usage:{...}}` shape is read-compatible but
  never written.
- Raw usage sections are the payload; derived numbers (pace, forecast)
  live in caches, never in the log. A log you can replay beats a log
  you must trust.
- Unknown is not zero. Gaps in the record render as unknown, and the
  forecast refuses to speak below its minimum history.

## Layout

    $CCPACE_DATA_DIR/                 default: ~/.claude/statusline
      usage.jsonl, *.cache            the untagged account (see identity below)
      calendar-alerts.json            bounded derived calendar conditions/events
      calendar-alerts.lock            serializes calendar notification transitions
      refresh-<hash>.stamp            epoch of the last `--refresh` ask, per account uuid
      providers/codex/accounts/<id>/  Codex-only quota cache and history
        usage.cache                   last successful account-scoped observation
        usage.jsonl, usage.jsonl.1     quota-only samples; same 32 MiB rotation cap
        usage.lock                    serializes reads/fetch/publication per account
      providers/sub2api/accounts/<id>/  same quota format, isolated by server and account
      accounts/<account>/             tagged / named accounts
        usage.jsonl                   append-only samples (this spec)
        usage.jsonl.1                 single rotation backup
        usage.cache                   newest usage reading, with when and from where
        profile.cache                 who the account is, from the login on disk
        forecast.cache                derived weekday burn profile (rebuildable)

The default root deliberately equals statusline's home: same machine,
same account, one history. Override with CCPACE_DATA_DIR only to
isolate (tests, exotic setups).

The experimental calendar reads the same usage records and forecast model.
Its separate alert journal contains at most 200 transitions and eight days
of condition state, with stable condition IDs, observation timestamps, and
transition IDs. It is derived state, not an additional usage-log format.
The lock serializes read/update/write across calendar processes. Delivery
is recorded as attempted, not confirmed. Demo mode never opens this journal.

### Account identity

For Sub2API the opaque key is derived from the HTTPS origin and numeric
account ID. The cache stores quota windows, reset inventory, paid balance,
plan and observation time. It excludes account credentials, names, email,
IDs of redeemed credits and raw server responses. A managed JSON row adds
`sub2api` with the numeric ID, display label, status, scheduling flag and
shadow flag. The optional top-level `errors` array reports source failures
or an empty authorized roster without inventing an account.

`<account>` is the write key, and it is the same key statusline uses
for the same session:

- a named credentials file is its own account: `work.credentials.json`
  or `.credentials.work.json` -> `work` (the part that is not
  "credentials"; only `.credentials.json` is the default);
- the default file (`claude login`, or a runner's overlay) is whoever
  the runner says — statusline's rule, sanitized the same way:
  `STATUSLINE_ACCOUNT`, else `DEVA_AUTH_TAG` (`auth-file-<stem>` ->
  `<stem>`, `auth-default` = none), else the pre-0.18
  `DEVA_AUTH_DETAILS` stem, else untagged -> the store ROOT. It is
  displayed by that tag, or `default`.

Directories are where a sample was WRITTEN, not who it belongs to: the
same account lands at the root when an untagged statusline logged it, in
`accounts/<tag>/` when a tagged container did, in `accounts/<alias>/`
when an older ccpace did. Readers therefore read every store under the
root and partition by `user.uuid`; only without a known uuid (no profile
yet) does ccpace fall back to the account's own directories. Cross-account
mixing is the classic corruption here (statusline observed 9000%/day burn
rates) — never trust placement alone.

A row with no `user.uuid` (the field is younger than the log) is dropped
from every uuid-partitioned read, and the drop is counted (`corpus.
dropped_no_uuid`). Not guessed: some of those rows carry an email that
would identify them, and guessing identity on a store that already
proved it interleaves accounts is how burn rates get manufactured. Loss
is acceptable; silent loss is not.

## usage.jsonl records

One JSON object per line. `type` discriminates; readers skip unknown
types (forward compatibility). `timestamp` is unix epoch seconds (int).

### type: "usage" — a sample

    {
      "type": "usage",
      "timestamp": 1754870000,            // when the reading was taken
      "source": "ccpace/0.11.0",         // writer; statusline: "stdin", "claude-code"
      "session_id": null,                 // statusline sets; ccpace watch has none
      "user": {
        "email": "...", "name": "...", "uuid": "...",
        "display_name": "...",
        "subscriptions": {"claude_pro": false, "claude_max": true}
      },
      "organization": {
        "name": "...", "type": "claude_max",
        "billing_type": "stripe_subscription",
        "rate_limit_tier": "default_claude_max_20x"
      },
      "five_hour":  {...},                // raw API section, verbatim
      "seven_day":  {...},                // raw API section, verbatim
      "seven_day_opus": {...},            // legacy section when present
      "extra_usage": {...},               // raw API section, verbatim
      "limits": [...],                    // raw API array, verbatim
      "model": null,                      // statusline sets from session
      "predicted_end": null               // statusline's walk; ccpace omits
    }

ccpace additions are additive only (`source`); it never renames or
re-nests statusline fields. ccpace logs one thing: a full reading it adopted
from Claude Code. A reading served from the store is NOT logged again — the log
records observations, not echoes.

`five_hour: null` means the plan has no 5h cap. Such a sample still counts:
readers key it on its 7d period's 5h grid, slot
`floor((timestamp - period_start) / 18000)`, which is the window ending at
`period_start + (slot + 1) * 18000`, with `period_start =
seven_day.resets_at - 604800`. A `five_hour` object whose `resets_at` is
null is different: an idle window echoing old numbers, not a missing cap.

### type: "session_start" / "session_end" — statusline's markers

    {"type":"session_start","session_id":"...","timestamp":...,
     "five_hour_window_end":"...","seven_day_window_end":"..."}
    {"type":"session_end","session_id":"...","timestamp":...}

ccpace never writes these (no session), always tolerates them.

## Rotation

32 MiB cap (USAGE_LOG_MAX_BYTES), single `.1` backup, mkdir-based
lock (`usage.jsonl.rotate.lock`) — identical to statusline so either
writer can rotate without eating the other's history. Readers read
`.1` then current.

## Caches (derived, disposable)

- profile.cache: `account` and `organization`, built from `oauthAccount` in
  Claude Code's state file when it names the signed-in account. The
  tier chip does not depend on it: `rateLimitTier` / `subscriptionType`
  are read from the credentials file itself (the CLI keeps them there),
  so a plan change shows on the next frame with no request.
- forecast.cache: `{schema, computed_at, days_history, recent_24h,
  recent_48h, weekday_profile:{"0".."6"}, hour_profile:{"0".."23"}, ...}`
  — statusline's shape, and statusline computes a SUPERSET off the same
  log (`pct_per_window`, `scoped_*`, `cost`). Rebuild at most hourly.
  Unknown weekday = -1.

  `weekday_profile` is %/day; `hour_profile` is 24 dimensionless
  MULTIPLIERS on it by local hour, mean 1.0, so a whole day still burns
  its weekday total and only the shape inside the day changes. Floored at
  0.1 and rounded at BUILD time by whichever writer built it — both
  writers implement the same arithmetic, and a reader that re-rounded
  would be a third opinion. Omitted when nothing was learned; a reader
  takes flat (all 1.0) for absent, short, out-of-range or off-mean, and
  never goes silent over it. `REST_MULT_MAX = 0.25` marks a rest hour, and
  `REST_SLOT_AWAKE_MIN_SECS = 9000` marks a 5h ledger slot as a night when
  under half of it is waking. Full contract: docs/statusline-interop.md.

  This is the one derived cache more than one tool wants to write, so
  `schema` versions the MODEL (2 = envelope burn) and the rule cuts both
  ways. **Reading**: freshness is necessary and not sufficient — a cache
  whose schema is missing or lower is rebuilt on sight, however recently
  it was written. **Writing**: stamp the schema you actually implement,
  and MERGE into what is already there. ccpace rebuilt only the five
  fields it knew for months, which silently truncated statusline's
  exchange rate, per-model profile and price join on every run; those
  surfaces then said "still learning" until the next hourly scan. A
  writer owns the keys it computes and nothing else.

  When a fresh cache of our own schema is already there, read it rather
  than recompute: same numbers, one scan. See claude-code-statusline
  `docs/api/state-dir.md`, "The co-writer contract".

  `corpus` is the stamp that says WHICH samples the model was run over —
  `{uuid, files, samples, dropped_no_uuid, oldest}`. `schema` versions
  the model and cannot carry this: two writers that agree on envelope
  burn and read different stores both pass the gate, and the same
  account then gets `days_history: 28` from one binary and `301` from
  the other depending on which rendered last. The stamp is informative,
  not a gate; a reader that wants to know why two caches disagree reads
  it, and a rebuild overwrites it.

## Shared readings

usage.cache and profile.cache are shared, not private. The contract is
claude-code-statusline `docs/api/state-dir.md`, version 3:

- `fetched_at` is when the account was last heard from. `five_at` and `seven_at`
  date the two windows, `detail_at` everything else (per-model rows, extra
  usage): the last `/usage`. `account_uuid` says whose. ccpace never shows a file that names another
  account.
- For one account ccpace reads every directory of the store and takes the
  newest `fetched_at`, then adopts `cachedUsageUtilization` from Claude Code's
  state file if that is newer than `detail_at`. Each window keeps its later
  reading.
- Values of an unexpected type read as "not reported".
- Publishing is atomic (tmp + rename), so a reader never sees a torn file. The
  worst race costs one repeated adoption, never a corrupt cache.
- `t/test_passive.py` runs both tools on the same files and compares what they
  write, when `CCPACE_STATUSLINE` names a `statusline.sh`.

Lower-priority mode is deliberately not part of this store. Its offer,
active state, and separate allowance are session/request facts that are not
present in the usage reading. A consumer may distinguish a capped 5h window
from remaining `seven_day` headroom, but must not turn that relation into a
claim that `/low-priority` is available.

## Limit-reset grants

Section `cedar_ember` of the usage reading. In the one Claude Code reading
checked (2.1.357) it was null, so grants show only if a later version fills it.
Field contract: claude-code-statusline `docs/api/oauth-usage.md`.

Readers treat a null or absent section as "not reported", never as "no
grants". A grant is live while `resets_left > 0`, `starts_at <= now <
ends_at`, and it is not `paused`. `clears` names the sections it zeroes;
`seven_day_overage_included` is drawn as the model-scoped pool (inferred
from one capture, where it matched Fable's weekly percent). ccpace reads
grants and never redeems one.

## Request discipline

- Anthropic: none. ccpace holds no endpoint, no token use and no borrowed client
  identity; a test fails if one appears.
- `--refresh` runs `claude -p "/usage"`. The claim in `refresh-<hash>.stamp` is taken
  under an exclusive lock file before the ask, holds for 300 s for every process
  and container on the store, and is kept on failure.
- Codex and Sub2API: 900 s default, 60 s minimum. A source asks once per
  interval however often it is loaded, failures included, and its cached answer
  serves every process on the store for that long. `r`, or a window reset since
  the last ask, makes it due at once. `Retry-After` is honoured, on `r` too.

## Forecast inputs

The weekday model consumes only `type:"usage"` records, partitioned by
`user.uuid` and EWMA-weighted with a 14-day half-life (plan changes
rescale percentages; old scales must fade). Below 14 days of history
the forecast is silent — a model with no data is decoration, and 14 is
also statusline's floor, so the two surfaces agree about whether a
forecast exists at all.

Daily burn is **the rise of a monotone envelope**, never the sum of raw
positive deltas. Utilization inside a window only climbs, so a sample
below the running max is one of two things and they need opposite
answers:

| | what it is | what to do |
|---|---|---|
| stale | an idle session reporting the numbers it last saw | hold the envelope |
| reset | the counter really went back to zero | re-baseline, credit nothing |

`resets_at` cannot tell them apart on its own — an observed 7d reset
(100 -> 0) left it untouched — so the window key is a ONE-WAY hint: a
newer key is certainly a new window, an unchanged one proves nothing.
A stale window's samples are dropped; everything else falls to a
two-signal test, sustained (>= 2 samples below) AND deep (>= 15 points).
The failure mode is a bounded under-count, which costs a missed warning;
the over-count cost a false alarm on every frame.

This is not a refinement. Summing raw deltas credits every stale dip and
then credits the re-climb, counting the same burn twice — measured, it
read 146 points of burn against a real 50-point week, and put 149%/day
into a Thursday. The projection built on that said `+133% rest of week`
on a week with 56% of the pool left.

## The projection

One walk, read twice. `project_week` steps from now to the reset (or to
the access boundary, whichever binds) a day at a time against the
weekday profile, blending the last 24h over the first day so a hot
streak escalates before the weekday average catches up. It returns the
landing **capped at 100** and the moment the pool dries, if it does.

The cap is the point. Utilization cannot exceed the pool: a projection
of 177% is not a landing, it is a wall plus burn that never happens.
Above 100 the fact is the DATE, and that is what the block prints — a
`!` wall with the time and the gap before reset — while the budget line
lands on exactly 100. Two readings of one model, never two models.

It stays silent rather than guess: below the history floor, on a window
younger than 24 h (the profile describes the windows *before* this one),
on nothing spent yet, and on any profile claiming a weekday averages more
than the whole pool per day — no real one can, so that input came from a
broken accountant.

## The budget line

Three clauses, and the grammar keeps them apart because two of them are
different kinds of statement:

```
budget: ~9 windows left · 6.2%/window stays even · lands ~91% on your pattern
         runway              RATION                  PREDICTION
```

`N%/window stays even` is what to spend — that rate lands the pool
exactly on 100. `lands ~N%` is where your own behaviour takes you, tagged
`on your pattern` for the learned walk and `at this pace` for the linear
fallback, so the reader always knows which model spoke. The runway counts
windows AHEAD of the one you are in: the current window is where you are,
not what you have left, and it is already drawn as `▮`.
