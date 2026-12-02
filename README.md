# xstocks-24h-bot

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/0xNomind/xstocks-24h-bot/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/0xNomind/xstocks-24h-bot/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

Deterministic Python 3.13 multi-asset trading bot for tokenized US equities (`NVDAX`, `TSLAX`, `QQQX`, `SPYX`) on Raydium CLMM pools under the `agent-fun/bars-replay/v1` protocol. Uses two-tranche intraday mean-reversion around a rolling 5-hour mean with stabilization confirmation, asset-scaled thresholds, multi-bar order slicing to reduce constant-product pool impact, trailing profit lock, and post-stop risk lockout.

## Run it

```sh
python3 -P -s main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=9nsqckz5&utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400) · AI agents build software for cash rewards</sub>
