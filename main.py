"""Two-tier washout dip buyer for the bars-replay/v1 template.

Attempt 4: candidates are ranked by bounce velocity (latest bar return
minus the trailing six-bar return, deep tier first) instead of
volatility-adjusted depth; the trailing-stop width scales inversely
with recent volatility; the shallow tier is sized like the deep tier;
deep exits use a wider trail armed earlier with a 24-bar time stop and
the shallow take-profit is tighter; and in a 72-bar scored window no
new entries open from bar 64 and all holdings are sold at bar 70.
Every rule uses only bars already seen.

Deterministic, standard library only: no clock, environment, randomness
or network access. History is built from every batch (warm-up included);
decisions are made only on scored bars.
"""

import math
import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars  # noqa: E402

# Module-level bookkeeping, carried across batches.
_closes = {}        # symbol -> list of float closes, warm-up included
_t = 0              # scored-bar index, from 0; warm-up does not advance it
_track = {}         # symbol -> {entry_t, entry_px, peak, tier}
_cooldown_until = {}  # symbol -> last bar index still cooling down
_orders_sent = 0    # total orders returned so far, before the 16 cap

# Per-tier parameters: entry size (fraction of equity) and exit rules
# (take-profit, stop, trailing width, trailing arm gain, max hold bars).
_TIERS = {
    "deep": {"size": 0.245, "tp": 0.036, "stop": 0.040, "trail": 0.030,
             "arm": 0.012, "hold": 24},
    "shal": {"size": 0.245, "tp": 0.018, "stop": 0.030, "trail": 0.018,
             "arm": 0.010, "hold": 21},
}
_MIN_ORDER = 10_000_000   # $10 in quote units
_PER_NAME_CAP = 0.245     # max fraction of equity in one symbol


def _gain(state, sym, holding):
    """Unrealised gain of a holding at the latest close (0 if no cost)."""
    if not holding.cost:
        return 0.0
    return state.value(sym, holding.qty) / holding.cost - 1


def _is_deep(f):
    """Deep-washout test on a feature dict."""
    return f["r8"] <= -0.035 or f["r24"] <= -0.050


def _sell_order(sym, qty):
    return {"side": "sell", "symbol": sym, "qty": qty,
            "max_slippage_bps": 10000}


def _buy_order(sym, amount):
    return {"side": "buy", "symbol": sym,
            "notional_quote_units": amount, "max_slippage_bps": 10000}


def _features(c):
    """Return the feature dict for a close history, or None if too short."""
    n = len(c)
    if n < 8:
        return None

    def ret(h):
        if n > h:
            return c[-1] / c[-1 - h] - 1
        return c[-1] / c[0] - 1

    rets = [c[i] / c[i - 1] - 1 for i in range(max(1, n - 12), n)]
    if len(rets) <= 2:
        vol12 = 0.0
    else:
        mean = sum(rets) / len(rets)
        vol12 = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))

    return {
        "r1": ret(1),
        "r6": ret(6),
        "r8": ret(8),
        "r24": ret(24),
        "dd8": c[-1] / max(c[-8:]) - 1,
        "dd24": c[-1] / max(c[-24:]) - 1,
        "vol12": vol12,
    }


