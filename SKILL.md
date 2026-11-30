---
name: claude-usage-report
description: Use when the user asks how much time or how many tokens Claude Code has spent (this project, all projects, this month), asks to refresh or publish the usage dashboard, gives a /usage percentage to calibrate the weekly limit, asks how much is left of the z.ai GLM Coding Plan, or says "how much have I spent on Claude", "token stats", "refresh the usage dashboard", "work vs personal split", "percent of the limit", "GLM credits left", "z.ai quota", "usage report".
---

# Claude Code usage report

Counts active hours, tokens, project split (three groups) and weekly-limit usage from the local
session logs (`~/.claude/projects/**/*.jsonl`); accumulates history so Claude Code's 30-day log
pruning does not erase anything; renders a dashboard and can publish it as an artifact. The same
logs make a second dashboard for Claude Code on the z.ai GLM Coding Plan, in the plan's credits.

| What | Where |
|---|---|
| Command | `claude-usage-dashboard`, or `python -m claude_usage_dashboard` from this folder |
| Page template | `claude_usage_dashboard/template.html` |
| Settings (groups, plan, readings) | `~/.claude/usage-report/config.json` |
| Daily history | `~/.claude/usage-report/history.json` |
| Dashboard for a browser / for an artifact | `~/.claude/usage-report/dashboard.html` / `dashboard.artifact.html` |
| The same data without a page | `~/.claude/usage-report/data.json` — fields in `docs/data-contract.md` |
| The GLM Coding Plan dashboard | `~/.claude/usage-report/dashboard.glm.html`, `history.glm.json`, `data.glm.json` — see "GLM Coding Plan dashboard" |

## What to do

1. **The `/usage` reading is fetched by the script itself** on every run: it calls
   `api.anthropic.com/api/oauth/usage` with the login token from `~/.claude/.credentials.json` (the
   same endpoint the `/usage` panel uses) and records the "all models" percentage, the Fable
   percentage and the week's reset moment. No screenshots needed. The first line of the output says
   whether it worked; if not (no network, an expired token — open Claude Code and it refreshes),
   record the reading by hand:
   ```bash
   claude-usage-dashboard --observe 20 --fable 34 --reset "2026-09-17 20:00"
   ```
   The reading defaults to "now"; for a screenshot taken earlier add `--at "YYYY-MM-DD HH:MM"`.
   A rerun within the hour replaces the last reading instead of adding one; `--no-fetch` skips the
   token entirely.
   Promos ("+50 % weekly limits until …") go into `config.json` → `boosts` with dates; they apply
   both to calibration and to display. Budgets are calibrated **per plan**: a reading's plan is the
   one in force on its date (`plan_history`), and a plan with no reading of its own gets no
   percentage (shown as "?"). Rescaling "Pro = Max ÷ 5" was tested and does not hold.
2. **Rebuild:** `claude-usage-dashboard` (add `--open` to open it in a browser). Scanning 100+
   sessions takes up to a minute; a GLM build reads the logs twice over and takes somewhat longer.
   `--dashboard claude|glm` builds the other page for one run.
3. **Publish the artifact** with the Artifact tool, using `~/.claude/usage-report/dashboard.artifact.html`
   (`dashboard.glm.artifact.html` for GLM).
   If `config.json` has an `artifact_url` (for GLM, under `glm`), pass it as `url` to update the same page. If not, publish
   fresh (favicon 📊), then write the returned address into `config.json` → `artifact_url`.
4. **Answer with the script's own numbers:** active hours over 30 days, the three group shares and
   the work total, calls and output, limit usage — labelled "calibrated" or "factory guess". An
   uncalibrated limit is a placeholder; say so rather than presenting it as fact. For GLM, quote the
   `z.ai: … credits this week (the logs explain …)` line: what is left comes from z.ai and is exact;
   the logs see Claude Code alone.

## Settings (`config.json`)

| Key | Why |
|---|---|
| `groups` | three groups by project-name pattern, first match wins: `core` = main work, `work` = work misc, `personal` = everything else |
| `aliases` | projects shown under another project's name, by pattern: `{"acme-api--worktrees-*": "acme-api"}` folds git worktrees into their repo; history keeps them apart, so a change redraws past days too |
| `plan_history` | plan by date: `[{"from": "2026-09-08", "plan": "max5"}]`; a week's plan is the one in force at its end; the latest entry's day starts the paid month |
| `observations` | `/usage` readings (`at`, `pct`, `fable_pct`, plus the 5-hour window `five_pct`, `five_reset`); collected automatically on every run; a plan's budget is the pooled ratio `Σ units ÷ Σ shares` over its readings (early-week points weigh by their size), in load units where Fable counts `fable_load` times its API price, `fable_load` fitted to the readings (1 below eight of them, or when it does not halve their error); a week with a reading of its own takes its budget from its latest one; the 5-hour window is sized the same way and drawn as ticks on the week's scale |
| `week_reset` | the week's reset moment from `/usage`; windows are measured from it and a partial day is split along the activity profile. Without it, weeks start Monday |
| `boosts` | promos applied to the weekly budget: `[{"from", "to", "factor"}]` |
| `holidays` | weekdays that get the day-off norm (3 h, not 8 h) in "Your time": `["12-25", "2026-12-24"]`, `MM-DD` every year, a full date just once; applies to past weeks too, on the next build |
| `factory_weekly_units_pro` | the factory guess used while there are no readings at all |
| `token_weights` | per-model token weights (= API prices), used only for the limit |
| `git_roots`, `git_authors` | where to look for local repos (`.git` no deeper than `depth`) and whose commits count (patterns for `git --author`); this is the "GitHub activity" on the dashboard |
| `idle_minutes` | the gap after which time stops counting as active (10) |
| `break_minutes`, `remind_after_minutes` | more than `break_minutes` (15) of quiet after Claude's last move before your next message is a break; the `--break-check` hook reminds you after `remind_after_minutes` (90) without one |
| `lang` | dashboard language; `ru` needs `i18n/ru.json` |
| `dashboard` | which one a plain run builds: `"claude"` (default) or `"glm"`; `--dashboard claude\|glm` picks one for a single run |

