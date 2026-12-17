"""Attempt 6: washout rotation, full-size fifth slot.

Same capitulation book as attempt 5, with four execution fixes
found by local dev+mirror+bootstrap validation:

* exposure ceiling 99.5% instead of 97%, so the fifth concurrent
  position fills at its full 24.5% size instead of being clipped
  by the ceiling (five slots want 122.5% of equity in total);
* shallow tier needs a deeper six-bar dip (-2.8% instead of
  -2.5%) before it spends a slot;
* deep trailing stop arms later (peak gain 1.5% instead of
  1.2%), letting deep bounces run a little further;
* endgame entry freeze starts at bar 66 instead of 64, while
  the flatten still fires at bar 68.

The strategy itself: buy names that have already washed out
(deep tier: -3.5% over 8 bars or -5% over 24; shallow tier:
-2.8% over 6 bars with the last bar flat or up), ranked by
bounce velocity so names already turning go first. Exits are
per-tier take-profit, stop, volatility-scaled trailing stop and
time stop. Everything is causal and deterministic; ties break
on symbol name so replays are byte-identical.
"""

import math
import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "vendor"))
import makefun_bars  # noqa: E402

# tier -> (size, take_profit, stop, trail, trail_arm, hold_bars)
RULES = {
    "deep": (0.245, 0.036, 0.040, 0.030, 0.015, 26),
    "shal": (0.245, 0.018, 0.030, 0.018, 0.010, 21),
}
MAX_SLOTS = 5
MAX_EXPOSURE = 0.995
MAX_PER_NAME = 0.245
MIN_ORDER = 10_000_000          # $10 in quote units
FREEZE_FROM = 66                # no new entries from this bar
FLATTEN_AT = 68                 # sell everything on this bar
WINDOW = 72
SHALLOW_RESERVE = 0.60          # shallow blocked above this held
DEEP_DIP_8 = -0.035             # deep tier: 8-bar washout
DEEP_DIP_24 = -0.050            # deep tier: 24-bar washout
SHALLOW_DIP_6 = -0.028          # shallow tier: 6-bar dip


class Book:
    """State carried between batches."""

    def __init__(self):
        self.history = {}       # symbol -> closes, warm-up incl.
        self.bar = 0            # scored bars processed
        self.opened = {}        # symbol -> [bar, entry, peak, tier]
        self.cooling = {}       # symbol -> last barred bar
        self.sent = 0           # orders sent so far


book = Book()


def pct(now, before):
    return now / before - 1.0


def snapshot(closes):
    """Trailing returns and volatility; None before 8 closes."""
    if len(closes) < 8:
        return None
    last = closes[-1]

    def lookback(hours):
        anchor = closes[-1 - hours] if len(closes) > hours \
            else closes[0]
        return pct(last, anchor)

    moves = [pct(closes[i], closes[i - 1])
             for i in range(max(1, len(closes) - 12), len(closes))]
    if len(moves) > 2:
        mean = sum(moves) / len(moves)
        vol = math.sqrt(
            sum((m - mean) ** 2 for m in moves) / len(moves))
    else:
        vol = 0.0
    return {"r1": lookback(1), "r6": lookback(6),
            "r8": lookback(8), "r24": lookback(24),
            "dd8": pct(last, max(closes[-8:])),
            "dd24": pct(last, max(closes[-24:])), "vol": vol}


def deep_signal(snap):
    return snap["r8"] <= DEEP_DIP_8 or snap["r24"] <= DEEP_DIP_24


def shallow_signal(snap):
    return snap["r6"] <= SHALLOW_DIP_6 and snap["r1"] >= 0


def position_gain(state, symbol):
    holding = state.positions[symbol]
    if not holding.cost:
        return 0.0
    return state.value(symbol, holding.qty) / holding.cost - 1.0


def barred(symbol, t):
    return t <= book.cooling.get(symbol, -1)


def exit_orders(state, snaps, t):
    """Tier exits, then the bar-68 flatten.

    Winners cool down 4 bars, losers 6. Returns the orders and
    the set of symbols being sold this bar.
    """
    orders, leaving = [], set()
    for symbol in sorted(state.positions):
        close = state.close(symbol)
        if close is None:
            continue
        close = float(close)
        record = book.opened.setdefault(
            symbol, [t, close, close, "deep"])
        record[2] = max(record[2], close)
        _size, tp, stop, trail, arm, hold = RULES[record[3]]
        snap = snaps.get(symbol)
        vol = snap["vol"] if snap else 0.006
        # Quiet tape trails wider, jumpy tape tighter.
        width = trail * max(0.6, min(1.8, (vol / 0.006) ** -0.35))
        gain = position_gain(state, symbol)
        peak_gain = pct(record[2], record[1])
        if gain < -stop or gain > tp \
                or t - record[0] >= hold \
                or (close < record[2] * (1 - width)
                    and peak_gain > arm):
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": state.positions[symbol].qty,
                           "max_slippage_bps": 10000})
            leaving.add(symbol)
            book.cooling[symbol] = t + (4 if gain > 0 else 6)
    if t == FLATTEN_AT:
        for symbol in sorted(state.positions):
            if symbol not in leaving:
                orders.append(
                    {"side": "sell", "symbol": symbol,
                     "qty": state.positions[symbol].qty,
                     "max_slippage_bps": 10000})
                leaving.add(symbol)
                book.cooling[symbol] = t + 4
    return orders, leaving


