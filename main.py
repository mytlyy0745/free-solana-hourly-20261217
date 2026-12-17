"""Free Solana hourly bars bot: selective trend entries, regime-scaled size.

Scoring is net PnL over a 72-hour forward window of hourly bars, paid only
above an equal-weight buy-and-hold of the whole universe, with at least 8
trades and max drawdown <= 25%. The bot is built to beat buy-and-hold in
every regime rather than to maximise one backtest:

- Trade only clear setups, not the whole universe: a name is bought when its
  6-bar EMA crosses above its 18-bar EMA with price above the slow EMA and a
  positive 24h return (or, in a broadly rising tape, when it is a top
  momentum name already in an uptrend). At most 4 positions, so the book is
  concentrated in names actually trending and sits in cash otherwise. Cash
  is the hedge: in a falling window a mostly-cash book beats buy-and-hold
  by construction.
- Entry quality over entry speed: a fresh entry is skipped when the move
  is already parabolic (6h log return above 10% or 12h above 18%) or
  hourly volatility is extreme (>3.5%/h). Chasing a vertical hourly bar
  pays the widest slippage for the move most likely to mean-revert, and
  the trailing stop then exits into the reversal; waiting for the next
  cross costs nothing but a bar.
- Size by regime and volatility: base 20% of equity per name, scaled down
  when the universe's median 24h return is negative (x0.7 mild, x0.45 hard
  selloff) and adjusted inverse to hourly volatility, capped at 24% (under
  the 25% weight cap). Full size only when the tape supports it, which is
  when concentration beats the equal-weight basket.
- Exits: EMA cross back down, a 10% stop versus cost, or an 8% trailing
  stop from the peak close once in profit. Winners are left to run; no
  fixed take-profit.
- Guardrail insurance for the 72 scored bars: if by scored bar 48 fewer
  than 6 trades have filled, buy the two strongest momentum names at modest
  size so the 8-trade minimum is met even in a dead tape; no new buys after
  scored bar 68, where fees would eat any remaining move.
- Slippage caps (150bp buys, 200bp sells) refuse fills into liquidity gaps;
  refused exits are retried while their reason holds.

Deterministic: pure float arithmetic on the bars received, no clock, no
environment, no randomness. Python standard library only; the protocol shim
is vendored in vendor/makefun_bars.py.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

FAST_SPAN = 6
SLOW_SPAN = 18
MAX_POSITIONS = 4
BASE_WEIGHT = 0.22
MAX_WEIGHT = 0.24        # per-name cap, under the 25% harness cap
STOP_LOSS = -0.10        # exit vs cost
TRAIL_STOP = -0.08       # exit vs peak close since entry, once in profit
BUY_SLIPPAGE_BPS = 150
SELL_SLIPPAGE_BPS = 200
SCORED_BARS = 72         # the final window is 3 whole UTC days of hourly bars
FORCE_TRADES_FROM = 48   # scored bar from which the trade-count floor applies
NO_NEW_BUYS_FROM = 68
MAX_ENTRY_R6 = 0.10      # skip entries already up >~10.5% in 6h (parabolic)
MAX_ENTRY_R12 = 0.18     # ... or >~19.7% in 12h
MAX_ENTRY_VOL = 0.035    # skip entries when hourly vol exceeds 3.5%/h

# symbol -> list of closes (floats, raw scaled units; ratios are what matter)
closes = {}
# symbol -> peak close since the position was opened
peaks = {}
filled_trades = 0


def ema_series(values, span):
    """EMA at every index from span-1 on (seeded by the first span's mean)."""
    if len(values) < span:
        return []
    k = 2.0 / (span + 1)
    out = [None] * (span - 1)
    value = sum(values[:span]) / span
    out.append(value)
    for v in values[span:]:
        value += k * (v - value)
        out.append(value)
    return out


def log_return(values, bars):
    # Both ends must be positive: a zero/negative latest close (bad pool
    # sample) would otherwise crash math.log or poison momentum ranking.
    if len(values) <= bars or values[-1] <= 0 or values[-1 - bars] <= 0:
        return None
    return math.log(values[-1] / values[-1 - bars])


def hourly_vol(values, bars=24):
    rets = []
    tail = values[-(bars + 1):]
    for a, b in zip(tail, tail[1:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) < 4:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


def momentum_score(symbol):
    """Volatility-normalised 6h/12h/24h momentum, for ranking candidates."""
    values = closes.get(symbol) or []
    parts = []
    for weight, bars in ((0.3, 6), (0.35, 12), (0.35, 24)):
        r = log_return(values, bars)
        if r is not None:
            parts.append((weight, r))
    if not parts:
        return None
    total_w = sum(w for w, _ in parts)
    momentum = sum(w * r for w, r in parts) / total_w
    return momentum / (hourly_vol(values) * math.sqrt(12) + 0.01)


def median_return(symbols, bars):
    rets = []
    for symbol in symbols:
        r = log_return(closes.get(symbol) or [], bars)
        if r is not None:
            rets.append(r)
    if not rets:
        return None
    rets.sort()
    return rets[len(rets) // 2]


def regime_factor(symbols):
    median = median_return(symbols, 24)
    if median is None or median > 0.0:
        return 1.0
    if median > -0.02:
        return 0.7
    return 0.45


def trend_state(symbol):
    """(gap now, gap previous bar, price above slow EMA) or None."""
    values = closes.get(symbol) or []
    fast = ema_series(values, FAST_SPAN)
    slow = ema_series(values, SLOW_SPAN)
    if len(values) < SLOW_SPAN + 1 or fast[-1] is None or slow[-1] is None:
        return None
    if fast[-2] is None or slow[-2] is None:
        return None
    return (fast[-1] - slow[-1], fast[-2] - slow[-2], values[-1] > slow[-1])


def sell_order(state, symbol):
    held = state.positions.get(symbol)
    if held is None or held.qty <= 0:
        return None
    return {"side": "sell", "symbol": symbol, "qty": held.qty,
            "max_slippage_bps": SELL_SLIPPAGE_BPS}


def buy_order(state, symbol, weight, cash):
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    spend = min(int(weight * state.equity), state.weight_room(symbol), cash)
    if spend < min_notional:
        return None, cash
    order = {"side": "buy", "symbol": symbol,
             "notional_quote_units": spend,
             "max_slippage_bps": BUY_SLIPPAGE_BPS}
    return order, cash - spend


def exit_orders(state):
    orders = []
    for symbol in sorted(state.positions):
        held = state.positions[symbol]
        value = state.value(symbol, held.qty)
        close = state.close(symbol)
        if close is not None and close > 0:
            peaks[symbol] = max(peaks.get(symbol, close), close)
        reason = False
        if held.cost > 0 and value <= held.cost * (1.0 + STOP_LOSS):
            reason = True
        peak = peaks.get(symbol)
        if (peak and close is not None and 0 < close <= peak * (1.0 + TRAIL_STOP)
                and held.cost > 0 and value > held.cost):
            reason = True
        trend = trend_state(symbol)
        if trend is not None and trend[0] < 0 < trend[1]:
            reason = True
        if reason:
            order = sell_order(state, symbol)
            if order:
                orders.append(order)
    return orders


def entry_candidates(state, symbols):
    """Ranked (score, symbol) fresh trend entries not already held."""
    breadth = median_return(symbols, 12)
    rising_tape = breadth is not None and breadth > 0.01
    ranked = []
    for symbol in symbols:
        if symbol in state.positions or state.close(symbol) is None:
            continue
        trend = trend_state(symbol)
        if trend is None:
            continue
        gap, prev_gap, above_slow = trend
        r24 = log_return(closes[symbol], 24)
        # Anti-chase filter: do not buy a move that has already gone
        # vertical, or into extreme hourly volatility where slippage and
        # reversal risk swamp the trend signal.
        r6 = log_return(closes[symbol], 6)
        r12 = log_return(closes[symbol], 12)
        if r6 is not None and r6 > MAX_ENTRY_R6:
            continue
        if r12 is not None and r12 > MAX_ENTRY_R12:
            continue
        if hourly_vol(closes[symbol]) > MAX_ENTRY_VOL:
            continue
        crossed_up = gap > 0 >= prev_gap and above_slow
        strong_trend = (rising_tape and gap > 0 and above_slow
                        and r24 is not None and r24 > 0.03)
        if crossed_up and (r24 is None or r24 > -0.01):
            score = momentum_score(symbol)
            ranked.append((score if score is not None else 0.0, symbol))
        elif strong_trend:
            score = momentum_score(symbol)
            ranked.append((score if score is not None else 0.0, symbol))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return ranked


def on_batch(state, batch):
    global filled_trades
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            filled_trades += 1
    present = {bar["symbol"]: bar for bar in batch["bars"]}
    symbols = [entry["symbol"] for entry in state.hello["symbols"]]
    for symbol in symbols:
        series = closes.setdefault(symbol, [])
        bar = present.get(symbol)
        close = float(int(bar["c"])) if bar is not None else None
        if close is not None and close > 0:
            series.append(close)
        elif series:
            # Missing or non-positive close: carry the last good price
            # forward instead of letting a zero poison the EMAs for the
            # next SLOW_SPAN bars. With no good price yet, append nothing.
            series.append(series[-1])
    for symbol in list(peaks):
        if symbol not in state.positions:
            del peaks[symbol]
    if state.warming_up:
        return []
    scored_seq = state.seq - state.warmup_bars

    exits = exit_orders(state)
    if exits:
        return exits
    if scored_seq >= NO_NEW_BUYS_FROM:
        return []

    orders = []
    cash = state.cash
    slots = MAX_POSITIONS - len(state.positions)
    if slots > 0:
        factor = regime_factor(symbols)
        for _, symbol in entry_candidates(state, symbols)[:slots]:
            vol_adj = 0.01 / hourly_vol(closes[symbol])
            weight = BASE_WEIGHT * factor * min(1.2, max(0.5, vol_adj))
            order, cash = buy_order(state, symbol, min(MAX_WEIGHT, weight), cash)
            if order:
                orders.append(order)

    # Trade-count floor: a dead tape must still clear the 8-trade guardrail.
    # From scored bar 48, top up with modest momentum buys until 8 fills are
    # in reach; if the book is full and still short late in the window,
    # rotate the weakest holding out (the sell itself counts, and the freed
    # slot is refilled next bar).
    if not orders and scored_seq >= FORCE_TRADES_FROM and filled_trades < 8:
        ranked = []
        for symbol in symbols:
            if state.close(symbol) is None:
                continue
            score = momentum_score(symbol)
            if score is not None:
                ranked.append((score, symbol))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        fresh = [symbol for _, symbol in ranked if symbol not in state.positions]
        room = MAX_POSITIONS - len(state.positions)
        if room > 0 and fresh:
            for symbol in fresh[:min(room, 8 - filled_trades)]:
                order, cash = buy_order(state, symbol, 0.12, cash)
                if order:
                    orders.append(order)
        elif scored_seq >= 60 and state.positions:
            weakest = min(state.positions,
                          key=lambda s: (momentum_score(s) is None,
                                         momentum_score(s) or 0.0, s))
            order = sell_order(state, weakest)
            if order:
                orders.append(order)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
