# Evaluating research and simulated strategies

Treat prediction quality, net trading performance and risk as separate outcomes. Preserve the original thesis, evidence timestamp, forecast, model and policy version, horizon and objective exit rules. Later observations and costs belong in separate records.

## Available tools

Use the virtual environment's Python and `scripts/run_module.py` from the checkout. Each module supports `--help`.

| Module | Purpose |
| --- | --- |
| `robinhood_review.background status` | Worker health, research allowance and saved job status |
| `robinhood_review.background decisions EXECUTION_ID` | Durable decision receipts for a run |
| `robinhood_review.background decision-evidence` | Original forecasts and observed or unknown labels |
| `robinhood_review.background decision-evidence --signals` | Accepted and rejected quantitative decisions |
| `robinhood_review.background forward-experiments --bull-bear` | Structured bull/bear shadow study coverage and paired results |
| `robinhood_review.research_audit` | Decision funnel, missing data, operational failures and passes |
| `robinhood_review.judgment_review` | Frozen judgments and declared shadow alternatives |
| `robinhood_review.paired_evaluation` | Paired portfolio replay with chronological boundaries and shared costs |
| `robinhood_review.quant_reference` | Optional independent indicator and simulation checks |

Pass `--data-dir` before a background subcommand when using a separate data directory. Keep exported research and account records inside ignored `private/` or `reports/`.

## Structured bull and bear shadow study

The control applies `paper-judgment-v1` guidance to one frozen public evidence packet. The challenger adds the strongest bull and bear cases, responses to opposing evidence, a check on priced-in expectations, a plausible failure path and observable invalidation. It adapts [TradingAgents' debate](https://arxiv.org/html/2412.20138v7#S4.SS2) and [thesis-review method](https://github.com/TauricResearch/TradingAgents/blob/main/specs/skills/thesis-review/SKILL.md) to one challenger turn.

Each arm receives identical timestamped evidence with the same model, schema, reasoning effort and timeout. Inputs and prompts are fingerprinted before results. One eligible pair can reserve two starts per Eastern day inside the optional research allowance. Live research has priority. Failed arms retain their usage and partial records. The CLI reports token usage after completion. Response acceptance limits cannot impose a hard generation-token spend cap.

Forecast metrics include direction accuracy, return error, gain-probability Brier score, interval coverage and descriptive uncertainty clustered by decision day. The initial stock study uses regular-session cases with a three-session horizon. Its shared replay enters at the next archived five-minute open after both decisions complete and exits at the frozen horizon. Both books use a hypothetical ten percent of available cash per entry, up to three positions, five basis points of slippage per side, and ten or twenty-five basis points of assumed half-spread per side.

Modeled returns include those costs and compare matched-notional SPY, cash and simple stock baselines. Risk estimates require adequate observed marks. Missing bars, incomplete pairs and unobserved outcomes remain explicit. Bar opens are historical price proxies with assumed spreads. Executable historical depth, intraday stop behavior, dividends and taxes are unobserved in this replay.

## Interpreting evidence

Use information available at the original decision timestamp. Keep feature construction and outcome labels distinct, purge overlapping training/test horizons, and choose evaluation rules before viewing forward outcomes. Retrospective experiments may contain selection and survivorship bias. Store dataset provenance and sample sizes with every comparison.

A synthetic passing test verifies a code path. A completed worker verifies execution. Comparative investment value requires subsequent untouched outcomes and adequate independent samples. A profitable trade or rising rejected stock alone cannot establish reasoning quality. Policy deployment requires separate independent review. Training, reinforcement learning and automatic policy promotion are outside the initial starter configuration.
