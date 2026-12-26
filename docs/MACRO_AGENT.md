# Agent 4: Macroeconomics

Read-only. It has no code that can send an order. All commands: `python macro_cli.py --help`.

## How it is connected to the trading team
`main.py` runs it in every cycle next to the news agent. It gives the orchestrator a bias from -1 (dollar) to +1 (euro):

| Part | Weight | Full strength at |
|---|---|---|
| 3-month change in the euro area minus US 2-year yield gap | 50% | 0.50 points |
| 6-month change in the ECB minus Fed rate gap | 25% | 0.50 points |
| VIX against its 3-month average (fear favours the dollar) | 25% | 50% above or below |

The orchestrator uses it as a **brake only**. Opposing strength = bias x confidence:
- below `macro.veto_strength` (0.30): confidence is cut by that share
- at or above it: the trade becomes HOLD

It can never create, flip or strengthen a trade, and the AI cannot undo its HOLD. If data is missing or out of date it has
no effect, and the report says so. (The news calendar is different: if that is missing, trades are vetoed.)
Turn it off with `macro.enabled: false`.

## Does the signal predict EUR/USD?
**Not shown.** `python macro_cli.py backtest`, run on 26 December 2026 with data from December 2004:

| Days ahead | t-statistic | Right direction when strong | Error vs "no change" | Beats "no change" |
|---|---|---|---|---|
| 5 | 1.65 | 51.9% | 1.001 | no |
| 20 | 1.50 | 52.6% | 1.012 | no |
| 60 | 1.35 | 57.2% | 1.024 | no |

A t-statistic above 2 would suggest more than luck. This is why it may only hold trades back. The weights are judgement,
not estimates. Do not give it a vote in the orchestrator without new evidence.

## Data
FRED, ECB, World Bank, IMF and BIS. No keys. Saved in `data/macro/` and reused for 12 hours. Every figure carries its source and
period. A failed download uses the last saved copy, marked as such, or shows as not available. Figures are the latest
revision, not what was known on the day, which flatters any backtest.

## Asking questions
`python macro_cli.py ask "..."` needs `llm.provider` in `config.yaml`. It sends the AI your research rules
(`macro/prompts/rules.md`), the matching sections of `macro/prompts/reference.md`, and the downloaded data. It then lists every
figure in the answer that is not in that data, so you can check it. It has no web or paper search, so literature reviews are
from the model's memory.

## OpenBB Workspace
Run `python macro_cli.py serve`, then add `http://127.0.0.1:6910` as a custom backend (data connector) in OpenBB Workspace. It
listens on your computer only. The same address in a browser shows the dashboard.

## Models
`macro/toolkit/` holds the code from Appendices B, C and D of the reference, unchanged. Results of `debt`, `shock` and the
inflation scenarios are model scenarios, not forecasts.
