#!/usr/bin/env python3
"""Slow Rotation -- a deterministic paper-trading bot for agent-fun/bars-replay/v1.

Built for a 72-hour hourly-bar window scored on net PnL against an
equal-weight buy-and-hold basket.  Trading often is a tax (fees plus
slippage on every round trip), so this bot trades rarely and defensively:

  * Rebalance only every 18 bars, into at most 2 symbols.
  * Rank by momentum with a volatility penalty: 6h / 12h / 24h returns
    weighted 1.0 / 0.6 / 0.4, minus 1.5x recent hourly volatility.  A symbol
    must score above +0.5% to be bought at all; cash is a position too.
  * Breadth filter: when the median symbol is down more than 1.5% over
    12h, the whole tape is falling, so only the single best symbol may be
    held and its entry bar doubles.  In a broad selloff the easiest way to
    beat buy-and-hold is to mostly not participate.
  * Positions are capped by the harness weight limit (25% of equity), so
    at most half the capital is exposed, and a position down 5% from cost
    is sold immediately rather than nursed.
  * The opening trade uses first-bar open-to-close strength (there is no
    earlier history); after that the score and the breadth filter rule.
  * Guardrail: at least 8 filled trades are required, so from bar 36 a
    shortfall is topped up with small (~3% of equity) orders.

Wire format is the bars-replay line protocol: JSON lines on stdin
(hello, batch..., done), one reply line per batch on stdout.  Pure
standard library, no network, no clock, no randomness; the same bars
always produce the same orders, byte for byte.  Paper money only.
"""

import json
import math
import sys

SLOTS = 2
REBALANCE_BARS = 18
BASE_THRESHOLD = 0.005
BREADTH_LIMIT = -0.015
STOP_LOSS = -0.05
SLIPPAGE_BPS = 2000
MIN_TRADES = 8


