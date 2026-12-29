#!/usr/bin/env python3
"""Walrus Lone Strike - one-strike options bot for predicted.gg.

Strategy (one strike a day, nothing else):
  * Pick the stronger of SPY / QQQ by 5-day and 1-day momentum.
  * Buy one at-the-money call, nearest expiry inside 0-3 days.
  * Enter only in the morning window 09:35-11:30 ET, premium about
    75% of equity, sliced so no single opening order exceeds the
    per-order cap (venue limit is 25% of equity).
  * Exit on the first trigger: premium +15% take-profit, premium
    -25% stop, day equity +4% bank, day equity -8% flatten, or
    15:30 ET on expiry day (and on the final session).
  * After any exit the bot pauses for the rest of that day.

There is no quote endpoint on the venue, so the limit price comes
from a Black-Scholes estimate using 20-day realized volatility,
marked up a little each cycle until the ask is crossed.  Fills
happen at the ask/bid, the limit is only a cap.

Credentials live outside the repo (~/.predicted/agent-options-week3.json
by default).  Live orders are tagged mf1.<commit8>.<n> with the
counter persisted before each POST so a crash cannot reuse a tag.
Default mode is a dry run that sends no orders.
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
API = "https://api.predicted.gg"
UNDERLYINGS = ("SPY", "QQQ")
PREMIUM_TARGET = 0.75          # share of equity spent on premium
SLICE_CAP = 0.15               # max share of equity per opening order
EXIT_CHUNKS = 5                # sell in up to this many chunks
TAKE_PROFIT = 0.15             # premium gain that banks the strike
STOP_LOSS = -0.25              # premium loss that cuts the strike
BANK_DAY = 0.04                # day-equity gain that banks and pauses
FLATTEN_DAY = -0.08            # day-equity loss that flattens and pauses
ENTRY_START = dtime(9, 35)
ENTRY_END = dtime(11, 30)
SESSION_END = dtime(15, 55)
EXPIRY_FLATTEN = dtime(15, 30)
FINAL_SESSION = date(2027, 1, 4)
HOLIDAYS = {date(2026, 12, 25), date(2027, 1, 1)}
VOL_FLOOR = {"SPY": 0.12, "QQQ": 0.15}
STATE_PATH = os.path.expanduser("~/.predicted/options-week3-state.json")
CREDS_PATH = os.environ.get(
    "PREDICTED_CREDS",
    os.path.expanduser("~/.predicted/agent-options-week3.json"))


# ---------------------------------------------------------------- pricing

def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_call(spot, strike, years, vol, rate=0.04):
    """Black-Scholes European call price per share."""
    if years <= 0 or vol <= 0:
        return max(0.0, spot - strike)
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * years) \
        / (vol * math.sqrt(years))
    d2 = d1 - vol * math.sqrt(years)
    return spot * norm_cdf(d1) - strike * math.exp(-rate * years) * norm_cdf(d2)


def realized_vol(closes, window=20):
    """Annualized stdev of daily log returns over the last `window` bars."""
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])
            if a > 0 and b > 0][-window:]
    if len(rets) < 5:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var * 252.0)


def momentum(closes):
    """Blend of 5-day and 1-day return; higher is stronger."""
    if len(closes) < 6:
        return 0.0
    five = closes[-1] / closes[-6] - 1.0
    one = closes[-1] / closes[-2] - 1.0
    return five + one


def occ_symbol(underlying, expiry, strike):
    """OCC symbol for a call, e.g. SPY261229C00738000."""
    return "%s%sC%08d" % (underlying, expiry.strftime("%y%m%d"),
                          int(round(strike * 1000)))


def expiry_candidates(today):
    """Trading days from today through today+3, nearest first."""
    out = []
    for offset in range(0, 4):
        day = today + timedelta(days=offset)
        if day.weekday() < 5 and day not in HOLIDAYS:
            out.append(day)
    return out


def years_to_expiry(now_et, expiry):
    """Years until 16:00 ET on the expiry date, floored at one hour."""
    close = datetime.combine(expiry, dtime(16, 0), tzinfo=ET)
    seconds = max(3600.0, (close - now_et).total_seconds())
    return seconds / (365.0 * 86400.0)


# ---------------------------------------------------------------- sizing

def contracts_for(equity, premium_per_share, share=PREMIUM_TARGET):
    """Whole contracts whose premium is about `share` of equity."""
    if premium_per_share <= 0:
        return 0
    return int((share * equity) // (premium_per_share * 100.0))


def slice_plan(total_contracts, equity, premium_per_share, cap=SLICE_CAP):
    """Split an opening buy into slices under the per-order equity cap."""
    if total_contracts <= 0:
        return []
    per_slice = max(1, contracts_for(equity, premium_per_share, cap))
    plan, left = [], total_contracts
    while left > 0:
        take = min(per_slice, left)
        plan.append(take)
        left -= take
    return plan


def chunk_plan(held_contracts, chunks=EXIT_CHUNKS):
    """Split a closing sell into at most `chunks` parts summing exactly."""
    if held_contracts <= 0:
        return []
    parts = min(chunks, held_contracts)
    base, extra = divmod(held_contracts, parts)
    return [base + (1 if i < extra else 0) for i in range(parts)]


# ---------------------------------------------------------------- timing

def is_session_day(day):
    return day.weekday() < 5 and day not in HOLIDAYS


def entry_allowed(now_et):
    return (is_session_day(now_et.date())
            and ENTRY_START <= now_et.time() <= ENTRY_END)


def in_session(now_et):
    return (is_session_day(now_et.date())
            and dtime(9, 30) <= now_et.time() <= SESSION_END)


def exit_reason(now_et, expiry, premium_pnl, day_pnl):
    """First exit trigger that fires, or None to keep holding."""
    if day_pnl is not None and day_pnl >= BANK_DAY:
        return "bank_day"
    if day_pnl is not None and day_pnl <= FLATTEN_DAY:
        return "flatten_day"
    if premium_pnl is not None and premium_pnl >= TAKE_PROFIT:
        return "take_profit"
    if premium_pnl is not None and premium_pnl <= STOP_LOSS:
        return "stop_loss"
    if now_et.time() >= EXPIRY_FLATTEN and (
            expiry == now_et.date() or now_et.date() >= FINAL_SESSION):
        return "expiry_flatten"
    return None


# ---------------------------------------------------------------- venue

class VenueError(Exception):
    def __init__(self, status, body):
        super().__init__("venue %s: %s" % (status, str(body)[:200]))
        self.status = status
        self.body = body


def _opener():
    proxies = {k[:-6]: v for k, v in os.environ.items()
               if k.lower().endswith("_proxy") and v}
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))


class Client:
    """Thin predicted.gg REST client; money fields stay decimal strings."""

    def __init__(self, api_key, opener=None):
        self.api_key = api_key
        self.opener = opener or _opener()

    def call(self, method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            API + path, data=data, method=method,
            headers={"Authorization": "Bearer " + self.api_key,
                     "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw
            raise VenueError(err.code, body)

    def account(self):
        return self.call("GET", "/v1/account")

    def positions(self):
        return self.call("GET", "/v1/positions").get("items", [])

    def open_orders(self):
        page = self.call("GET", "/v1/orders?status=open&limit=100")
        return page.get("items", [])

    def cancel(self, order_id):
        return self.call("DELETE", "/v1/orders/" + urllib.parse.quote(order_id))

    def place(self, order):
        return self.call("POST", "/v1/orders", order)

    def instrument(self, symbol):
        try:
            return self.call("GET", "/v1/instruments/"
                             + urllib.parse.quote(symbol, safe=""))
        except VenueError as err:
            if err.status == 404:
                return None
            raise

    def fills_count(self):
        try:
            return len(self.call("GET", "/v1/fills?limit=50").get("items", []))
        except Exception:
            return None          # fills are reporting only, never fatal


def critical(read, attempts=3):
    """Retry a critical read; raise rather than trade blind."""
    last = None
    for _ in range(attempts):
        try:
            return read()
        except Exception as err:            # noqa: BLE001 - re-raised below
            last = err
            time.sleep(1)
    raise last


def yahoo_closes(symbol, opener=None):
    """Daily closes for an underlying from Yahoo's chart endpoint."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/%s"
           "?range=3mo&interval=1d" % symbol)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with (opener or _opener()).open(req, timeout=30) as resp:
        chart = json.load(resp)["chart"]["result"][0]
    closes = chart["indicators"]["quote"][0]["close"]
    spot = chart["meta"].get("regularMarketPrice")
    series = [c for c in closes if c]
    if spot:
        series.append(float(spot))
    return series


