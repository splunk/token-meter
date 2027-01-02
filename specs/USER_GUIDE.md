# Token Meter User Guide

This guide covers installation, daily use, updates, evidence semantics, and
troubleshooting. For a product overview, start with the
[README](../README.md). For the canonical security boundary, see
[SECURITY.md](SECURITY.md).

## Requirements

- Python 3.8 or newer.
- At least one supported runtime if you want trace data.
- macOS companion: Swift toolchain, normally from Xcode Command Line Tools.
- Linux companion: GTK 3, PyGObject, and Ayatana AppIndicator. GNOME
  generally needs an AppIndicator/KStatusNotifierItem extension.
- Linux server: `systemd --user`.
- Windows extension (beta): Windows PowerShell and WinGet from Microsoft App
  Installer. The bootstrap installs missing Git and native Windows Python 3.8
  or newer.
- `curl` for macOS and Linux lifecycle helpers.

The browser dashboard uses only the Python standard library. A machine with no
supported evidence still starts normally and shows an empty state.

## Install and Run

### macOS or Linux

On macOS, installation prefers an already-installed Python version that supports
reliable parallel history indexing. If none is available, indexing runs
sequentially. Token Meter does not download Python on macOS.

```bash
git clone https://github.com/splunk/token-meter.git
./token-meter/scripts/install
```

The installer selects the current operating system, stages a stable per-user
runtime outside the clone, starts the local server and native companion, waits
for readiness, and configures automatic startup.

To install only the local server and browser dashboard, without the macOS
menu-bar or Linux tray companion, run:

```bash
./token-meter/scripts/install --backend-only
```

Backend-only mode does not require the Swift toolchain or Linux
GTK/AppIndicator packages. It removes a previously installed native companion,
keeps the server configured for automatic startup, and remains backend-only
after automatic updates.

### Windows

> **Beta:** The Windows extension is still in beta.

```powershell
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command '$p=Join-Path $env:TEMP "token-meter-bootstrap.ps1"; try { Invoke-WebRequest -UseBasicParsing "https://raw.githubusercontent.com/splunk/token-meter/main/scripts/bootstrap-windows.ps1" -OutFile $p; & $p } finally { Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue }'
```

The bootstrap reuses compatible Git and Python installations. If either is
missing, it installs exact packages through WinGet and verifies the executable
before continuing. WinGet is part of Microsoft's App Installer. Token Meter
requests no administrator access.

The managed source and runtime are stored under `%LOCALAPPDATA%\Token Meter`.
The installer starts the hidden server and WinForms tray and creates only the
current user's login startup entry. The process-scoped bypass does not change
the machine or user execution policy, and the downloaded bootstrap file is
removed when the command finishes.

For a local rerun from an existing checkout, use
`.\scripts\install-windows.cmd`. Pass `-NoOpenDashboard` to the downloaded
script invocation when an unattended bootstrap should not open the dashboard.

To install only the local server and browser dashboard without the Windows notification-area companion,
pass `-BackendOnly` to the downloaded bootstrap
invocation (`& $p -BackendOnly`) or run:

```powershell
.\scripts\install-windows.cmd -BackendOnly
```

Backend-only mode removes a running Token Meter tray process, keeps the server
configured for automatic startup, and remains backend-only after automatic
updates.

### Run without installing

For development or troubleshooting:

```bash
cd token-meter
./scripts/start-token-meter
```

To run only the web server:

```bash
python3 meter.py
```

