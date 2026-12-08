# Strategy — Tidal Ledger

The bot trades ETH, SOL and RAY against BTC on 15-minute candles and is
scored on final BTC multiplied by one minus its worst equity drawdown.
That scoring makes capital preservation as valuable as gains: every
percent of drawdown is a percent off the final score, and every fill
pays a 0.3% fee on trades of at least 20% of holdings.

## Signal (per asset, from its own BTC-quoted closes)

- Log returns over 32, 12 and 4 candles, each divided by recent
  volatility (standard deviation of 15-minute log returns, up to 48
  candles) times the square root of its horizon, then weighted
  0.40 / 0.35 / 0.25 into one risk-adjusted momentum score.
- EMAs of closes with spans 20 (fast) and 80 (slow).

## Decisions

- **Buy** only when the score exceeds 1.15, the close is above the slow
  EMA, the fast EMA is at or above the slow EMA, the 12-candle return is
  positive, portfolio drawdown is at most 5%, and at least 24 steps
  remain in the 288-step window. Size is 40% of estimated holdings
  (60% when the score exceeds 2.2), capped so no asset exceeds 60% of
  holdings, total invested stays under 80%, and at least 15% remains in
  BTC. At least 32 candles (8 hours) pass between buys on one asset.
- **Sell everything in the asset** when the slow trend breaks (close
  below the slow EMA with the fast EMA also below it), or immediately
  when a single candle drops more than 3.2 recent volatilities.
- **Trim** a position above 60% of holdings by the excess (at least the
  20% minimum trade) once its momentum score falls back under the entry
  threshold.
- **Drawdown guard:** the bot tracks estimated equity (its replica
  ledger: cash plus positions at latest closes, pending orders applied
  at fills). Beyond a 10% drawdown from the equity peak it exits every
  position; beyond 5% it makes no new buys until equity recovers.

## Why these edges

- In quiet, alternating markets the entry bar and cooldowns keep the
  bot mostly in BTC, so fees and whipsaw drawdowns stay near zero
  instead of compounding against the score multiplier.
- In a steady BTC-relative trend the slow-EMA trend filter holds the
  position through momentum-score dips that are only noise, avoiding
  paying 0.6% round-trip fees to re-enter the same trend.
- The drawdown guard trades a little upside for a hard floor under the
  score multiplier, which is where most of the ranking is decided.

Parameters live in `PARAMS` at the top of `main.py`. They were chosen
on a broad plateau of the practice window (2026-12-01 to 2026-12-04)
rather than at a single optimum: on that window the shipped settings
score about 1.0245x the starting BTC (final about 1.0427 BTC, worst
drawdown about 1.74%, 5 filled trades), against about 0.62x for the
naive one-candle momentum baseline. The final window is unseen data,
so the settings favour robust trend capture with limited drawdown
over fitting the practice days.
