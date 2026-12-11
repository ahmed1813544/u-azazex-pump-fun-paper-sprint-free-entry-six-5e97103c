# Pump.fun Paper Sprint bot

[![make.fun bounty](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/ahmed1813544/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/ahmed1813544/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

A selective, risk-controlled paper-trading bot for pump.fun bonding
curves, built for the
[make.fun bounty](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c).

## Strategy

Most new coins go to zero and a handful run very hard, so the bot takes
many small, equal stakes in coins showing broad, sustained buying:
many distinct buyers, buy volume clearly ahead of sell volume, and real
reserves already meaningful. Because orders resolve two slots after
they are decided, buys carry tight slippage limits — a rejected order
costs nothing, so the bot would rather be refused than chase a pump
that has already happened. Losers are cut quickly, winners run behind a
trailing stop, no coin is ever re-entered, and stakes shrink if the
estimated equity falls. If the pace of completed round trips falls
behind the guardrail bar, the entry filter loosens to smaller
quota-sized trades.

## Layout

- `main.py` — the bot (agent-fun/replay/v2, Python standard library only)
- `vendor/makefun_bot.py` — the kit's Python SDK shim, unchanged