Run `scripts/open-dashboard` (or choose **Dashboard** in the macOS menu bar, **Open dashboard** in the Windows or Linux tray)
to open [http://127.0.0.1:8722](http://127.0.0.1:8722) signed in. Then start a normal
agent run and select it from **Sessions**. Only the account that runs Token Meter can
see its data; a browser without that sign-in gets a locked page.

## Daily Workflows

### Welcome and Learn

The first time the dashboard opens, a full-page welcome tour explains how AI
usage turns into cost in 12 short slides, in four chapters. Each slide is named
after the Token Meter page it teaches, so the tour and the dashboard use the
same words:

1. **The basics:** Tokens (you pay for every token, counted on your computer)
   and Model pricing (not every token costs the same).
2. **While you work:** Current sessions (context in use; long chats cost more),
   the Menu bar companion, and Compare (change one thing, run again).
3. **Review and find waste:** Spend, Models, Efficiency, Tools, and Subagents.
4. **Do better:** Agent connection (ask your AI agent about spending) and Get
   started (four habits, starting with a monthly budget).

If you open a page from the full-screen tour, a **Back to the tour** button
(and browser Back) returns you to the same slide.

Each slide shows a real piece of the dashboard filled with simple example
numbers, marked **Example**, so they are never mistaken for yours. Numbered
markers on the picture match a short numbered list beside it. Each slide
explains one idea, and most link to the page where you can see your own
numbers.

A chapter rail on the left shows where you are; click any slide to jump to it.
Use **→** and **←** to page, **Skip chapter** to move to the next chapter, and
**Open …** buttons to go to the page a slide describes. Close the tour with the
✕ button, **Esc**, or **Skip tour**; it does not open by itself again. If you
used the earlier getting-started checklist, it does not open automatically.

**Learn** shows the same slides as an inline deck and remembers the slide you
were on. **Play as full screen** opens the tour at that slide. Reopen the tour
any time with the ⌘K command **Open welcome tour**; if you left it partway, it
offers **Resume where you left off** or **Start over**.

### Sessions

**Current sessions** shows recently active runs. **All sessions** searches
history by project, application, or activity window. Tick the box at the start
of up to four rows and choose **Compare** to see them side by side in
**Sessions → Compare**: setup differences, cost, tokens, cache, time, context,
tools, cumulative cost or tokens by execution, where the cost went, and short
insights. To judge repeated runs of one prompt, select one run and add the
other sessions with the same title from the list below the comparison; with
three or more same-prompt runs, Compare reports the run-to-run spread. Compare
measures effort, not answer quality, and unavailable evidence shows `--`
rather than zero. **Sessions → Subagents**
investigates child-agent runs and issues; the top-level **Subagents** page compares
roles. Selecting a session opens a
durable local URL such as `/sessions/<id>#summary`.

Within a session, **Run** shows usage, timing, tool activity, and the session
budget cap in one view. When local Claude or Codex evidence establishes a
parent-child relationship, **Agent activity** adds the main session and its
descendants with model, activity state, tokens, estimated cost, group share,
and work time. Work time is the cumulative duration of completed
prompt-to-response turns. It includes reasoning and tool use, excludes idle
gaps between prompts and time after completion, and stays unavailable when the
provider trace cannot establish it. A navigable Codex child opens its own
session detail. Claude child work stays a structural component of the grouped
Claude session, so it does not become duplicate top-level spend.

Relative cost color highlights expensive children in their session; exact
figures remain visible. Explicit investigation signals can include active cost concentration,
a comparable-peer cost outlier, provider-reported retry or failed-attempt
pressure, spend above the browser-local session cap, or covered estimated cost
that increased by at least $0.25 while a child remained active. Cost-derived
signals are withheld unless the group has complete cost coverage. Token Meter
does not stop, pause, or change an agent.

Completion state is separate. A stale trace with no terminal provider event is
shown as **Incomplete**; a terminal trace is **Complete**. Completion and cost
or retry evidence are separate: a complete agent can still be a cost outlier.
When Codex reports a safe role such as
`token_meter_reviewer`, that role is the primary name and the provider nickname
is secondary. If no role exists, the nickname or a neutral ordinal is used.

The hierarchy displays at most 100 agents and reports any hidden count, while
its totals continue to cover the full resolved group. Ambiguous, unresolved,
or cyclic relationships are excluded and relationship coverage becomes
partial. Missing token or cost evidence remains partial or unavailable rather
than becoming zero.

**Subagents** counts child work only and groups it by application,
runtime-scoped model, depth, kind, or provider-reported role. Its bounded
inventory can be filtered by role or nickname, project, application, model,
status, attention reason, and activity window. A compact evidence strip keeps
incomplete agents, cost or retry signals, matching child cost, and cost
coverage visible without treating a zero-valued signal as a finding. Select an
**Incomplete** or a signal tag to apply that filter;
select the active tag again to remove it. Spawned
and internal Codex children remain separate in model, depth, role, and kind
cohorts. A role is never inferred from a prompt, filename, or conversation. If
the inventory reaches its bound, visible rows remain filterable but exact
filtered totals are withheld.

The dedicated Subagents page contains **Roles** only. It compares provider-reported roles within their
application and child kind. Three summary metrics separate total named-role
covered spend, cost per covered run, and run volume, so reduced spend is not
mistaken for fewer executions. Each role then gets its own trend chart with a
shared Spend, Cost/run, or Runs mode. Spend and cost-per-run changes compare the
selected period with the one before it: Today with yesterday up to the same
time, Yesterday with the day before, 7, 30, or 90 days with the previous period
of the same length, Month with the same number of days at the start of last
month, and Last month with the month before. **All history** shows available
history without a comparison baseline. Each compact role row keeps run count, cost coverage,
average and p95 estimated cost, incomplete and review counts, and a **View
runs** action. It opens **Sessions → Subagents**, filtered to that exact role,
application, and child kind,
with a model distribution by app and model for matching child runs. Browser Back
returns to the same Roles state; Forward restores the run list. In Sessions →
Subagents, **Sessions** keeps every matching child under its parent and shows
the spawned-run count for each parent. **Issues** shows only parent sessions
containing an incomplete child or a deterministic attention signal. The run
filters apply to both investigation views; the view preference is preserved.

Role trends use exact server-side app, project, and time aggregates rather than
the bounded visible inventory. Search, Model, Status, and Signal are row-level
filters; while any is active, Token Meter pauses the exact trend and explains
why instead of mixing incompatible scopes. Known spend and cost per covered run
remain visible with explicit coverage; cost changes require complete cost
evidence in both compared periods. Lower spend does not
establish better output or a successful task.

Select a child in Issues or Sessions → Subagents to keep the parent list visible while the
inspector shows identity, lifecycle, cost, tokens, work time, executions,
tool calls, retry evidence, sibling position, comparable-agent cost evidence,
and the exact reasons for a review signal. **Open parent session** moves to the
normal session detail and its full Agent activity hierarchy. Parent titles are
resolved from the existing local session history; no prompt or response text
is added to the child-agent projection.

OpenCode child runs are counted in every total from the moment they exist, because
an OpenCode parent session's cost does not include its children. To keep the All
sessions list readable, those runs are not listed as rows by default. Their spend
still appears in global totals, and the row-count line states how much subagent
spend is counted and listed under parents. Each parent session card carries a
**Subagents** subsection showing its child runs inline with the reported role,
model, tokens, and cost; selecting one opens that run like any other session. Use
the **Subagents** filter, set to **Hidden** or **Listed**, to include child runs as
their own rows. The All sessions header figures include child-run spend in both
modes, and searching in **Hidden** mode finds a child run by showing its parent
session card. Nested runs appear under their top-level session. A child run
priced at $0.00 on a free tier shows a measured zero rather than missing billing.
Archiving an OpenCode session removes it and its child runs from Token Meter.

While a child run is active, it appears as part of its parent's current session:
the parent's live cost and session cap include every child run, and a child run
has no separate cap.

Session cards, the menu bar, and the Linux tray show a **prompt-cache countdown**: how long the
latest request's cache stays warm, and the estimated extra cost if the next
request arrives after it expires. That cost is discounted the same way as the
session's own cost. See
[Prompt-cache countdown](COST_AND_BUDGETS.md#prompt-cache-countdown).

Session deletion is available only where the runtime and platform expose a
safe, recoverable target.

### Spend

Spend supports Today, Yesterday, 7 days, 30 days, 90 days, Month, Last month,
All history, and Custom calendar ranges.
Use its trend bars (grouped by day, week, or month, chosen automatically for the
range and changeable with the Day / Week / Month control), platform split,
projects, runtimes, and highest-cost logs to
understand where usage accumulated. Partial and locally estimated costs remain
explicitly labeled. Session economics shows the share attributable to the top
10% of cost-covered sessions, P10-to-P90 shapes for spend, processed input,
executions, and active time, plus an openable outlier map. Cost uses the selected
period; input, executions, and active time are full-session totals for sessions
that contributed spend during that period.

**Discounts** live with the monthly budget. If you pay less than list price, use
**Add a discount** in the budget card (or ⌘K → "Spend · Discounts"). Each
discount names the provider's price list, who bills you, a percentage, and
optional From and Until dates. Every cost, budget, and goal is then recalculated
at your rate, and Spend totals read "After discounts · list $X". See
[Discounts](COST_AND_BUDGETS.md#discounts-show-what-you-actually-pay) for how
requests are matched, and the [Local API](LOCAL-API.md) for setting them from
another tool.

### Efficiency goals

Efficiency goals use previous usage to suggest a target, showing the reference
period, exact values, and evidence coverage. Without usable history, choose
Custom. Context load, Reasoning ratio, Frontier share, and Spend support
reduction or Hold targets; existing older goals remain readable. Percentage
metrics distinguish percentage points from relative percentage changes.

Every preset and custom period can repeat. Custom periods repeat their duration
from the saved start; calendar weeks/months keep their calendar boundaries.
Select a completed period to see its results and save a structured personal
check-in. Saving a check-in does not change the goal.

One-day Efficiency goal charts use real hourly evidence for recent history,
with missing data and partial hours identified. Open **Learn → Efficiency
metrics**, or the link in a goal, for definitions, examples, and tradeoffs.
See [Goals](GOALS.md) for calculation, repetition, reflection, and privacy details.

### Models

Models keeps identical model names separate across applications. Filter by
project, model runtime, or history. Workload-matched pace is withheld when
sample count, coverage, token authority, or workload similarity is
insufficient.

### Tools and skills

Tools shows observed calls, returned-text estimates, failures, repeats, catalog
exposure, skill-pack activation, and review candidates. Incomplete evidence,
built-in packs, default tools, and read-only runtimes are not treated as safe
disable recommendations.

### Work

The exact rules behind every number and suggestion are in
[Work insights: how it works](WORK_INSIGHTS.md).

Running sessions on **Sessions → Current sessions** show the same kind of
suggestions live (for example a long session, or routine work on a premium
model), and the menu bar notifies you once per session unless you turn off
**Notify me about live suggestions** in Settings.

Work is available on macOS only. It is off until you turn on **Settings → Work
insights**, which also sets up Ollama and the model in the background (see the
README). A local Gemma 4 E4B model then labels each request with an
area (editable, up to eight; the defaults follow the software stack, such as
Frontend & UI or Backend & APIs), a work type (feature, bug fixing, refactoring,
testing, code review, planning, questions, DevOps and setup, docs, or
non-software), and a complexity level, and asks of
each follow-up turn whether you pushed back on the previous work. For that
question it also reads the last 600 characters of the assistant reply before
your turn. Tool output and files are never read, and cloud-proxied Ollama
models are refused.

- **Right-sizing** comes first, as three cards: model suggestions (the biggest
  possible saving and the top switches), reasoning suggestions (routine work on
  high effort), and pushback (how often follow-ups pushed back, by week and by
  model). Select a suggestion to open its sessions; **View as tables** lists
  every suggestion. Model tiers rank the models you use by catalog output price
  into thirds; premium is your most expensive third. Suggestions, each with
  sessions, spend, and an estimated saving:
  - *Try a cheaper model* for one kind of work at one complexity level, when a
    model that costs less per token resolves within five points as often for at
    most 70% of the cost per resolved session. The current model needs ten
    judged sessions there and the alternative five; routine work is never
    pointed at a premium model.
  - *Use a newer version of the same model* (for example Opus 5.5 instead of
    Opus 4.8) when it is cheaper per token in the same app and resolves about as
    often across your sessions (ten judged sessions on the current model, five
    on the newer one). Older versions are never suggested. The saving applies
    the price difference to the current model's spend.
  - *Try a mid-priced model for routine work*, naming the premium models used
    and, for each app they ran in, your most-used standard model there.
  - *Lower reasoning effort on routine work*, *use a stronger model for complex
    work* that got pushback on light models, and *start a fresh session sooner*
    when sessions with 30+ requests cost at least 1.5× more per request than
    sessions with 10 or fewer.
  Savings can overlap. Below them, spend is split by model tier and reasoning
  effort; striped segments are the mismatches.
- **Work breakdown** is one table with a row per kind of work. Each request in
  a session is labeled on its own and carries its share of the session's cost,
  so a long session that moved from planning to frontend work to docs is split
  across those kinds. A short reply such as "yes" keeps the request before it.
  Columns: spend and share, requests, task outcomes (accepted, recovered after
  pushback, ended on pushback, or unclear), cost per resolved task, **Agent :
  human** (model calls per message you typed, shown as `14.1 : 1`; apps that
  don't split model calls by request are left out), pushback, and the best and
  worst model (least and most pushback among models with 20 or more labeled
  follow-ups and 3 sessions for that kind of work). Select a heading to sort;
  the Model filter limits every row to one model.
- **Session tags** are worked out from data Token Meter already has, not from
  the model: Marathon (top 10% by active time, and at least an hour), Long thread (30 or
  more requests), Big
  spender (top 10% by cost), Subagent team (three or more subagent runs),
  Overkill (most of the spend is routine requests on a premium model or high
  effort), Underpowered (complex work on a light model that got pushback), Rescued, Ended on
  pushback, and One-shot. Relative tags need at least ten sessions. A session
  can have several tags; select one to open its sessions.
- **When you work** shows session starts by weekday and hour in local time, and
  the pushback rate in the morning, afternoon, evening, and night.
- **Pushback over time** and **Agent : human over time** sit side by side:
  the share of follow-up turns that pushed back, and agent turns per human
  turn, weekly (daily for short ranges). A task is a run of requests on the
  same kind of work; it is resolved when the follow-ups and the request that
  ended it had no pushback, or it recovered from one. Rates under 20 labeled
  turns are marked "few".
- **Model choices** lists your top models by spend with pushback, resolved
  share, cost per resolved task, and the kinds of work each is best and
  weakest at. Select a heading to sort.

History offers 1 day, 1 week, 1 month, Month (from the 1st, by day), 3, 6, or 12 months, or all history.
The worker labels at most the configured pace (5 a minute by default), pauses
on battery, waits when the machine is busy, and backs off when Ollama is
unreachable. Changing areas relabels only areas, newest first. Pause it from
the page, Settings, or the menu bar.

### Git

Git compares locally observed successful pushes with covered AI spend.
The installer seeds readable remote-tracking reflogs immediately. Token Meter
then rechecks accessible repositories every five minutes and matches authored
changes to each repository's effective local Git email. Code pushed is text
additions plus deletions; binary changes are excluded. Spend per 1K lines uses
only projects with both Git and covered-cost evidence. Push yield reports pushed
lines per 1K covered output tokens, and Deleted share reports the deleted portion
of pushed lines. Daily chart inspection keeps exact added, deleted, covered
spend, daily Spend / 1K, and trailing seven-day Spend / 1K values. The plotted
cost-intensity line uses trailing seven-day totals. A dashed guide marks the
median day once at least four days qualify, and a marker flags each day with
covered spend and no pushed lines. Selecting a day in either chart opens one
shared day inspector with previous and next controls. The coverage readout leads
with the share of available spend represented by comparable repositories; open
it to see comparable, spend-only, Git-only, and unavailable project counts. The
Projects table can be filtered by those same evidence states while keeping its
visible columns focused on spend, pushed code, and Spend / 1K.

**Delivery economics** interprets that evidence in three parts. Signals neutrally
rank the period's observations: cost-intensity and push-yield direction, the costliest day
relative to the typical day, days with covered spend and no pushed lines, deleted
share, spend concentration, and remaining coverage gaps. Daily shape gives the
median and high day for Spend / 1K, lines per push day, and push yield. Five or
more qualifying days show the middle half; smaller samples show the observed
range. A hollow marker means the high day sits beyond the rail scale, and the
exact value stays in the numbers column. Days below 50 comparable pushed lines
are excluded from ratio distributions and ranked outliers. Code by model shows
covered spend and estimated lines for each model, app, and reasoning effort; the
lines are each comparable project's pushed lines split by that model's share of
the project's covered spend. Signals with a specific day, project, or coverage gap link to that evidence.
Ratios describe only projects with comparable evidence; projects outside that
coverage may change the result. Every reading here is a statistic, not a quality
judgment.

No remote request is made and GitHub CLI is not required. A macOS-protected
location can remain partial after the installer seed rather than triggering a
folder permission prompt. The local ledger stores hashed repository and object
keys, observation time, numeric line totals, and each commit's kind of work. It does not store paths,
remotes, branches, identities, messages, file names, or diff content.

**Work pushed by type** stacks each day's pushed commits, or lines, by the kind
of work: features, fixes, refactoring, performance, tests, docs, and build & ops.
With **Settings → Work insights** on, a commit whose subject starts with a
conventional type (`feat:`, `fix(ui):`, `docs:`, `chore:`, and so on) is labeled
with that type as written. For other commits the local model reads the subject,
the first line of the body, and how many files of each kind (code, UI, tests,
docs, config, and so on) and lines changed, once, in memory; Token Meter keeps only the label.
When an update improves the labeling, earlier labels show as not labeled yet until they are redone.
Commits it was unsure about show as Unclear; commits not labeled yet (Work
insights off, or still queued) stay visible as their own segment, never as zero.
Deleting Work labels also deletes these labels. Missing
or expired reflog evidence is shown as partial or unavailable rather than zero.
Git evidence history is bounded to the latest 12 months. Clear the ledger under
**Settings → Git evidence history** to remove its totals and begin a new baseline;
older reflog entries are not imported again.

### Settings

Settings contains effective-dated model pricing, Git evidence history, software
updates, menu-bar preferences, and local agent connections. The monthly budget
status, runtime allocations, alert thresholds, and the default session budget
live on **Spend → Monthly budget** (`#spend-budgets`); choose **Set budgets** or
**Edit budgets** to open the editor. The default session
budget applies whenever a session has no saved cap; changing it
does not replace existing per-session caps. Model pricing shows the review date
and provider sources for bundled rates. Select the models to change, edit their
prices, choose **From now**, **From date**, or **All history**, and save them
together. Unselected models are not changed.

## Native Companions

The macOS menu bar and Linux AppIndicator tray are supported. The Windows
notification-area extension is beta. All three read the compact local
`/menubar` payload; they do not parse traces or read provider credentials
directly.

The macOS companion provides **Run**, **Claude**, **Codex**, and
**Grok Build (Cursor)** scopes. Run shows the current or pinned session. Provider scopes show only
quota windows reported by that provider. Missing means unavailable, not 0%.
Menu-bar title fields and quota notifications are configurable in Settings.

The server decides when quota, budget, and live-suggestion notifications fire,
and each one is shown once even if several companions are running. Other local
tools running as the same user can read the same feed from `http://127.0.0.1:8722/notifications`
with the API token from `~/.token-meter/api-token` as a bearer token.

## Ask From Codex or Claude

Open **Settings → Agent connections** to connect the local MCP entry
named `tokenmeter`. There is one button for **Codex** and one for **Claude**.
The Claude button connects every Claude surface it finds: Claude Code (the
`claude` CLI, `~/.claude.json`) and the Claude desktop app
(`claude_desktop_config.json` in both its `Claude` and `Claude-3p` folders;
`Claude-3p` is used when the app runs through Bedrock, Vertex, or a gateway).
Token Meter changes only the `tokenmeter` entry and leaves the rest of each
file alone.

The Claude app rewrites its config while it is open, so quit it (⌘Q) before
connecting or disconnecting; the dashboard runs in your browser and does not
need the app. Afterwards, start a new Claude Code session and reopen the app.

Each client card also has a **Token Meter skills** button, separate from the
MCP connection. It copies Token Meter's skill package into
`~/.codex/skills/<name>/SKILL.md` for Codex or `~/.claude/skills/<name>/SKILL.md`
for Claude Code. **Learn more about skills** opens
[the skills README](../agent-skills/README.md). The package holds:

- `token-meter-usage-review`: ask your agent to "review my agent usage". It
  calls the tools above over the last 30 days and returns up to five learnings
  ranked by estimated cost impact. Each comes with evidence, a likely cause, one
  change to try, and a query to check it.
- `token-meter-budget-pacing`: ask "am I on track this month?". It shows
  month-to-date estimated spend, the run rate, and the projected total. It
  changes a session cap only when you ask, with `confirm: true`.
- `token-meter-skill-hygiene`: ask "which skills and MCP servers do I actually
  use?". It lists unused skill packs and MCP servers ranked by use, and never
  changes your configuration.
- `token-meter-debug`: run `/token-meter-debug` in Claude Code, or ask Codex for
  `token-meter-debug`, when Token Meter is broken or a number looks wrong. It
  asks whether you want a diagnosis, a shareable GitHub issue, or a fix with a
  pull request. It then checks the install, logs, and local endpoints, and asks
  questions along the way. It never opens trace contents. It shows sanitized
  issue or pull request text for your approval before posting.

Costs are labeled as estimates, and missing evidence is listed. The usage,
budget, and hygiene skills need the MCP connection to work; `token-meter-debug`
also works without it.

Token Meter manages only the exact files it shipped:

- When Token Meter updates, it refreshes its unedited copies. It never adds
  skills on its own.
- **Remove** deletes only those unedited copies, plus the folder when it is
  empty.
- A skill of the same name that you created or edited is never changed or
  deleted.

The Claude app has no file-based user skills, so the package targets Claude Code
only.

The bounded tools are:

- `mcp__tokenmeter__check` for the caller-matched current run and optional
  execution drill-down;
- `mcp__tokenmeter__usage` for aggregate spend, model, tool, or change review;
- `mcp__tokenmeter__budget` for the effective selected-session cap, estimated
  spend, remaining amount, and threshold state;
- `mcp__tokenmeter__set_session_budget` to set a matched or selected session
  cap, with `confirm: true` and optional compare-and-set protection;
- `mcp__tokenmeter__set_default_session_budget` to change the default cap for
  sessions without an override, with `confirm: true`;
- `mcp__tokenmeter__capabilities` for named user-installed skill-pack evidence.
  On a freshly started MCP process it waits at most about 20 seconds for local
  session history, then answers from the sessions read so far: `coverage` says how many, a partial answer says
  "Partial review", and it names no candidates until it has evidence. Call it
  again shortly for the full review;
- `mcp__tokenmeter__sessions` for content-free session selection by runtime,
  client, model, state, and time;
- `mcp__tokenmeter__trace` for standardized evidence or sanitized native
  structure from one selected session;
- `mcp__tokenmeter__stats` for selected metrics grouped by stable dimensions;
- `mcp__tokenmeter__git_stats` for the Git page's pushed lines, commits,
  covered spend, spend per 1k changed lines, neutral period change, and
  spend-share model attribution, with paginated days (`view: "days"`). On a
  freshly started MCP process it returns `available: false` with reason
  `history_scan_incomplete` until local session history has been read; call
  again shortly;
- `mcp__tokenmeter__work_stats` for the Work page's spend by area, kind of
  work, outcomes, pushback, model scorecard and fit, right-sizing, model
  suggestions with estimated savings (`view: "suggestions"`), and a paginated
  trend. It returns `available: false` with a reason when Work insights are
  off, the classifier has not labeled anything yet, label storage cannot be
  read, or (`history_scan_incomplete`) a freshly started MCP process is still
  reading local session history;
- `mcp__tokenmeter__schema` for query fields, units, limits, and evidence
  semantics.

A typical experiment uses `sessions` to choose comparable runs, `trace` to
retrieve per-execution tokens, cost, timing, semantic event types, tool
identities, context, and coverage, then `stats` to group the same standardized
evidence by runtime, model, day, or session ID. Use `schema` first when building
a reusable harness rather than assuming a provider-specific field exists.

`sessions`, `trace`, `stats`, `git_stats` days, and `work_stats` trend are
cursor-paginated. When
`page.next_cursor` is present, repeat the identical query with that cursor. A
trace changed during pagination returns `stale_cursor`; restart that query to
avoid mixing revisions. A response is capped at 65,536 serialized bytes.

Each metric reports evidence coverage and retains whether values were measured,
estimated, inferred, or unavailable. `native_structure` is diagnostic only: it
is not raw trace content, and provider payloads are never recursively returned.

`check` current detail is runtime/project matched. Explicit trace queries use
an opaque selected session ID and remain content-free. Prompts, responses,
reasoning text, tool arguments/results, credentials, environment values,
settings, project names, session titles, and trace paths are excluded.
`git_stats` and `work_stats` also exclude repository names, branches, commit
messages, file names, request and reply text, and Work's salted session keys;
they return only the numbers and labels behind the Git and Work pages. The one
setting they return is your Work area names, so an area named after a client
or project reaches the connected agent. Results
returned to an explicitly connected agent may be processed by that client's
model provider under its own terms.

## Software Updates

**Check for updates every 10 minutes** and **Automatically install available
updates** are both enabled by default. They are separate controls: turning off
automatic installation keeps checks running, while turning off checks also
turns off automatic installation. The interval is fixed at 10 minutes while
the server is active. Checks fetch revision metadata without modifying the
checkout.

Automatic installation is limited to a managed checkout that is on `main`,
tracks a remote `main`, is clean and non-diverged, and is behind upstream. A
safe update fast-forwards the checkout, reruns the installer, and returns after
the local server restarts. Other branches, dirty checkouts, and diverged
history remain untouched and report that the update needs attention.

Normal automatic updates do not require the dashboard. When automatic
installation is off and a safe update is available, the native menu shows
**New update available** as an install action. During installation it shows
**Updating Token Meter...**; a blocked or failed update shows **Update needs
attention** and opens the Software updates settings. **Check now** remains
available in Settings. After correcting the reported condition, retry the
available update from the native menu or dashboard; an explicitly retried
failed revision is allowed to reinstall.

On Windows, builds installed before the fix for
[issue #94](https://github.com/splunk/token-meter/issues/94) could not start
their own updater, so **Updating** never finished and retries failed the same
way. Run the Windows install command from the README once; it fast-forwards
the managed checkout and reinstalls, and later updates install normally.

## Automatic Startup and Uninstall

macOS installs separate per-user LaunchAgents for the server and menu bar:

```bash
"$HOME/Library/Application Support/Token Meter/runtime/scripts/uninstall-launch-agent"
```

Linux installs separate server and tray `systemd --user` services:

```bash
"${XDG_DATA_HOME:-$HOME/.local/share}/token-meter/runtime/scripts/uninstall-systemd-user"
```

The Windows extension (beta) installs one owned current-user startup entry:

```powershell
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\Token Meter\runtime\scripts\uninstall-windows.ps1"
```

These helpers stop and remove Token Meter lifecycle entries. They do not
require `sudo` or security-control changes.

## Data and Evidence

Cursor is now called Grok Build. Token Meter shows it as **Grok Build (Cursor)**
and keeps the `grok` terminal app separate as **Grok**. Saved history, filters,
settings, and MCP results still use the name `Cursor`.

Token Meter reads local runtime stores: JSONL traces for Claude, Codex,
Grok Build (Cursor), Kiro, Pi, and Antigravity; read-only SQLite enrichment for
Grok Build (Cursor), OpenCode, Hermes Agent, and Antigravity; Grok session directories plus numeric inference
events in `~/.grok/logs/unified.jsonl`; numeric usage rows from Freehand's
`~/.freehand/sessions/<id>/log/journal.jsonl`; and
runtime-owned metadata needed to join a visible session to its trace.

Discovery and parsing are runtime adapters. Operating-system paths are platform
services. Optional enrichment falls back to the authoritative base trace when
its source is missing, locked, corrupt, or unsupported. Opening a historical
session without new trace activity does not make it current. See
[ARCHITECTURE.md](ARCHITECTURE.md) for path precedence, data flow, cache
invalidation, and extension contracts.

### Hermes Agent sessions

Token Meter reads Hermes' local aggregate session database in read-only mode.
It deliberately excludes message and tool-payload tables, so it can show
recorded aggregate tokens and qualifying cost without importing conversation
content. When Hermes records a context window and last-request prompt tokens
in the session `model_config`, Current sessions shows that quota for local or
cloud models. Missing window or prompt-token evidence stays unavailable rather
than 0%. Hermes does
not provide per-call daily cost evidence, so a session total is not assigned
to a calendar day. `HERMES_STATE_DB` takes precedence; otherwise Token Meter
uses `HERMES_HOME/state.db`, then the default Hermes state location. Hermes
support reads SQLite aggregate evidence, not JSONL.

### Pi coding-agent sessions

Pi discovery reads only Pi-owned JSONL session files. Its default root is
`~/.pi/agent`; set `PI_CODING_AGENT_DIR` when Pi stores its local agent files
elsewhere. A file must have the expected Pi session header before Token Meter
will show it. The adapter does not import cloud transcripts, scan arbitrary
directories, or project message, reasoning, or tool-payload content.

Pi sessions use a generic content-free title. Recorded input, output, cache,
cost, and tool-call evidence can be shown when present. Wait is inferred from
the user-to-assistant timestamps. Context pressure, output speed, cache savings,
and semantic token classification remain unavailable because Pi's records do
not establish them. A provider resource identifier, such as an
application-profile reference, is replaced with a safe generic model label;
Token Meter does not infer or price a foundation model from it.

Pi child runs started by the `subagent` tool are counted in the owning
session's totals and appear under **Sessions → Subagents** and in the selected
session's agent group with their provider-reported agent name, model, duration,
and completion state. Token Meter reads only the structural result fields of
that tool; child prompts, tasks, messages, stderr, and outputs stay unread. A
child that reports no usage keeps its tokens and cost unavailable rather than
zero, and a session with more child runs than Token Meter retains shows its
totals as unavailable rather than as a complete figure.

### Antigravity sessions

Antigravity discovery reads transcript files and subagent descriptors under
Antigravity's brain directory, `~/.gemini/antigravity/brain`, plus the
workspace and last-modified columns of `conversation_summaries.db` beside it. Set `AGY_BRAIN_DIR`
(or `ANTIGRAVITY_BRAIN_DIR`) to use another brain directory, or `AGY_HOME` (or
`ANTIGRAVITY_HOME`) to the directory that contains it. Token Meter never
changes Antigravity's files, so Antigravity sessions cannot be deleted from
Token Meter.

A session's project comes only from workspace metadata that Antigravity
records itself: its conversation summary database or a subagent's workspace
descriptor. Many sessions have none and show no project. Token Meter does not
guess a project from the files a session touched.

Newer transcripts record token counts, and Token Meter shows them as measured.
Older transcripts record none; Token Meter then estimates tokens from visible
transcript length at about four characters per token and labels the session
`est`. Each estimated request counts only the visible text added since the
previous model response; it does not re-count the conversation history sent
with every request, system prompts, or internal context. These estimates
therefore understate real cost substantially (by roughly ten times on sessions
that also have measured counts), and the long-context rate rarely applies to
them: only when one request adds more than about 800,000 characters. Antigravity records cache reads but not cache writes, so
cache writes stay unavailable rather than zero, and the dashboard's cache panel
shows unavailable for Antigravity sessions.

A session longer than Token Meter reads (2,000 model requests or 10,000
transcript rows) shows its tokens and cost as unavailable rather than as a
complete total. Costs estimated from transcript length count toward the
monthly budget shown, but not toward budget notifications, because they
understate real cost; measured costs count toward both. Requests on Claude or OpenAI models use your Anthropic or
OpenAI "Anyone" discount; Gemini requests stay at list price.

Gemini costs use Google's published Gemini API rates. Gemini 2.5 Pro and 3.1 Pro
requests whose prompt exceeds 200k tokens use Google's long-context rates for
that request. A Gemini model that Google's pricing page does not list stays
unpriced. Gemini prices can be changed in **Settings → Model pricing** under
Google Gemini.

Child conversations started by Antigravity subagents appear under **Sessions →
Subagents**, linked to their parent session. A child with no model selection of
its own inherits its parent's model; it does not inherit a project. A child's
role and name are shown only when they are short names such as `research` or
`Code Reviewer`; anything longer stays hidden.

### Grok sessions

Grok discovery reads session directories under `~/.grok/sessions`. Set
`GROK_SESSIONS_DIR` to use another directory, `GROK_LOG_PATH` to point at a
different inference log, or `GROK_HOME` to the directory that contains both
`sessions` and `logs`. Token Meter never changes those files, so Grok sessions
cannot be deleted from Token Meter.

Token counts come from numeric `shell.turn.inference_done` fields in
`~/.grok/logs/unified.jsonl`: prompt tokens, cached prompt tokens, completion
tokens, and reasoning tokens. In that log, completion tokens already include
reasoning tokens, so reasoning is not added a second time. Prompts, responses,
reasoning text, and tool payloads are not read into the dashboard. A session
with no inference rows is discovered with unavailable usage, not a measured
zero. The dashboard session list omits zero-turn rows, so that session is not
shown there. MCP session listings still include it. Grok keeps one
`unified.jsonl` and does not rotate it. When the file is larger than Token
Meter reads, calls outside the retained tail are missing: a session that
started before that tail has unavailable cost, and a session created inside
the tail is still priced. One session that exceeds the per-session call cap
does not blank the others. Token Meter reads the model from each session's
`chat_history.jsonl`; when that file is larger than 64 MB, the scan cannot
confirm a single model, so that session's cost is unavailable. Cache writes
are not in the log. Costs are
estimates at xAI's published API rates, which can differ from a subscription.
A prompt of 200,000 tokens or more uses the published long-context rates for
every token in that request.

### Freehand sessions

Token Meter reads Freehand's per-session usage journal,
`~/.freehand/sessions/<id>/log/journal.jsonl`, plus the session's
`session.json` (identity, title, and project folder) and `config.json` (model,
provider, and context window). Set `FREEHAND_HOME` to use another Freehand home
directory. Token counts are measured: each `model_call` row reports input,
cache-read, cache-write, output, and reasoning tokens. Freehand's input count
includes cached tokens, so Token Meter subtracts cache reads and writes to show
fresh input.

Cost is a Token Meter list-price estimate for Claude and OpenAI models, with
your discounts applied. Freehand sends Claude cache breakpoints without a TTL,
so cache writes are priced as Anthropic's default five-minute writes. A model
ID such as `us.anthropic.claude-opus-5-5` is priced as `claude-opus-5-5` on the
Bedrock channel. For a model Token Meter cannot price, the session shows
Freehand's own recorded per-call estimate; without either, cost stays
unavailable rather than zero.

The journal also holds prompts, replies, reasoning, and tool output. Token
Meter reads only the numeric usage fields, timestamps, tool names, exit
status, and result sizes from it, and never stores or shows the rest. Freehand
sessions are read-only: the dashboard offers no delete action for them.

Freehand reaches MCP servers and skills through bash, so Token Meter
recognizes them from each command's shape: `freehand mcp call <server> <tool>`
counts as a call to that MCP server (listing a server's tools does not), and
reading a `<skill>/SKILL.md` file counts as using that skill. The loaded counts
(marked `*`) are what Freehand is configured with now: skills in
`~/.freehand/skills` and the project's `.agents/skills` and `.freehand/skills`,
and the servers under `mcp_servers` in `~/.freehand/config.json`.

A session's title is the name Freehand itself stores in `session.json`: the
short title Freehand's model writes after the first exchange (unless Freehand's
`session_titles` setting is `off`), or your own rename. Token Meter never
derives a title from prompt text; a session without one is labeled
"Freehand session".

### Costs and estimates

Token Meter uses effective-dated provider/model price periods. Reinstalling
after a price update does not rewrite estimates for events before the price's
effective time. Manual overrides can start a new period or explicitly apply to
all history. **Restore built-in price** follows the same scope: **From now**
stops an override from now and keeps older dated prices, **From date** restores
built-in prices from the chosen date until the next saved price, and
**All history** removes every saved price period for that model. A built-in row
keeps its Restore button while any saved period remains, so a model already on
built-in prices from now can still be cleared with **All history**.

Codex costs use public API-equivalent rates and remain estimates because
subscription billing can differ. Grok Build (Cursor) input, output, pace, and cost are local
proxies derived from persisted evidence and remain labeled `est`; cache and
hidden model work may be unavailable. Pi cost is the local estimate persisted
in its session record, never a Token Meter price-table lookup. Token Meter does
not display Pi application-profile identifiers, and leaves Pi context pressure,
semantic token classification, and cache savings unavailable when the trace
does not record that evidence.
Token Meter reports recorded evidence, not a pre-flight prediction.

## Privacy

Token Meter binds to `127.0.0.1`. It does not upload traces, prompts, responses,
project paths, token counts, costs, or derived analytics. Do not expose the
localhost dashboard publicly.

Claude, Codex, and Grok Build (Cursor) quota views make bounded read-only requests using the
matching provider's existing sign-in. Credentials and raw responses are not
persisted, returned through localhost, included in logs/errors, or sent to a
different provider. Third-party Claude authentication such as Bedrock fails
closed as unavailable.

The dashboard can display local project paths, runtime/model names, capability
names, and derived metrics. See [SECURITY.md](SECURITY.md) and the
[architecture privacy invariants](ARCHITECTURE.md#privacy-and-security-invariants)
for the complete boundary.

Agent activity and subagent statistics project only opaque relationships,
bounded provider-reported labels and roles, model/activity fields, and numeric
usage evidence. Prompts, responses, reasoning, tool contents, commands, raw
provider events, agent-definition paths, and trace paths are excluded.

## Troubleshooting

### The dashboard is blank or stopped updating

When the server stops returning live data for about 8 seconds, the dashboard
shows a notice at the top of the page. While the server is still reading your
agent history after a start, the notice says so and offers nothing to click.

- **Restart server** in the notice appears when the server still answers but
  is stuck, and its background service (the macOS LaunchAgent or the Linux
  systemd user unit) will start it again. The page reconnects on its own.
- When the server does not answer at all, restart it from outside the page:
  on macOS open the Token Meter menu in the menu bar and choose
  **Restart server**; on Linux run
  `systemctl --user restart token-meter-server.service`.
- If neither brings it back, rerun the installer from your Token Meter folder.

### Port 8722 is already in use

```bash
lsof -nP -iTCP:8722 -sTCP:LISTEN
```

Stop only the process you recognize, then rerun the installer or foreground
server. Do not start multiple Token Meter servers on the same port.

### Work insights setup keeps retrying

The Work page shows the setup step, download progress and speed, and the
reason for a stop, and setup retries a dropped download on its own. For more
detail, this prints the state, reason and detail codes, and the Ollama
versions, with no prompts or file contents:

```bash
printf 'header = "Authorization: Bearer %s"\n' "$(cat ~/.token-meter/api-token)" | curl -s -K - http://127.0.0.1:8722/work-insights/status | python3 -m json.tool; curl -s -m 3 http://127.0.0.1:11434/api/version; echo; curl -s -m 3 http://127.0.0.1:11435/api/version; echo; grep "work setup\|work insights" ~/Library/Application\ Support/Token\ Meter/runtime/meter.err.log | tail -20
```

An Ollama older than 0.34 on the default address is replaced by Token Meter's
own; upgrading it (`brew upgrade ollama`) lets Token Meter use it instead.

### No logs were found

Start a normal supported agent session and reload. Confirm the runtime uses its
standard local store and that Token Meter can read it. A regular Claude Desktop
cloud chat is not measurable unless Agent/Cowork produces joined local metadata
and a trace.

### Codex sessions are missing with a custom `CODEX_HOME`

Token Meter reads Codex sessions, including archived ones, from `$CODEX_HOME`
(default `~/.codex`). On macOS and Linux the background server does not see
variables set only in your shell, so the installer records `CODEX_HOME` for it.
When `CODEX_HOME` is not in the installer's environment, it asks your login
shell. In-app updates keep the recorded value, and ask your login shell only if
no earlier install or update has, so a folder set in your shell startup file is
picked up without a reinstall. Rerun `./scripts/install` if sessions are still
missing, or after changing or removing `CODEX_HOME`. On
Windows, set `CODEX_HOME` as a user environment variable so the server sees it
at sign-in.

The `tokenmeter` MCP server runs inside the app that starts it. It uses that
app's `CODEX_HOME` when the app has one, and otherwise the value the installer
recorded, so an app opened from the Dock reads the same sessions as the
dashboard. On Windows it uses the user environment variable. After you rerun
the installer, restart the agent app so its MCP server picks up the change.

### Claude Desktop appears under another Claude label

Desktop attribution depends on current metadata containing a joinable session
identifier. If metadata is missing or uses an unknown schema, Token Meter keeps
the authoritative trace and uses the narrower label rather than guessing.

### Pi sessions do not appear

Run a normal Pi coding-agent session, then confirm that its local JSONL evidence
is under `~/.pi/agent` or the directory named by `PI_CODING_AGENT_DIR`. Token
Meter ignores files without a Pi session header, malformed files, symlinks, and
cloud-only conversations. It does not need an API key or a provider account to
read local Pi evidence.

### Source changes do not appear

Run `./scripts/install` from the intended checkout. Do not patch only the
staged Application Support or XDG runtime. The installer validates and stages
the manifest-owned source together.

### Notifications do not appear

Check browser/system notification permission and the relevant Settings toggle.
Unavailable or denied browser delivery still leaves in-app alert history.

### The native companion does not start

Check server readiness first:

```bash
curl -fsS http://127.0.0.1:8722/health
printf 'header = "Authorization: Bearer %s"\n' "$(cat ~/.token-meter/api-token)" | curl -fsS -K - http://127.0.0.1:8722/menubar
```

`/menubar` and every other data route need the API token, so the command above sends it
through standard input. Passing it with `-H` would show it to other accounts in the
process list.

Then rerun the platform installer. Linux users should inspect the user services
and AppIndicator dependencies; macOS users need the Swift toolchain. Windows
beta users need native Windows Python outside WSL; rerun the Windows wrapper to
install and verify it when missing.
