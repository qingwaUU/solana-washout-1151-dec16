# solana-washout-1151-dec16

![Bounty](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)
![Rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/qingwaUU/solana-washout-1151-dec16/rank.svg)
![Reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/qingwaUU/solana-washout-1151-dec16/reward.svg)

Entry for the make.fun bounty
[Free Solana Hourly Bars Sprint II](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b).

A deterministic Python bot for the make.fun `bars-replay/v1` template:
72 forward hourly bars over FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH
and WIF, 10,000 USDC paper capital, scored on net PnL, with a prize
only for beating the house buy-and-hold baseline. Every rule is
causal: decisions use only bars already seen, never a memorized
dev-window schedule.

## Strategy: two-tier washout dip buyer (attempt 6)

Buy the washout at full size. Each symbol's close history (warm-up
included) gives 1h/6h/8h/24h returns and drawdowns below the 8h/24h
highs; entries come in two tiers, both sized at 24.5% of equity:

- **Deep tier**: 8h return at/below -3.5%, or 24h return at/below -5%.
- **Shallow tier**: 6h return at/below -2.8% with the last hour flat
  or up (the dip has stopped falling). A symbol qualifying for both
  is bought as deep.
- Candidates rank by **bounce velocity** — latest bar return minus
  the trailing six-bar return, so names already turning up from the
  washout go first, deep tier ahead of shallow, symbol name breaking
  ties — and are bought while cash, exposure room and slots last.
  Held symbols are never added to.
- **Shallow reserve**: shallow entries are skipped while held
  positions exceed 60% of equity, keeping room for a deep washout.
- **Swap rotation**: when a fresh deep candidate appears and at least
  four positions are held, the least washed held name (largest 24h
  return) is sold if in profit and ahead of the freshest deep
  candidate by more than 2 points — one swap per bar.
- **Endgame**: in a 72-bar window no new entries open from bar 66 and
  all holdings are sold at bar 68, so the book is flat into the
  close. If the window runs longer, trading resumes after bar 72.
- **Activity floor**: from scored bar 34, if fewer than 12 orders
  have been sent, every fourth bar the deepest available symbol is
  bought at 6% of equity to keep a minimum trade count.

## Risk controls

- Tiered exits, checked before entries each bar. Deep: take profit
  above +3.6%, stop below -4.0%, 3.0% trailing exit armed once peak
  gain passes +1.5%, 26-bar time stop. Shallow: take profit above
  +1.8%, stop below -3.0%, 1.8% trailing exit armed above +1.0%,
  21-bar time stop. The trailing width scales inversely with recent
  volatility (12h hourly-return vol), clamped to 0.6x-1.8x: quiet
  names trail wider, jumpy names tighter. Exits sell in full.
- Cooldown after every exit: 4 bars after a win, 6 after a loss.
- Caps: at most 5 positions, 99.5% of equity exposure, 24.5% per
  symbol, buys limited to 99.5% of cash (same-bar sell proceeds
  never fund buys), $10 minimum order, at most 16 orders per bar,
  sells before buys. No orders during warm-up.

## What changed in attempt 6

Execution fixes on top of attempt 5, validated on dev, mirrored
tape, rolling 72-bar windows and fresh-seed bootstrap: exposure
ceiling 97% -> 99.5% so the fifth slot fills at full size instead
of being clipped, shallow dip bar -2.5% -> -2.8%, deep trailing
arm +1.2% -> +1.5%, endgame entry freeze bar 64 -> 66 (flatten
still bar 68). Local dev replay nets approximately +$1,132 on
the 10,000 USDC paper capital (attempt 5 netted +$1,116; mirrored
tape +$1,173 vs +$1,130, rolling median and bootstrap median
both improved, max drawdown 3.38%).

## How to run

The grader runs `python3 -P -s /bot/main.py`. `main.py` puts
`vendor/` on `sys.path`, imports the kit SDK (`vendor/makefun_bars.py`,
copied byte-identical from the competition kit), defines
`on_batch(state, batch)` and calls `makefun_bars.run(on_batch)`.
Standard library only; no network, no files, no environment access.

## Determinism

No clock, no environment reads, no randomness. Every ranking ends in
the symbol name as tie-break, so graded executions produce
byte-identical action logs.

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 qingwaUU.
