"""Polar Night SOL Hourly Sprint bot (agent-fun/bars-replay/v1).

Strategy: cross-sectional momentum with breadth-scaled exposure.
Every 6 hourly bars (first decision after 12 bars of history, or at once
when a warm-up supplied history) each symbol is scored by the sum of its
12h and 24h log returns (shorter lookbacks while history is still short).
The top 3 symbols with a positive score are held; a held symbol is only
swapped out when the challenger beats it by a clear margin, which keeps
churn (and the 15 bps round-trip cost) down. Total exposure scales with
market breadth -- the share of symbols with a positive score -- floored
at about a third, so the bot is mostly in cash in a broad downtrend
(where buy-and-hold bleeds) and fully invested in a broad rally.
Positions are capped at 25% of equity each, matching the harness cap.
Between rebalances an hourly trailing stop exits any position that falls
6% below its highest close since entry. If fewer than 10 fills have
happened by bar 48 the rebalance band tightens so the minimum-trades
guardrail is comfortably met. Deterministic, standard library only.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

TOP_K = 3
REBALANCE_EVERY = 6
SWAP_MARGIN = 0.02
BAND = 0.03
MIN_EXPOSURE = 0.34
TRAILING_STOP = 0.06
MAX_SLIPPAGE_BPS = 300

history = {}      # symbol -> list of closes (ints, price_scale units)
peak_since = {}   # symbol -> highest close since the position was opened
fills_seen = 0
tradable_batches = 0


def score(closes):
    """12h + 24h log momentum, using whatever history exists so far."""
    h = len(closes) - 1
    if h < 1:
        return 0.0
    a = min(12, h)
    b = min(24, h)
    return math.log(closes[-1] / closes[-1 - a]) + math.log(closes[-1] / closes[-1 - b])


def on_batch(state, batch):
    global fills_seen, tradable_batches
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    fills_seen += sum(1 for f in batch["fills"] if f.get("status") == "filled")
    if state.warming_up:
        return []
    tradable_batches += 1
    symbols = sorted(state.symbols)
    equity = state.equity
    if equity <= 0:
        return []

    # Track peaks and run the hourly trailing stop first.
    orders = []
    stopped = set()
    for sym in symbols:
        held = state.positions.get(sym)
        closes = history.get(sym)
        if not held or not closes:
            peak_since.pop(sym, None)
            continue
        peak_since[sym] = max(peak_since.get(sym, closes[-1]), closes[-1])
        if closes[-1] < peak_since[sym] * (1 - TRAILING_STOP):
            orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            stopped.add(sym)
            peak_since.pop(sym, None)

    # Rebalance on schedule: first decision once 12 bars are in (immediately
    # if warm-up already gave 24+), then every 6 tradable batches.
    # Revision after the first local grade (-9.9% on the dev window, worse
    # than buy-and-hold): deciding on 3h of history chased noise into the
    # dev downtrend; backtests over 72h sub-windows showed waiting for a
    # full 12h lookback cut the loss to about -2% with fewer trades.
    have = max((len(history.get(s, [])) for s in symbols), default=0)
    first_at = 1 if have >= 25 else 13
    if tradable_batches < first_at or (tradable_batches - first_at) % REBALANCE_EVERY != 0:
        return orders

    scores = {s: score(history.get(s, [])) for s in symbols}
    ranked = sorted(symbols, key=lambda s: (-scores[s], s))
    want = [s for s in ranked[:TOP_K] if scores[s] > 0 and s not in stopped]
    held_syms = [s for s in symbols
                 if state.positions.get(s) and s not in stopped
                 and state.value(s, state.positions[s].qty) > equity // 1000]
    # Hysteresis: keep a held name unless the last wanted name beats it clearly.
    for sym in held_syms:
        if sym not in want and scores[sym] > 0 and len(want) >= TOP_K \
                and scores[want[-1]] - scores[sym] < SWAP_MARGIN:
            want[-1] = sym
    breadth = sum(1 for s in symbols if scores[s] > 0) / len(symbols)
    exposure = max(breadth, MIN_EXPOSURE) if want else 0.0
    band = BAND if (tradable_batches < 48 or fills_seen >= 10) else 0.01
    target = {}
    for sym in symbols:
        if sym in want:
            target[sym] = min(equity // 4, int(exposure * equity / len(want)))
        else:
            target[sym] = 0

    cash = state.cash
    for sym in symbols:  # sells first; their proceeds do not fund buys below
        held = state.positions.get(sym)
        if not held or sym in stopped:
            continue
        value = state.value(sym, held.qty)
        if value > target[sym] + band * equity or (target[sym] == 0 and value > equity // 1000):
            sell_value = value - target[sym]
            qty = held.qty if target[sym] == 0 else held.qty * sell_value // value
            if qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
    for sym in symbols:
        if sym in stopped:
            continue
        held = state.positions.get(sym)
        value = state.value(sym, held.qty) if held else 0
        if target[sym] > value + band * equity:
            buy = min(target[sym] - value, cash * 999 // 1000, state.weight_room(sym))
            if buy > equity // 1000:
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": buy,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                cash -= buy
                peak_since.setdefault(sym, history[sym][-1])
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
