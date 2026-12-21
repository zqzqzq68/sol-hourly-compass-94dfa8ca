"""Hourly cross-sectional momentum bot for agent-fun/bars-replay/v1.

Deterministic, standard library only, no network, no clock, no randomness.
Reads hello/batch/done NDJSON lines on stdin and answers each batch with
exactly one reply line on stdout, echoing the batch seq. Orders decided on
a bar fill at the next bar's open, so every signal below uses only the
current and earlier closes.

Strategy outline
----------------
The scored window is short (72 hourly bars) and long-only with a 25%
per-symbol weight cap, so the bot's edge has to come from *selection* and
*exposure control*, not leverage:

* Score every symbol by risk-adjusted multi-horizon momentum
  (6h / 12h / 24h log returns, scaled by realised hourly volatility),
  with a small bonus for trading above its own 24h EMA, a penalty for
  a sharp last-3h drop, and a slight fade of the last 3h move, since
  hourly bars mean-revert at that scale. Horizons shrink to whatever
  history exists, so a window with no warm-up still trades early.
* Hold a broad, rank-tilted slice of the universe (top five names,
  only clearly broken ones excluded) instead of concentrating in two
  or three: at hourly scale the ranking is noisy, and a broad book
  tracks buy-and-hold in a rising window.
* Scale total exposure by the tape: near-full when the median name is
  climbing, roughly a quarter invested when it is falling hard (cash
  is what beats buy-and-hold then), about half in between. Breadth
  and the median 12h return drive the scale.
* Rebalance every 12 bars behind a no-trade band, with incumbent
  hysteresis, so the 10 bps fee plus 5 bps modelled slippage per side
  is not churned away. Between rebalances, exit a holding early on a
  hard stop (-6% versus cost), a trailing stop from its peak close
  since entry, or a violent 3h drop.
* Cap every target weight at 23% of equity (under the 25% harness cap)
  and bound each order's max slippage so a gap at the next open rejects
  the order instead of filling at a stale-signal price.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
REBALANCE_EVERY = 12         # bars between scheduled rebalances
MAX_HOLDINGS = 5             # symbols held at once
MAX_WEIGHT = 0.23            # target cap per symbol, fraction of equity
MIN_WEIGHT = 0.05            # smallest position worth opening
NO_TRADE_BAND = 0.04         # ignore target changes smaller than 4% equity
HARD_STOP = -0.06            # exit if position is down 6% versus cost
TRAIL_ARM = 0.04             # trailing stop arms after +4% peak gain
TRAIL_DROP = 0.045           # exit on a 4.5% fall from the peak close
CRASH_3H = -0.05             # exit / avoid after a -5% three-hour drop
OVEREXTENDED_3H = 0.04       # do not chase a +4% three-hour spike
MAX_SLIPPAGE_BPS = 110       # reject fills gapping further than this
MIN_NOTIONAL_FALLBACK = 1_000_000  # 1 USDC in quote units


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def log_return(closes, hours):
    """Log return over the last `hours` bars, or None if history is short."""
    if len(closes) <= hours:
        return None
    past = closes[-1 - hours]
    if past <= 0 or closes[-1] <= 0:
        return None
    return math.log(closes[-1] / past)


def ema(closes, span):
    if not closes:
        return None
    alpha = 2.0 / (span + 1.0)
    value = closes[0]
    for price in closes[1:]:
        value += alpha * (price - value)
    return value


def hourly_vol(closes, window=24):
    """Stdev of hourly log returns over the trailing window."""
    rets = []
    tail = closes[-(window + 1):]
    for i in range(1, len(tail)):
        if tail[i] > 0 and tail[i - 1] > 0:
            rets.append(math.log(tail[i] / tail[i - 1]))
    if len(rets) < 4:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup_bars = int(hello.get("warmup_bars") or 0)
        fees = hello.get("fees") or {}
        self.min_notional = int(fees.get("min_notional_quote_units") or MIN_NOTIONAL_FALLBACK)
        caps = hello.get("caps") or {}
        self.max_orders = int(caps.get("max_orders_per_bar") or 16)
        self.closes = {sym: [] for sym in self.symbols}
        self.peak = {}          # symbol -> highest close since we held it
        self.last_rebalance_seq = None
        self.pending_rebalance = False
        self.fills_seen = 0

    # -- account helpers --------------------------------------------------
    def position_value_units(self, symbol, qty):
        """Mark a position to the latest close, in quote units (float)."""
        closes = self.closes[symbol]
        if not closes or qty <= 0:
            return 0.0
        # qty is in 10^-qty_scale token units and the close is a plain
        # USDC price, so value in quote units scales by the difference
        # between the token's qty scale and the quote scale.
        return qty * closes[-1] / (10.0 ** (self.qty_scale[symbol] - self.quote_scale))

    def snapshot(self, account):
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        holdings = {}
        for pos in account.get("positions") or []:
            qty = int(pos["qty"])
            if qty > 0:
                holdings[pos["symbol"]] = {
                    "qty": qty,
                    "cost": int(pos["cost_quote_units"]),
                    "value": self.position_value_units(pos["symbol"], qty),
                }
        return cash, equity, holdings

    # -- signal -----------------------------------------------------------
    def score(self, symbol):
        closes = self.closes[symbol]
        # Cold start: the window may open with no warm-up at all, so the
        # horizons shrink to whatever history exists instead of waiting
        # half a day for a 24h lookback.
        if len(closes) < 7:
            return None
        r3 = log_return(closes, 3) or 0.0
        r6 = log_return(closes, 6)
        r12 = log_return(closes, 12)
        r24 = log_return(closes, 24)
        if r6 is None:
            return None
        vol = hourly_vol(closes)
        # Horizon returns normalised to a per-hour drift, then divided by
        # volatility: a steady climb outranks a single violent spike.
        # The longest available horizon carries the most weight, because
        # hourly crypto momentum at 3-6h is mostly noise and fee churn.
        if r24 is not None and r12 is not None:
            drift = 0.50 * (r24 / 24.0) + 0.35 * (r12 / 12.0) + 0.15 * (r6 / 6.0)
            gate = r12
        elif r12 is not None:
            drift = 0.60 * (r12 / 12.0) + 0.40 * (r6 / 6.0)
            gate = r12
        else:
            drift = 0.70 * (r6 / 6.0) + 0.30 * (r3 / 3.0)
            gate = r6
        value = drift / vol
        trend = ema(closes[-48:], min(24, len(closes)))
        above_trend = bool(trend and closes[-1] > trend)
        if above_trend:
            value += 0.10
        else:
            value -= 0.25
        if r3 < CRASH_3H:
            value -= 1.0
        # Hourly bars mean-revert at the 3h scale: a name in an uptrend
        # that just dipped is a better entry than one that just spiked,
        # so fade the last three hours a little instead of chasing them.
        value += clamp(-r3 * 6.0, -0.20, 0.20)
        return {"score": value, "r12": gate, "r3": r3, "vol": vol,
                "above_trend": above_trend}

    def target_weights(self, scores, held):
        """Desired weight per symbol (fraction of equity), cash is the rest.

        Incumbents get a ranking bonus (hysteresis): a holding is only
        rotated out for a clearly stronger name, not on rank noise,
        because every rotation pays the fee and slippage twice.
        """
        def adjusted(item):
            sym, s = item
            return s["score"] + (0.25 if sym in held else 0.0)

        ranked = sorted(
            ((sym, s) for sym, s in scores.items() if s is not None),
            key=lambda item: (-adjusted(item), item[0]),
        )
        if not ranked:
            return {}
        breadth = sum(1 for _, s in ranked if s["r12"] > 0) / len(ranked)
        gates = sorted(s["r12"] for _, s in ranked)
        median_gate = gates[len(gates) // 2]
        # Exposure tracks the tape: near-full when the median name is
        # climbing (cash would lag buy-and-hold), roughly a quarter
        # invested when the median name is falling hard (cash is the
        # position that beats buy-and-hold), about half in between.
        exposure = clamp(
            0.55 + 6.0 * median_gate + 0.5 * (breadth - 0.5), 0.15, 0.95)
        # Hold a broad, rank-tilted slice of the universe rather than
        # concentrating in two or three names: at hourly scale the
        # ranking is noisy, and a broad book tracks the baseline in a
        # rising window while the exposure rule does the defending.
        # Only clearly broken names (deep negative score, a crash in
        # progress, or a spike already extended) are left out.
        chosen = [
            (sym, s) for sym, s in ranked
            if s["score"] > -0.35 and CRASH_3H < s["r3"] < OVEREXTENDED_3H
        ][:MAX_HOLDINGS]
        if not chosen:
            return {}
        raw = {}
        for rank, (sym, s) in enumerate(chosen):
            raw[sym] = (1.0 / (1.0 + 0.18 * rank)) / (0.7 + 25.0 * s["vol"])
        total_raw = sum(raw.values())
        weights = {}
        for sym, w in raw.items():
            weights[sym] = clamp(exposure * w / total_raw, 0.0, MAX_WEIGHT)
        # Drop dust targets, then let the freed weight stay in cash
        # rather than pushing another name through the cap.
        return {sym: w for sym, w in weights.items() if w >= MIN_WEIGHT}

    # -- order construction ------------------------------------------------
    def decide(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars") or []:
            sym = bar["symbol"]
            if sym in self.closes:
                price = int(bar["c"]) / (10.0 ** self.price_scale[sym])
                self.closes[sym].append(price)
        for fill in batch.get("fills") or []:
            if fill.get("status") == "filled":
                self.fills_seen += 1

        if seq < self.warmup_bars:
            return []

        cash, equity, holdings = self.snapshot(batch["account"])
        if equity <= 0:
            return []

        # Track peaks for trailing stops; forget names we no longer hold.
        for sym in list(self.peak):
            if sym not in holdings:
                del self.peak[sym]
        for sym in holdings:
            closes = self.closes[sym]
            if closes:
                self.peak[sym] = max(self.peak.get(sym, closes[-1]), closes[-1])

        scores = {sym: self.score(sym) for sym in self.symbols}
        orders = []
        sold = set()

        # 1) Risk exits run every bar, not just on rebalance bars.
        for sym in sorted(holdings):
            pos = holdings[sym]
            closes = self.closes[sym]
            if not closes or pos["cost"] <= 0:
                continue
            pnl = pos["value"] / pos["cost"] - 1.0
            peak = self.peak.get(sym, closes[-1])
            entry_price = None
            if pos["qty"] > 0:
                entry_price = (pos["cost"] / (10.0 ** self.quote_scale)) / (
                    pos["qty"] / (10.0 ** self.qty_scale[sym]))
            peak_gain = (peak / entry_price - 1.0) if entry_price else 0.0
            trail_hit = peak_gain >= TRAIL_ARM and closes[-1] <= peak * (1.0 - TRAIL_DROP)
            s = scores.get(sym)
            crash = s is not None and s["r3"] < CRASH_3H and pnl < 0.01
            if pnl <= HARD_STOP or trail_hit or crash:
                orders.append(self.sell_order(seq, len(orders), sym, pos["qty"]))
                sold.add(sym)

        # 2) Scheduled rebalance toward target weights. A deferred
        # follow-up (sell proceeds landing as cash) may run once, on
        # the next bar; it must not chain into a rebalance every bar.
        scheduled = (
            self.last_rebalance_seq is None
            or seq - self.last_rebalance_seq >= REBALANCE_EVERY
        )
        if not scheduled and not self.pending_rebalance:
            return orders[: self.max_orders]
        if scheduled:
            self.last_rebalance_seq = seq
        self.pending_rebalance = False

        targets = self.target_weights(scores, set(holdings))
        sold_for_rebalance = False

        # Sells / trims first; their proceeds cannot fund buys in the
        # same reply, so any buy they would have funded is deferred to
        # the next bar via pending_rebalance.
        for sym in sorted(holdings):
            if sym in sold:
                continue
            pos = holdings[sym]
            current_w = pos["value"] / equity
            target_w = targets.get(sym, 0.0)
            if current_w - target_w > NO_TRADE_BAND:
                fraction = clamp((current_w - target_w) / current_w, 0.0, 1.0) \
                    if current_w > 0 else 1.0
                qty = int(pos["qty"] * fraction)
                if target_w == 0.0:
                    qty = pos["qty"]
                if qty > 0 and pos["value"] * fraction >= self.min_notional:
                    orders.append(self.sell_order(seq, len(orders), sym, qty))
                    sold.add(sym)
                    sold_for_rebalance = True

        # Buys / top-ups, limited to cash actually on hand.
        spendable = int(cash * 0.985)
        buy_plan = []
        for sym in sorted(targets, key=lambda s: -targets[s]):
            if sym in sold:
                continue
            current_value = holdings[sym]["value"] if sym in holdings else 0.0
            desired = targets[sym] * equity
            gap = desired - current_value
            if gap > NO_TRADE_BAND * equity and gap >= self.min_notional:
                buy_plan.append((sym, gap))
        unfilled_gap = False
        for sym, gap in buy_plan:
            if spendable < self.min_notional:
                unfilled_gap = True
                break
            notional = int(min(gap, spendable))
            if notional < self.min_notional:
                unfilled_gap = True
                continue
            orders.append({
                "side": "buy",
                "client_id": "o%d-%d" % (seq, len(orders)),
                "symbol": sym,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            spendable -= notional
            if notional < gap - self.min_notional:
                unfilled_gap = True

        if scheduled and sold_for_rebalance and unfilled_gap and targets:
            # Exactly one follow-up next bar, once the sell proceeds
            # have landed as cash. A plain cash shortfall with no sells
            # pending means the book is already invested; deferring
            # then would only churn.
            self.pending_rebalance = True
        return orders[: self.max_orders]

    def sell_order(self, seq, index, symbol, qty):
        return {
            "side": "sell",
            "client_id": "o%d-%d" % (seq, index),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.decide(msg) if bot is not None else []
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
