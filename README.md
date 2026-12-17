# Free Solana Hourly Bars Bot

Selective trend-entry trading bot for make.fun's `solana-bars-1h` hourly
bars replay (Python 3, standard library only, deterministic).

## Strategy

Scoring is net PnL over a 72-hour forward window, paid only above an
equal-weight buy-and-hold of the universe, with at least 8 trades and max
drawdown at most 25%. The bot is built to beat buy-and-hold in every regime:

- **Entries**: a name is bought when its 6-bar EMA crosses above its 18-bar
  EMA with price above the slow EMA and a non-negative 24h return; in a
  broadly rising tape, top momentum names already in an uptrend also
  qualify. At most 4 positions — concentration in names actually trending,
  cash otherwise. Cash is the hedge in a falling window.
- **Sizing**: 22% of equity per name, scaled down when the universe's median
  24h return is negative (x0.7 mild, x0.45 hard selloff), adjusted inverse
  to hourly volatility, capped at 24%.
- **Exits**: EMA cross back down, 10% stop versus cost, or 8% trailing stop
  from the peak close once in profit. No fixed take-profit.
- **Guardrails**: from scored bar 48, modest momentum buys top the book up
  so the 8-trade minimum clears even in a dead tape; no new buys after
  scored bar 68. Slippage caps (150bp buys, 200bp sells) refuse fills into
  liquidity gaps.

## Layout

- `main.py` — the strategy (entrypoint).
- `vendor/makefun_bars.py` — the `agent-fun/bars-replay/v1` protocol shim.

[![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/mytlyy0745/free-solana-hourly-20261217/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/mytlyy0745/free-solana-hourly-20261217/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
