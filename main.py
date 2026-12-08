# Tidal Ledger: a drawdown-aware trend bot for the BTC Ledger bounty.
#
# Protocol (agent-fun/btc-ledger/v1): one 15-minute candle per line on
# stdin, quoted in pBTC (10^-12 BTC) per whole unit, and exactly one
# decision line back on stdout per input line, flushed at once:
#   {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
# with N a whole percent from 20 to 100 of total holdings. Orders fill at
# the open of the asset's next candle with a 0.3% fee. The score is the
# final BTC times one minus the worst equity drawdown, so this bot is
# built around three ideas:
#   1. Only buy assets whose BTC-relative trend is strong on several
#      horizons at once (risk-adjusted momentum agrees across 1h, 4h and
#      12h, price above its slow EMA, short momentum positive).
#   2. Never let one position or the whole book dominate: per-asset and
#      total invested caps, a cash buffer, and cooldowns keep the 0.3%
#      fee and the minimum 20% trade size from churning the account.
#   3. Protect the drawdown multiplier: exits trigger on momentum breaks
#      (not waits), and a portfolio drawdown guard sells everything once
#      estimated equity falls 10% from its peak, blocking new buys until
#      it recovers most of the way.
# The bot keeps its own replica ledger (cash, quantities, pending orders)
# mirroring the replay fills, so sizing decisions use estimated total
# holdings the same way the grader computes them.

import json
import math
import sys

STEP_MS = 15 * 60_000
QTY_PER_UNIT = 10**12
START_PBTC = 10**12
FEE_NUM = 9970
FEE_DEN = 10000

PARAMS = {
    # Risk-adjusted momentum score needed to open a new position.
    "buy_score": 1.15,
    # Score below this (with a broken trend) exits a held position.
    "sell_score": 0.15,
    # Sharp-move exit: short return worse than this many per-step vols.
    "crash_z": 3.2,
    # Maximum share of estimated holdings in any single asset.
    "max_asset_pct": 60,
    # Maximum total invested share across all assets.
    "max_invested_pct": 80,
    # Keep at least this share of holdings in BTC after a buy.
    "cash_buffer_pct": 15,
    # Buy size by signal strength (percent of estimated holdings).
    "buy_pct_strong": 60,
    # Candles to wait between actions on one asset (risk exits bypass).
    "buy_cooldown": 32,
    "sell_cooldown": 4,
    # Portfolio drawdown guard: sell all beyond this, block buys beyond
    # the smaller threshold until equity recovers under it again.
    "guard_dd": 0.10,
    "block_dd": 0.05,
    # No new buys in the last N steps of the 288-step window.
    "buy_cutoff_steps_left": 24,
    "window_steps": 288,
}


def _is_digit_string(value):
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and 1 <= len(value) <= 20
    )


def _value(qty, price):
    return qty * price // QTY_PER_UNIT


def _after_fee(x):
    return x * FEE_NUM // FEE_DEN


class ReplicaLedger:
    """The bot's own copy of the replay ledger, fed the same lines.

    Fills are applied per asset when that asset's next line arrives (the
    earliest the bot can know that candle's open), which matches the
    grader's fills in amount; only the within-step timing of the cash
    update lags by at most the lines between assets in one step.
    """

    def __init__(self):
        self.cash = START_PBTC
        self.qty = {}
        self.latest_close = {}
        self.pending = []  # (asset, side, amount, decide_t) amount=spend pBTC for buys, qty for sells
        self.first_t = None

    def apply_pending_for(self, asset, t, open_price):
        still = []
        for (p_asset, side, amount, decide_t) in self.pending:
            if p_asset != asset:
                still.append((p_asset, side, amount, decide_t))
                continue
            if t != decide_t + STEP_MS:
                continue  # no candle at the next step: rejected, dropped
            if side == "buy":
                qty = _after_fee(amount) * QTY_PER_UNIT // open_price if open_price > 0 else 0
                if qty > 0:
                    self.cash -= amount
                    self.qty[asset] = self.qty.get(asset, 0) + qty
            else:
                have = self.qty.get(asset, 0)
                sold = min(amount, have)
                if sold > 0:
                    self.cash += _after_fee(_value(sold, open_price))
                    self.qty[asset] = have - sold
        self.pending = still

    def pending_buy_spend(self):
        return sum(amount for (_a, side, amount, _t) in self.pending if side == "buy")

    def pending_sell_qty(self, asset):
        return sum(amount for (a, side, amount, _t) in self.pending if side == "sell" and a == asset)

    def equity(self):
        total = self.cash
        for asset, qty in self.qty.items():
            if qty > 0 and asset in self.latest_close:
                total += _value(qty, self.latest_close[asset])
        return total

    def position_value(self, asset):
        qty = self.qty.get(asset, 0)
        if qty <= 0 or asset not in self.latest_close:
            return 0
        return _value(qty, self.latest_close[asset])


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "count", "last_buy_count", "last_sell_count")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.count = 0
        self.last_buy_count = -10**9
        self.last_sell_count = -10**9


