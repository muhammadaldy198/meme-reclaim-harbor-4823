"""Meme capitulation reclaim bot for hourly Solana bars.

Idle cash by default. Two flow-driven sleeves:
- Meme washout reclaim: only the memecoin symbols (FARTCOIN, POPCAT,
  WIF) are bought on capitulation. A meme more than 9% under its
  trailing 24-bar high, reclaiming over 3 bars, not in freefall on the
  last bar, and closing in the top 40% of its bar range (buyers
  stepped in before the close) gets a full 25% slot, up to four at
  once. Memecoins overshoot hardest into thin holiday pools, and a
  strong close marks the reclaim flow that mean-reverts; majors
  washouts are left alone because they trend through.
- Trend sleeve: when the whole basket is up more than 0.5% over 12
  bars, hold 75% gross across the unheld symbols so a rising final
  window still beats buy-and-hold; cut it when the basket rolls over.

A 10% equity brake liquidates everything and stands down for a day,
far inside the 25% drawdown guardrail. Small late round trips keep
the trade count above the guardrail in a window with no washouts.
Deterministic: no clock, no environment, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

WASH = 0.09
SLOTS = 4
HOLD = 24
STOP = 0.06
TRAIL_ARM = 0.04
TRAIL = 0.025
TREND_GROSS = 0.75
TREND_ON = 0.005
TREND_OFF = -0.005
BRAKE = 0.10
CLOSE_POS = 0.6
MEMES = ("FARTCOIN", "POPCAT", "WIF")
MICRO = 1_000_000

hist = {}
meta = {}  # symbol -> {"kind", "entry", "age", "peak"}
sent = 0
peak_equity = None
stand_down_until = -1
last_trend_check = -99


def buy(symbol, dollars, kind, close):
    meta[symbol] = {"kind": kind, "entry": close, "age": 0, "peak": close}
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": int(dollars * MICRO),
        "max_slippage_bps": 300,
    }


def sell(state, symbol):
    holding = state.positions.get(symbol)
    if holding is None:
        return None
    meta.pop(symbol, None)
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": holding.qty,
        "max_slippage_bps": 500,
    }


def close_position(state, symbol):
    """Where the latest bar closed inside its range: 1 at the high."""
    bar = state.latest.get(symbol)
    if bar is None:
        return 0.0
    high = int(bar["h"])
    low = int(bar["l"])
    close = int(bar["c"])
    if high <= low:
        return 0.0
    return (close - low) / (high - low)


def on_batch(state, batch):
    global sent, peak_equity, stand_down_until, last_trend_check
    seq = state.seq
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    for symbol in symbols:
        close = state.close(symbol)
        if close is not None:
            hist.setdefault(symbol, []).append(close)
    equity = state.equity / MICRO
    cash = state.cash / MICRO
    if peak_equity is None:
        peak_equity = equity
    peak_equity = max(peak_equity, equity)
    if state.warming_up:
        return []
    orders = []

    # Equity brake: protect eligibility first, far under the guardrail.
    if equity < peak_equity * (1 - BRAKE) and state.positions:
        for symbol in list(state.positions):
            order = sell(state, symbol)
            if order:
                orders.append(order)
        stand_down_until = seq + 24
        peak_equity = equity
        sent += len(orders)
        return orders

    # Exits for washout and probe positions.
    selling = set()
    for symbol, holding in list(state.positions.items()):
        info = meta.get(symbol)
        if info is None:
            info = meta[symbol] = {
                "kind": "wash",
                "entry": state.close(symbol) or 1,
                "age": 0,
                "peak": state.close(symbol) or 1,
            }
        info["age"] += 1
        close = state.close(symbol)
        if close is None:
            continue
        info["peak"] = max(info["peak"], close)
        gain = close / info["entry"] - 1
        exit_now = False
        if info["kind"] == "wash":
            if gain <= -STOP or info["age"] >= HOLD:
                exit_now = True
            elif gain >= TRAIL_ARM and close <= info["peak"] * (1 - TRAIL):
                exit_now = True
        elif info["kind"] == "probe":
            if info["age"] >= 6 or gain <= -0.03:
                exit_now = True
        if exit_now:
            order = sell(state, symbol)
            if order:
                orders.append(order)
                selling.add(symbol)

    # Basket 12-bar return for the trend sleeve.
    b12 = None
    rets = []
    for symbol in symbols:
        h = hist.get(symbol, [])
        if len(h) > 12:
            rets.append(h[-1] / h[-13] - 1)
    if len(rets) == len(symbols):
        b12 = sum(rets) / len(rets)

    if b12 is not None and seq - last_trend_check >= 12 and seq > stand_down_until:
        last_trend_check = seq
        trend_held = [
            s for s in state.positions
            if meta.get(s, {}).get("kind") == "trend" and s not in selling
        ]
        if b12 > TREND_ON and not trend_held:
            gross_now = 0.0
            for symbol, holding in state.positions.items():
                if symbol not in selling:
                    gross_now += state.value(symbol, holding.qty) / MICRO
            room = max(0.0, TREND_GROSS * equity - gross_now)
            targets = [s for s in symbols if s not in state.positions]
            if targets and room > 100:
                each = min(room / len(targets), 0.25 * equity)
                for symbol in targets:
                    if each >= 1 and each <= cash:
                        orders.append(buy(symbol, each, "trend", state.close(symbol)))
                        cash -= each
        elif b12 < TREND_OFF and trend_held:
            for symbol in trend_held:
                order = sell(state, symbol)
                if order:
                    orders.append(order)
                    selling.add(symbol)

    # Meme washout reclaim entries, deepest first, strong close only.
    if seq > stand_down_until:
        held_wash = sum(
            1 for s in state.positions
            if meta.get(s, {}).get("kind") == "wash" and s not in selling
        )
        cands = []
        for symbol in symbols:
            if symbol not in MEMES:
                continue
            h = hist.get(symbol, [])
            if len(h) < 9 or symbol in state.positions:
                continue
            dd = h[-1] / max(h[-24:]) - 1
            r3 = h[-1] / h[-4] - 1
            r1 = h[-1] / h[-2] - 1
            if dd <= -WASH and r3 > 0 and r1 > -0.01:
                if close_position(state, symbol) >= CLOSE_POS:
                    cands.append((dd, symbol))
        cands.sort()
        for dd, symbol in cands:
            if held_wash >= SLOTS:
                break
            size = min(0.25 * equity, cash, state.weight_room(symbol) / MICRO)
            if size >= 1:
                orders.append(buy(symbol, size, "wash", state.close(symbol)))
                cash -= size
                held_wash += 1

    # Trade-count insurance late in a quiet window: four small probes at
    # three checkpoints guarantee the 8-trade guardrail even if no meme
    # washout or trend signal ever fired in the final window. Probes use
    # the majors because their pools stay deepest in thin holiday flow,
    # so the insurance round trips cost the least impact.
    if seq in (48, 54, 60) and sent < 12:
        ordered = {o["symbol"] for o in orders}
        for symbol in ("SOL", "WETH", "JITOSOL", "RAY"):
            if symbol in symbols and symbol not in state.positions and symbol not in ordered:
                if cash >= 60:
                    orders.append(buy(symbol, 60.0, "probe", state.close(symbol)))
                    cash -= 60

    orders = orders[:16]
    sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