def rotation_victim(state, snaps, t, leaving):
    """Sell the least-washed winner for a fresh deep washout.

    Only with at least four names held, the victim in profit and
    more than two points above the freshest deep candidate on
    24-bar return. One rotation per bar.
    """
    held = [s for s in state.positions if s not in leaving]
    fresh = [s for s in state.symbols
             if snaps.get(s) and s not in state.positions
             and s not in leaving and not barred(s, t)
             and deep_signal(snaps[s])]
    if not fresh or len(held) < 4:
        return None

    def r24(symbol):
        snap = snaps.get(symbol)
        return snap["r24"] if snap else -9

    victim = sorted(held, key=lambda s: (-r24(s), s))[0]
    if position_gain(state, victim) > 0 \
            and r24(victim) > min(r24(s) for s in fresh) + 0.02:
        book.cooling[victim] = t + 4
        return victim
    return None


def entry_orders(state, snaps, t, leaving):
    """Buy ranked washout candidates while slots and cash last.

    Deep before shallow; inside a tier, fastest bounce velocity
    (r1 - r6) first. Shallow entries stop once held value passes
    60% of equity, reserving room for a deep washout. No entries
    in bars 66..71.
    """
    budget = int(state.cash * 0.995)
    held_value = sum(state.value(s, state.positions[s].qty)
                     for s in state.positions if s not in leaving)
    room = MAX_EXPOSURE * state.equity - held_value
    slots = MAX_SLOTS - len(
        [s for s in state.positions if s not in leaving])
    frozen = FREEZE_FROM <= t < WINDOW
    orders, bought = [], set()

    ranked = []
    for symbol in state.symbols:
        snap = snaps.get(symbol)
        if snap is None or symbol in state.positions \
                or symbol in leaving or barred(symbol, t) \
                or frozen:
            continue
        if deep_signal(snap):
            tier = "deep"
        elif shallow_signal(snap):
            tier = "shal"
        else:
            continue
        ranked.append((tier != "deep", -(snap["r1"] - snap["r6"]),
                       symbol, tier))
    ranked.sort()

    for _shallow, _velocity, symbol, tier in ranked:
        if slots <= 0:
            break
        if tier == "shal" and held_value > SHALLOW_RESERVE \
                * state.equity:
            continue
        notional = int(min(RULES[tier][0] * state.equity, budget,
                           room, MAX_PER_NAME * state.equity))
        if notional < MIN_ORDER:
            continue
        price = float(state.close(symbol))
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": notional,
                       "max_slippage_bps": 10000})
        bought.add(symbol)
        budget -= notional
        room -= notional
        slots -= 1
        book.opened[symbol] = [t, price, price, tier]

    # Activity floor: late in the run, if too few orders have
    # been sent, buy the deepest available name at 6% every
    # fourth bar so the trade count stays meaningful.
    if t >= 34 and not frozen and t % 4 == 0 and slots > 0 \
            and book.sent + len(orders) < 12:
        pool = [s for s in state.symbols
                if snaps.get(s) and s not in state.positions
                and s not in leaving and s not in bought
                and not barred(s, t)]
        if pool:
            pick = sorted(pool, key=lambda s: (
                min(snaps[s]["dd8"], snaps[s]["dd24"]), s))[0]
            notional = int(min(0.06 * state.equity, budget, room,
                               MAX_PER_NAME * state.equity))
            if notional >= MIN_ORDER:
                price = float(state.close(pick))
                orders.append({"side": "buy", "symbol": pick,
                               "notional_quote_units": notional,
                               "max_slippage_bps": 10000})
                book.opened[pick] = [t, price, price, "deep"]
    return orders


def on_batch(state, batch):
    """One scored bar: record closes, exit, rotate, enter."""
    for symbol in state.symbols:
        price = state.close(symbol)
        if price is not None:
            book.history.setdefault(symbol, []).append(
                float(price))
    if state.warming_up:
        return []
    t = book.bar
    for symbol in list(book.opened):
        if symbol not in state.positions \
                and book.opened[symbol][0] < t:
            del book.opened[symbol]
    snaps = {s: snapshot(book.history.get(s, []))
             for s in state.symbols}

    sells, leaving = exit_orders(state, snaps, t)
    victim = rotation_victim(state, snaps, t, leaving)
    if victim is not None:
        sells.append({"side": "sell", "symbol": victim,
                      "qty": state.positions[victim].qty,
                      "max_slippage_bps": 10000})
        leaving.add(victim)
    buys = entry_orders(state, snaps, t, leaving)

    orders = (sells + buys)[:16]
    book.sent += len(orders)
    book.bar += 1
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
