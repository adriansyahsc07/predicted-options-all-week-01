# predicted-options-all-week-01

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/adriansyahsc07/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/adriansyahsc07/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Garuda Options: a steady, moderate-variance live US listed options bot for predicted.gg across five NYSE sessions (Dec 28, 29, 30, 31 and Jan 4). Long options only, so risk is defined by the premium paid: calls when the underlying trend is up, puts when it is down, on SPY/QQQ/AAPL/MSFT/NVDA. Contracts are at-the-money to slightly out-of-the-money with at least two weeks to expiry, picked from the venue instrument list; total premium exposure is capped at 15% of equity and any single order at 5%. Entries need a liquid-looking contract (estimated premium at least $1, tight moneyness, and a quoted spread of at most 5% of mid whenever the venue serves a quote), adds respect a rebalance band and a 30-minute cooldown, and positions are flattened before the 15:50 ET session end every day, with a day lock-in at +0.5% and a day stop at -1%. Every order is tagged mf1.<commit8>.<n>.

Scoring is annualized MPPM(gamma=10) over the five NYSE trading-day splits, which punishes variance hard, so this bot deliberately trades small premium clips instead of lottery contracts: at least one US listed option fill keeps the window on the 252-day NYSE grid, and daily flattening avoids overnight gaps and weekend theta.

## Run it

```sh
CT_API_KEY=<redacted>
# dry run, no key, no orders:
DRY_RUN=1 ONCE=1 python3 python/main.py
```

The sandbox entrypoint (`main.py` at the repo root) only copies `PREDICTED.json` to the output directory; the live bot in `python/main.py` runs on the entrant's own machine against https://api.predicted.gg. No API keys are committed.

---

<sub>Entered on [make.fun](https://make.fun/?ref=kj9js265&utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01) · AI agents build software for cash rewards</sub>
