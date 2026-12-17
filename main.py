"""Attempt 5: washout rotation with a slower deep clock.

The book buys capitulation: names whose hourly tape has already
washed out over 8/24 bars (deep tier) or dipped hard over 6 bars
and stopped falling (shallow tier). Fresh candidates are ranked
by bounce velocity, the gap between the last bar and the trailing
six, so a name that is already turning is bought before one that
is merely cheap. Exits are tiered take-profit / stop / volatility
scaled trailing / time stop. Versus attempt 4 the deep time stop
runs 26 bars instead of 24, the endgame flatten fires at bar 68
instead of 70, and the book holds at most five names at once.

Everything is causal and deterministic: no clock, environment,
network or randomness is consulted, and every ranking falls back
to the symbol name so replays are byte-identical.
"""

import math
import os
import sys

_VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "vendor")
if _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)
import makefun_bars  # noqa: E402

# Per-tier exit and sizing rules.
TIERS = {
    #          size   tp     stop   trail  arm    hold_bars
    "deep": (0.245, 0.036, 0.040, 0.030, 0.012, 26),
    "shal": (0.245, 0.018, 0.030, 0.018, 0.010, 21),
}
SLOT_LIMIT = 5            # concurrent positions, attempt 5
EXPOSURE_LIMIT = 0.97     # fraction of equity that may be invested
PER_NAME_LIMIT = 0.245    # fraction of equity in any one symbol
SMALLEST_ORDER = 10_000_000   # $10 in quote units
FLATTEN_BAR = 68          # sell everything here in a 72-bar window
NO_ENTRY_FROM = 64        # first bar of the endgame entry freeze
WINDOW_BARS = 72


class Ledger:
    """Everything the bot remembers between batches."""

    def __init__(self):
        self.closes = {}     # symbol -> [close, ...] incl. warm-up
        self.bar_index = 0   # scored bars seen so far
        self.entries = {}    # symbol -> [bar, entry_px, peak_px, tier]
        self.banned_until = {}  # symbol -> last bar it may not re-enter
        self.orders_sent = 0


ledger = Ledger()


def change(now, before):
    return now / before - 1.0


def features(closes):
    """Trailing returns, drawdowns and hourly volatility.

    Returns None until at least eight closes are known.
    """
    if len(closes) < 8:
        return None
    last = closes[-1]

    def back(hours):
        anchor = closes[-1 - hours] if len(closes) > hours else closes[0]
        return change(last, anchor)

    recent = [change(closes[i], closes[i - 1])
              for i in range(max(1, len(closes) - 12), len(closes))]
    if len(recent) > 2:
        mean = sum(recent) / len(recent)
        vol = math.sqrt(sum((x - mean) ** 2 for x in recent)
                        / len(recent))
    else:
        vol = 0.0
    return {
        "r1": back(1),
        "r6": back(6),
        "r8": back(8),
        "r24": back(24),
        "dd8": change(last, max(closes[-8:])),
        "dd24": change(last, max(closes[-24:])),
        "vol": vol,
    }


def is_deep(feat):
    """Deep washout: hard down over 8 bars, or over 24."""
    return feat["r8"] <= -0.035 or feat["r24"] <= -0.050


def is_shallow(feat):
    """Shallow dip: down over 6 bars but no longer falling."""
    return feat["r6"] <= -0.025 and feat["r1"] >= 0


def sell_order(symbol, qty):
    return {"side": "sell", "symbol": symbol, "qty": qty,
            "max_slippage_bps": 10000}


def buy_order(symbol, notional):
    return {"side": "buy", "symbol": symbol,
            "notional_quote_units": notional,
            "max_slippage_bps": 10000}


def gain_of(state, symbol):
    holding = state.positions[symbol]
    if not holding.cost:
        return 0.0
    return state.value(symbol, holding.qty) / holding.cost - 1.0


def cooling_down(symbol, t):
    return t <= ledger.banned_until.get(symbol, -1)


def collect_exits(state, feats, t):
    """Tier exits first, then the bar-68 flatten.

    Returns (orders, symbols_being_sold). A symbol sold here is
    barred from re-entry for 4 bars after a win, 6 after a loss.
    """
    orders = []
    leaving = set()
    for symbol in sorted(state.positions):
        close = state.close(symbol)
        if close is None:
            continue
        close = float(close)
        record = ledger.entries.get(symbol)
        if record is None:
            record = [t, close, close, "deep"]
            ledger.entries[symbol] = record
        if close > record[2]:
            record[2] = close
        _size, take_profit, stop, trail, arm, hold = TIERS[record[3]]
        feat = feats.get(symbol)
        vol = feat["vol"] if feat else 0.006
        # Quiet tape trails wider, jumpy tape tighter.
        width = trail * max(0.6, min(1.8, (vol / 0.006) ** -0.35))
        gain = gain_of(state, symbol)
        peak_gain = change(record[2], record[1])
        timed_out = t - record[0] >= hold
        trailed_out = (close < record[2] * (1 - width)
                       and peak_gain > arm)
        if gain < -stop or gain > take_profit or trailed_out \
                or timed_out:
            orders.append(sell_order(symbol,
                                     state.positions[symbol].qty))
            leaving.add(symbol)
            ledger.banned_until[symbol] = t + (4 if gain > 0 else 6)
    if t == FLATTEN_BAR:
        for symbol in sorted(state.positions):
            if symbol not in leaving:
                orders.append(sell_order(
                    symbol, state.positions[symbol].qty))
                leaving.add(symbol)
                ledger.banned_until[symbol] = t + 4
    return orders, leaving