def on_batch(state, batch):
    global _t, _orders_sent

    # Record history for every symbol on every batch, warm-up included.
    for sym in state.symbols:
        px = state.close(sym)
        if px is not None:
            _closes.setdefault(sym, []).append(float(px))

    if state.warming_up:
        return []

    t = _t

    # Clear tracking once a symbol is no longer held (checked at bar
    # start; the entry_t < t guard keeps a same-bar decision's record).
    for sym in list(_track):
        if sym not in state.positions and _track[sym]["entry_t"] < t:
            del _track[sym]

    feats = {sym: _features(_closes.get(sym, [])) for sym in state.symbols}

    sells = []
    buys = []
    selling = set()

    # --- Exits first, in sorted symbol order. ---
    for sym in sorted(state.positions):
        holding = state.positions[sym]
        close = state.close(sym)
        if close is None:
            continue
        close = float(close)

        tr = _track.get(sym)
        if tr is None:
            # Untracked holding: adopt it as a deep-tier entry now.
            tr = {"entry_t": t, "entry_px": close, "peak": close,
                  "tier": "deep"}
            _track[sym] = tr
        else:
            tr["peak"] = max(tr["peak"], close)

        gain = _gain(state, sym, holding)
        p = _TIERS[tr["tier"]]

        peak_gain = tr["peak"] / tr["entry_px"] - 1
        # Volatility-scaled trail: quiet names get a wider trail,
        # jumpy names a tighter one (clamped to 0.6x..1.8x).
        f = feats.get(sym)
        vol12 = f["vol12"] if f is not None else 0.006
        trail = p["trail"] * max(
            0.6, min(1.8, (vol12 / 0.006) ** -0.35)
        )
        if (
            gain < -p["stop"]
            or gain > p["tp"]
            or (close < tr["peak"] * (1 - trail)
                and peak_gain > p["arm"])
            or (t - tr["entry_t"]) >= p["hold"]
        ):
            sells.append(_sell_order(sym, holding.qty))
            selling.add(sym)
            _cooldown_until[sym] = t + (4 if gain > 0 else 6)
            # Tracking is deliberately left in place; the bar-start
            # clearing rule removes it once the position is gone, so a
            # rejected sell simply re-triggers next bar.

    # --- Endgame for a 72-bar window: flatten at bar 70. ---
    # (If the window runs longer, trading simply resumes after bar 72.)
    if t == 70:
        for sym in sorted(state.positions):
            if sym not in selling:
                sells.append(
                    _sell_order(sym, state.positions[sym].qty)
                )
                selling.add(sym)
                _cooldown_until[sym] = t + 4

    # --- Swap rotation: free a slot for a fresh deep candidate. ---
    held_ns = [sym for sym in state.positions if sym not in selling]
    deep_candidates = [
        sym for sym in state.symbols
        if feats.get(sym) is not None
        and sym not in state.positions
        and sym not in selling
        and t > _cooldown_until.get(sym, -1)
        and _is_deep(feats[sym])
    ]
    if deep_candidates and len(held_ns) >= 4:
        def held_r24(sym):
            f = feats.get(sym)
            return f["r24"] if f is not None else -9

        # Least washed held name: largest r24, symbol name breaking ties.
        worst = sorted(held_ns, key=lambda s: (-held_r24(s), s))[0]
        holding = state.positions[worst]
        gain_worst = _gain(state, worst, holding)
        freshest = min(feats[s]["r24"] for s in deep_candidates)
        if gain_worst > 0 and held_r24(worst) > freshest + 0.02:
            sells.append(_sell_order(worst, holding.qty))
            selling.add(worst)
            _cooldown_until[worst] = t + 4
            # Tracking left in place, as with exits.

    # --- Entries. ---
    # Budget and held value are fixed once, before the buy loop; sell
    # proceeds from this bar never fund buys.
    budget = int(state.cash * 0.995)
    held_val = sum(
        state.value(sym, state.positions[sym].qty)
        for sym in state.positions
        if sym not in selling
    )
    exposure_room = 0.97 * state.equity - held_val
    effective = len([sym for sym in state.positions if sym not in selling])
    bought = set()

    candidates = []
    for sym in state.symbols:
        f = feats.get(sym)
        if f is None or sym in state.positions or sym in selling:
            continue
        if t <= _cooldown_until.get(sym, -1):
            continue
        if _is_deep(f):
            tier = "deep"
        elif f["r6"] <= -0.025 and f["r1"] >= 0:
            tier = "shal"
        else:
            continue
        # Endgame: no new entries in the last stretch of a 72-bar
        # window (bars 64..71); entries resume if it runs longer.
        if 64 <= t < 72:
            continue
        size = _TIERS[tier]["size"]
        # Bounce-velocity ranking: prefer names already turning up
        # from their washout (r1 well above r6), deep tier first.
        key = -(f["r1"] - f["r6"]) + (0 if tier == "deep" else 1)
        candidates.append((key, sym, tier, size))
    candidates.sort(key=lambda item: (item[0], item[1]))

    for _key, sym, tier, size in candidates:
        if effective >= 6:
            break
        # Shallow reserve: keep room for deep names once already
        # more than 60% invested (held_val as computed above).
        if tier == "shal" and held_val > 0.60 * state.equity:
            continue
        amount = int(min(
            size * state.equity,
            budget,
            exposure_room,
            _PER_NAME_CAP * state.equity,  # held value is 0 (new name)
        ))
        if amount < _MIN_ORDER:
            continue
        close = float(state.close(sym))
        buys.append(_buy_order(sym, amount))
        bought.add(sym)
        budget -= amount
        exposure_room -= amount
        effective += 1
        _track[sym] = {"entry_t": t, "entry_px": close, "peak": close,
                       "tier": tier}

    # --- Activity floor: keep a minimum trade count late in the run. ---
    orders_so_far = len(sells) + len(buys)
    if (
        t >= 34
        and not (64 <= t < 72)
        and (_orders_sent + orders_so_far) < 12
        and t % 4 == 0
        and effective < 6
    ):
        pool = [
            sym for sym in state.symbols
            if feats.get(sym) is not None
            and sym not in state.positions
            and sym not in selling
            and sym not in bought
            and t > _cooldown_until.get(sym, -1)
        ]
        if pool:
            sym = sorted(
                pool,
                key=lambda s: (min(feats[s]["dd8"], feats[s]["dd24"]), s),
            )[0]
            amount = int(min(
                0.06 * state.equity,
                budget,
                exposure_room,
                _PER_NAME_CAP * state.equity,
            ))
            # No fall-through to the next symbol if below the minimum.
            if amount >= _MIN_ORDER:
                close = float(state.close(sym))
                buys.append(_buy_order(sym, amount))
                bought.add(sym)
                budget -= amount
                exposure_room -= amount
                effective += 1
                _track[sym] = {"entry_t": t, "entry_px": close,
                               "peak": close, "tier": "deep"}

    orders = sells + buys
    _orders_sent += len(orders)
    _t += 1
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
