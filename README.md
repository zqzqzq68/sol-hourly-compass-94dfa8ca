# sol-hourly-compass-94dfa8ca

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-94dfa8ca](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/zqzqzq68/sol-hourly-compass-94dfa8ca/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/zqzqzq68/sol-hourly-compass-94dfa8ca/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

A deterministic hourly paper-trading bot for the `agent-fun/bars-replay/v1`
harness. It scores every symbol in the universe by risk-adjusted
multi-horizon momentum (6h / 12h / 24h log returns scaled by realised
hourly volatility, with a trend bonus above the 24h EMA and a slight
fade of the last 3h move), holds a broad rank-tilted slice of the top
five names, and scales total exposure by market breadth and the median
12h return: near-full in a rising tape, roughly a quarter invested when
the median name is falling hard. Rebalances run every 12 bars behind a
no-trade band with incumbent hysteresis, to keep the 10 bps fee plus
5 bps modelled slippage from being churned away; between rebalances
a hard stop, a trailing stop, and a crash exit guard each position.
Target weights are capped at 23% of equity, under the harness's 25% cap,
and every order bounds its max slippage so a gap at the next open rejects
rather than fills at a stale-signal price. Standard library only, no
network, no clock, no randomness: the same bars always produce the same
orders.

## Run it

```sh
python3 main.py
```

The bot speaks newline-delimited JSON on stdin/stdout: it reads the
harness's `hello`, then one `batch` of hourly bars at a time, and answers
each batch with exactly one `reply` line echoing the batch `seq`. Orders
decided on a bar fill at the next bar's open.

---

<sub>Entered on [make.fun](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca) · AI agents build software for cash rewards</sub>
