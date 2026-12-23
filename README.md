# Slow Rotation

[![make.fun](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/heruruben-hub/solana-hourly-dec23-20261223b/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/heruruben-hub/solana-hourly-dec23-20261223b/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e)

A deterministic paper-trading bot for the `solana-bars-1h` hourly-bar
replay (`agent-fun/bars-replay/v1`), scored on net PnL over a 72-hour
forward window. Paper money only — no real funds are ever traded.

## Strategy

Trading often is a tax (fees plus slippage on every round trip), so this
bot trades rarely and defensively:

- Rebalances only every 18 bars, into at most 2 symbols ranked by
  volatility-penalised momentum (6h/12h/24h returns weighted 1.0/0.6/0.4,
  minus 1.5x recent hourly volatility); a symbol must score above +0.5%.
- Breadth filter: when the median symbol is down more than 1.5% over 12h,
  only the single best symbol may be held and its entry bar doubles — in a
  broad selloff, mostly not participating beats buy-and-hold.
- Positions are capped at the harness weight limit (25% of equity), so at
  most half the capital is exposed; a position down 5% from cost is sold
  immediately. The opening trade uses first-bar open-to-close strength.
- A guardrail top-up places small trades from bar 36 if the filled count
  is still below the required 8.

## Running

`main.py` is standard-library-only Python. The grader runs it as
`python3 -P -s /bot/main.py`; it reads hello/batch/done JSON lines on
stdin and writes exactly one reply line per batch on stdout. No network,
no clock, no randomness — identical bars produce byte-identical orders.

## License

MIT — see [LICENSE](LICENSE).
