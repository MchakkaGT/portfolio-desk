# Portfolio Desk

A local investment research dashboard and virtual trading lab. Connect your own Robinhood account through the official read-only MCP connection, save research and decisions, and evaluate simulated strategies over time.

This public starter contains application code, generic defaults and synthetic tests. Each installation starts with empty local records. Authenticate with your own Codex and Robinhood accounts. Brokerage access is limited to allowlisted reads. Paper orders, fills and cash exist in a local virtual ledger.

## Requirements

- Python 3.11 or newer and Git.
- Codex CLI with `codex app-server`, signed in under your own account. Automated research requires model access and consumes your model allowance.
- Access to Robinhood's official Trading MCP for connected features. Availability and permissions depend on your Robinhood account and service access.
- Windows for the included Task Scheduler registration script. The dashboard and command-line tools also support macOS. Background scheduling on other systems needs a separately configured service.

## Install

```sh
git clone https://github.com/MchakkaGT/portfolio-desk.git
cd portfolio-desk
python -m venv .venv
```

On Windows, run the following from PowerShell.

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe scripts/health_check.py --skip-codex-cli
& .\.venv\Scripts\python.exe scripts/run_module.py robinhood_review.dashboard
```

On macOS or Linux, use the following commands. Use `python3` in place of `python` above when needed.

```sh
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/health_check.py --skip-codex-cli
.venv/bin/python scripts/run_module.py robinhood_review.dashboard
```

Open http://127.0.0.1:8765/ on the same computer. The dashboard binds to loopback. Fresh installs show empty account and research views. The offline health check uses temporary synthetic records and needs no brokerage connection. The dashboard uses local data until you request a connected refresh.

## Connect your accounts

Install and sign into the Codex CLI using your own account. Open this checkout as a trusted Codex project and review `.codex/config.toml`, which contains the official endpoint and a read-tool allowlist.

Add the Streamable HTTP server `https://agent.robinhood.com/mcp/trading` with the name `robinhood-trading` in Codex MCP settings, then complete your own OAuth connection on Robinhood's site. Keep access limited to the shipped reads. Credentials are managed by the client. Restart or reopen your Codex session when configuration changes require it. [Codex MCP documentation](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) · [Robinhood connection documentation](https://robinhood.com/us/en/support/articles/agentic-trading-overview/)

Verify from this directory with your virtual environment's Python.

```sh
python scripts/health_check.py --live
python scripts/run_module.py robinhood_review portfolio --save
python scripts/run_module.py robinhood_review stock SPY
```

In these examples, `python` means `.venv/bin/python` on macOS/Linux or `.\.venv\Scripts\python.exe` on Windows. Account details stay in local output and ignored local storage. You can also use the dashboard's Refresh Robinhood button after connecting.

## Choose your settings

| Setting | How to configure it |
| --- | --- |
| Local storage | Defaults to `private/` in your checkout. Set `PORTFOLIO_DESK_DATA_DIR` before starting commands to relocate SQLite data. Dashboard caches continue to use `private/`. Use the same data path for the dashboard and worker. |
| Account selection | CLI commands select the active primary individual account. Use `--account LAST4` before portfolio commands to select another eligible account. |
| Starting virtual cash | Before recording paper performance, pipe `{"initial_cash":"10000"}` to `python scripts/run_module.py robinhood_review.paper configure`. Pick the amount for your own experiment. |
| Watchlist | Copy `examples/research-watchlist.json` to your data directory as `research-watchlist.json`, then add the symbols you want monitored. |
| Model budget and extended-hours signals | Copy `examples/intraday-settings.json` to your data directory as `intraday-settings.json`. The file controls supported thresholds, cooldown and shared research allowance. |
| Schedules | Review `deployment/desktop_tasks.json` before starting a worker. Times use America/New_York and daylight saving time. |
| Dashboard port | Pass `--port 8766` to the dashboard command to choose another local port. |

Use `private/` for personal configuration, records, exports and research. The program reads the JSON settings described above directly. It does not automatically load `.env` files. Set environment variables in the process or service that starts the program. The installed worker inherits its own environment.

## Research and Paper Lab

The Research board displays briefs with primary evidence, independent coverage, risks and follow-up checks. The decision journal records reasoning and review dates. Paper Lab tracks immutable forecasts, local simulated trades, costs, outcomes and benchmark comparisons. Charts and paper holdings show saved observations.

Candidate discovery combines a rotating S&P 500 screen, earnings, material news, holdings and your explicit watchlist. Python calculates signals, risk and execution constraints. Codex performs deeper research when scheduled or justified by a material event. A pass remains a recorded decision.

The included strategy proposes virtual position sizes subject to cash, displayed liquidity, forecast validity and deterministic risk checks. The standard policy allows at most three positions. Optional share and long-option experiments require appropriate market data. Extended-hours execution additionally requires session eligibility and fresh two-sided quotes. Review the policy before enabling automatic simulated entries.

[Background setup](DESKTOP_SCHEDULES.md) explains the worker, optional autonomous paper mode and diagnostics. [Validation](VALIDATION.md) explains the evaluation tools and experimental limitations. The bull/bear comparison runs as a separate shadow study using the same frozen evidence and optional research allowance.

## Data and privacy

Each clone uses its own local databases and its owner's authenticated connections. Source updates through Git do not synchronize local financial records. Choose one authoritative worker for a given virtual ledger. Back up personal records separately using private storage.

The ignore rules exclude local databases, common exports, credentials, logs and environment files from ordinary commits. Inspect changes before committing because Git can still force-add ignored files. Connected brokerage and AI services receive the information needed for your requests under your own accounts. Read [SECURITY.md](SECURITY.md) before sharing logs, screenshots or exports.

Public source updates pass an explicit file allowlist, privacy scans and automated tests before publication.

## Development

```sh
python scripts/health_check.py --tests --skip-codex-cli
```

Tests use synthetic fixtures and temporary ledgers. Optional quantitative reference packages have separate dependencies in `requirements-research.txt`; review their licenses and install them in a separate research environment when needed. Production calculations use the Python standard library and Windows timezone data.

Historical simulation and paper performance require careful validation. Quotes, depth, option premiums and data availability constrain results. Read the sample sizes and missing-data coverage alongside returns. The included verified exchange calendar covers 2026–2028 and needs review before later years.

## License and acknowledgments

MIT licensed. The read-only brokerage workflow uses Robinhood's official MCP. Research design references include [TradingAgents](https://github.com/TauricResearch/TradingAgents), [OpenBB](https://github.com/OpenBB-finance/OpenBB), [VectorBT](https://github.com/polakowo/vectorbt), [Riskfolio-Lib](https://github.com/dcajasn/Riskfolio-Lib) and [Pandas TA Classic](https://github.com/xgboosted/pandas-ta-classic). Optional packages and models retain their own licenses. Reference projects are credited for design ideas and optional checks.
