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

## Strategy: regime-gated washout basket

Mostly cash. Over a three-day window, buy-and-hold is beaten less by
picking winners than by refusing to own the drawdown, so this bot only
rents exposure after a broad washout has demonstrably stopped falling:

- **Track** per-symbol close history including warm-up bars; compute 1h,
  3h, 24h and 72h returns, breadth (symbols with positive 24h return)
  and SOL versus its 48h mean.
- **Enter** only when all gates pass: a market washout (median 24h return
  at/below -6%, or SOL 24h at/below -8%), stabilisation (median last-3h
  return better than -0.5% and breadth not making a new low), and no
  basket candidate in freefall (down more than 4% in the last hour).
- **Basket**: up to 4 strongest relative-strength symbols (best 24h return
  among those down less than the median, liquidity-preferred on ties),
  about 55% of equity in total, 18% per-symbol cap, any leg whose
  modelled pool impact exceeds 60 bps skipped.
- **Momentum add-on**: if the regime turns to a strong uptrend (breadth
  at least 5/7 and SOL above its 48h mean) while a basket is open, add up
  to +20% in the top-2 relative-strength names not already held.
- **Guardrail leg**: the template ranks entries with fewer than 8 trades
  below every entry meeting that bar, so if no washout has produced
  enough trades by scored bar 40, a small (16%) relative-strength basket
  is rented for a fixed 10-bar hold instead of sitting out entirely.

## Risk controls

- Hard stop: basket equity -6% from entry equity sells everything and
  cools down for 12 bars before any new entry.
- Trailing take-profit: after a +8% peak, a 3.5% retrace sells all.
- Time stop: 60 bars maximum for a washout basket.
- Sizing respects cash, the hello per-symbol weight room, the order cap
  per bar and a 150 bps max-slippage bound on every order.
- No orders during warm-up, and none on the final scored bar (orders fill
  at the next bar's open; the harness flattens what remains at the end).

## How to run

The grader runs `python3 -P -s /bot/main.py`. `main.py` puts `vendor/` on
`sys.path`, imports the kit SDK (`vendor/makefun_bars.py`, copied
byte-identical from the competition kit), defines `on_batch(state,
batch)` and calls `makefun_bars.run(on_batch, on_hello=on_hello)`.
Standard library only; no network, no files, no environment access.

## Determinism

No clock, no environment reads, no randomness. Every ranking ends in the
symbol name as a tie-break, so the two graded executions produce
byte-identical action logs.

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 qingwaUU.
