# Marlow Event Desk
[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/Poorya0128/quiet-fleet/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/Poorya0128/quiet-fleet/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Marlow Event Desk is a quiet paper-trading bot for binary prediction
contracts on predicted.gg. It scans open Polymarket contracts, picks
the quiet side of a contract that is very likely to resolve its way,
and builds the position in small slices so it does not move the price.
It then holds, re-checks the market on a slow clock, and only acts
again when the contract stops passing its filters.

## Run it

The sandbox entrypoint is `main.py`: it copies `PREDICTED.json` to
`/output/PREDICTED.json`, byte-identical on every run. The live bot
runs on your own machine with Python 3.13:

    CT_API_KEY=... python3 -m bot.fleet

Keys live outside the repository, in a mode-600 env file. No secret
is ever committed here.