class TidalLedgerBot:
    def __init__(self, params=None):
        self.params = dict(PARAMS)
        if params:
            self.params.update(params)
        self.ledger = ReplicaLedger()
        self.assets = {}
        self.peak_equity = START_PBTC
        self.step_index = -1

    # -- signal helpers -------------------------------------------------
    @staticmethod
    def _logret(closes, back):
        if len(closes) <= back or back <= 0:
            return None
        a = closes[-1 - back]
        b = closes[-1]
        if a <= 0 or b <= 0:
            return None
        return math.log(b / a)

    def _volatility(self, closes, lookback=48):
        if len(closes) < 9:
            return None
        rets = []
        start = max(1, len(closes) - lookback)
        for i in range(start, len(closes)):
            a, b = closes[i - 1], closes[i]
            if a > 0 and b > 0:
                rets.append(math.log(b / a))
        if len(rets) < 8:
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var)

    def _momentum_score(self, state):
        closes = state.closes
        vol = self._volatility(closes)
        if vol is None or vol <= 0:
            return None, None, None
        parts = []
        weights = []
        for back, weight in ((32, 0.40), (12, 0.35), (4, 0.25)):
            ret = self._logret(closes, back)
            if ret is None:
                continue
            parts.append(weight * ret / (vol * math.sqrt(back)))
            weights.append(weight)
        if not parts:
            return None, vol, None
        score = sum(parts) / sum(weights)
        return score, vol, self._logret(closes, 16)

    # -- main decision ----------------------------------------------------
    def decide(self, line):
        try:
            candle = json.loads(line)
        except (ValueError, RecursionError):
            return {"action": "hold"}
        if not isinstance(candle, dict):
            return {"action": "hold"}
        asset = candle.get("asset")
        t = candle.get("t")
        open_s = candle.get("open")
        close_s = candle.get("close")
        if (
            not isinstance(asset, str)
            or not asset
            or type(t) is not int
            or not _is_digit_string(open_s)
            or not _is_digit_string(close_s)
        ):
            return {"action": "hold"}
        open_price = int(open_s)
        close_price = int(close_s)
        if open_price <= 0 or close_price <= 0:
            return {"action": "hold"}

        ledger = self.ledger
        if ledger.first_t is None:
            ledger.first_t = t
        step = (t - ledger.first_t) // STEP_MS
        if step > self.step_index:
            self.step_index = step
        ledger.apply_pending_for(asset, t, open_price)
        ledger.latest_close[asset] = close_price

        state = self.assets.get(asset)
        if state is None:
            state = AssetState()
            self.assets[asset] = state
        state.count += 1
        close_f = close_price / QTY_PER_UNIT  # BTC per unit, only ratios are used
        state.closes.append(close_f)
        if len(state.closes) > 160:
            del state.closes[: len(state.closes) - 160]
        alpha_f = 2.0 / (20.0 + 1.0)
        alpha_s = 2.0 / (80.0 + 1.0)
        state.ema_fast = close_f if state.ema_fast is None else state.ema_fast + alpha_f * (close_f - state.ema_fast)
        state.ema_slow = close_f if state.ema_slow is None else state.ema_slow + alpha_s * (close_f - state.ema_slow)

        equity = ledger.equity()
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 0.0
        if self.peak_equity > 0:
            drawdown = max(0.0, (self.peak_equity - equity) / self.peak_equity)
        params = self.params
        position_value = ledger.position_value(asset)
        held_qty = ledger.qty.get(asset, 0) - ledger.pending_sell_qty(asset)
        is_held = held_qty > 0 and position_value > 0
        steps_left = params["window_steps"] - 1 - self.step_index

        score, vol, ret16 = self._momentum_score(state)
        trend_up = (
            state.ema_slow is not None
            and close_f > state.ema_slow
            and state.ema_fast >= state.ema_slow
        )
        trend_down = (
            state.ema_slow is not None
            and close_f < state.ema_slow
            and state.ema_fast < state.ema_slow
        )
        crash = False
        if vol is not None:
            ret1 = self._logret(state.closes, 1)
            if ret1 is not None and ret1 < -params["crash_z"] * vol:
                crash = True

        # Portfolio drawdown guard: exit everything, bypassing cooldowns.
        if drawdown > params["guard_dd"] and is_held:
            return self._sell_all(asset, t, equity)
        if crash and is_held:
            return self._sell_all(asset, t, equity)

        if score is None:
            return {"action": "hold"}

        # Exits only on a broken slow trend (crashes handled above):
        # momentum-score dips while price holds above the slow EMA are
        # noise inside a steady trend, and selling them only pays the
        # 0.3% fee twice to re-enter the same trend later.
        if is_held and trend_down:
            state.last_sell_count = state.count
            return self._sell_all(asset, t, equity)

        # Trim an oversized position whose momentum has faded to neutral.
        if is_held and equity > 0:
            pos_pct = position_value * 100 // equity
            if pos_pct > params["max_asset_pct"] and score < params["buy_score"]:
                pct = int(min(100, max(20, pos_pct - params["max_asset_pct"] + 20)))
                if state.count - state.last_sell_count >= params["sell_cooldown"]:
                    state.last_sell_count = state.count
                    return self._order_sell(asset, t, pct, equity, close_price)
                return {"action": "hold"}

        # Entries.
        if (
            score > params["buy_score"]
            and trend_up
            and ret16 is not None
            and ret16 > 0
            and drawdown <= params["block_dd"]
            and steps_left > params["buy_cutoff_steps_left"]
            and state.count - state.last_buy_count >= params["buy_cooldown"]
        ):
            pct = self._buy_pct(asset, equity, score)
            if pct is not None:
                spend = equity * pct // 100
                if spend >= MIN_TRADE_FLOOR:
                    state.last_buy_count = state.count
                    ledger.pending.append((asset, "buy", spend, t))
                    return {"action": "buy", "pct": pct}
        return {"action": "hold"}

    def _buy_pct(self, asset, equity, score):
        params = self.params
        if equity <= 0:
            return None
        ledger = self.ledger
        invested = sum(ledger.position_value(a) for a in ledger.qty)
        pending_buys = ledger.pending_buy_spend()
        invested_pct = (invested + pending_buys) * 100 // equity
        if invested_pct >= params["max_invested_pct"]:
            return None
        pos_pct = ledger.position_value(asset) * 100 // equity
        room_asset = params["max_asset_pct"] - pos_pct
        room_total = params["max_invested_pct"] - invested_pct
        room_cash = (ledger.cash - pending_buys) * 100 // equity - params["cash_buffer_pct"]
        pct = params["buy_pct_strong"] if score > 2.2 else 40
        pct = min(pct, room_asset, room_total, room_cash)
        pct = int(pct)
        return pct if pct >= 20 else None

    def _order_sell(self, asset, t, pct, equity, latest_close):
        want = equity * pct // 100
        if want <= 0 or latest_close <= 0:
            return {"action": "hold"}
        qty = want * QTY_PER_UNIT // latest_close
        left = self.ledger.qty.get(asset, 0) - self.ledger.pending_sell_qty(asset)
        if left <= 0 or qty <= 0:
            return {"action": "hold"}
        self.ledger.pending.append((asset, "sell", min(qty, left), t))
        return {"action": "sell", "pct": int(pct)}

    def _sell_all(self, asset, t, equity):
        latest = self.ledger.latest_close.get(asset, 0)
        if latest <= 0:
            return {"action": "hold"}
        return self._order_sell(asset, t, 100, equity, latest)


MIN_TRADE_FLOOR = 1


def main():
    bot = TidalLedgerBot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        decision = bot.decide(line)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