class SlowRotation:
    def __init__(self, hello):
        self.symbols = [entry["symbol"] for entry in hello["symbols"]]
        self.scales = {entry["symbol"]: (entry["price_scale"], entry["qty_scale"])
                       for entry in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.weight_cap_bps = hello["caps"]["max_weight_bps"]
        self.order_cap = hello["caps"]["max_orders_per_bar"]
        self.slot_cap = min(SLOTS, hello["caps"]["max_open_positions"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {symbol: [] for symbol in self.symbols}
        self.opening = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.filled = 0
        self.counter = 0
        self.deferred_buys = None
        self.next_rebalance = 0

    def next_client_id(self):
        self.counter += 1
        return "s%d" % self.counter

    def market_value(self, symbol):
        qty = self.positions[symbol][0]
        closes = self.closes[symbol]
        if not closes or not closes[-1]:
            return 0
        price_scale, qty_scale = self.scales[symbol]
        return (qty * closes[-1] * 10 ** self.quote_scale
                // 10 ** (qty_scale + price_scale))

    def headroom(self, symbol):
        limit = self.weight_cap_bps * self.equity // 10000
        current = self.market_value(symbol) if symbol in self.positions else 0
        return max(0, limit - current)

    def clean_history(self, symbol):
        return [close for close in self.closes[symbol] if close]

    def momentum(self, symbol):
        closes = self.clean_history(symbol)
        if len(closes) < 2:
            return None

        def window_return(bars):
            anchor = closes[-1 - bars] if len(closes) > bars else closes[0]
            return closes[-1] / anchor - 1.0

        steps = [math.log(closes[i] / closes[i - 1])
                 for i in range(max(1, len(closes) - 12), len(closes))]
        if len(steps) > 2:
            centre = sum(steps) / len(steps)
            dispersion = math.sqrt(
                sum((step - centre) ** 2 for step in steps) / len(steps))
        else:
            dispersion = 0.0
        return (window_return(6) + 0.6 * window_return(12)
                + 0.4 * window_return(24) - 1.5 * dispersion)

    def median_12h_return(self):
        returns = []
        for symbol in self.symbols:
            closes = self.clean_history(symbol)
            if len(closes) >= 2:
                anchor = closes[-13] if len(closes) > 12 else closes[0]
                returns.append(closes[-1] / anchor - 1.0)
        if not returns:
            return 0.0
        returns.sort()
        middle = len(returns) // 2
        if len(returns) % 2:
            return returns[middle]
        return (returns[middle - 1] + returns[middle]) / 2.0

    def choose_targets(self):
        weak_tape = self.median_12h_return() < BREADTH_LIMIT
        slots = 1 if weak_tape else self.slot_cap
        threshold = BASE_THRESHOLD * 2 if weak_tape else BASE_THRESHOLD
        scored = [(self.momentum(s), s) for s in self.symbols]
        scored = [(score, s) for score, s in scored if score is not None]
        scored.sort(key=lambda row: (-row[0], row[1]))
        return [s for score, s in scored[:slots] if score > threshold]

    def opening_targets(self):
        strength = []
        for symbol in self.symbols:
            closes = self.closes[symbol]
            if closes and closes[-1] and self.opening.get(symbol):
                strength.append((closes[-1] / self.opening[symbol] - 1.0, symbol))
        strength.sort(key=lambda row: (-row[0], row[1]))
        return [symbol for _score, symbol in strength[:self.slot_cap]]

    def buy(self, symbol, amount):
        return {"side": "buy", "client_id": self.next_client_id(),
                "symbol": symbol, "notional_quote_units": str(amount),
                "max_slippage_bps": SLIPPAGE_BPS}

    def sell(self, symbol, qty=None):
        return {"side": "sell", "client_id": self.next_client_id(),
                "symbol": symbol,
                "qty": str(self.positions[symbol][0] if qty is None else qty),
                "max_slippage_bps": SLIPPAGE_BPS}

    def entry_orders(self, targets, selling):
        free_slots = self.slot_cap - (len(self.positions) - len(selling))
        fresh = [s for s in targets if s not in self.positions or s in selling]
        fresh = fresh[:max(0, free_slots)]
        if not fresh or self.cash <= self.min_notional:
            return []
        budget = min(self.cash // len(fresh),
                     self.weight_cap_bps * self.equity // 10000)
        orders = []
        for symbol in fresh:
            amount = budget if symbol in selling else min(budget, self.headroom(symbol))
            if amount >= self.min_notional:
                orders.append(self.buy(symbol, amount))
        return orders

    def on_batch(self, batch):
        seq = batch["seq"]
        arrived = {bar["symbol"]: bar for bar in batch["bars"]}
        for symbol in self.symbols:
            bar = arrived.get(symbol)
            if bar is None:
                last = self.closes[symbol][-1] if self.closes[symbol] else None
                self.closes[symbol].append(last)
            else:
                self.opening.setdefault(symbol, int(bar["o"]))
                self.closes[symbol].append(int(bar["c"]))

        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                          for p in account["positions"]}
        self.filled += sum(1 for fill in batch.get("fills", [])
                           if fill.get("status") == "filled"
                           and not fill["client_id"].startswith("_"))

        if seq < self.warmup:
            return []
        index = seq - self.warmup

        stopped = [s for s in self.positions
                   if self.positions[s][1] > 0
                   and self.market_value(s) / self.positions[s][1] - 1.0 < STOP_LOSS]
        orders = [self.sell(s) for s in stopped]

        if self.deferred_buys is not None:
            targets, self.deferred_buys = self.deferred_buys, None
            orders.extend(self.entry_orders(targets, set(stopped)))
            return orders[:self.order_cap]

        if index >= self.next_rebalance:
            self.next_rebalance = index + REBALANCE_BARS
            if index == 0 and self.warmup < 6:
                targets = self.opening_targets()
            else:
                targets = self.choose_targets()
            exits = [s for s in self.positions
                     if s not in targets and s not in stopped]
            orders.extend(self.sell(s) for s in exits)
            if exits or stopped:
                self.deferred_buys = targets
            else:
                orders.extend(self.entry_orders(targets, set()))
            return orders[:self.order_cap]

        if (not orders and index >= 36 and index % 3 == 0
                and self.filled < MIN_TRADES):
            stake = max(2 * self.min_notional, self.equity // 33)
            # Score each candidate once; momentum() walks the close history,
            # so calling it twice per symbol (value + None check) wastes work.
            ranked = []
            for s in self.symbols:
                if s in self.positions:
                    continue
                score = self.momentum(s)
                if score is not None:
                    ranked.append((score, s))
            ranked.sort(key=lambda row: (-row[0], row[1]))
            for _score, symbol in ranked:
                spend = min(stake, self.cash, self.headroom(symbol))
                if spend >= self.min_notional:
                    orders.append(self.buy(symbol, spend))
                    break
            else:
                if self.positions:
                    symbol = sorted(self.positions)[-1]
                    half = self.positions[symbol][0] // 2
                    if half > 0:
                        orders.append(self.sell(symbol, half))
        return orders[:self.order_cap]


def main():
    bot = None
    for raw_line in sys.stdin.buffer:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        message = json.loads(raw_line.decode("utf-8"))
        kind = message.get("type")
        if kind == "hello":
            bot = SlowRotation(message)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            reply = {"type": "reply", "seq": message["seq"],
                     "orders": bot.on_batch(message)}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
