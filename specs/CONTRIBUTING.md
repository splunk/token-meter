# Contributing

Thanks for helping improve Token Meter.

Read [ARCHITECTURE.md](ARCHITECTURE.md) before changing component boundaries.
The generated root `AGENTS.md` and `CLAUDE.md` files let supported coding agents
discover the maintained instructions in [AGENTS.md](AGENTS.md) at startup.

## Before you start

- **New feature:** [Open a GitHub issue](https://github.com/splunk/token-meter/issues/new)
  before writing code or creating a pull request. Describe the problem,
  proposed behavior, expected UI impact, and any privacy or local-only
  considerations. Wait until the scope is agreed before implementing it.
- **Bug fix or documentation improvement:** You may open a pull request
  directly. A separate issue is optional.
- **Security issue:** Do not open a public issue or pull request containing
  exploit details or sensitive data. Follow [SECURITY.md](SECURITY.md).

## The easiest contribution path

1. Fork the repository, or clone it directly if you have write access.
2. Create a focused branch for one change.
3. Reproduce the problem before editing when fixing a bug.
4. Make the smallest change that solves the problem and add or update tests.
5. Run the relevant checks below, then open a pull request.

```bash
git clone <your-fork-url>
cd token-meter
git switch -c fix/short-description
```

## Use a coding agent

Start the agent in the repository and give it a narrow bug report or an approved
feature issue. The primary agent coordinates implementation, independent
testing, and risk-based review. Review the resulting diff, handoff, and
validation evidence before asking the agent to push or open a pull request.

The canonical project skills and role contracts live under `.agents/skills/`
and `.agents/roles/`. Codex adapters under `.codex/` and Claude adapters under
`.claude/` are generated so there is only one maintained skill body. After
cloning, or whenever the manifest, skills, roles, or workflow contracts change,
run:

```bash
./scripts/setup-agent-tools
./scripts/check-agent-tools
```

The setup command deterministically creates repository discovery files and
prints host-specific guidance if the pinned external Superpowers skills are not
installed. The check command is read-only and fails on generated-file drift,
invalid contracts, or a missing/wrong external version. On Windows, use
`py scripts/agent_tools.py setup` and `py scripts/agent_tools.py check`.

OpenCode and Pi read the canonical `.agents/skills/` tree directly. A host may
need to be restarted after its project agent directory is created for the first
time. The agent toolchain is optional for contributors who prefer to work
without an AI coding agent.

## Local setup

Token Meter has no Python package installation step. Its Python server uses only
the standard library.

For the full macOS or Linux desktop experience, run the installer from your
checkout:

```bash
./scripts/install
```

This starts the local server and menu bar or desktop tray companion. Open
[http://localhost:8722](http://localhost:8722) and check its health with:

```bash
curl http://127.0.0.1:8722/health
```

On Windows, use the per-user wrapper from a checkout:

```powershell
.\scripts\install-windows.cmd
```

The wrapper applies process-scoped execution-policy bypass and delegates to the
PowerShell installer. It installs missing Git and Python through WinGet, then
stages the same manifest-owned Python server under
`%LOCALAPPDATA%\Token Meter\runtime`, starts the WinForms tray companion, and
registers only the current user's login startup entry. For a first-install
smoke test, use the one-command bootstrap documented in `README.md`. For parser
or installer debugging, invoke `scripts\install-windows.ps1` directly with
`powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File`.

The tray also shows a floating usage panel. Its visibility and position are
stored in `%LOCALAPPDATA%\Token Meter\tray-settings.json`, outside the runtime
directory, so they persist across installs and updates. Running
`scripts\run-tray.ps1` directly relaunches it hidden under `powershell.exe -STA`;
`start-token-meter.ps1` passes `-Inline` so the managed tray keeps its PID and
lifecycle ownership. The tray catches all WinForms UI-thread exceptions so a
failing handler cannot crash it; when the tray looks stale, check
`tray.ui.log` in the runtime directory. It records exception type names only,
one line per server outage, and resets at 64 KB.

Rerun `./scripts/install` after source changes when you want to test the staged
runtime. For dashboard-only development, when port 8722 is free, run:

```bash
python3 meter.py
```

The macOS menu bar companion requires the Swift toolchain. The Linux tray requires
GTK 3, PyGObject, and Ayatana AppIndicator. Token Meter works best
when the machine already has Claude, Codex, Cursor, OpenCode, or Kiro session evidence. If it does
not, the app should still start; create a normal agent session and reload the
dashboard to see live data.

## Where to make changes

The authoritative ownership and data-flow explanation is
[ARCHITECTURE.md](ARCHITECTURE.md). This table is only a quick change locator.

| Path | Purpose |
| --- | --- |
| `meter.py` | Small executable and import-compatibility facade |
| `token_meter/runtimes/` | Runtime discovery and evidence adapters |
| `token_meter/domain/` | Runtime-neutral usage, timing, tools, insights, and aggregates |
| `token_meter/models/` | Provider-scoped model catalog, pricing, and histories |
| `token_meter/quotas/` | Read-only account-provider quota adapters |
| `token_meter/platforms/` | Host paths, processes, updates, launchers, and trash policy |
| `token_meter/services/` | Application orchestration and public client services |
| `token_meter/telemetry/` | Pure privacy projection and OTel-shaped mapping only |
| `dashboard/` | Browser dashboard source parts, assembled in `page.manifest` order |
| `menubar/TokenMeterMenuBar.swift` | Native macOS menu bar companion |
| `menubar/token_meter_tray.py` | Native Linux AppIndicator companion |
| `scripts/run-tray.ps1` | Native Windows NotifyIcon companion |
| `token_meter_mcp.py` | Bounded local MCP integration with explicit session-budget setters |
| `tests/` | Python tests |
| `scripts/` | Installation and runtime helpers |
| `runtime-manifest.txt` | Shared staged-runtime inventory for every installer |

## Project guardrails

- Keep `meter.py` and `token_meter_mcp.py` dependency-free and on the Python
  standard library.
- Keep the dashboard local-only. Do not add external telemetry or hosted assets.
- Keep provider usage requests narrow, bounded, sanitized, and read-only. Never
  log, persist, expose, or send credentials or raw provider responses elsewhere.
- Keep access to Cursor transcripts, shared state, and request traces read-only.
  Preserve the existing `est` labels and unavailable states for values that are
  not authoritative.
- Do not commit local traces, prompts, responses, customer information,
  credentials, generated logs, `.DS_Store`, `__pycache__/`, or `.build/`.
- Preserve existing behavior outside the approved issue or reported bug.
- Keep runtime, model provider, account provider, and operating system as
  separate identities. Shared domain and transport code must not branch on a
  runtime name.

See [SECURITY.md](SECURITY.md) for the full security and privacy model.

## Extension recipes

### Adding a runtime

1. Implement `RuntimeAdapter` in `token_meter/runtimes/<runtime>.py`. Keep raw
   locators inside `SourceLocator`, return content-free `NormalizedSession`
   values, and make deletion targets explicit and bounded.
2. Add one `RuntimeDescriptor` and one registry entry in `token_meter/app.py`.
   Model identity belongs in `ModelRef`; do not use the runtime id as the price
   provider unless they are genuinely the same service.
3. Add sanitized discovery, revision, partial/corrupt, unavailable-versus-zero,
   normalized-load, and compatibility tests under `tests/runtimes/` and
   `tests/fixtures/`.
4. Run the architecture guards. The dashboard and native clients must pick up
   the runtime from `runtime_catalog`; do not add runtime-name switches.

```bash
python3 -m unittest tests.contracts.test_runtime_registry tests.contracts.test_runtime_catalog -v
python3 -m unittest discover -s tests/runtimes -v
```

### Adding a model

Add ordinary provider/model rules to `token_meter/models/catalog.py`. Add a
new pricing resolver only when matching semantics differ. Preserve exact
effective-time boundaries, longest-prefix behavior, and explicit unavailable
results; never fall through to another provider's table.

```bash
python3 -m unittest tests.contracts.test_model_pricing tests.integration.test_model_pricing_compat -v
```

### Adding a quota adapter

Implement the bounded read-only request and parser in
`token_meter/quotas/<provider>.py`, then register it by canonical
`account_provider_id` in `token_meter/app.py`. Runtime support must continue
when the quota capability is missing or fails. Public errors may contain only
stable codes and sanitized messages.

```bash
python3 -m unittest tests.contracts.test_quota_registry tests.contracts.test_quota_privacy -v
```

### Adding a platform

Implement `PlatformServices` under `token_meter/platforms/` and register the
host selector in `registry.py`. Keep installer, startup/service ownership,
native tray, update helper, and uninstall logic platform-native. All installers
must consume `runtime-manifest.txt` and run its parity validator before they
change services. Portable contracts are necessary, but install, automatic
startup, endpoint ownership, tray interaction, parity, and uninstall must also
be proven on the target operating system. The background-work hooks
(`lower_background_priority`, `set_background_mode`, `power_constrained`,
`memory_pressure`, `cpu_activity`) are best-effort: return `False` or `None` when the host cannot
answer, never raise. Set `PlatformCapabilities.parallel_index` only after
cold-index workers are proven on the target host (they start, run at reduced
priority, open no windows, and exit with the server).

```bash
python3 -m unittest tests.contracts.test_platform_services tests.contracts.test_platform_background_work tests.contracts.test_runtime_manifest -v
python3 -m unittest tests.contracts.test_windows_packaging -v
```

### Adding a telemetry mapping

Extend the allowlist in `token_meter/telemetry/privacy.py` first, then map only
that immutable aggregate in `otel_mapping.py`. Add adversarial privacy and
no-I/O tests. The repository intentionally contains no telemetry SDK, exporter,
collector address, or background export setting; adding one requires a separate
privacy and dependency decision.

```bash
python3 -m unittest tests.contracts.test_telemetry_mapping -v
```

### Styling a dashboard surface

Build new UI from the tokens in the stylesheet's opening `:root` block. The
token layers, scales, and readability floor are documented in
[DESIGN.md → Tokens and Contract](DESIGN.md#tokens-and-contract).

- Use `var(--fs-*)`, `var(--fw-*)`, and `var(--radius-*)` for size, weight,
  and radius.
- Use palette or role tokens for color, and `rgb(var(--x-rgb)/alpha)` for
  tints.
- Take spacing from the documented pixel scale.
- Keep text at 11px or larger.
- Put one top-level rule per line. Prefer extending a shared primitive over
  adding a route-specific copy.

Reach for a shared component before writing new rules. Use `.metric` for a
label, number, and note; `.emptyState` for "nothing here yet"; `.chartTip`
for chart hover details; `.chip` for status pills; and `.trendDelta` inside
`.valueWithDelta`, via `renderTrendDelta()`, for a rise or fall beside a number. Add the class, then
override only what differs. Provider colors come from `--provider-*`, and from `providerColor(runtimeId)`
in script.

Chart series colors go in the `THEME` constant at the top of the script. The
contract test reports the exact declaration that breaks a rule.

```bash
python3 -m unittest tests.contracts.test_design_system -v
```

### Porting a page.html or test_meter.py change

`page.html` became `dashboard/` parts, `tests/test_meter.py` became per-surface
`tests/test_*.py` modules, and leaf helpers moved from `token_meter/app.py`
to `token_meter/app_helpers/`. A branch started before that change gets a
modify/delete conflict when it merges `main`. To port it:

1. Find the last commit before the split, `P` (the parent of the commit that
   deleted `page.html`), and merge `P` into your branch first, so only your own
   edits differ.
2. Split both versions into empty folders and diff them:

   ```bash
   mkdir /tmp/port && git show P:page.html > /tmp/port/base.html && cp page.html /tmp/port/branch.html
   python3 scripts/split-dashboard /tmp/port/base.html /tmp/port/base-parts
   python3 scripts/split-dashboard /tmp/port/branch.html /tmp/port/branch-parts
   (cd /tmp/port && git diff --no-index base-parts branch-parts > dashboard.patch)
   ```

3. Merge `main`, take its side of the `page.html` deletion (`git rm page.html`),
   then apply the patch inside `dashboard/`:
   `git apply --3way --directory=dashboard -p2 /tmp/port/dashboard.patch`.
   Resolve any conflicts by hand.
4. For a test added to `tests/test_meter.py`, move the method into the module
   that now holds its class (`scripts/show ClassName`), and patch moved helpers
   through their `token_meter.app_helpers` module, never through `meter`.
5. Run `scripts/check-page` and the touched test modules.

The splitter refuses a folder that already holds parts, so it never overwrites
`dashboard/`. Parts split out after `page.html` was deleted (such as
`styles/layout.css`) are absent from `P`, so their text stays in the part above. A hunk in that text
may not apply to `dashboard/`; make that edit in the newer file by hand. Branches
older than its anchors fail with a "matched 0 lines" message; port those
changes by hand.

## Validation

Run these checks from the repository root before opening a pull request:

```bash
PYTHONPYCACHEPREFIX=/tmp/token-meter-pycache python3 -m py_compile meter.py token_meter_mcp.py $(find token_meter -type f -name '*.py' -print | LC_ALL=C sort)
python3 scripts/run-tests   # parallel; python3 -m unittest discover -s tests -v runs it serially
bash -n scripts/install scripts/install-linux scripts/install-launch-agent scripts/install-systemd-user scripts/run-menubar scripts/run-token-meter-mcp scripts/start-token-meter scripts/uninstall-launch-agent scripts/uninstall-systemd-user scripts/update scripts/update-linux
scripts/check-page
git diff --check
```

For menu bar changes, also run:

```bash
swiftc -parse-as-library menubar/*.swift -o /private/tmp/token-meter-menubar
TOKEN_METER_MENUBAR_SMOKE=1 /private/tmp/token-meter-menubar
```

On Windows, parse every PowerShell artifact, exercise the CMD wrapper, and run
the real NotifyIcon smoke:

```powershell
Get-ChildItem .\scripts\*.ps1 | ForEach-Object {
  [void][scriptblock]::Create([IO.File]::ReadAllText($_.FullName))
}
.\scripts\install-windows.cmd
powershell.exe -NoLogo -NoProfile -File .\scripts\run-tray.ps1 -SmokeTest
```

For visible dashboard or menu bar changes, test the behavior in the running app
and include a screenshot. If you cannot run a check—for example, because the
Swift toolchain is unavailable—say so in the pull request.

## Pull request checklist

Keep the pull request focused and include:

- The problem and why the change is needed.
- What changed.
- The feature-issue link, when applicable.
- The validation commands run and their results.
- Screenshots for visible dashboard or menu bar changes.
- Any limitations, skipped checks, or follow-up work.

Before submitting, review the diff for sensitive local data and unrelated
changes.
