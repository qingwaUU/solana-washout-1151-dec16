"""Two-tier washout dip buyer for the make.fun bars-replay/v1 template.

Deterministic, standard library only. Buys full-size positions after
deep washouts (or a slightly smaller size after a shallow dip that has
stopped falling for one bar), exits on tiered take-profit / stop /
trailing / time rules, and cools down after every exit. A small
activity-floor leg keeps the trade count up late in the window if few
orders have been sent.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# Tier parameters. "stop" is a magnitude: exit when gain < -stop.
# "arm" is the peak gain that must be exceeded before the trailing
# exit can fire; "hold" is the maximum holding period in bars.
TIERS = {
    "deep": {
        "size": 0.245,
        "take_profit": 0.036,
        "stop": 0.040,
        "trail": 0.020,
        "arm": 0.018,
        "hold": 30,
    },
    "shal": {
        "size": 0.21,
        "take_profit": 0.025,
        "stop": 0.030,
        "trail": 0.018,
        "arm": 0.010,
        "hold": 21,
    },
}

MAX_POSITIONS = 6
MAX_ORDERS = 16
MAX_SLIPPAGE_BPS = 10000
MIN_NOTIONAL = 10_000_000  # $10 in quote units (1e6 = $1)
PER_NAME_CAP = 0.245       # fraction of equity, any single symbol
EXPOSURE_CAP = 0.97        # fraction of equity, all positions together
CASH_FRACTION = 0.995      # fraction of cash a bar's buys may spend
FLOOR_SIZE = 0.06          # activity-floor leg, fraction of equity

# Module-level bookkeeping, reset only by process start (one run).
_closes = {}          # symbol -> list of float closes, warm-up included
_t = 0                # scored bar index, counts non-warm-up batches only
_tracking = {}        # symbol -> {"entry_t", "entry_px", "peak", "tier"}
_cooldown_until = {}  # symbol -> last bar index still cooling down
_orders_sent = 0      # total orders returned so far


def _features(closes):
    """(returns, drawdowns) for one symbol, or None if history is short.

    returns[h] is the h-bar return (falling back to the first close
    when the history is not yet h bars deep); drawdowns[h] is the
    distance below the highest close of the last h bars (the whole
    history when shorter).
    """
    if len(closes) < 8:
        return None
    last = closes[-1]
    returns = {}
    for h in (1, 6, 8, 24):
        base = closes[-1 - h] if len(closes) > h else closes[0]
        returns[h] = last / base - 1.0
    drawdowns = {}
    for h in (8, 24):
        window = closes[-h:] if len(closes) >= h else closes
        drawdowns[h] = last / max(window) - 1.0
    return returns, drawdowns


def _buy_order(symbol, amount):
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": amount,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def _sell_order(symbol, qty):
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": qty,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def _record_entry(symbol, t, tier):
    close = _closes[symbol][-1]
    _tracking[symbol] = {"entry_t": t, "entry_px": close, "peak": close, "tier": tier}


def on_batch(state, batch):
    global _t, _orders_sent

    # Record history for every symbol on every batch, warm-up included.
    for sym in state.symbols:
        close = state.close(sym)
        if close is not None:
            _closes.setdefault(sym, []).append(float(close))

    if state.warming_up:
        return []

    t = _t
    _t += 1

    # Forget tracking for symbols no longer held (checked at bar start;
    # the entry_t < t guard keeps a same-bar decision from being wiped).
    for sym in list(_tracking):
        if sym not in state.positions and _tracking[sym]["entry_t"] < t:
            del _tracking[sym]

    # Features per symbol with enough history.
    feats = {}
    for sym, closes in _closes.items():
        feature = _features(closes)
        if feature is not None:
            feats[sym] = feature

    sells = []
    selling = set()

    # Exits first, over every held position.
    for sym in sorted(state.positions):
        holding = state.positions[sym]
        close = state.close(sym)
        if close is None:
            continue
        close = float(close)
        track = _tracking.get(sym)
        if track is None:
            track = {"entry_t": t, "entry_px": close, "peak": close, "tier": "deep"}
            _tracking[sym] = track
        if close > track["peak"]:
            track["peak"] = close

        params = TIERS[track["tier"]]

        gain = state.value(sym, holding.qty) / holding.cost - 1.0 if holding.cost else 0.0
        peak_gain = track["peak"] / track["entry_px"] - 1.0 if track["entry_px"] else 0.0

        if (
            gain < -params["stop"]
            or gain > params["take_profit"]
            or (close < track["peak"] * (1.0 - params["trail"]) and peak_gain > params["arm"])
            or (t - track["entry_t"]) >= params["hold"]
        ):
            sells.append(_sell_order(sym, holding.qty))
            selling.add(sym)
            _cooldown_until[sym] = t + (4 if gain > 0 else 6)
            # Tracking is left in place; the bar-start clearing rule
            # removes it once the position is actually gone, so a
            # rejected sell simply re-triggers next bar.

    # Entry candidates: not held, not selling, out of cooldown.
    candidates = []
    for sym, (r, dd) in feats.items():
        if sym in state.positions or sym in selling:
            continue
        if t <= _cooldown_until.get(sym, -1):
            continue
        if r[8] <= -0.035 or r[24] <= -0.050:
            tier = "deep"
        elif r[6] <= -0.025 and r[1] >= 0:
            tier = "shal"
        else:
            continue
        candidates.append((min(dd[8] * 1.2, dd[24]), sym, tier))
    candidates.sort(key=lambda item: (item[0], item[1]))

    equity = state.equity
    budget = int(state.cash * CASH_FRACTION)
    held_val = sum(
        state.value(sym, holding.qty)
        for sym, holding in state.positions.items()
        if sym not in selling
    )
    exposure_room = EXPOSURE_CAP * equity - held_val
    effective = sum(1 for sym in state.positions if sym not in selling)

    buys = []
    bought = set()
    for _key, sym, tier in candidates:
        if effective >= MAX_POSITIONS:
            break
        # New symbols only, so the per-name room is the full cap.
        amount = int(
            min(TIERS[tier]["size"] * equity, budget, exposure_room, PER_NAME_CAP * equity)
        )
        if amount < MIN_NOTIONAL:
            continue
        buys.append(_buy_order(sym, amount))
        bought.add(sym)
        budget -= amount
        exposure_room -= amount
        effective += 1
        _record_entry(sym, t, tier)

    orders = sells + buys

    # Activity floor: late in the window, if very few orders have been
    # sent, rent the deepest available name at a small size.
    if (
        t >= 34
        and (_orders_sent + len(orders)) < 12
        and t % 4 == 0
        and effective < MAX_POSITIONS
    ):
        pool = []
        for sym, (r, dd) in feats.items():
            if sym in state.positions or sym in selling or sym in bought:
                continue
            if t <= _cooldown_until.get(sym, -1):
                continue
            pool.append((min(dd[8], dd[24]), sym))
        if pool:
            pool.sort(key=lambda item: (item[0], item[1]))
            sym = pool[0][1]
            amount = int(min(FLOOR_SIZE * equity, budget, exposure_room, PER_NAME_CAP * equity))
            if amount >= MIN_NOTIONAL:
                orders.append(_buy_order(sym, amount))
                budget -= amount
                exposure_room -= amount
                effective += 1
                _record_entry(sym, t, "deep")

    _orders_sent += len(orders)
    return orders[:MAX_ORDERS]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
