# solana-washout-1151-dec16

![Bounty](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)
![Rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/qingwaUU/solana-washout-1151-dec16/rank.svg)
![Reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/qingwaUU/solana-washout-1151-dec16/reward.svg)

Entry for the make.fun bounty
[Free Solana Hourly Bars Sprint II](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b).

A deterministic Python bot for the make.fun `bars-replay/v1` template:
72 forward hourly bars over FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and
WIF, 10,000 USDC paper capital, scored on net PnL, with a prize only for
beating the house buy-and-hold baseline.

## Strategy: two-tier washout dip buyer

Buy the washout, at full size, one name at a time. Each symbol's close
history (warm-up bars included) gives 1h/6h/8h/24h returns and the
drawdown below the 8h and 24h highs; entries come in two tiers:

- **Deep tier**: 8h return at/below -3.5%, or 24h return at/below -5%.
  Sized at 24.5% of equity in a single order.
- **Shallow tier**: 6h return at/below -2.5% with the last hour flat or
  up (the dip has stopped falling). Sized at 24.5% of equity, like the
  deep tier. A symbol qualifying for both is bought as deep.
- Candidates are ranked by bounce velocity — the latest bar's return
  minus the trailing six-bar return, so names already turning up from
  their washout go first, deep tier ahead of shallow, symbol name
  breaking ties — and bought while cash, exposure room and position
  slots last. Held symbols are never added to.
- **Endgame**: in a 72-bar window no new entries open from bar 64 and
  all holdings are sold at bar 70, so the book is flat into the close
  instead of carrying open risk over the final bars. If the window
  runs longer, trading resumes after bar 72.
- **Shallow reserve**: shallow-tier entries are skipped while held
  positions already exceed 60% of equity, keeping room for a deep
  washout instead of filling the book with shallow dips.
- **Swap rotation**: when a fresh deep candidate appears and at least
  four positions are held, the least washed held name (largest 24h
  return) is sold if it is in profit and its 24h return beats the
  freshest deep candidate's by more than 2 points — one swap per bar,
  freeing cash and a slot for the deeper washout.
- **Activity floor**: from scored bar 34, if fewer than 12 orders have
  been sent in total, every fourth bar the deepest available symbol is
  bought at 6% of equity so the entry keeps a minimum trade count.

## Risk controls

- Tiered exits, checked before any entry each bar. Deep tier: take
  profit above +3.6%, stop below -4.0%, a 3.0% trailing exit armed once
  the peak gain passes +1.2%, and a 24-bar time stop. Shallow tier:
  take profit above +1.8%, stop below -3.0%, a 1.8% trailing exit armed
  above +1.0%, and a 21-bar time stop. The trailing width scales with
  recent volatility (12h hourly-return vol): quiet names trail wider,
  jumpy names tighter, clamped to 0.6×–1.8× the tier width. Exits sell
  the full position.
- Cooldown after every exit before the symbol can be bought again:
  4 bars after a winning exit, 6 bars after a losing one.
- Sizing caps: at most 6 positions, 97% of equity total exposure,
  24.5% of equity per symbol, buys limited to 99.5% of cash on hand
  (same-bar sell proceeds never fund buys), a $10 minimum order, and at
  most 16 orders per bar, sells returned before buys.
- No orders during warm-up; warm-up bars only build history.

## Local results

On the local dev replay this strategy nets approximately +$1,109 on the
10,000 USDC paper capital (attempt 3, with depth ranking and a 21%
shallow tier, netted +$1,064).

## How to run

The grader runs `python3 -P -s /bot/main.py`. `main.py` puts `vendor/` on
`sys.path`, imports the kit SDK (`vendor/makefun_bars.py`, copied
byte-identical from the competition kit), defines `on_batch(state,
batch)` and calls `makefun_bars.run(on_batch)`.
Standard library only; no network, no files, no environment access.

## Determinism

No clock, no environment reads, no randomness. Every ranking ends in the
symbol name as a tie-break, so the two graded executions produce
byte-identical action logs.

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 qingwaUU.
