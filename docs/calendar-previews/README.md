# Usage calendar

Accounts compares Claude and Codex without combining their allowances.
The live table shows every account's current limits at the top of every
view. Selecting a row only changes the calendar or history detail below.
The scoped-cap example shows why short and weekly percentages alone are
insufficient: Fable is capped while those two meters still have headroom.
The screenshots below use synthetic data only.

![Account overview](accounts-120.png)

Use `./bin/ccpace --accounts --demo fleet` to compare scheduled resets with
banked expiries across eight synthetic accounts. Press `s` to change the sort
order or `b` for the selected account's expiry dates.

![Managed Codex accounts](fleet-120.png)

![Managed Codex accounts at 80 columns](fleet-80.png)

The week grid combines interval totals with small hourly strips. Selecting
an interval shows the day's pattern and the underlying observations.

Unavailable values remain blank. The inspector explains missing history,
unavailable forecasts, and future quota periods when selected. Observed
zero remains `0.0`; `+` marks a partial observed amount.

![Calendar, 120 columns](calendar-120.png)

The ruler is local clock time. A 5h window can be inactive while weekly
history remains available. Codex reset inventory and paid credits are
shown separately when the provider supplies them.

![Codex account](codex-120.png)

Spectrum is the default dark palette. Quiet softens the accents; Paper
uses a light background. Select a palette with the theme picker or `Ctrl+t`.

![Quiet palette](calendar-quiet.png)

![Paper palette](calendar-paper.png)

## Compact layouts

Accounts keeps conditions, resets, and observation age on the same page.
At 80 columns they fit in separate columns; narrow terminals wrap them
within each account's row.

![Accounts, 80 columns, light](accounts-80.png)

![Accounts, 50 columns](accounts-50.png)

At 80 columns the inspector moves below the calendar. Narrower terminals
use a daily agenda with the same selection and data.

![Calendar, 80 columns, light](calendar-80.png)

![Daily agenda, 50 columns](calendar-50.png)

## Run this checkout

```sh
make demo
./bin/ccpace --calendar
```

Demo mode has no account access or notification delivery. `d` cycles cap,
stale, cold-history, reset, paid-credit, rebase, and missing-short-window
scenarios. `Ctrl+t` cycles Spectrum, Quiet, and Paper; `q` quits.

Regenerate these synthetic captures with JetBrains Mono installed:

```sh
uv run --script t/capture_calendar.py --output docs/calendar-previews
```
