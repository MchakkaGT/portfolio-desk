# Background worker setup

Start with your own connected account, an empty local ledger and a reviewed data path. The worker opens its own official read-only Robinhood connections and saves results locally. The program requires the computer to be awake, online, and signed in with access to its Codex authentication.

## Try a foreground worker

From an activated virtual environment in this checkout, run the command below. Use the explicit virtual Python path if your environment is not activated.

```sh
python scripts/run_module.py robinhood_review.background --data-dir private serve --intraday monitor
```

This starts scheduled research and lightweight monitoring with new automatic paper entries disabled. Research consumes your Codex allowance. Choose your watchlist and research budget before starting. `--duration 300` limits a trial to five minutes. The dashboard and worker must point to the same data directory.

```sh
python scripts/run_module.py robinhood_review.background --data-dir private status
python scripts/run_module.py robinhood_review.background --data-dir private intraday-status
python scripts/run_module.py robinhood_review.background --data-dir private log EXECUTION_ID
```

## Windows Task Scheduler

The registration script uses paths supplied by the installer. Start with the virtual environment's `pythonw.exe`, your checkout as `Runtime`, its `private` folder as `DataDirectory`, and your own native Codex executable. If your Codex command is a wrapper, provide the native `.exe` used by your installation. Keep that runtime writable only by trusted users.

Run from PowerShell after installing dependencies and connecting your own accounts.

```powershell
$repoRoot = (Resolve-Path .).Path
New-Item -ItemType Directory -Force -Path (Join-Path $repoRoot 'private') | Out-Null
$codexPath = (Get-Command codex.exe -ErrorAction Stop).Source
.\scripts\register_background.ps1 `
  -Runtime $repoRoot `
  -DataDirectory (Join-Path $repoRoot 'private') `
  -Codex $codexPath `
  -Python (Join-Path $repoRoot '.venv\Scripts\pythonw.exe') `
  -Intraday monitor
```

Registration explicitly creates or updates the task named `Portfolio Desk Background` for the signed-in user. It starts at logon and checks again every two minutes. Inspect an existing task with this name before reusing it. One task owns a ledger. The lightweight worker generates its internal jobs from the versioned schedule and uses separate worker processes, durable job state, leases, bounded retries and transactional writes.

## Schedule defaults

| Workflow | Default Eastern times |
| --- | --- |
| Paper Lab | Weekdays at 10:30, 13:30 and 15:30 |
| News and earnings | Weekdays at 09:00, 13:00 and 18:00 |
| Weekly review | Friday at 18:30 |
| Intraday probe | Five-minute intervals during supported regular sessions |
| Extended monitoring | Optional supported nonregular sessions and a deterministic 01:00 checkpoint |

Review `deployment/desktop_tasks.json` and the supported market windows before changing these defaults. News and earnings use independent jobs. Recurring runs require fresh inputs and retain failed or expired states. Sleeping through a market window leaves a visible gap. An old slot cannot reproduce the original market.

## Autonomous virtual entries

Review the read-only allowlist, validator, sizing and exit behavior. Run the synthetic lifecycle checks in `scripts/health_check.py --tests --skip-codex-cli`, then verify your own connection with `scripts/health_check.py --live`. A successful fixture establishes implementation behavior. Your own market-data and unattended execution checks remain necessary.

Once reviewed, the foreground worker accepts `--entry-policy market-and-earnings-v3 --intraday trade`. The registration script accepts the corresponding `-EntryPolicy market-and-earnings-v3 -Intraday trade` arguments. Add `--extended` or `-Extended` only after checking provider coverage and fresh executable quotes for the relevant securities. These switches enable local simulated entries.

Keep the configured policy and original exit rules in each prediction. A model-usage outage leaves research requests deferred with durable reasons. Monitoring and predefined management continue independently where market data is available. The model budget is a local call allowance, and the provider may impose additional usage limits.

## Diagnostics and recovery

`background enqueue-check TIMEZONE_AWARE_ISO` requests a diagnostic in the existing queue. `--live-entry` uses labeled fixture reasoning and observed prices in an isolated test ledger. Review stock and option outcomes separately. A rejected quote or incomplete call cannot establish a successful fill.

Inspect `background status` and `background log EXECUTION_ID` after the first unattended run. Verify saved local receipts. Retry a recoverable job only within its original valid window after inspecting what already committed. Changing the code in this public checkout does not update a separately staged runtime automatically.

macOS users can run the foreground worker and arrange their own service lifecycle. The included registration script targets Windows. Share code between machines with Git and move private records through separate private backups. Stop the old worker before moving authoritative data to another computer.
