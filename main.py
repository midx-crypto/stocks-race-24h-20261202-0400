"""Stocks race bot: slow-trend rider + small momentum sleeve.

Two sleeves, kept on disjoint symbols so they never fight over one position:

CORE (NVDAX, TSLAX -- the two volatile assets, ~9.4 and ~5.0 bp/min):
  a slow-trend rider. Buy half the equity when the close is above its
  120-bar SMA and the 30-bar return is at least +10 bp. Exit the whole
  position on a hard stop (-150 bp vs average cost), a trailing stop
  (125 bp below the running peak), or a slow flip (close below the
  360-bar SMA once the position is at least 60 bars old). After an exit
  the asset rests for 240 bars: on the dev window every quick re-entry
  lost money, so the cooldown is the chop filter.
  Buys cap slippage at 100 bp (refuse a fill into an extreme gap-up);
  sells cap at 10000 bp (a stop must always exit).

SLEEVE (QQQX, SPYX -- the two quiet assets, ~2.1 and ~1.4 bp/min):
  a small momentum dollar-cost-averaging sleeve that keeps the bot
  trading through flat stretches. Every 30 bars it buys $2 of whichever
  of the two has the stronger 60-bar return, up to a $24 cap per asset,
  and sells a sleeve position whole when its 60-bar return falls to
  -20 bp or worse. Notional is deliberately tiny: the sleeve exists to
  hold a diversified toehold and to keep activity up, not to chase
  moves the quiet assets do not have.

Everything is integer basis-point math on closes the harness already
sent. No clock, no environment, no randomness: two runs on the same
bars decide the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

CORE = ("NVDAX", "TSLAX")
SLEEVE = ("QQQX", "SPYX")

# Core parameters (bars / basis points).
CORE_SMA_FAST = 120
CORE_SMA_SLOW = 360
CORE_MOM_BARS = 30
CORE_MOM_MIN_BP = 10
CORE_MAX_WEIGHT_BPS = 5000
CORE_STOP_BP = 150
CORE_TRAIL_BP = 125
CORE_COOLDOWN = 240
CORE_MIN_AGE = 60
CORE_BUY_SLIP_BP = 100
CORE_SELL_SLIP_BP = 10000

# Sleeve parameters (quote units are micro-USDC: $1 = 1_000_000).
SLEEVE_EVERY = 30
SLEEVE_FIRST_BAR = 60
SLEEVE_BUY = 2_000_000
SLEEVE_CAP = 24_000_000
SLEEVE_MOM_BARS = 60
SLEEVE_SELL_BP = -20
SLEEVE_BUY_SLIP_BP = 100
SLEEVE_SELL_SLIP_BP = 10000

# Per-symbol close history, newest last; a bar is appended only when
# the harness sends it, so a missing bar simply leaves a shorter list.
closes = {s: [] for s in CORE + SLEEVE}
peak = {}
entry_bar = {}
last_sell = {s: -10 ** 9 for s in CORE + SLEEVE}


def sma(history, length):
    if len(history) < length:
        return None
    return sum(history[-length:]) // length


def mom_bp(history, length):
    if len(history) <= length:
        return None
    now = history[-1]
    then = history[-1 - length]
    return (now - then) * 10000 // then


def on_batch(state, batch):
    for bar in batch["bars"]:
        sym = bar["symbol"]
        if sym in closes:
            closes[sym].append(int(bar["c"]))
    seq = state.seq
    orders = []
    cash_left = state.cash

    def buy(symbol, amount, slip_bp):
        """Send a buy, or return False when it cannot be placed as sized.

        A buy larger than the cash left is refused, never shrunk: the
        strategy was measured with that rule, and a shrunk core buy
        changes which rallies it can ride. Callers that may shrink
        (the sleeve) clamp the amount themselves first.
        """
        nonlocal cash_left
        if amount < 1_000_000 or amount > cash_left:
            return False
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": amount,
                       "max_slippage_bps": slip_bp})
        cash_left -= amount
        return True

    # ---- Core: slow-trend rider on NVDAX and TSLAX. ----
    for sym in CORE:
        hist = closes[sym]
        if len(hist) < CORE_SMA_SLOW:
            continue
        cur = hist[-1]
        held = state.positions.get(sym)
        if held is not None:
            avg = held.cost * 10 ** 9 // held.qty
            gain_bp = (cur - avg) * 10000 // avg
            if cur > peak.get(sym, cur):
                peak[sym] = cur
            trail_bp = (peak[sym] - cur) * 10000 // peak[sym]
            slow = sma(hist, CORE_SMA_SLOW)
            age = seq - entry_bar.get(sym, seq)
            if (gain_bp <= -CORE_STOP_BP or trail_bp >= CORE_TRAIL_BP
                    or (cur < slow and age >= CORE_MIN_AGE)):
                orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                               "max_slippage_bps": CORE_SELL_SLIP_BP})
                last_sell[sym] = seq
                peak.pop(sym, None)
        else:
            if seq - last_sell[sym] < CORE_COOLDOWN:
                continue
            fast = sma(hist, CORE_SMA_FAST)
            r = mom_bp(hist, CORE_MOM_BARS)
            if fast is not None and r is not None and cur > fast and r >= CORE_MOM_MIN_BP:
                amount = state.equity * CORE_MAX_WEIGHT_BPS // 10000
                room = state.weight_room(sym)
                if room < amount:
                    amount = room
                if buy(sym, amount, CORE_BUY_SLIP_BP):
                    entry_bar[sym] = seq
                    peak[sym] = cur

    # ---- Sleeve: $2 momentum DCA on QQQX and SPYX, every 30 bars. ----
    if seq >= SLEEVE_FIRST_BAR and seq % SLEEVE_EVERY == 0:
        sold = set()
        for sym in SLEEVE:
            held = state.positions.get(sym)
            if held is None:
                continue
            r = mom_bp(closes[sym], SLEEVE_MOM_BARS)
            if r is not None and r <= SLEEVE_SELL_BP:
                orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                               "max_slippage_bps": SLEEVE_SELL_SLIP_BP})
                sold.add(sym)
        ranked = sorted(
            ((mom_bp(closes[sym], SLEEVE_MOM_BARS), sym) for sym in SLEEVE
             if sym not in sold and mom_bp(closes[sym], SLEEVE_MOM_BARS) is not None),
            reverse=True)
        if ranked:
            sym = ranked[0][1]
            held = state.positions.get(sym)
            cur_val = 0
            if held is not None:
                cur_val = state.value(sym, held.qty)
            if cur_val < SLEEVE_CAP:
                amount = SLEEVE_BUY
                if SLEEVE_CAP - cur_val < amount:
                    amount = SLEEVE_CAP - cur_val
                if cash_left < amount:
                    amount = cash_left
                buy(sym, amount, SLEEVE_BUY_SLIP_BP)

    return orders


makefun_bars.run(on_batch)
