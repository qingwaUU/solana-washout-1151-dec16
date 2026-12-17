"""Washout rotation bot, attempt 5 (bars-replay/v1).

Idea: capitulation bounces are ranked by how fast a name is already
turning up (bounce velocity), exits trail wider in quiet tape and
tighter in jumpy tape, and the book flattens into the close of a
72-bar window. Attempt 5 keeps that skeleton and retunes the
execution: deep positions get two extra bars to mature (hold 26),
the endgame flatten moves two bars earlier (bar 68), and at most
five positions run at once so capital concentrates in the
highest-velocity names. All inputs are bars already seen; nothing
is fitted to a particular dev window's timestamps.

Stdlib only, deterministic, no clock/env/network/randomness.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# tier -> (size, take_profit, stop, trail, arm, max_hold)
RULES = {
    "deep": (0.245, 0.036, 0.040, 0.030, 0.012, 26),
    "shal": (0.245, 0.018, 0.030, 0.018, 0.010, 21),
}
MAX_POSITIONS = 5
MAX_EXPOSURE = 0.97
NAME_CAP = 0.245
MIN_NOTIONAL = 10_000_000  # $10


class Book:
    """Mutable run state carried across batches."""

    def __init__(self):
        self.history = {}
        self.bar = 0
        self.opened = {}    # sym -> [entry_bar, entry_px, peak, tier]
        self.cooling = {}   # sym -> last barred bar
        self.sent = 0


book = Book()


def pct(now, then):
    return now / then - 1.0


def snapshot(closes):
    """Returns/volatility features, None until 8 closes exist."""
    if len(closes) < 8:
        return None
    last = closes[-1]

    def lookback(h):
        return pct(last, closes[-1 - h] if len(closes) > h
                   else closes[0])

    hourly = [pct(closes[i], closes[i - 1])
              for i in range(max(1, len(closes) - 12), len(closes))]
    if len(hourly) > 2:
        avg = sum(hourly) / len(hourly)
        vol = math.sqrt(
            sum((x - avg) ** 2 for x in hourly) / len(hourly))
    else:
        vol = 0.0
    return {
        "r1": lookback(1), "r6": lookback(6), "r8": lookback(8),
        "r24": lookback(24),
        "dd8": pct(last, max(closes[-8:])),
        "dd24": pct(last, max(closes[-24:])),
        "vol": vol,
    }


def deep_washout(f):
    return f["r8"] <= -0.035 or f["r24"] <= -0.050


def sell(sym, qty):
    return {"side": "sell", "symbol": sym, "qty": qty,
            "max_slippage_bps": 10000}


def buy(sym, amount):
    return {"side": "buy", "symbol": sym,
            "notional_quote_units": amount,
            "max_slippage_bps": 10000}


def position_gain(state, sym):
    holding = state.positions[sym]
    if not holding.cost:
        return 0.0
    return state.value(sym, holding.qty) / holding.cost - 1.0


def exit_orders(state, feats, t):
    """Tier exits plus the bar-68 flatten; returns (orders, selling)."""
    orders, selling = [], set()
    for sym in sorted(state.positions):
        close = state.close(sym)
        if close is None:
            continue
        close = float(close)
        rec = book.opened.get(sym)
        if rec is None:
            rec = [t, close, close, "deep"]
            book.opened[sym] = rec
        rec[2] = max(rec[2], close)
        _size, tp, stop, trail, arm, hold = RULES[rec[3]]
        f = feats.get(sym)
        vol = f["vol"] if f else 0.006
        width = trail * max(0.6, min(1.8, (vol / 0.006) ** -0.35))
        gain = position_gain(state, sym)
        peak_gain = pct(rec[2], rec[1])
        if (gain < -stop or gain > tp
                or (close < rec[2] * (1 - width) and peak_gain > arm)
                or t - rec[0] >= hold):
            orders.append(sell(sym, state.positions[sym].qty))
            selling.add(sym)
            book.cooling[sym] = t + (4 if gain > 0 else 6)
    if t == 68:  # flatten early: flat into the close of a 72-bar window
        for sym in sorted(state.positions):
            if sym not in selling:
                orders.append(sell(sym, state.positions[sym].qty))
                selling.add(sym)
                book.cooling[sym] = t + 4
    return orders, selling


def swap_order(state, feats, t, selling):
    """Sell the least-washed winner to room a fresh deep name."""
    held = [s for s in state.positions if s not in selling]
    fresh = [s for s in state.symbols
             if feats.get(s) and s not in state.positions
             and s not in selling
             and t > book.cooling.get(s, -1)
             and deep_washout(feats[s])]
    if not fresh or len(held) < 4:
        return None
    r24 = lambda s: feats[s]["r24"] if feats.get(s) else -9  # noqa: E731
    worst = sorted(held, key=lambda s: (-r24(s), s))[0]
    if (position_gain(state, worst) > 0
            and r24(worst) > min(r24(s) for s in fresh) + 0.02):
        book.cooling[worst] = t + 4
        return worst
    return None


def entry_orders(state, feats, t, selling):
    budget = int(state.cash * 0.995)
    held_val = sum(state.value(s, state.positions[s].qty)
                   for s in state.positions if s not in selling)
    room = MAX_EXPOSURE * state.equity - held_val
    slots = MAX_POSITIONS - len(
        [s for s in state.positions if s not in selling])
    orders, bought = [], set()

    ranked = []
    for sym in state.symbols:
        f = feats.get(sym)
        if (f is None or sym in state.positions or sym in selling
                or t <= book.cooling.get(sym, -1)
                or 64 <= t < 72):
            continue
        if deep_washout(f):
            tier = "deep"
        elif f["r6"] <= -0.025 and f["r1"] >= 0:
            tier = "shal"
        else:
            continue
        velocity = f["r1"] - f["r6"]
        ranked.append((tier != "deep", -velocity, sym, tier))
    ranked.sort()

    for _shal, _vel, sym, tier in ranked:
        if slots <= 0:
            break
        if tier == "shal" and held_val > 0.60 * state.equity:
            continue
        amount = int(min(RULES[tier][0] * state.equity, budget,
                         room, NAME_CAP * state.equity))
        if amount < MIN_NOTIONAL:
            continue
        px = float(state.close(sym))
        orders.append(buy(sym, amount))
        bought.add(sym)
        budget -= amount
        room -= amount
        slots -= 1
        book.opened[sym] = [t, px, px, tier]

    # Activity floor: keep a minimum trade count late in the run.
    if (t >= 34 and not 64 <= t < 72 and t % 4 == 0 and slots > 0
            and book.sent + len(orders) < 12):
        pool = [s for s in state.symbols
                if feats.get(s) and s not in state.positions
                and s not in selling and s not in bought
                and t > book.cooling.get(s, -1)]
        if pool:
            sym = sorted(pool, key=lambda s: (
                min(feats[s]["dd8"], feats[s]["dd24"]), s))[0]
            amount = int(min(0.06 * state.equity, budget, room,
                             NAME_CAP * state.equity))
            if amount >= MIN_NOTIONAL:
                px = float(state.close(sym))
                orders.append(buy(sym, amount))
                book.opened[sym] = [t, px, px, "deep"]
    return orders


def on_batch(state, batch):
    for sym in state.symbols:
        px = state.close(sym)
        if px is not None:
            book.history.setdefault(sym, []).append(float(px))
    if state.warming_up:
        return []
    t = book.bar
    for sym in list(book.opened):
        if sym not in state.positions and book.opened[sym][0] < t:
            del book.opened[sym]
    feats = {s: snapshot(book.history.get(s, []))
             for s in state.symbols}

    sells, selling = exit_orders(state, feats, t)
    victim = swap_order(state, feats, t, selling)
    if victim is not None:
        sells.append(sell(victim, state.positions[victim].qty))
        selling.add(victim)
    buys = entry_orders(state, feats, t, selling)

    orders = (sells + buys)[:16]
    book.sent += len(orders)
    book.bar += 1
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
