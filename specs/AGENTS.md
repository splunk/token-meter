# Coding-Agent Instructions

Edit `specs/AGENTS.md` as the source for these instructions. The root
`CLAUDE.md` imports it directly. The root `AGENTS.md` is a checked-in copy
with a generated header and an adjusted architecture link. Verify it with
`python3 -m unittest tests.contracts.test_agent_workflow -v` from the repository
root. The current engineering map is [ARCHITECTURE.md](ARCHITECTURE.md).

AI-agent context for Token Meter, a local cross-platform dashboard and native companion for Claude, Codex, Cursor, OpenCode, and Kiro usage.

## Context

Token Meter reads local agent traces, calculates clearly labeled usage estimates, and serves a browser dashboard plus a native macOS menu-bar companion. The Python server is dependency-free and local-only. Mistakes can misstate cost, expose private trace data, or leave the installed runtime out of sync with the repository.

## Key Paths

| Path | Purpose |
|---|---|
| `meter.py` | Small executable/import compatibility facade for `token_meter.app` |
| `token_meter/app.py` | Composition, compatibility exports, settings, and application lifecycle |
| `token_meter/app_helpers/` | Leaf helpers moved out of `app.py`; `app.py` re-exports them. Find a name's home from `app.py`'s `app_helpers` imports |
| `token_meter/runtimes/` | Registered runtime discovery, parsing, revisions, and safe projections |
| `token_meter/platforms/` | Host paths, process/update policy, and trash behavior |
| `token_meter/domain/` | Runtime-neutral usage, timing, tools, insights, and aggregates |
| `token_meter/domain/compare.py` | Content-free session comparison, cheapest/fastest picks, and same-title matching |
| `token_meter/app_helpers/local_auth.py` | Per-user loopback auth: bearer token, `/auth` session cookie, locked page |
| `token_meter/projections.py` | Explicit allowlisted public compatibility projections |
| `dashboard/` | Browser dashboard source, one file per view: `styles/*.css`, `markup/*.html`, `js/*.js`. `page.manifest` lists the serving order; the server concatenates the parts into one page. Read the one part you need, not the assembled page |
| `specs/DESIGN.md` | Visual system: tokens, provider identity, components, readability floor, contract |
| `tests/contracts/test_design_system.py` | Design-system contract: tokens, scales, contrast, components, dead CSS, provider colors |
| `scripts/style-snapshot.js` | Browser computed-style before/after diff for stylesheet-wide changes |
| `menubar/TokenMeterMenuBar.swift` | Native AppKit companion, preferences, notifications |
| `menubar/TokenMeterLocalAuth.swift` | Menu bar owner token, listener-owner check, signed-in dashboard opens |
| `token_meter/services/work_insights.py` | Opt-in local classifier: queue, pacing, pause, loopback Ollama client, label ledger |
| `token_meter/domain/work.py` | Work page aggregation over cached summaries and content-free labels |
| `token_meter/domain/work_evidence.py` | Per-request cost slices and action evidence for Work insights |
| `token_meter/services/git_delivery.py` | Local push reflog scan, hashed Git ledger, commit work-type labels, Git payload |
| `token_meter_mcp.py` | Bounded MCP interface; evidence is read-only except explicit confirmed session-budget changes |
| `tests/test_*.py` | One module per surface (for example `test_dashboard_spend.py`, `test_menubar_tray.py`, `test_pricing.py`); shared fixtures live in `tests/*_support.py` and `tests/dashboard_page.py`. Run the one module you changed first |
| `tests/test_mcp_server.py` | MCP contract and privacy tests |
| `runtime-manifest.txt` | Shared source-to-runtime packaging contract |
| `scripts/install` | Stage user runtime and install both macOS LaunchAgents |
| `scripts/install-windows.ps1` | Stage the same manifest and install Windows lifecycle/tray launchers |
| `README.md` | User installation and behavior documentation |
| `specs/ARCHITECTURE.md` | Canonical component boundaries, data flow, invariants, and extension budgets |
| `specs/CONTRIBUTING.md` | Human contribution policy and extension recipes |
| `specs/plans/active.md` | Ignored local execution state for multi-file work |
| `.agents/skills/` | Canonical project capability skills shared by agent hosts |
| `.agents/roles/` | Canonical specialist role boundaries and result contracts |
| `.agents/workflow/` | Routing, review gates, and structured handoff contracts |
| `agent-toolchain.lock.yaml` | Supported hosts, checked-in adapters, and pinned external skills |
| `tests/contracts/test_agent_workflow.py` | Check workflow rules and the root copies of the agent and review instructions |