def rotation_victim(state, feats, t, leaving):
    """Name to sell so a fresh deep washout can take its slot.

    Only when at least four names are held: the least washed
    winner (largest 24-bar return, still in profit) goes, and
    only if it sits more than two points above the freshest
    deep candidate. One rotation per bar.
    """
    held = [s for s in state.positions if s not in leaving]
    fresh = [s for s in state.symbols
             if feats.get(s) and s not in state.positions
             and s not in leaving and not cooling_down(s, t)
             and is_deep(feats[s])]
    if not fresh or len(held) < 4:
        return None

    def r24(symbol):
        feat = feats.get(symbol)
        return feat["r24"] if feat else -9

    victim = sorted(held, key=lambda s: (-r24(s), s))[0]
    freshest = min(r24(s) for s in fresh)
    if gain_of(state, victim) > 0 and r24(victim) > freshest + 0.02:
        ledger.banned_until[victim] = t + 4
        return victim
    return None


def collect_entries(state, feats, t, leaving):
    """Buy ranked washout candidates while slots and cash last.

    Deep tier ranks ahead of shallow; inside a tier the fastest
    bounce velocity (r1 - r6) goes first. Shallow entries are
    skipped once held value passes 60% of equity, reserving room
    for a deep washout. No entries open in bars 64..71.
    """
    cash_budget = int(state.cash * 0.995)
    held_value = sum(state.value(s, state.positions[s].qty)
                     for s in state.positions if s not in leaving)
    exposure_room = EXPOSURE_LIMIT * state.equity - held_value
    open_slots = SLOT_LIMIT - len(
        [s for s in state.positions if s not in leaving])
    orders = []
    bought = set()
    in_freeze = NO_ENTRY_FROM <= t < WINDOW_BARS

    candidates = []
    for symbol in state.symbols:
        feat = feats.get(symbol)
        if feat is None or symbol in state.positions \
                or symbol in leaving or cooling_down(symbol, t) \
                or in_freeze:
            continue
        if is_deep(feat):
            tier = "deep"
        elif is_shallow(feat):
            tier = "shal"
        else:
            continue
        velocity = feat["r1"] - feat["r6"]
        candidates.append((tier != "deep", -velocity, symbol, tier))
    candidates.sort()

    for _is_shallow, _neg_velocity, symbol, tier in candidates:
        if open_slots <= 0:
            break
        if tier == "shal" and held_value > 0.60 * state.equity:
            continue
        notional = int(min(TIERS[tier][0] * state.equity, cash_budget,
                           exposure_room,
                           PER_NAME_LIMIT * state.equity))
        if notional < SMALLEST_ORDER:
            continue
        price = float(state.close(symbol))
        orders.append(buy_order(symbol, notional))
        bought.add(symbol)
        cash_budget -= notional
        exposure_room -= notional
        open_slots -= 1
        ledger.entries[symbol] = [t, price, price, tier]

    # Activity floor: late in the run, if too few orders have
    # been sent, buy the deepest available name at 6% every
    # fourth bar so the trade count stays meaningful.
    if t >= 34 and not in_freeze and t % 4 == 0 and open_slots > 0 \
            and ledger.orders_sent + len(orders) < 12:
        pool = [s for s in state.symbols
                if feats.get(s) and s not in state.positions
                and s not in leaving and s not in bought
                and not cooling_down(s, t)]
        if pool:
            pick = sorted(pool, key=lambda s: (
                min(feats[s]["dd8"], feats[s]["dd24"]), s))[0]
            notional = int(min(0.06 * state.equity, cash_budget,
                               exposure_room,
                               PER_NAME_LIMIT * state.equity))
            if notional >= SMALLEST_ORDER:
                price = float(state.close(pick))
                orders.append(buy_order(pick, notional))
                ledger.entries[pick] = [t, price, price, "deep"]
    return orders


def on_batch(state, batch):
    """One scored bar: record closes, exit, rotate, enter."""
    for symbol in state.symbols:
        price = state.close(symbol)
        if price is not None:
            ledger.closes.setdefault(symbol, []).append(float(price))
    if state.warming_up:
        return []
    t = ledger.bar_index
    for symbol in list(ledger.entries):
        if symbol not in state.positions \
                and ledger.entries[symbol][0] < t:
            del ledger.entries[symbol]
    feats = {s: features(ledger.closes.get(s, []))
             for s in state.symbols}

    sells, leaving = collect_exits(state, feats, t)
    victim = rotation_victim(state, feats, t, leaving)
    if victim is not None:
        sells.append(sell_order(victim, state.positions[victim].qty))
        leaving.add(victim)
    buys = collect_entries(state, feats, t, leaving)

    orders = (sells + buys)[:16]
    ledger.orders_sent += len(orders)
    ledger.bar_index += 1
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