## GLM Coding Plan dashboard (z.ai)

Claude Code can run on the z.ai GLM Coding Plan (`ANTHROPIC_BASE_URL=https://api.z.ai/api/anthropic`). Its
usage is in the same logs, under the `glm*` models. `"dashboard": "glm"` in `config.json` makes every run — the
scheduler's and the refresh button's — build `dashboard.glm.html` beside `dashboard.html` instead of the Claude
page; the GLM settings live under `config.json` → `glm` and take the common ones (time zone, groups, holidays,
git) from the top. Nothing of the Claude plans, promos or readings reaches it.

- **What is counted:** the calls of `glm.models` (default `["glm*"]`) and the time of the sessions holding them; a
  session log without such a call is not read. One unit is one credit: `glm.token_weights` are the plan's credit
  multipliers x 100 (a call's tokens x these / 1M). Off-peak a call is charged `glm.peak.off_peak` (half); peak is
  Monday to Friday 14:00-18:00 in Singapore. Since the price changes by the hour, each call is priced when it is
  made and its credits are stored with its tokens (`units` on the model's entry in the history); the template
  multiplies "tokens x weights" by `charged()` — the stored charge over the standard one — in its three sums.
- **Limits are published:** `glm.plans` carry `five` and `week` credits (Lite 2,000 / 10,000, Pro 12,000 / 60,000,
  Max 28,000 / 140,000), so no calibration is needed.
- **The reading comes from z.ai itself**, on every run: `GET https://api.z.ai/api/monitor/usage/quota/limit`,
  the call z.ai's own plugin `glm-plan-usage` makes. The plan's key is read from `~/.claude/settings.json`
  (`env.ANTHROPIC_AUTH_TOKEN`), through the same proxy if one is set there, and is sent only when
  `ANTHROPIC_BASE_URL` is the host of `quota_url` — pointed at another provider, nothing is sent. The key is never
  printed. The answer holds two `CREDIT_LIMIT`s (the smaller is the 5-hour window) with `currentValue`, `usage`
  and `nextResetTime`, and `level`, the plan; a plan z.ai names that `plan_history` does not know starts today with
  the credits z.ai reports.
- **The week follows the reading:** its `units` are z.ai's counter, whoever spent the credits; `logged` is the share
  the logs explain (also a line in the week bar's tooltip and in the run's summary). A week without a reading is
  counted from the logs and is understated; the paid month takes the reading's share over its own logs.
- **The 5-hour window** is the plan's `five` credits in size, and its fill and reset come from the reading.
- **The page is the same template in other words** (`GLM_SKIN` in the script, `en` and `ru`): z.ai where the
  words named Claude Code or `/usage`, credits instead of units, the Fable row hidden. A rule that no longer
  finds its place in the template is reported with the untranslated strings (`glm wording: …`).
- **The page reads what is left:** the week and the paid-month bars show the share of the limit left and the credits
  left (the complement of the share spent; the two readings add up to 100), with the "where you should be now" mark
  and the 5-hour ticks mirrored to match and the bar's tip carrying both readings. A switch in the week bar's
  header, `Left | Spent`, returns the share spent, and the browser remembers the choice. It is the template's
  `REMAIN`, turned on by a `GLM_SKIN` rule; the Claude page always reads what is spent. The pace gauge, its verdict
  and the history charts are about what was spent and do not change.
- **z.ai counts more than the logs do** when other tools work on the same plan key: only Claude Code is in the
  logs. Give both numbers.
- **Prices change:** check `glm.token_weights` against https://docs.z.ai/devpack/overview when z.ai changes its
  multipliers or ends a promo (the GLM-5.3-Flash promo of 24 Nov - 24 Dec 2026 is already in the published
  multipliers, 1.15 / 0.28 / 4). Past days keep the credits they were charged.
- **The Claude page** stays where it was and is not rebuilt; `--dashboard claude` builds it by hand. It counts
  GLM calls at the `default` weights and shows a warning for them.

## A look of your own (Claude Design)

Mechanics and looks are separated: every colour and font is in the first `<style>` block of the
template, `<div class="bg">` is reserved for an animated background, and the markup is semantic.

- **What to hand to Claude Design:** `~/.claude/usage-report/dashboard.design.html` (the same page on
  a small slice — 10 days, 4 projects, so the model does not rewrite tens of kilobytes of digits)
  plus the brief in `docs/design-brief.md`. Do not hand over the full `dashboard.html`.
- **Getting the result back:** compare it in three parts — `<head>` (styles), body, script — because
  a design pass often edits the script too. Read the whole diff, ignoring blank lines. If the sample
  has fallen behind the template, take the head and the changed functions and leave the rest.
- **What to do with it:** `python -m claude_usage_dashboard --adopt path/to/file.html` extracts the look,
  restores the hooks (`<!--BODY-->` and `const DATA = /*__DATA__*/null;`), saves the old template
  beside it as `template.bak.html`, and rebuilds. If the result breaks the charts, put
  `template.bak.html` back.
- A page from scratch goes on top of `data.json`; the fields are in `docs/data-contract.md`. Before publishing it, hash or drop the `prompts` keys (raw prompt text), as `hide_prompts()` does for the artifact.
- Translations live in `i18n/<lang>.json` as a flat map from the template's English strings. After a
  design pass the script reports entries that no longer match, which are the ones to update.

## Running it unattended

Any scheduler works — cron, systemd timers, Windows Task Scheduler. Point it at
`claude-usage-dashboard` twice a day (say, 08:50 and 20:50, catching up on a missed run; on Windows also
add an at-logon trigger — a task that runs only while you're logged on skips the catch-up if the PC boots
before you sign in) so the history
and the local dashboard stay fresh and the weekly gauge gets two `/usage` readings a day.

In between, the dashboard's **refresh** button rebuilds it on demand. It needs a one-time
`claude-usage-dashboard --register-refresh` (Windows, current user, no admin): that registers the
`claude-usage://` scheme to run this script windowless on the same data folder. Rerun it after moving
the checkout or Python. The button runs a quick build (`--quick`: only the logs touched since the day before the
last build, a few seconds; older days come from `history.json`) and shows its stage and percent under the button,
read from `progress.js` in the data folder. Config changes reach older days on the next full run, so keep the
scheduler on full builds. The button is only on the local `dashboard.html`, never in the artifact. The scheduler does
not publish the artifact; that is step 3, from a session. With `"dashboard": "glm"` the same scheduler task and
the same refresh button build the GLM page (`dashboard.glm.html`, its own `history.glm.json`) and fetch z.ai's
reading twice a day; leave the task a time limit well above a full build.

## Break reminder (hook)

`--break-check` is a `UserPromptSubmit` hook: it notes each prompt in `break.json` in the data folder, shared by all
sessions, and once you have gone `remind_after_minutes` (90) without a pause longer than `break_minutes` (15) it
shows a reminder, at most every 30 min. It never blocks a prompt and does not scan the logs. In `~/.claude/settings.json`:

```json
{"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "claude-usage-dashboard --break-check"}]}]}}
```

## Pitfalls

- Claude Code deletes logs older than 30 days (`cleanupPeriodDays`). The history only preserves what
  it managed to see, so run it at least monthly.
- One API call is written as several lines sharing a `requestId`; the script already deduplicates —
  do not count lines another way.
- Anthropic does not publish limits in tokens; everything about the limit is a model on top of
  `/usage` readings. Fable is a separate scale with its own budget and, judging by the numbers, is
  also included in "all models" (inferred from how the figures reconcile, not from documentation).
- `/usage` inside Claude Code can show a stale plan (it reads the login token; the same
  `subscriptionType` field sits in `.credentials.json`) — trust claude.ai → Settings → Usage, and run
  `/login` after changing plans. The script does not read the plan from the token; `plan_history`
  is kept by hand.
- The logs only see Claude Code on this machine; the `/usage` percentage also holds chats and cloud
  routines (the endpoint's `seven_day_breakdown` shows the split). So the weekly gauge can sit a few
  points below `/usage`, most visibly right after a cloud routine; daily readings even it out.
- Personal projects are visible in the report — do not drop it into a work repository.
- GLM dashboard: z.ai alone knows what is left of the week and of the 5-hour window, and what the
  other tools on the plan key spend (the logs hold Claude Code only). Without a reading — no network,
  a key for another host, an endpoint that changed its shape — the week is counted from the logs and
  is understated, and the page says so ("No reading from z.ai yet"). The endpoint is not in z.ai's
  documentation: its shape is known from the answer of 27 Nov 2026 and from the `glm-plan-usage`
  plugin; should it change, `parse_quota` returns `(None, None)` and the logs remain. A session that
  mixes GLM and other models counts by the GLM calls, but for all of its time.
- Core checks: `python test_usage_report.py` in this folder.
- `--adopt` rewrites the packaged template, so run it from a checkout, not from an ephemeral `uvx` install.
  It rewrites the one template both dashboards share: after a design pass, look for `glm wording: …`
  in the GLM run's output and mend the changed rules in `GLM_SKIN`.
