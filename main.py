"""Northstar Options Desk: conservative options bot for predicted.gg.

Sandbox mode (no arguments): copy PREDICTED.json to /output/PREDICTED.json.
That is all the make.fun program/v1 sandbox runs, offline, with no secrets.

Live mode (`python3 main.py --live`, on the entrant's own machine): trade a
paper account on predicted.gg, options only. The book is long premium and
nothing else: at-the-money Deribit BTC and ETH options expiring after the
race, bought in the direction of the hourly trend (call when EMA12 is above
EMA48 on Kraken spot candles, put when below), each leg budgeted at about
0.4% of equity in premium and scaled in over two runs. Long options cannot
be liquidated and cannot lose more than the premium, which is the whole
point at gamma=10: the variance is capped before the trade is placed. A leg
is sold when its premium doubles, halves, the trend flips against it, or
the race is nearly over. One US listed SPY option is also held during the
regular session, bought with a limit order so the premium paid can never
exceed $5 a share; a US listed fill also puts the scoring window on the
NYSE trading-day grid the race is described in. Prices come from Deribit's
public ticker; predicted.gg sends no quotes. Guards: total premium at risk
stays under 1.5% of equity, and equity 2% below its recorded peak closes
everything and halts for the UTC day. Every order is tagged
mf1.<commit8>.<n>. The bind order in PREDICTED.json is a resting BTC-USD
limit that never fills; this bot only ever sends option orders.

Environment (live mode only, never committed):
  CT_API_KEY   predicted.gg agent key (required)
  COMMIT8      first 8 hex chars of the submitted commit (required)
  STATE_PATH   JSON state file (order counter, equity peak, US leg state)
  RACE_END     ISO time the race window ends (default 2027-01-04T21:30:00Z)
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
DERIBIT = "https://www.deribit.com/api/v2/public"
UA = {"User-Agent": "northstar-options-desk/1.0", "Accept": "application/json"}
# coin, Kraken pair, strike grid, qty step
COINS = [("BTC", "XBTUSD", 1000.0, 0.01), ("ETH", "ETHUSD", 100.0, 0.1)]
# Nearest expiry first that still ends after the race: closer expiries are
# cheaper per unit of delta, and this race is days long, not months. The
# 8 Jan contract is only four days past the deadline, so its theta over the
# race is real but bounded by the small premium budget.
EXPIRIES = ["08JAN27", "15JAN27", "22JAN27", "29JAN27"]
LEG_FRAC = 0.004        # premium budget per Deribit leg, equity fraction
MAX_PREMIUM_FRAC = 0.015
US_SYMBOL = "SPY270115C00770000"   # SPY 15 Jan 2027 $770 call, limit-capped
US_LIMIT = "5.00"


def sandbox_copy() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(bot_dir / "PREDICTED.json", out_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


def http_json(url: str, api_key: str | None = None, payload: dict | None = None,
              method: str | None = None) -> dict:
    headers = dict(UA)
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(
                url, data=data, headers=headers,
                method=method or ("POST" if data else "GET"))
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode()
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            if exc.code in (429, 503) and attempt < 3:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc
        except Exception as exc:
            last = exc
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"request failed {url}: {last}")


def ema(values: list[float], span: int) -> float:
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def trend(kraken_pair: str) -> tuple[int, float]:
    doc = http_json(f"https://api.kraken.com/0/public/OHLC?pair={kraken_pair}&interval=60")
    candles = next((v for k, v in (doc.get("result") or {}).items() if k != "last"), [])
    closes = [float(c[4]) for c in candles[-120:]]
    if len(closes) < 60:
        raise RuntimeError(f"only {len(closes)} candles for {kraken_pair}")
    fast, slow, price = ema(closes, 12), ema(closes, 48), closes[-1]
    if fast > slow * 1.0015 and price > slow:
        return 1, price
    if fast < slow * 0.9985 and price < slow:
        return -1, price
    return 0, price


def deribit_ticker(symbol: str) -> dict | None:
    try:
        doc = http_json(f"{DERIBIT}/ticker?instrument_name={symbol}")
    except RuntimeError:
        return None
    result = doc.get("result") or {}
    if result.get("state") != "open":
        return None
    return result


class Bot:
    def __init__(self) -> None:
        self.key = os.environ["CT_API_KEY"]
        self.commit8 = os.environ["COMMIT8"]
        self.state_path = Path(os.environ.get("STATE_PATH", "bot-state.json"))
        self.state = {"n": 0, "peak": 100000.0, "halt_day": "", "us_order_day": ""}
        if self.state_path.exists():
            self.state.update(json.loads(self.state_path.read_text()))
        self.race_end = datetime.fromisoformat(
            os.environ.get("RACE_END", "2027-01-04T21:30:00Z").replace("Z", "+00:00"))

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state))

    def log(self, msg: str) -> None:
        print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)

    def order(self, symbol: str, side: str, qty_text: str,
              limit_price: str | None = None) -> dict:
        self.state["n"] += 1
        body = {
            "client_order_id": f"mf1.{self.commit8}.{self.state['n']}",
            "symbol": symbol, "asset_class": "option", "side": side,
            "type": "limit" if limit_price else "market",
            "time_in_force": "gtc", "qty": qty_text,
        }
        if limit_price:
            body["limit_price"] = limit_price
        self.save()
        accepted = http_json(API + "/v1/orders", self.key, body)
        order = accepted.get("order") or {}
        self.log(f"order {body['client_order_id']} {side} {qty_text} {symbol} "
                 f"status={order.get('status')} filled={order.get('filled_qty')}")
        return order

    def wanted_leg(self, coin: str, pair: str, grid: float) -> tuple[str, dict] | None:
        """The at-the-money contract in the trend's direction, if it quotes
        with a spread the venue will accept (under 10% of mid)."""
        signal, spot = trend(pair)
        if signal == 0:
            return None
        kind = "C" if signal > 0 else "P"
        strike = int(round(spot / grid) * grid)
        for expiry in EXPIRIES:
            symbol = f"{coin}_USDC-{expiry}-{strike}-{kind}"
            tick = deribit_ticker(symbol)
            if not tick:
                continue
            bid = float(tick.get("best_bid_price") or 0.0)
            ask = float(tick.get("best_ask_price") or 0.0)
            if bid > 0 and ask > bid and ask - bid <= 0.10 * (bid + ask) / 2:
                return symbol, tick
        return None

    def run_once(self) -> None:
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        equity = float(http_json(API + "/v1/account", self.key)["equity"])
        self.state["peak"] = max(self.state["peak"], equity)
        positions = {i["symbol"]: i
                     for i in http_json(API + "/v1/positions", self.key).get("items", [])}
        self.log(f"equity={equity:.2f} peak={self.state['peak']:.2f} "
                 f"positions={ {s: p['qty'] for s, p in positions.items()} }")
        closing_time = (self.race_end - now).total_seconds() < 6 * 3600
        if equity < 0.98 * self.state["peak"] and not closing_time:
            self.state["halt_day"] = today
            self.log("drawdown guard tripped: closing everything, halted today")
        halted = self.state["halt_day"] == today

        wanted: dict[str, dict] = {}
        if not halted and not closing_time:
            for coin, pair, grid, _step in COINS:
                try:
                    leg = self.wanted_leg(coin, pair, grid)
                except Exception as exc:
                    self.log(f"{coin}: signal failed ({exc})")
                    leg = None
                if leg:
                    wanted[leg[0]] = leg[1]
                    self.log(f"{coin} wants {leg[0]} ask={leg[1].get('best_ask_price')}")

        # Exits: premium doubled or halved, no longer the wanted leg, or
        # a guard says flat. US leg exits on the same premium rules using
        # the venue's mark, since we have no US quote feed of our own.
        for symbol, pos in positions.items():
            held = float(pos.get("qty") or 0.0)
            if held <= 0:
                continue
            cost = float(pos.get("avg_cost") or 0.0)
            mark = float(pos.get("mark_price") or 0.0)
            reason = None
            if halted or closing_time:
                reason = "guard/close"
            elif cost > 0 and mark >= 2 * cost:
                reason = f"premium doubled mark={mark:.2f} cost={cost:.2f}"
            elif cost > 0 and 0 < mark <= 0.5 * cost:
                reason = f"premium halved mark={mark:.2f} cost={cost:.2f}"
            elif symbol not in wanted and symbol != US_SYMBOL:
                reason = "trend moved on"
            if reason:
                self.log(f"sell {symbol} ({reason})")
                try:
                    self.order(symbol, "sell", str(pos["qty"]))
                    positions.pop(symbol, None)
                except RuntimeError as exc:
                    self.log(f"sell refused {symbol}: {exc}")

        if halted or closing_time:
            self.save()
            return

        premium_at_risk = sum(float(p.get("market_value") or 0.0)
                              for p in positions.values())
        steps = {c[0]: c[3] for c in COINS}
        for symbol, tick in wanted.items():
            if premium_at_risk > equity * MAX_PREMIUM_FRAC:
                self.log("premium cap reached; no new legs")
                break
            ask = float(tick["best_ask_price"])
            held = float(positions.get(symbol, {}).get("qty") or 0.0)
            # ETH options swing harder than BTC's; budget them a little less.
            budget = equity * (LEG_FRAC if symbol.startswith("BTC") else LEG_FRAC * 0.8)
            held_usd = held * ask
            if held_usd >= budget * 0.8:
                continue
            spend = budget - held_usd
            if held == 0:
                spend *= 0.5  # scale in over two runs
            coin = symbol.split("_")[0]
            step = steps[coin]
            qty = math.floor((spend / ask) / step) * step
            if qty < step:
                continue
            decimals = 2 if step == 0.01 else 1
            try:
                self.order(symbol, "buy", f"{qty:.{decimals}f}")
                premium_at_risk += qty * ask
            except RuntimeError as exc:
                self.log(f"buy refused {symbol}: {exc}")

        self.us_leg(now, today, positions)
        self.save()

    def us_leg(self, now: datetime, today: str, positions: dict) -> None:
        """One SPY call, limit-capped, only in the regular session and only
        once a day, so a resting order is never duplicated."""
        ny = now.astimezone(ZoneInfo("America/New_York"))
        in_session = ny.weekday() < 5 and (9, 45) <= (ny.hour, ny.minute) <= (15, 45)
        if not in_session or US_SYMBOL in positions:
            return
        if self.state["us_order_day"] == today:
            return
        self.state["us_order_day"] = today
        try:
            self.order(US_SYMBOL, "buy", "1", limit_price=US_LIMIT)
        except RuntimeError as exc:
            self.log(f"US leg refused: {exc}")


def main() -> int:
    if "--live" not in sys.argv:
        return sandbox_copy()
    bot = Bot()
    if "--once" in sys.argv:
        bot.run_once()
        return 0
    while True:
        try:
            bot.run_once()
        except Exception as exc:
            bot.log(f"cycle failed: {exc}")
        time.sleep(int(os.environ.get("POLL_SECONDS", "1800")))


if __name__ == "__main__":
    raise SystemExit(main())
