"""Regime-gated washout basket for agent-fun/bars-replay/v1 (Solana hourly).

Idea in one line: stay in cash almost all of the 72 scored hours, and only
buy a small relative-strength basket after a broad, sharp 24h washout has
stopped falling.  Beating buy-and-hold over three days is mostly about not
owning the drawdown, then renting the first stabilisation bounce with a
hard brake, rather than being fully invested through whatever happens.

Protocol notes (from the kit SDK docstring):
  * The grader runs ``python3 -P -s /bot/main.py``; vendor/ is put on
    sys.path below and ``makefun_bars.run(on_batch)`` owns the wire.
  * Orders decided on bar k fill at bar k+1's open with modelled slippage
    plus constant-product impact, so size costs and the last bar's orders
    are rejected.  Warm-up batches build history and reject every order.
  * ``state.cash`` / ``state.equity`` are quote units (USDC, 6dp),
    ``state.positions`` maps symbol -> Holding(qty, cost),
    ``state.impact_bps(symbol, amount)`` estimates impact at the latest
    close's pool depth, and ``state.weight_room(symbol)`` is the room left
    under the per-symbol weight cap.

Determinism: no clock, no environment, no randomness at all.  Every sort
key ends in the symbol name so ties resolve identically in both runs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars  # noqa: E402

# --------------------------------------------------------------------------
# Universe and fixed strategy constants (all returns are plain fractions).
# --------------------------------------------------------------------------
SYMBOLS = ("FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF")
# Liquidity preference used only as a tie-break / small ranking bonus.
LIQUID = {"SOL": 3, "WETH": 2, "JITOSOL": 2, "RAY": 1, "WIF": 1,
          "POPCAT": 0, "FARTCOIN": 0}

SCORED_BARS = 72              # forward window length from the bounty rules
MAX_SLIPPAGE_BPS = 150
MAX_IMPACT_BPS = 60           # skip a leg whose modelled impact is worse
MIN_NOTIONAL = 1_000_000      # 1 USDC in quote units (hello fees floor)

WASHOUT_MEDIAN_24H = -0.06    # median 24h return at/below this = washout
WASHOUT_SOL_24H = -0.08       # ... or SOL alone down this much in 24h
STABILISE_3H = -0.005         # median last-3h return must be above this
FREEFALL_1H = -0.04           # no basket candidate down more last hour

BASKET_LEGS = 4
BASKET_WEIGHT = 0.55          # target total basket weight of equity
LEG_CAP = 0.18                # per-symbol cap (hello cap is 25%)
HARD_STOP = -0.06             # basket equity vs entry equity
TRAIL_ARM = 0.08              # peak gain that arms the trailing exit
TRAIL_GIVEBACK = 0.035        # retrace from peak that triggers the exit
TIME_STOP_BARS = 60           # max bars a washout basket is held
COOLDOWN_BARS = 12            # quiet bars after a hard stop

MOMENTUM_BREADTH = 5          # of 7 symbols with positive 24h return
MOMENTUM_WEIGHT = 0.20        # extra leg added in a strong uptrend
MOMENTUM_LEGS = 2

# Guardrail leg: the template ranks entries with fewer than 8 trades below
# every entry that meets the bar, so a bot that never sees a washout still
# needs a handful of honest, small trades before the window closes.
MIN_TRADES = 8
GUARDRAIL_START_BAR = 40      # scored bar from which the fallback may act
GUARDRAIL_LAST_ENTRY = 62     # last scored bar a fallback basket may open
GUARDRAIL_WEIGHT = 0.16       # total fallback weight (small on purpose)
GUARDRAIL_LEGS = 4
GUARDRAIL_HOLD_BARS = 10


class Book:
    """Mutable strategy state, reset on hello so replays start clean."""

    def __init__(self):
        self.history = {s: [] for s in SYMBOLS}   # closes, warm-up included
        self.breadth_hist = []                    # breadth per answered bar
        self.mode = None          # None | "washout" | "guardrail"
        self.entry_bar = -1       # scored bar the current basket was sent
        self.entry_equity = 0     # equity when the basket was sent
        self.peak_equity = 0      # best equity seen since entry
        self.momentum_added = False
        self.cooldown_until = -1  # scored bar before which no new basket
        self.filled_trades = 0    # fills reported by the harness
        self.sent_orders = 0      # orders we have sent (fill estimate)


BOOK = Book()


def on_hello(state):
    """Reset all strategy state; the shim calls this once per run."""
    global BOOK
    BOOK = Book()


# --------------------------------------------------------------------------
# Small pure helpers (unit-tested directly).
# --------------------------------------------------------------------------
def pct_change(closes, bars_back):
    """Return over the last ``bars_back`` bars, or None without history."""
    if len(closes) <= bars_back or closes[-1 - bars_back] <= 0:
        return None
    return closes[-1] / closes[-1 - bars_back] - 1.0


def median(values):
    """Median of a non-empty list of floats (deterministic, no statistics)."""
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def mean(values):
    return sum(values) / len(values) if values else None


def rank_candidates(stats, median_24h):
    """Relative-strength ranking for basket legs.

    ``stats`` maps symbol -> dict with r24/r72/r1.  Washout legs must have
    fallen less than the median symbol (they are the ones being bought
    back first) and must not be in freefall in the last hour.  Ranking is
    24h return first, then 72h return, then the liquidity preference,
    then the symbol name so the order is total and deterministic.
    """
    legs = []
    for symbol in SYMBOLS:
        s = stats.get(symbol)
        if s is None or s["r24"] is None:
            continue
        if median_24h is not None and s["r24"] < median_24h:
            continue
        if s["r1"] is not None and s["r1"] <= FREEFALL_1H:
            continue
        legs.append(symbol)
    legs.sort(key=lambda sym: (-(stats[sym]["r24"] or 0.0),
                               -(stats[sym]["r72"] or 0.0),
                               -LIQUID.get(sym, 0), sym))
    return legs


def rank_momentum(stats):
    """Strongest 24h names for the uptrend / guardrail legs."""
    legs = [s for s in SYMBOLS
            if stats.get(s) and stats[s]["r24"] is not None
            and (stats[s]["r1"] is None or stats[s]["r1"] > FREEFALL_1H)]
    legs.sort(key=lambda sym: (-(stats[sym]["r24"] or 0.0),
                               -(stats[sym]["r72"] or 0.0),
                               -LIQUID.get(sym, 0), sym))
    return legs


def washout_signal(stats):
    """True when the market has washed out and has stopped falling.

    Three gates, all required: (1) a broad washout -- median 24h return
    at/below -6%, or SOL alone at/below -8%; (2) stabilisation -- the
    median last-3h return is better than -0.5% and breadth is not making
    a new low versus the previous bar; (3) no freefall in the candidate
    set is enforced per-leg in rank_candidates.
    """
    r24 = [stats[s]["r24"] for s in SYMBOLS
           if stats.get(s) and stats[s]["r24"] is not None]
    r3 = [stats[s]["r3"] for s in SYMBOLS
          if stats.get(s) and stats[s]["r3"] is not None]
    if len(r24) < 5 or len(r3) < 5:
        return False, None
    med24 = median(r24)
    sol24 = stats.get("SOL", {}).get("r24")
    washed = med24 <= WASHOUT_MEDIAN_24H or (
        sol24 is not None and sol24 <= WASHOUT_SOL_24H)
    if not washed:
        return False, med24
    if median(r3) <= STABILISE_3H:
        return False, med24
    if len(BOOK.breadth_hist) >= 2 and \
            BOOK.breadth_hist[-1] < BOOK.breadth_hist[-2]:
        return False, med24
    return True, med24


def strong_uptrend(stats, breadth):
    """Breadth >= 5/7 and SOL above its 48h mean: allow the extra leg."""
    sol = stats.get("SOL") or {}
    return (breadth >= MOMENTUM_BREADTH
            and sol.get("above_mean48") is True)


# --------------------------------------------------------------------------
# Order construction.
# --------------------------------------------------------------------------
def buy_orders(state, symbols, total_weight, cap_orders):
    """Split ``total_weight`` of equity over ``symbols`` as buy orders.

    Each leg is capped at LEG_CAP of equity, at the hello weight room, at
    the cash actually available (sells in the same reply never fund buys,
    and we never mix sides in one reply anyway), and skipped when the
    modelled impact at the latest depth exceeds MAX_IMPACT_BPS.  Legs
    below the minimum notional are dropped rather than padded.
    """
    if not symbols or cap_orders <= 0:
        return []
    equity = state.equity
    cash = state.cash
    per_leg = int(equity * total_weight / len(symbols))
    leg_cap = int(equity * LEG_CAP)
    orders = []
    for symbol in symbols:
        if len(orders) >= cap_orders:
            break
        if symbol in state.positions:
            continue
        amount = min(per_leg, leg_cap, state.weight_room(symbol), cash)
        if amount < MIN_NOTIONAL:
            continue
        impact = state.impact_bps(symbol, amount)
        if impact is not None and impact > MAX_IMPACT_BPS:
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": int(amount),
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        cash -= amount
    return orders


def sell_all_orders(state, cap_orders):
    """Sell every held position in full, largest cost first."""
    held = sorted(state.positions.items(),
                  key=lambda kv: (-kv[1].cost, kv[0]))
    orders = []
    for symbol, holding in held:
        if len(orders) >= cap_orders:
            break
        if holding.qty <= 0:
            continue
        orders.append({"side": "sell", "symbol": symbol,
                       "qty": int(holding.qty),
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
    return orders


def _open_basket(state, orders, mode, scored_bar):
    BOOK.mode = mode
    BOOK.entry_bar = scored_bar
    BOOK.entry_equity = state.equity
    BOOK.peak_equity = state.equity
    BOOK.momentum_added = False
    BOOK.sent_orders += len(orders)
    return orders


def _close_basket(state, cap_orders, scored_bar, cooldown):
    orders = sell_all_orders(state, cap_orders)
    BOOK.sent_orders += len(orders)
    BOOK.mode = None
    BOOK.entry_bar = -1
    BOOK.momentum_added = False
    if cooldown:
        BOOK.cooldown_until = scored_bar + COOLDOWN_BARS
    return orders


# --------------------------------------------------------------------------
# Main callback.
# --------------------------------------------------------------------------
def on_batch(state, batch):
    # 1) Record history from every bar in the batch, warm-up included, and
    #    count reported fills for the minimum-trades guardrail.
    for bar in batch.get("bars", []):
        symbol = bar.get("symbol")
        if symbol in BOOK.history:
            try:
                BOOK.history[symbol].append(int(bar["c"]))
            except (KeyError, TypeError, ValueError):
                pass
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            BOOK.filled_trades += 1

    stats = {}
    for symbol in SYMBOLS:
        closes = BOOK.history[symbol]
        sol_mean48 = mean(closes[-48:]) if len(closes) >= 48 else None
        stats[symbol] = {
            "r1": pct_change(closes, 1),
            "r3": pct_change(closes, 3),
            "r24": pct_change(closes, 24),
            "r72": pct_change(closes, 72),
            "above_mean48": (closes[-1] > sol_mean48
                             if closes and sol_mean48 else None),
        }
    breadth = sum(1 for s in SYMBOLS
                  if stats[s]["r24"] is not None and stats[s]["r24"] > 0)
    BOOK.breadth_hist.append(breadth)

    # 2) Warm-up batches only build history; their orders are rejected.
    if state.warming_up:
        return []

    scored_bar = state.seq - state.warmup_bars
    # Orders fill at the next bar's open and the last bar rejects orders,
    # so the final two scored bars are for holding / being flattened only.
    if scored_bar >= SCORED_BARS - 1:
        return []

    caps = state.hello.get("caps", {})
    cap_orders = int(caps.get("max_orders_per_bar", 16))
    held = bool(state.positions)

    # 3) Manage an open basket first: hard stop, trailing take-profit,
    #    time stop, then the optional momentum add-on.
    if BOOK.mode is not None:
        if not held and scored_bar > BOOK.entry_bar + 1:
            # Basket orders never filled (or already flattened): reset so
            # a fresh signal can be taken instead of waiting forever.
            BOOK.mode = None
            BOOK.entry_bar = -1
        else:
            BOOK.peak_equity = max(BOOK.peak_equity, state.equity)
            entry = BOOK.entry_equity or state.equity
            gain = state.equity / entry - 1.0 if entry > 0 else 0.0
            peak_gain = BOOK.peak_equity / entry - 1.0 if entry > 0 else 0.0
            age = scored_bar - BOOK.entry_bar
            hold_limit = (TIME_STOP_BARS if BOOK.mode == "washout"
                          else GUARDRAIL_HOLD_BARS)
            if held and gain <= HARD_STOP:
                return _close_basket(state, cap_orders, scored_bar,
                                     cooldown=True)
            if held and peak_gain >= TRAIL_ARM and \
                    gain <= peak_gain - TRAIL_GIVEBACK:
                return _close_basket(state, cap_orders, scored_bar,
                                     cooldown=False)
            if held and age >= hold_limit:
                return _close_basket(state, cap_orders, scored_bar,
                                     cooldown=False)
            if held and scored_bar >= SCORED_BARS - 4 and \
                    BOOK.filled_trades + len(state.positions) < MIN_TRADES:
                # Realise the sells ourselves so the trade count clears
                # the minimum bar instead of relying on end flattening.
                return _close_basket(state, cap_orders, scored_bar,
                                     cooldown=False)
            if held and BOOK.mode == "washout" and \
                    not BOOK.momentum_added and \
                    strong_uptrend(stats, breadth):
                legs = [s for s in rank_momentum(stats)
                        if s not in state.positions][:MOMENTUM_LEGS]
                orders = buy_orders(state, legs, MOMENTUM_WEIGHT,
                                    cap_orders)
                if orders:
                    BOOK.momentum_added = True
                    BOOK.sent_orders += len(orders)
                    return orders
            return []

    if held:
        # Positions without a tracked basket (e.g. a late fill after a
        # reset): apply the same hard brake against current equity peak.
        BOOK.mode = "washout"
        BOOK.entry_bar = scored_bar
        BOOK.entry_equity = state.equity
        BOOK.peak_equity = state.equity
        return []

    if scored_bar < BOOK.cooldown_until:
        return []

    # 4) Flat and allowed to enter: washout basket first.
    signal, med24 = washout_signal(stats)
    if signal:
        legs = rank_candidates(stats, med24)[:BASKET_LEGS]
        orders = buy_orders(state, legs, BASKET_WEIGHT, cap_orders)
        if len(orders) >= 2:
            return _open_basket(state, orders, "washout", scored_bar)

    # 5) Guardrail fallback: if the washout never came and the trade count
    #    is still short late in the window, rent a small relative-strength
    #    basket for a fixed hold so the entry meets the minimum bar.
    projected = max(BOOK.filled_trades, BOOK.sent_orders)
    if GUARDRAIL_START_BAR <= scored_bar <= GUARDRAIL_LAST_ENTRY and \
            projected + 2 * GUARDRAIL_LEGS <= MIN_TRADES + 2:
        legs = rank_momentum(stats)[:GUARDRAIL_LEGS]
        orders = buy_orders(state, legs, GUARDRAIL_WEIGHT, cap_orders)
        if len(orders) >= 2:
            return _open_basket(state, orders, "guardrail", scored_bar)

    # 6) Otherwise: cash.  Cash cannot lose to the drawdown, and over a
    #    falling 72h window cash alone already beats buy-and-hold.
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