# ---------------------------------------------------------------- state

def load_state(path=STATE_PATH):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"seq": 0}


def save_state(state, path=STATE_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


# ---------------------------------------------------------------- cycle

def option_positions(positions):
    return [p for p in positions
            if p.get("asset_class") == "option" and float(p.get("qty", 0)) != 0]


def premium_pnl(position):
    cost = float(position.get("cost_basis") or 0)
    value = position.get("market_value")
    if cost <= 0 or value is None:
        return None
    return float(value) / cost - 1.0


def parse_expiry(symbol):
    """Expiry date embedded in an OCC symbol, or None."""
    for i, ch in enumerate(symbol):
        if ch.isdigit():
            try:
                return datetime.strptime(symbol[i:i + 6], "%y%m%d").date()
            except ValueError:
                return None
    return None


class Bot:
    def __init__(self, client, state, commit8, live, closes_fn=yahoo_closes,
                 save=save_state):
        self.client = client
        self.state = state
        self.commit8 = commit8
        self.live = live
        self.closes_fn = closes_fn
        self.save = save
        self.orders_sent = 0

    def tag(self):
        self.state["seq"] = int(self.state.get("seq", 0)) + 1
        self.save(self.state)               # persist before the POST
        return "mf1.%s.%d" % (self.commit8, self.state["seq"])

    def send(self, order):
        if not self.live:
            order["client_order_id"] = "mf1.%s.dry" % self.commit8
            return {"dry_run": True, "order": order}
        order["client_order_id"] = self.tag()
        try:
            result = self.client.place(order)
        except VenueError as err:
            if err.status == 429:
                raise
            clamped = self._clamp(order, err)
            if clamped is None:
                raise
            clamped["client_order_id"] = self.tag()
            result = self.client.place(clamped)
        self.orders_sent += 1
        return result

    @staticmethod
    def _clamp(order, err):
        """One retry at the venue's max_qty, else half the quantity."""
        details = err.body.get("details", {}) if isinstance(err.body, dict) else {}
        qty = int(float(order.get("qty", 0)))
        max_qty = details.get("max_qty")
        smaller = int(float(max_qty)) if max_qty else qty // 2
        if smaller < 1 or smaller >= qty:
            return None
        retry = dict(order)
        retry["qty"] = str(smaller)
        return retry

    def cancel_resting(self):
        """Cancel stale race orders; never touch the mf1: bind order."""
        for order in self.client.open_orders():
            cid = order.get("client_order_id", "")
            if cid.startswith("mf1:"):
                continue
            if self.live:
                self.client.cancel(order["id"])

    def flatten(self, position, reason):
        held = int(abs(float(position["qty"])))
        mark = float(position.get("mark_price") or position.get("avg_cost") or 0)
        limit = max(0.01, round(mark * 0.97, 2))
        sent = []
        for chunk in chunk_plan(held):
            sent.append(self.send({
                "symbol": position["symbol"], "asset_class": "option",
                "side": "sell", "type": "limit", "time_in_force": "day",
                "qty": str(chunk), "limit_price": "%.2f" % limit,
                "position_effect": "close"}))
        self.state["paused_date"] = self.state.get("today")
        self.state.pop("strike", None)
        self.save(self.state)
        return {"action": "flatten", "reason": reason, "chunks": len(sent)}

    def pick_strike(self, now_et):
        """Strongest underlying, ATM strike, nearest 0-3DTE expiry listed."""
        ranked = []
        for symbol in UNDERLYINGS:
            closes = self.closes_fn(symbol)
            ranked.append((momentum(closes), symbol, closes))
        ranked.sort(reverse=True)
        for _, underlying, closes in ranked:
            spot = closes[-1]
            vol = max(VOL_FLOOR[underlying], realized_vol(closes) or 0.0)
            atm = round(spot)
            for expiry in expiry_candidates(now_et.date()):
                for step in (0, 1, -1, 2, -2, 3, -3, 5, -5):
                    strike = atm + step
                    symbol = occ_symbol(underlying, expiry, strike)
                    inst = self.client.instrument(symbol)
                    if inst and inst.get("tradable", True):
                        premium = bs_call(spot, strike,
                                          years_to_expiry(now_et, expiry), vol)
                        return {"underlying": underlying, "spot": spot,
                                "vol": vol, "strike": strike,
                                "expiry": expiry, "symbol": symbol,
                                "premium": premium}
        return None

    def enter(self, now_et, equity):
        strike = self.pick_strike(now_et)
        if not strike or strike["premium"] <= 0:
            return {"action": "no_strike"}
        attempts = int(self.state.get("entry_attempts", 0))
        markup = min(0.15, 0.06 + 0.03 * attempts)
        limit = round(strike["premium"] * (1.0 + markup), 2)
        total = contracts_for(equity, limit)
        plan = slice_plan(total, equity, limit)
        if not plan:
            return {"action": "too_small", "symbol": strike["symbol"]}
        for qty in plan:
            self.send({"symbol": strike["symbol"], "asset_class": "option",
                       "side": "buy", "type": "limit", "time_in_force": "day",
                       "qty": str(qty), "limit_price": "%.2f" % limit,
                       "position_effect": "open"})
        if self.live:
            self.state["entry_attempts"] = attempts + 1
        self.state["strike"] = {"symbol": strike["symbol"],
                                "expiry": strike["expiry"].isoformat(),
                                "limit": limit, "contracts": total}
        self.save(self.state)
        return {"action": "enter", "symbol": strike["symbol"],
                "expiry": strike["expiry"].isoformat(), "limit": limit,
                "contracts": total, "slices": len(plan),
                "premium_share": round(total * limit * 100.0 / equity, 4)}

    def run_once(self, now_et=None):
        now_et = now_et or datetime.now(ET)
        today = now_et.date().isoformat()
        self.state["today"] = today
        if self.state.get("day") != today:
            self.state.update(day=today, entry_attempts=0, day_start_equity=None)
        account = critical(self.client.account)
        positions = critical(self.client.positions)
        equity = float(account["equity"])
        if self.state.get("day_start_equity") is None:
            self.state["day_start_equity"] = equity
        self.save(self.state)
        report = {"time_et": now_et.isoformat(), "equity": equity,
                  "fills": self.client.fills_count(), "live": self.live}
        if not in_session(now_et):
            report["action"] = "outside_session"
            return report
        try:
            self.cancel_resting()
        except VenueError as err:
            if err.status == 429:
                report["action"] = "rate_limited"
                return report
            raise
        held = option_positions(positions)
        day_pnl = equity / float(self.state["day_start_equity"]) - 1.0
        report["day_pnl"] = round(day_pnl, 4)
        if held:
            position = held[0]
            pnl = premium_pnl(position)
            report.update(symbol=position["symbol"], premium_pnl=pnl)
            reason = exit_reason(now_et, parse_expiry(position["symbol"]),
                                 pnl, day_pnl)
            if reason:
                report.update(self.flatten(position, reason))
            else:
                report["action"] = "hold"
            report["orders_sent"] = self.orders_sent
            return report
        if self.state.get("paused_date") == today:
            report["action"] = "paused"
        elif entry_allowed(now_et):
            try:
                report.update(self.enter(now_et, equity))
            except VenueError as err:
                if err.status == 429:
                    report["action"] = "rate_limited"
                else:
                    raise
        else:
            report["action"] = "entry_window_closed"
        report["orders_sent"] = self.orders_sent
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true",
                        help="send real orders (default: dry run)")
    parser.add_argument("--once", action="store_true", help="one cycle")
    parser.add_argument("--watch", type=int, metavar="SECONDS",
                        help="repeat cycles every SECONDS inside the session")
    args = parser.parse_args(argv)
    commit8 = os.environ.get("COMMIT8", "")
    if args.live and len(commit8) != 8:
        parser.error("--live needs COMMIT8=<submitted commit first 8 hex>")
    with open(CREDS_PATH) as fh:
        creds = json.load(fh)
    bot = Bot(Client(creds["api_key"]), load_state(), commit8 or "dryrun00",
              live=args.live)
    while True:
        print(json.dumps(bot.run_once()), flush=True)
        if not args.watch:
            return 0
        now = datetime.now(ET)
        if now.date() > FINAL_SESSION or (
                now.date() == FINAL_SESSION and now.time() > SESSION_END):
            return 0
        time.sleep(args.watch)


if __name__ == "__main__":
    sys.exit(main())
