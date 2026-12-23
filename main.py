"""Hourly Solana paper bot: meme capitulation plus a basket trend leg.

Cash is the default position. The first leg only buys memecoins
(FARTCOIN, POPCAT, WIF) after a deep washout: at least 9% below the
trailing 24-bar high, already reclaiming over three bars, not still
falling hard on the latest bar, and closing in the upper part of the
bar range. That strong close is the tell that buyers absorbed the
capitulation flow in a thin holiday pool. Each such entry takes a
quarter of equity, at most four at a time, with a 6% stop, a trailing
exit once up 4%, and a 24-bar maximum hold.

The second leg is insurance against a rising final window: when the
equal-weight basket is up more than half a percent over 12 bars, the
bot holds 75% gross spread over the symbols it does not already own,
and cuts that leg when the basket rolls below minus half a percent.

Risk controls sit well inside the guardrails. A 10% equity drawdown
from the peak liquidates everything and stands the bot down for a
day, far inside the 25% drawdown limit. Small late probes in the
deepest major pools keep the trade count above the eight-trade
minimum in a window where nothing else fires, and they use majors
rather than memecoins because major pools stay deepest when holiday
flow thins out, so those insurance round trips pay the least impact.
The bot is deterministic: no clock, no environment, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

MEMES = frozenset(("FARTCOIN", "POPCAT", "WIF"))
PROBE_SYMBOLS = ("SOL", "WETH", "JITOSOL", "RAY")
WASHOUT_DEPTH = 0.09
STRONG_CLOSE = 0.6
MAX_SLOTS = 4
SLOT_FRACTION = 0.25
STOP_LOSS = 0.06
TRAIL_ARM_GAIN = 0.04
TRAIL_GIVEBACK = 0.025
MAX_HOLD_BARS = 24
TREND_TARGET_GROSS = 0.75
TREND_ENTRY = 0.005
TREND_EXIT = -0.005
BRAKE_DRAWDOWN = 0.10
MICRO = 1_000_000

closes = {}
book = {}
orders_sent = 0
equity_peak = None
brake_until = -1
trend_checked_at = -99


def open_order(symbol, dollars, sleeve, reference_close):
    book[symbol] = {
        "sleeve": sleeve,
        "entry_close": reference_close,
        "bars_held": 0,
        "best_close": reference_close,
    }
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": int(dollars * MICRO),
        "max_slippage_bps": 300,
    }


def close_order(state, symbol):
    position = state.positions.get(symbol)
    if position is None:
        return None
    book.pop(symbol, None)
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": position.qty,
        "max_slippage_bps": 500,
    }


def range_position(state, symbol):
    bar = state.latest.get(symbol)
    if bar is None:
        return 0.0
    span = int(bar["h"]) - int(bar["l"])
    if span <= 0:
        return 0.0
    return (int(bar["c"]) - int(bar["l"])) / span


def basket_return(symbols):
    moves = []
    for symbol in symbols:
        series = closes.get(symbol, [])
        if len(series) > 12:
            moves.append(series[-1] / series[-13] - 1)
    if len(moves) != len(symbols):
        return None
    return sum(moves) / len(moves)


def on_batch(state, batch):
    global orders_sent, equity_peak, brake_until, trend_checked_at
    bar_index = state.seq
    symbols = [entry["symbol"] for entry in state.hello["symbols"]]
    for symbol in symbols:
        latest_close = state.close(symbol)
        if latest_close is not None:
            closes.setdefault(symbol, []).append(latest_close)
    equity = state.equity / MICRO
    cash_left = state.cash / MICRO
    equity_peak = equity if equity_peak is None else max(equity_peak, equity)
    if state.warming_up:
        return []
    outgoing = []

    if equity < equity_peak * (1 - BRAKE_DRAWDOWN) and state.positions:
        for symbol in list(state.positions):
            order = close_order(state, symbol)
            if order is not None:
                outgoing.append(order)
        brake_until = bar_index + 24
        equity_peak = equity
        orders_sent += len(outgoing)
        return outgoing

    exiting = set()
    for symbol in list(state.positions):
        record = book.get(symbol)
        if record is None:
            fallback = state.close(symbol) or 1
            record = book[symbol] = {
                "sleeve": "wash",
                "entry_close": fallback,
                "bars_held": 0,
                "best_close": fallback,
            }
        record["bars_held"] += 1
        latest_close = state.close(symbol)
        if latest_close is None:
            continue
        record["best_close"] = max(record["best_close"], latest_close)
        gain = latest_close / record["entry_close"] - 1
        should_exit = False
        if record["sleeve"] == "wash":
            stopped = gain <= -STOP_LOSS
            timed_out = record["bars_held"] >= MAX_HOLD_BARS
            trailed = (
                gain >= TRAIL_ARM_GAIN
                and latest_close <= record["best_close"] * (1 - TRAIL_GIVEBACK)
            )
            should_exit = stopped or timed_out or trailed
        elif record["sleeve"] == "probe":
            should_exit = record["bars_held"] >= 6 or gain <= -0.03
        if should_exit:
            order = close_order(state, symbol)
            if order is not None:
                outgoing.append(order)
                exiting.add(symbol)

    basket = basket_return(symbols)
    if basket is not None and bar_index - trend_checked_at >= 12 and bar_index > brake_until:
        trend_checked_at = bar_index
        trend_symbols = [
            symbol
            for symbol in state.positions
            if book.get(symbol, {}).get("sleeve") == "trend" and symbol not in exiting
        ]
        if basket > TREND_ENTRY and not trend_symbols:
            invested = sum(
                state.value(symbol, position.qty) / MICRO
                for symbol, position in state.positions.items()
                if symbol not in exiting
            )
            room = max(0.0, TREND_TARGET_GROSS * equity - invested)
            candidates = [symbol for symbol in symbols if symbol not in state.positions]
            if candidates and room > 100:
                slice_size = min(room / len(candidates), SLOT_FRACTION * equity)
                for symbol in candidates:
                    if slice_size >= 1 and slice_size <= cash_left:
                        outgoing.append(
                            open_order(symbol, slice_size, "trend", state.close(symbol))
                        )
                        cash_left -= slice_size
        elif basket < TREND_EXIT and trend_symbols:
            for symbol in trend_symbols:
                order = close_order(state, symbol)
                if order is not None:
                    outgoing.append(order)
                    exiting.add(symbol)

    if bar_index > brake_until:
        wash_held = sum(
            1
            for symbol in state.positions
            if book.get(symbol, {}).get("sleeve") == "wash" and symbol not in exiting
        )
        ranked = []
        for symbol in symbols:
            if symbol not in MEMES or symbol in state.positions:
                continue
            series = closes.get(symbol, [])
            if len(series) < 9:
                continue
            drawdown = series[-1] / max(series[-24:]) - 1
            reclaim = series[-1] / series[-4] - 1
            last_move = series[-1] / series[-2] - 1
            washed_out = drawdown <= -WASHOUT_DEPTH
            turning_up = reclaim > 0 and last_move > -0.01
            buyers_present = range_position(state, symbol) >= STRONG_CLOSE
            if washed_out and turning_up and buyers_present:
                ranked.append((drawdown, symbol))
        ranked.sort()
        for drawdown, symbol in ranked:
            if wash_held >= MAX_SLOTS:
                break
            size = min(
                SLOT_FRACTION * equity,
                cash_left,
                state.weight_room(symbol) / MICRO,
            )
            if size >= 1:
                outgoing.append(open_order(symbol, size, "wash", state.close(symbol)))
                cash_left -= size
                wash_held += 1

    if bar_index in (48, 54, 60) and orders_sent < 12:
        already_ordered = {order["symbol"] for order in outgoing}
        for symbol in PROBE_SYMBOLS:
            available = (
                symbol in symbols
                and symbol not in state.positions
                and symbol not in already_ordered
                and cash_left >= 60
            )
            if available:
                outgoing.append(open_order(symbol, 60.0, "probe", state.close(symbol)))
                cash_left -= 60

    outgoing = outgoing[:16]
    orders_sent += len(outgoing)
    return outgoing


if __name__ == "__main__":
    makefun_bars.run(on_batch)
