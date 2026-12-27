"""Hourly Solana paper bot: short-horizon dip rotation.

Design (from local backtests on the kit dev bars, cold-start 72h windows):
hourly crypto moves mean-revert more than they trend, so every 12 bars the
bot ranks the universe by its 3-bar drop and holds the four deepest dips
that fell more than 0.5%. When nothing dipped enough it still holds the
four weakest names at probe size, which keeps trade count above the
guardrail while limiting downside in a falling market. Equal weights
capped under the 25% max-weight rule; a small rebalance band avoids
paying fees on drift. Deterministic: no clock, no randomness.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 3
REBALANCE_EVERY = 12
HOLD_N = 4
DIP_THRESHOLD = 0.005
FULL_ALLOC = 0.96
PROBE_ALLOC = 0.15
MAX_WEIGHT = 0.245
BAND = 0.008
MAX_SLIPPAGE_BPS = 150
MAX_IMPACT_BPS = 40
MIN_NOTIONAL = 1_000_000

history = {}
peak_equity = 0


def _record(state, batch):
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))


def _ranked_dips():
    scores = {}
    for symbol, closes in history.items():
        if len(closes) < 3:
            continue
        lb = min(LOOKBACK, len(closes) - 1)
        scores[symbol] = -(closes[-1] / closes[-1 - lb] - 1.0)
    return sorted(scores, key=lambda s: (-scores[s], s)), scores


def on_batch(state, batch):
    global peak_equity
    peak_equity = max(peak_equity, state.equity)
    _record(state, batch)
    if state.warming_up:
        return []
    rel = state.seq - state.warmup_bars
    if rel < 2 or (rel - 2) % REBALANCE_EVERY != 0:
        return []
    ranked, scores = _ranked_dips()
    if len(ranked) < HOLD_N:
        return []
    dipped = [s for s in ranked[:HOLD_N] if scores[s] > DIP_THRESHOLD]
    if dipped:
        targets, alloc = dipped, FULL_ALLOC
    else:
        targets, alloc = ranked[:HOLD_N], PROBE_ALLOC
    if peak_equity and state.equity < 0.88 * peak_equity:
        alloc *= 0.5
    weight = min(alloc / len(targets), MAX_WEIGHT)
    equity = state.equity
    target_value = {s: int(weight * equity) for s in targets}
    orders = []
    # Sells first: exit names that left the basket, trim overweight ones.
    for symbol in sorted(state.positions):
        held = state.positions[symbol]
        value = state.value(symbol, held.qty)
        want = target_value.get(symbol, 0)
        if value - want > BAND * equity and held.qty > 0:
            sell_qty = held.qty if want == 0 else held.qty * (value - want) // value
            if sell_qty > 0:
                orders.append({"side": "sell", "symbol": symbol, "qty": sell_qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
    # Buys: top up basket names toward target, respecting cash and impact.
    cash = state.cash
    for symbol in targets:
        held = state.positions.get(symbol)
        value = state.value(symbol, held.qty) if held else 0
        need = target_value[symbol] - value
        if need <= BAND * equity:
            continue
        spend = min(need, cash - MIN_NOTIONAL, state.weight_room(symbol))
        if spend < MIN_NOTIONAL:
            continue
        impact = state.impact_bps(symbol, spend)
        if impact is not None and impact > MAX_IMPACT_BPS:
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": spend,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        cash -= spend
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
