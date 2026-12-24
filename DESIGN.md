# DESIGN — ccpace's language

The opt-in calendar adds a week grid and hourly inspection to this compact
grammar. Its interaction and evidence rules are in [Usage calendar](docs/calendar-tui.md).
Spectrum uses mint usage, cyan forecasts, and rose model identity; Quiet
and Paper keep the same meanings. Warm colors remain pressure signals.

Same family as [claude-code-statusline/DESIGN.md](https://github.com/thevibeworks/claude-code-statusline/blob/main/DESIGN.md):
same glyphs, same math, same log. ccpace is the full-screen view of what
the statusline shows in one line.

## The block

```
── [20x] feast · period ends ~Sep 10 ─────────────────────────────
5h     13% █▒▒▒▒▒▒▒░░  4h 11m   @04:00         +3%  0.6x
7d     42% ████▒▒▒▒░░  10h 29m  @Wed 19 09:00       0.7x
fable  70% ███████▒▒░  10h 29m  @Wed 19 09:00       0.7x
           ▅▂▃ ▄▅▁▄▅ ▄▄▂▃▂ ▅▁▃▂▂ ▁▁▁▄▅ ▁▁▁▅ ▆▆▁▃▮▯▯
           budget: ~2 windows left · 29%/window stays even · lands ~58% on your pattern
```

Three bands, one question each: **rows** how much of this window is
left; **ledger** where the week went; **advice** what to do about it.
Every account is one block; the rule is the splitter and carries
identity (tier, alias, provenance).

## Rows

One grammar per row: `name  pct  bar  remaining  @reset  Δ  pace`.
The bar merges usage with elapsed time — `█` both passed, `▓` usage ahead
(hot), `▒` time ahead (headroom), `░` untouched. Pace = used ÷ elapsed
(`>1x` = capping early). Reset is wall clock (`@04:00`, `@Wed 19 09:00`),
never a countdown that rots.

## Ledger

```
▂▃▄▅▆▇█    burned; height = 7d points that 5h slot cost (▂ ≤2 … █ >20)
▁          baseline: ran, negligible — the shortest bar of the same block,
           so the zero line and the bars share one font and one width
░          unknown — no sample; never drawn as idle
▮          now
▯          ahead — the hollow of ▮
▯ dim      ahead, but you sleep through most of it
┤          access ends here (trial / period end)
```

34 cells, oldest left, a gap at each local midnight *in history only*.
Tint = the 7d row's color; nothing else in the row is colored.

A GRID anchored to the period start, not a row of your real 5h windows —
those follow the 5h reset, in phase only by coincidence, and 34 cells span
170h against a 168h period. That grid is what makes a day's windows land
under one day. Read the row for shape; the budget line owns the count,
which comes from clocks. They sit within one cell of each other — and so
do the dim cells and `~N awake`, for exactly the same reason.

The night is the row's one refinement carried by tint alone, and the one
place that is honest: a dim ▯ is still a window ahead, so the tint says
only how likely that capacity is to be reachable and a reader who cannot
see it loses nothing they could have acted on. It makes the future a SHAPE
instead of a count. A slot is a night when under half of it (9000 s) falls
in hours you are awake for — the slot's whole wall span, not the hour it
opens in, because 20:00–01:00 and 05:00–10:00 straddle the same night and
only one of them is a window you can spend. Gated on the same evidence the
walk needs; unlearned, the row is byte-for-byte what it was. ▮ and the
record are untouched — and no cell ahead is ever a verdict. The ledger
used to overwrite dry-projected cells as red `×`; drawn out, a run of
them read as *deleted windows* (measured live, 2026-09-01, on
statusline's unfolded row — its v0.39.0 and this release retire the cell
together). The wall's owner is the `7d dry ~...` advice row directly
under this ledger, which states the exact time with its own gates. A
guess may not delete a window.

## Advice

```
 !  7d dry ~Wed 14:20, 19h before reset; then hard stop until reset
    fable: ~15% of its 37% left reachable at this mix · heavier fable extracts more
    budget: ~9 windows left · ~6 awake · 9.3%/window stays even · lands ~91% on your pattern
             runway            REST       RATION                   PREDICTION
```

`!` is a wall: a date, and the gap before the reset. The budget line is
the week in one breath, and its two futures are different kinds of
statement — the RATION is what to spend (that rate lands exactly on 100),
the PREDICTION is where your own behaviour takes you. Tagged `on your
pattern` when the learned weekday walk spoke, `at this pace` when it was
linear, so the reader always knows which model answered.

A limit reset changes what a wall is. claude.ai hands out grants with end
dates. One that is alive at the 7d wall turns `then hard stop until reset`
into `a limit reset clears it (1 left, until Tue 15 20:59)`. One that ends
before the wall is named, because it is gone by then. A spent week with a
spendable grant adds `a limit reset clears it now`. The cheapest grant that
clears a wall is the one named: a model-only reset before a full one,
because the full one is also worth the account's wall later. A 5h cap is
never offered a reset, since it lifts within hours. A grant inside 48 h of
its end is a `!` row of its own, `limit reset expires ~Tue 15 20:59 unused,
11h 1m before 7d reset · clears 7d 24%, fable 13%`. What it would hand back
is lost at a known time, so that row is a wall too. Every other grant sits on one dim
line, `resets: 7d ×1 until Tue 15 20:59 · fable ×3 until Mar 9`. ccpace
reads grants and never spends one.

`~6 awake` is the runway with the nights taken out. Claude Code can work
around the clock; you cannot, and a ration that divides the pool across
windows you sleep through asks you to hit a number lower than the one you
can actually spend. The clause appears only when the hour shape is learned
and the two counts differ, and it names the RATION's denominator by sitting
beside it — nine windows, six of them yours, 9.3% each. Nothing awake ahead
is not a rate: the line states the count and stops.

The scoped row is the other pool, and it is an opportunity rather than a
wall. The 7d cap ends the week for every model, so a model-scoped cap
draining slower than the account's simply never empties. Both counters
start at the same reset, which makes their ratio this week's MIX RATE with
no history behind it: at 81/63 the week bought 0.78 fable points per 7d
point, so the 19 points left on the account reach 15 of fable's 37. Stated
as the reachable half, never the wasted one — 22 expiring points is not
something anyone can act on, and running fable heavier is. It sits above
the budget because it qualifies the same headroom the budget then rations,
and it appears only when the reading is honest: one wall (both resets
within two minutes), the account deep enough for the question to exist,
the model actually touched this week, neither pool capped, and at least ten
points on the table.

One model per block. A landing is capped at 100 — above that the fact is
the DATE, and the `!` row is where it goes. Two lines describing one week
with two numbers is not more information; it is an argument the reader has
to settle.

A 5h cap is not a weekly cap. Its quota row says `cap`, never the occasional
endpoint value `101%`; the reset is the useful fact once the counter binds.
The wall row keeps the weekly pool beside it: `5h capped · 47% of 7d left · back
@Tue 2 04:00`. Claude Code may offer `/low-priority` there, but that gated
offer and its allowance are absent from the usage reading; this surface
states the two counters it can prove and does not impersonate session state.

## Notifications

The watch surface and its side channels share one vocabulary. Every event
payload names `window`, `utilization`, `reset_at`, and the display-safe
`reset_time`; producers do not invent aliases that formatters have to guess.
The envelope adds a stable, readable `id` (`full:work:5h:<reset>`), so a
custom notifier can dedupe or trace one condition across process restarts.
Threshold and delta IDs add the utilization that caused the event; two real
climbs inside one window remain two events.

## Provenance on the rule

`(idle 2h 5m)`: no Claude Code session has heard from the API since these
numbers. `~2d 7h` in the pace column: this per-model limit was last read then,
and no advice is built on it past an hour. `(stale 12m · !)` on a Codex block:
its last request failed. Never a blank block: the last reading beats an empty
frame. A window whose reset has passed reads `no session`, not its last number.

## Requests

None to Anthropic, and no use of a Claude token. The best request is the one we
never make.

- Claude is local files: the shared store, and the reading Claude Code keeps in
  `.claude.json`. Read again every 60 s.
- `--refresh` is the last resort. Claude Code runs its own `/usage`, as itself.
  A person asks for it; no timer does. One ask per account per 5 minutes across
  every process on the store, and a failure keeps the claim.
- Codex and Sub2API: once per interval however often a view redraws, failures
  included. `r` or a window reset makes them due. Processes share the answer.

## Words

Lowercase, terse: `lands`, `stays even`, `windows left`, `awake`.
Numbers first. One line per thought; `·` between clauses.