## Commands

| Command | Purpose |
|---|---|
| `python3 -m unittest discover -s tests -v` | Run all unit and contract tests serially |
| `python3 scripts/run-tests` | Run the same suite across one worker per CPU (`-j N` to limit, `-v` for per-test times) |
| `python3 -m unittest tests.contracts.test_design_system -v` | Check dashboard styling against the design-system contract |
| `PYTHONPYCACHEPREFIX=/private/tmp/token-meter-pycache python3 -m py_compile meter.py token_meter_mcp.py $(find token_meter -type f -name '*.py' -print)` | Compile Python without polluting the repo |
| `scripts/check-page` | Assemble the dashboard and parse its JavaScript |
| `scripts/show [FILE] NAME` | Print one Python or dashboard JS definition with line numbers; use it instead of a wide grep or `sed -n` range |
| `bash -n scripts/install scripts/install-linux scripts/install-launch-agent scripts/install-systemd-user scripts/run-menubar scripts/run-token-meter-mcp scripts/start-token-meter scripts/uninstall-launch-agent scripts/uninstall-systemd-user scripts/update scripts/update-linux scripts/setup-work-classifier scripts/check-page` | Check shell syntax |
| `swiftc -parse-as-library menubar/*.swift -o /private/tmp/token-meter-menubar` | Compile the native companion (one `@main` app across `menubar/*.swift`) |
| `TOKEN_METER_MENUBAR_SMOKE=1 /private/tmp/token-meter-menubar` | Run deterministic native smoke output |
| `powershell -NoProfile -Command "[void] [scriptblock]::Create((Get-Content -Raw scripts/install-windows.ps1))"` | Parse a Windows script on a Windows host |
| `./scripts/install` | Stage and start the exact repository runtime |
| `curl -fsS http://127.0.0.1:8722/health` | Verify server/page readiness |
| `printf 'header = "Authorization: Bearer %s"\n' "$(cat ~/.token-meter/api-token)" \| curl -fsS -K - http://127.0.0.1:8722/menubar` | Verify compact native payload (every data route needs the owner's API token) |
| `git diff --check` | Reject whitespace errors |

## Rules & Patterns

- For any new feature, bug fix, or design change, run the `token-meter-interview`
  skill before writing code, and build only after the user confirms its spec.
  Skip it only when the user says "just do it".
- When a feature, bug fix, or design change is done, run the `token-meter-retro`
  skill to log its main slip to `specs/plans/learnings.md`. When the user says
  "analyse learnings.md", run its weekly analysis and fix only the top one or two
  patterns by time lost. Never stage or commit the log or its archive.
- Treat `README.md` and `specs/CONTRIBUTING.md` as human documentation; keep this file dense and agent-specific.
- Treat `specs/ARCHITECTURE.md` as the canonical engineering map. Link to it instead of copying a second component inventory.
- For multi-file or multi-milestone work, create or replace `specs/plans/active.md` before code edits.
- Keep `specs/plans/active.md` current with goal, decisions, progress, validation, and remaining work at every stopping point.
- `specs/plans/active.md` is ignored local execution state: never stage or commit it.
- Preserve unrelated worktree changes. Do not reset, checkout, or rewrite user changes.
- Keep `meter.py` and `token_meter_mcp.py` on the Python standard library.
- Keep the dashboard local-only; do not add hosted assets, analytics, or telemetry.
- Never output, commit, persist, or transmit prompts, responses, reasoning, tool contents, credentials, account data, or raw traces.
- Work insights are the only sanctioned consumer of typed user-turn text, the preceding assistant-reply tail (600 characters), per request, the basenames of files the agent changed, and, for Git work types, the subject and first body line (200 characters each) of the user's own pushed commits with content-free counts of the kinds of files and lines each changed: they stay in the bounded in-memory queue, are sent only to the validated loopback Ollama URL, and only salted keys, labels, and content-free counts (costs, tool and command kinds, file categories) persist. The one other sanctioned reader is child-run task text for local display: `token_meter/runtimes/claude_subagent_text.py` reads a Claude subagent's launch name and description (`.meta.json`) and its opening prompt (first 4,000 characters). It is served only by `GET /subagent-titles`, which requires the dashboard's per-process action token (the API Bearer token is refused). This keeps out other browser origins and API/MCP clients, but not a local process that reads the token from `/state`. The text is read on demand and kept only in page memory. It never enters summaries, caches, `/state`, agent usage, MCP, the menu bar, telemetry, or exports. Do not add other consumers.
- Provider-account requests must remain narrow, bounded, sanitized, and read-only.
- Cursor databases, transcripts, and request logs are read-only inputs.
- Label estimates as estimates. Unavailable evidence must not become a measured zero.
- Scope models by runtime when aggregating; identical model names in different clients are not one history.
- Persist machine-wide settings through the existing atomic JSON-write path and action-token-protected HTTP endpoints.
- New settings require validation, idempotent writes, migration behavior, and tests.
- Preserve legacy hash routes and stored preferences when changing navigation or native settings.
- Keep the top-level dashboard order `Sessions → Spend → Models → Subagents → Efficiency → Work → Git → Learn → Tools → Settings`. The top-level Subagents page owns only role economics. Sessions contains `Current sessions`, `All sessions`, `Compare`, and `By branch`. All sessions is the one session list: subagents nest under their parent session, the row cost is the group total (parent plus additive child cost), and More filters (Subagents, Role, Model, Branch, Signal) own child-run investigation. Compare (`#sessions-compare`) owns side-by-side comparison of up to four selected sessions and By branch (`#sessions-branches`) owns spend grouped by trace branch. Preserve both `#subagents` and `#sessions-subagents` routes; `#sessions-subagents` redirects to All sessions filtered to sessions with subagents.
- Global is not a dashboard surface. Keep cross-session aggregation as shared backend data for Sessions All, Daily, Models, Tools, Efficiency, MCP, and the menu bar.
- Keep the complete machine-wide monthly budget status and editor on the Spend page (`#spend-budgets`). The native companion deep-links there; preserve `#settings-budgets` and `#budgets` as compatibility redirects.
- Use macOS labels such as `⌥`, never `Alt`, in user-facing copy.
- Before changing dashboard styling, read `specs/DESIGN.md` → Tokens and Contract,
  Provider identity, and Components. Build from what exists. Check them in this
  order:
  - a shared component: `.metric`, `.emptyState`, `.chartTip`, `.chip`, or
    `.trendDelta`
  - a role token: `--fg`, `--panel`, `--line`, and so on
  - a scale token: `--fs-*`, `--fw-*`, `--radius-*`, or the spacing scale

  Only after those, write a new rule.
- Never type a hex, `rgba()`, px font size, raw weight, raw radius, or off-scale
  spacing value into a stylesheet rule or script markup. A new color is a token
  in the stylesheet's opening `:root`. A chart series color goes in `THEME` or
  `MODEL_COLORS`. A repeated pattern used three or more times becomes a
  `:where()` component, registered in `ZERO_SPECIFICITY_COMPONENTS` and
  documented in DESIGN.md.
- Provider colors come only from `--provider-*`, through `providerColor(runtimeId)`
  in script. Models colors come from `modelColor()` or `modelRankedColors()`.
  Never add a per-screen provider palette.
- Show period-over-period change with `.trendDelta` and `renderTrendDelta()`.
  Wrap the number and its delta in `.valueWithDelta`, so the delta sits to the
  right of the number in larger type, never in a box. Git deltas stay neutral
  (no good/bad tone).
- Stretched SVG charts (`preserveAspectRatio=none`) size their viewBox to the
  element and register in `PIXEL_CHARTS`. Text never renders below 11px.
- For stylesheet-wide or component migrations:
  - capture and diff with `scripts/style-snapshot.js` at 1440 and 1024 px,
    passing `ignoreClasses` for newly added shared classes;
  - report every visual delta.
- When the design-system contract test fails, fix the code; do not loosen the
  test. `RGBA_LITERAL_BASELINE`, `JS_COLOR_LITERAL_BASELINE`, and
  `LEGACY_UNREFERENCED_CLASSES` may only shrink.
- Do not add a top-level dashboard view when an existing workflow can contain the complete capability, unless the approved design explicitly calls for one.
- Visible dashboard behavior or layout changes require embedded-JS validation. Phone, tablet, and sub-1024-pixel layouts are outside the supported product target. An isolated presentation-only change may use the low-risk fast path when it has no layout, interaction, accessibility, navigation, or responsive impact.
- Native changes require Swift compilation, smoke output, and a live menu-bar check.
- Source-only success is insufficient for product or runtime behavior changes: run `./scripts/install`, verify `/health` and `/menubar`, and confirm staged runtime parity. An eligible low-risk fast path does not require installed-runtime verification unless its acceptance criteria depend on live behavior.
- Do not patch only `~/Library/Application Support/Token Meter/runtime`; change source, reinstall, then verify.
- Never use `sudo` or disable macOS security controls for installation.
- Keep maintained documentation under `specs/`. Root `AGENTS.md` and
  `REVIEW.md` are checked-in copies of `specs/AGENTS.md` and
  `specs/agent-workflow/REVIEW.md`: edit the source, update the copy to match,
  and run `tests.contracts.test_agent_workflow`. Root `CLAUDE.md` only imports
  `specs/AGENTS.md`. Mark point-in-time research or state records historical.
- Do not commit local traces, settings, generated logs, caches, `.DS_Store`, `.build/`, or `specs/plans/active.md`.

## Agent Workflow

- The primary agent is the coordinator. It owns task routing, user context,
  approvals, handoff validation, gate state, and the final response.
- The `communication-manager` owns the exact wording and channel fit of every
  contributor- or user-facing Slack, GitHub, release, and status message in an
  active Token Meter team flow. It is a read-only message author and quality
  gate; the authorized coordinator or operator performs and reads back the
  external write.
- Apply these general communication principles: evidence before claims,
  channel-appropriate detail, concise-by-default wording, privacy and sensitive
  data minimization, exact delivery-state language, no invented diagnosis,
  deadline, or commitment, preserved approval scope, duplicate prevention, and
  read-back verification.
- Before routing work, read `.agents/workflow/routing.yaml`,
  `.agents/workflow/review-policy.yaml`, and
  `.agents/workflow/handoff.schema.json`. Use the canonical capability
  skills under `.agents/skills/` according to the routing contract. For a
  pull-request review request, use `token-meter-pr-review`.
- Work directly by default. Delegate only a bounded, independently verifiable
  assignment to the matching specialist adapter. Specialists must not delegate.
- Keep one tracked-file writer per worktree. The coordinator may write directly
  or assign the developer, but never allow two writers in the same worktree at
  the same time.
- Tester and reviewer work must be independent of implementation. They inspect
  an immutable base-to-head target and return structured evidence; they do not
  repair what they find.
- Any tracked-file change after a passing verification or review invalidates
  that result. Rerun every required gate against the new head.
- Re-gate efficiently: collect every open finding from all gates, have the
  developer fix them in one pass, then re-gate once. A delta review of the
  previously reviewed head to the new head satisfies the reviewer gate unless the
  delta adds a high-risk category, touches a surface outside the reviewed diff, or
  goes beyond the open findings; then run a full re-gate.
- Reviewers reuse the tester's suite results for the same head and do not run the
  full suite. The tester runs the full suite at most once per head.
- Spawn specialists on a model tier alias (`opus`, `sonnet`, or `haiku`), never a
  pinned or dated model ID, so each run gets the latest model of that tier. Pass
  the tier from `model_tiers` in `.agents/workflow/review-policy.yaml`: `opus` for
  the developer and the primary reviewer lens, `sonnet` for the tester, any
  additional reviewer lens, and the communication manager, and `haiku` for the
  GitHub operator and identical-command re-verification. Never use `haiku` for
  review judgment, privacy, pricing, or new checks.
- The coordinator may explicitly select the low-risk fast path only when every
  condition in `.agents/workflow/review-policy.yaml` is satisfied. It covers
  non-behavioral documentation or copy, coverage-preserving test maintenance,
  and isolated presentation changes with no layout or interaction impact. The
  coordinator must name the matching allowed change kind and record its eligibility
  evidence; uncertainty defaults to the standard route.
- A low-risk fast path uses one writer and focused evidence. It requires no
  independent tester or reviewer and does not require installed-runtime verification
  by default. Uncertain eligibility, scope expansion, an unexpected failure, a
  cross-surface consumer, or a runtime dependency escalates the work to standard.
- A standard change requires one independent tester result and one project
  reviewer result. High-risk changes require one tester and two project
  reviewers with distinct lenses, as defined by the review policy.
- Read this file before editing, then inspect the relevant implementation and tests.
- For a bug fix, reproduce the problem when practical and distinguish the observed failure from an inferred cause.
- Keep work scoped to the requested bug or feature. Preserve unrelated changes and avoid opportunistic refactors.
- Add or update tests for behavior changes. Run the smallest checks that cover every
  acceptance criterion, followed by the broader gates required by the selected route.
- Every transfer of work must use the envelope/result shape from
  `.agents/workflow/handoff.schema.json`; the coordinator rejects incomplete or
  stale handoffs.
- Before final handoff, report files changed, exact validation results,
  installed-runtime checks when applicable, review findings and disposition,
  and anything not verified.
- Delivery flows and their standing approvals live in skills; load the skill
  before acting:
  - `reporter-end-to-end` (Pratik explicitly asks to start the Token Meter team
    flow or manage a linked reporter request): `token-meter-intake` and
    `token-meter-github-ops`. It authorizes committing only the scoped files
    so the gates can bind to that exact commit. Once every required gate
    passes on that head with no open finding, it also authorizes pushing a
    dedicated `codex/` branch, the linked pull request, the issue testing
    handoff, and one short Slack reply in the existing thread signed as
    Pratik's agent, for that linked issue and thread only. GitHub owns clone,
    install, and procedural next steps; Slack gets no code or procedural next
    steps. It never includes merge, release, close, label changes, or hosted
    review requests.
  - Pull-request status replies and contributor result acknowledgments, also
    signed as Pratik's agent: `token-meter-github-ops` and
    `token-meter-communication`. Those approvals cover only one non-duplicate
    reply per inspected head or result thread; merges, closes, pushes, review
    requests, and every other action stay separately gated.
- Commits, pushes, pull requests, reviews posted to GitHub, Slack messages,
  releases, and other external side effects require explicit user approval.

## Documentation and Release Hygiene

- README owns installation, primary workflows, trust, updates, uninstall, and troubleshooting. Maintainer internals belong here or in `specs/ARCHITECTURE.md`.
- Update links when documents move; verify relative Markdown links and referenced repository paths before committing.
- Do not maintain a current-state ledger with copied test counts, process IDs, local paths, or installed revisions. Git history and fresh validation output are the evidence.
- Before publishing, review staged files for traces, settings, credentials, logs, caches, generated binaries, `.DS_Store`, `.build/`, and temporary plans.
- Keep `runtime-manifest.txt` authoritative for staged source. New imported runtime files must be covered by its expanded tree and parity checks.
- Target-host claims require target-host evidence. macOS checks do not prove Linux tray or Windows PowerShell/NotifyIcon behavior.

## Change Boundaries

- Bug fixes, documentation, and new features may proceed directly when clearly requested by the user.
- Prefer the smallest complete behavior and retain current semantics outside the requested scope.
- Update tests with implementation. UI-source string assertions are useful but do not replace behavioral tests.
- Keep API payloads bounded and free of local paths or raw exception text.
- Keep Current-session caps separate from machine-wide monthly budgets.
- Preserve the current pricing engine unless pricing behavior is explicitly in scope; model-table edits require exact source evidence and tests.

## Installed Runtime

`./scripts/install` stages files under `~/Library/Application Support/Token Meter/runtime` and manages `com.token-meter.server` plus `com.token-meter.menubar`.

For an agent-led installation, complete the clone and install workflow directly instead of asking the user to copy commands into Terminal. If the sandbox blocks the user-owned Application Support runtime, LaunchAgents directory, or `launchctl`, request only the narrow permission needed and continue after approval. Never use `sudo` or disable macOS security controls.

A healthy handoff reports the installed source commit, dashboard URL, both LaunchAgent states, valid `/health` and `/menubar` responses, source/runtime parity, automatic-start status, and the uninstall command printed by the installer.
