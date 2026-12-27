#!/usr/bin/env python3
"""Garuda Options — live US listed options bot for predicted-options-all-week-01.

Runs on the entrant's own machine against https://api.predicted.gg (paper
trading) across five NYSE sessions: 2026-12-28, 29, 30, 31 and 2027-01-04.
Scoring is annualized MPPM(gamma=10) over the five NYSE trading-day splits,
which punishes variance hard, so this bot is deliberately moderate:

- Long options only (defined risk = premium paid): calls when the
  underlying trend is up, puts when it is down. Never short, never sells
  more than held. Underlyings SPY/QQQ/AAPL/MSFT/NVDA, US listed OCC
  contracts only (at least one US listed fill keeps the window on the
  252-day NYSE grid; Deribit-only would fall to the 365-day UTC grid).
- Contracts: at-the-money to slightly out-of-the-money (delta near 0.40),
  expiry at least 14 days out, chosen from GET /v1/instruments. Total
  premium exposure capped at 15% of equity, any single order at 5%.
- The venue serves no option quotes (GET /v1/markets is empty outside a
  licensed display), so premium is estimated with Black-Scholes from the
  Yahoo underlying price and a fixed per-name implied vol, purely for
  sizing. Liquidity guard instead of a live spread: estimated premium at
  least $1.00 and moneyness within 2%, so a typical $0.05 spread stays
  near 5% of mid; whenever /v1/markets does serve a bid/ask, a quoted
  spread over 5% of mid blocks entries (the venue itself refuses >10%
  and surcharges >5%). Minimum order premium $500 keeps the $0.65/contract
  commission ($1 minimum) negligible.
- EMA(12/26) trend on Yahoo 5-minute closes; weak trend trades half size,
  no trend stands aside. Adds need a rebalance band and a 30-minute
  per-underlying cooldown, so a 300s poll cannot churn fees.
- Exits: trend flip, premium stop at -50% of entry estimate, take-profit
  at +75%, day lock-in at +0.5% of equity and day stop at -1% (both
  flatten and stop entries for the split), and a hard flatten from
  15:50 ET every session, including the final session on Jan 4, so no
  overnight gap or weekend theta is carried between splits.
- Every order tagged client_order_id "mf1.<COMMIT8>.<n>" with a persisted
  counter; positions reconciled from the API every tick, so a restart
  resumes cleanly. HTTP 429 honours Retry-After.

Environment (never commit keys):
  CT_API_KEY          predicted.gg agent API key (not needed in DRY_RUN)
  RACE_COMMIT8        first 8 hex chars of the submitted commit SHA
  PREDICTED_API_URL   API base (default https://api.predicted.gg)
  DRY_RUN=1           print intended orders, no key, no orders placed
  POLL_INTERVAL_SEC   tick interval (default 300)
  STATE_FILE          state JSON path (default ./garuda-options-state.json)
  ONCE=1              run a single tick and exit (testing)
  SIM_EQUITY          dry-run starting equity (default 100000)
  GARUDA_OPTIONS_SIM_NOW  dry-run only: ISO-8601 UTC clock override
"""

from __future__ import annotations

import base64
import gzip
import http.client
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

try:
    from zoneinfo import ZoneInfo

    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - winter is EST (UTC-5) regardless
    from datetime import tzinfo

    class _EST(tzinfo):
        def utcoffset(self, dt):
            return timedelta(hours=-5)

        def tzname(self, dt):
            return "EST"

        def dst(self, dt):
            return timedelta(0)

    ET = _EST()

ASSET_CLASS = "option"
TIME_IN_FORCE = "day"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")

# Universe, share of the premium budget, and assumed implied vol for the
# Black-Scholes sizing estimate (not a forecast; only sizes clips).
UNIVERSE = {
    "SPY": {"weight": 0.30, "iv": 0.18},
    "QQQ": {"weight": 0.25, "iv": 0.22},
    "AAPL": {"weight": 0.15, "iv": 0.28},
    "MSFT": {"weight": 0.15, "iv": 0.26},
    "NVDA": {"weight": 0.15, "iv": 0.42},
}
MAX_PREMIUM_FRAC = 0.15        # total premium exposure cap, fraction of equity
MAX_ORDER_FRAC = 0.05          # per-order premium cap, fraction of equity
MIN_ORDER_PREMIUM = 500.0      # fees: $0.65/contract, $1 min; stay well above
MIN_EST_PREMIUM = 1.00         # per share; keeps a $0.05 spread near 5% of mid
MAX_MONEYNESS = 0.02           # strike within 2% of spot (ATM / slight OTM)
TARGET_DELTA = 0.40
MIN_DAYS_TO_EXPIRY = 14
REBALANCE_BAND_USD = 600.0
COOLDOWN_SEC = 1800            # per underlying, between entry adds
PREMIUM_STOP = 0.50            # exit if premium estimate halves from entry
PREMIUM_TAKE = 1.75            # exit if premium estimate is up 75%
DAY_LOCK_PCT = 0.005           # +0.5% day PnL -> flatten, lock the split
DAY_STOP_PCT = -0.01           # -1% day PnL -> flatten, done for the split
ENTRY_START_ET = (9, 45)
ENTRY_END_ET = (14, 30)        # no fresh premium late in the session
FLATTEN_ET = (15, 50)          # flatten every session from here
SESSION_CLOSE_ET = (16, 0)
SESSIONS = {(2026, 12, 28), (2026, 12, 29), (2026, 12, 30),
            (2026, 12, 31), (2027, 1, 4)}
FINAL_SESSION = (2027, 1, 4)
# Deadline 2027-01-04T21:30Z; never send an order after this.
HARD_STOP_UTC = datetime(2027, 1, 4, 21, 0, tzinfo=timezone.utc)

YAHOO_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
             "?range=2d&interval=5m&includePrePost=false")
STOOQ_URL = "https://stooq.com/q/l/?s={sym}.us&f=sd2t2ohlcv&h&e=csv"
FEED_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
                "Accept": "application/json"}


def log(msg: str) -> None:
    now = datetime.now(timezone.utc)
    print(f"[{now:%Y-%m-%dT%H:%M:%SZ} {now.astimezone(ET):%H:%M} ET] {msg}", flush=True)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


# --------------------------------------------------------------------------
# External underlying feed (predicted.gg serves no quotes)
# --------------------------------------------------------------------------

class Feed:
    """Yahoo Finance 5-minute bars, cached; stooq quote as a last resort."""

    def __init__(self) -> None:
        self.cache: dict[str, tuple[float, float, list[float]]] = {}

    def bars(self, symbol: str) -> tuple[float, list[float]] | None:
        hit = self.cache.get(symbol)
        if hit and time.time() - hit[0] < 120:
            return hit[1], hit[2]
        got = self._yahoo(symbol) or self._stooq(symbol)
        if got:
            self.cache[symbol] = (time.time(), got[0], got[1])
        return got

    def _yahoo(self, symbol: str) -> tuple[float, list[float]] | None:
        try:
            req = Request(YAHOO_URL.format(sym=symbol), headers=FEED_HEADERS)
            with urlopen(req, timeout=20) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
            result = doc["chart"]["result"][0]
            quote_ = result["indicators"]["quote"][0]
            closes = [float(c) for c in (quote_.get("close") or []) if c]
            price = float(result["meta"].get("regularMarketPrice") or 0.0)
            if price <= 0 and closes:
                price = closes[-1]
            if price > 0 and closes:
                return price, closes
        except Exception as exc:
            log(f"feed yahoo {symbol} failed: {exc}")
        return None

    def _stooq(self, symbol: str) -> tuple[float, list[float]] | None:
        try:
            req = Request(STOOQ_URL.format(sym=symbol.lower()), headers=FEED_HEADERS)
            with urlopen(req, timeout=10) as resp:
                lines = resp.read().decode("utf-8", "replace").strip().splitlines()
            if len(lines) >= 2:
                close = float(lines[1].split(",")[6])
                if close > 0:
                    return close, [close]
        except Exception as exc:
            log(f"feed stooq {symbol} failed: {exc}")
        return None


def ema(values: list[float], period: int) -> float:
    k = 2.0 / (period + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def trend_signal(price: float, closes: list[float]) -> tuple[int, float]:
    """(direction, size_factor): +1 calls, -1 puts, 0 stand aside.

    Strong trend (price and fast EMA on the same side of the slow EMA,
    separation at least 0.03%) trades full size; a mild lean trades half;
    a flat tape stands aside so premium is not bled to theta and spreads.
    """
    if len(closes) < 30:
        return 0, 0.0
    fast, slow = ema(closes[-60:], 12), ema(closes[-60:], 26)
    if slow <= 0:
        return 0, 0.0
    sep = (fast - slow) / slow
    if price > slow and sep >= 0.0003:
        return 1, 1.0
    if price < slow and sep <= -0.0003:
        return -1, 1.0
    if price > slow and sep > 0:
        return 1, 0.5
    if price < slow and sep < 0:
        return -1, 0.5
    return 0, 0.0


# --------------------------------------------------------------------------
# Black-Scholes estimate (sizing only; fills happen at the venue ask/bid)
# --------------------------------------------------------------------------

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price_delta(spot: float, strike: float, days: float, iv: float,
                   is_call: bool) -> tuple[float, float]:
    """(premium per share, delta) with zero rates; good enough to size."""
    t = max(days, 0.5) / 365.0
    vol_sqrt_t = iv * math.sqrt(t)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * t) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    if is_call:
        price = spot * _norm_cdf(d1) - strike * _norm_cdf(d2)
        delta = _norm_cdf(d1)
    else:
        price = strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        delta = _norm_cdf(d1) - 1.0
    return max(price, 0.01), delta


def occ_symbol(underlying: str, expiry: date, is_call: bool, strike: float) -> str:
    return (f"{underlying}{expiry:%y%m%d}{'C' if is_call else 'P'}"
            f"{int(round(strike * 1000)):08d}")


def parse_occ(symbol: str) -> tuple[str, date, bool, float] | None:
    m = OCC_RE.match(symbol.upper())
    if not m:
        return None
    und, ymd, cp, strike_raw = m.groups()
    try:
        expiry = date(2000 + int(ymd[0:2]), int(ymd[2:4]), int(ymd[4:6]))
    except ValueError:
        return None
    return und, expiry, cp == "C", int(strike_raw) / 1000.0


def target_expiry(today: date) -> date:
    """First Friday at least MIN_DAYS_TO_EXPIRY out (weekly/monthly listed)."""
    d = today + timedelta(days=MIN_DAYS_TO_EXPIRY)
    while d.weekday() != 4:  # Friday
        d += timedelta(days=1)
    return d


# --------------------------------------------------------------------------
# predicted.gg API client
# --------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


class Api:
    def __init__(self, base_url: str, api_key: str):
        self.base = base_url.rstrip("/")
        self.key = api_key

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        """One request; 429 waits out Retry-After, 5xx backs off, same body
        resent so the idempotent client_order_id can never double-fill."""
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        delay = 2.0
        for attempt in range(4):
            req = Request(self.base + path, data=data, method=method, headers={
                "Accept": "application/json",
                # Instruments pages are large; uncompressed reads get cut
                # mid-chunk by the venue, gzip reads complete cleanly.
                "Accept-Encoding": "gzip",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.key}",
                "User-Agent": "garuda-options/1.0",
            })
            try:
                with urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return json.loads(raw.decode("utf-8"))
            except HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and attempt < 3:
                    wait = exc.headers.get("Retry-After", "")
                    secs = float(wait) if wait.replace(".", "", 1).isdigit() else delay
                    log(f"429 on {path}; waiting {secs:.0f}s (Retry-After)")
                    time.sleep(min(secs, 120.0))
                    continue
                if exc.code >= 500 and attempt < 3:
                    log(f"{exc.code} on {path}; retry in {delay:.0f}s")
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise ApiError(exc.code, body) from exc
            except (URLError, http.client.IncompleteRead,
                    http.client.RemoteDisconnected, ConnectionError) as exc:
                if attempt < 3:
                    log(f"network error on {path}: {exc}; retry in {delay:.0f}s")
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
        raise ApiError(0, "retries exhausted")


# --------------------------------------------------------------------------
# Bot state (persisted so restarts keep the counter, entries and cooldowns)
# --------------------------------------------------------------------------

class State:
    def __init__(self, path: Path):
        self.path = path
        self.counter = 0
        self.orders_sent = 0
        self.entries: dict[str, dict] = {}   # OCC symbol -> {premium, underlying, is_call}
        self.last_entry_ts: dict[str, float] = {}  # underlying -> epoch seconds
        self.disabled: dict[str, str] = {}   # underlying -> reason (this run)
        self.day_key = ""
        self.day_start_equity = 0.0
        self.day_locked = False
        self.day_stopped = False
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        self.counter = int(raw.get("counter", 0))
        self.orders_sent = int(raw.get("orders_sent", 0))
        self.entries = dict(raw.get("entries") or {})
        self.last_entry_ts = {k: float(v) for k, v in (raw.get("last_entry_ts") or {}).items()}
        self.day_key = str(raw.get("day_key", ""))
        self.day_start_equity = float(raw.get("day_start_equity", 0.0))
        self.day_locked = bool(raw.get("day_locked", False))
        self.day_stopped = bool(raw.get("day_stopped", False))

    def save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({
            "counter": self.counter,
            "orders_sent": self.orders_sent,
            "entries": self.entries,
            "last_entry_ts": self.last_entry_ts,
            "day_key": self.day_key,
            "day_start_equity": self.day_start_equity,
            "day_locked": self.day_locked,
            "day_stopped": self.day_stopped,
        }, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def next_tag(self, commit8: str) -> str:
        self.counter += 1
        self.save()  # persist before sending: a crash never reuses a tag
        return f"mf1.{commit8}.{self.counter}"


# --------------------------------------------------------------------------
# Strategy
# --------------------------------------------------------------------------

class GarudaOptions:
    def __init__(self) -> None:
        self.dry = env("DRY_RUN") == "1"
        self.commit8 = env("RACE_COMMIT8").lower()
        if not COMMIT8_RE.match(self.commit8):
            if self.dry:
                self.commit8 = "00000000"
            else:
                raise SystemExit("RACE_COMMIT8 must be 8 hex chars of the submitted commit")
        self.api = None
        if not self.dry:
            key = env("CT_API_KEY")
            if not key:
                raise SystemExit("CT_API_KEY is required (or set DRY_RUN=1)")
            base = env("PREDICTED_API_URL") or env("CT_API_URL") or "https://api.predicted.gg"
            self.api = Api(base, key)
        state_path = Path(env("STATE_FILE") or ("garuda-options-state.dryrun.json" if self.dry
                                               else "garuda-options-state.json"))
        self.state = State(state_path)
        self.feed = Feed()
        self.sim_equity = float(env("SIM_EQUITY") or "100000")
        self.sim_positions: dict[str, float] = {}
        self.instrument_cache: dict[str, list[dict]] = {}

    # -- clock -------------------------------------------------------------
    def now_utc(self) -> datetime:
        if self.dry and env("GARUDA_OPTIONS_SIM_NOW"):
            return datetime.fromisoformat(env("GARUDA_OPTIONS_SIM_NOW").replace("Z", "+00:00"))
        return datetime.now(timezone.utc)

    @staticmethod
    def phase(now_et: datetime) -> str:
        """closed | entries | hold | flatten, race sessions only."""
        if (now_et.year, now_et.month, now_et.day) not in SESSIONS:
            return "closed"
        t = (now_et.hour, now_et.minute)
        if t < (9, 30) or t >= SESSION_CLOSE_ET:
            return "closed"
        if t >= FLATTEN_ET:
            return "flatten"
        if ENTRY_START_ET <= t < ENTRY_END_ET:
            return "entries"
        return "hold"

    # -- account -----------------------------------------------------------
    def account(self) -> tuple[float, dict[str, float], dict[str, float]]:
        """(equity, {OCC symbol: contracts}, {OCC symbol: mark premium}).

        API truth live, simulated in dry-run. Only long option positions
        are returned; anything else is ignored (never traded by this bot).
        """
        if self.dry:
            return self.sim_equity, dict(self.sim_positions), {}
        acct = self.api.call("GET", "/v1/account")
        equity = float(acct.get("equity") or 0.0)
        if equity <= 0:
            for dom in acct.get("domains") or []:
                if dom.get("domain") == "equities_options":
                    equity = float(dom.get("domain_equity") or 0.0)
                    break
        pos = self.api.call("GET", "/v1/positions")
        held: dict[str, float] = {}
        marks: dict[str, float] = {}
        for item in pos.get("items", []):
            if item.get("asset_class") != ASSET_CLASS:
                continue
            qty = float(item.get("qty") or 0.0)
            if qty > 0:
                sym = str(item["symbol"])
                held[sym] = qty
                for field in ("mark_price", "current_price", "last_price"):
                    if item.get(field) is not None:
                        marks[sym] = float(item[field])
                        break
        return equity, held, marks

    # -- contract selection --------------------------------------------------
    def instruments_for(self, underlying: str, expiry: date, is_call: bool,
                        spot: float) -> list[dict]:
        """Listed contracts near the money for one expiry, via cursor jump.

        Symbols sort lexicographically and next_cursor is unpadded base64
        of the last symbol (padded base64 is refused), so jumping to a
        strike just below spot pages straight to the tradable strikes
        instead of walking years of expired contracts. One page of 100
        covers the 2% moneyness band; larger pages get cut mid-chunk.
        """
        cache_key = f"{underlying}:{expiry.isoformat()}:{is_call}:{int(spot)}"
        if cache_key in self.instrument_cache:
            return self.instrument_cache[cache_key]
        jump = occ_symbol(underlying, expiry, is_call, max(spot * 0.97, 1.0))
        cursor = base64.b64encode(jump.encode()).decode().rstrip("=")
        path = (f"/v1/instruments?underlying={underlying}&asset_class=option"
                f"&limit=100&cursor={quote(cursor, safe='')}")
        doc = self.api.call("GET", path)
        want = "call" if is_call else "put"
        chosen = [it for it in (doc.get("items") or [])
                  if str(it.get("expiration", ""))[:10] == expiry.isoformat()
                  and str(it.get("venue", "")) == "ALPACA_OPRA"
                  and str(it.get("option_type", "")).lower() == want
                  and not it.get("close_only")]
        self.instrument_cache[cache_key] = chosen
        return chosen

    def pick_contract(self, underlying: str, spot: float, direction: int,
                      today: date) -> tuple[str, float, float] | None:
        """(OCC symbol, est premium/share, delta) or None if nothing liquid.

        Calls sit at/above spot, puts at/below, strike within 2% and delta
        closest to 0.40. Live: strikes come from the instrument list.
        Dry-run: the OCC symbol is constructed on the usual strike grid.
        """
        is_call = direction > 0
        expiry = target_expiry(today)
        days = (expiry - today).days
        iv = UNIVERSE[underlying]["iv"]
        strikes: list[float] = []
        if self.dry:
            step = 1.0 if spot < 200 else 5.0
            base = math.floor(spot / step) * step
            strikes = [base + step * i for i in range(-6, 7)]
        else:
            for it in self.instruments_for(underlying, expiry, is_call, spot):
                try:
                    strikes.append(float(it["strike"]))
                except (KeyError, TypeError, ValueError):
                    continue
        best: tuple[float, str, float, float] | None = None
        for strike in strikes:
            if strike <= 0:
                continue
            moneyness = (strike - spot) / spot
            if is_call and not (0.0 <= moneyness <= MAX_MONEYNESS):
                continue
            if not is_call and not (-MAX_MONEYNESS <= moneyness <= 0.0):
                continue
            premium, delta = bs_price_delta(spot, strike, days, iv, is_call)
            if premium < MIN_EST_PREMIUM:
                continue
            score = abs(abs(delta) - TARGET_DELTA)
            if best is None or score < best[0]:
                best = (score, occ_symbol(underlying, expiry, is_call, strike),
                        premium, delta)
        if best is None:
            log(f"{underlying} no liquid {'call' if is_call else 'put'} "
                f"expiry {expiry} spot {spot:.2f}; standing aside")
            return None
        return best[1], best[2], best[3]

    def quoted_spread_ok(self, symbol: str) -> bool:
        """True unless the venue serves a bid/ask wider than 5% of mid."""
        if self.dry:
            return True
        try:
            doc = self.api.call("GET", f"/v1/markets?symbols={quote(symbol, safe='')}")
        except Exception:
            return True  # no quote service: the liquidity proxy already ran
        for item in doc.get("items") or []:
            if str(item.get("symbol", "")) != symbol:
                continue
            bid, ask = item.get("bid"), item.get("ask")
            if bid is None or ask is None:
                return True
            bid, ask = float(bid), float(ask)
            mid = (bid + ask) / 2.0
            if mid > 0 and (ask - bid) / mid > 0.05 and (ask - bid) > 0.10:
                log(f"{symbol} quoted spread {ask - bid:.2f} over 5% of mid "
                    f"{mid:.2f}; entry skipped")
                return False
        return True


    # -- orders ------------------------------------------------------------
    def order(self, symbol: str, side: str, contracts: int, est_premium: float,
              why: str) -> bool:
        """Market order, whole contracts, long only. True when accepted."""
        if contracts < 1:
            return False
        tag = self.state.next_tag(self.commit8)
        body = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "qty": str(int(contracts)),
            "time_in_force": TIME_IN_FORCE,
        }
        notional = contracts * est_premium * 100.0
        if self.dry:
            log(f"DRY-RUN {side} {contracts} {symbol} ~${notional:,.0f} premium "
                f"tag={tag} ({why})")
            held = self.sim_positions.get(symbol, 0.0)
            held += contracts if side == "buy" else -contracts
            if held <= 0:
                self.sim_positions.pop(symbol, None)
            else:
                self.sim_positions[symbol] = held
            self.state.orders_sent += 1
            self.state.save()
            return True
        try:
            accepted = self.api.call("POST", "/v1/orders", body)
        except ApiError as exc:
            log(f"order rejected {side} {contracts} {symbol} tag={tag}: {exc}")
            parsed = parse_occ(symbol)
            if exc.status in (400, 404, 422) and "session" not in exc.body.lower() and parsed:
                self.state.disabled[parsed[0]] = exc.body[:120]
                log(f"{parsed[0]} disabled for this run: {exc.body[:120]}")
            return False
        order = accepted.get("order") or {}
        self.state.orders_sent += 1
        self.state.save()
        log(f"{side} {contracts} {symbol} ~${notional:,.0f} premium tag={tag} "
            f"status={order.get('status')} ({why})")
        return True

    def sell_all(self, symbol: str, qty: float, est_premium: float, why: str) -> None:
        contracts = int(math.floor(qty))
        if contracts >= 1 and self.order(symbol, "sell", contracts, est_premium, why):
            self.state.entries.pop(symbol, None)
            self.state.save()

    def est_premium_now(self, symbol: str, spots: dict[str, float],
                        marks: dict[str, float], today: date) -> float | None:
        """Current premium/share: venue mark if served, else BS estimate."""
        if symbol in marks and marks[symbol] > 0:
            return marks[symbol]
        parsed = parse_occ(symbol)
        if not parsed:
            return None
        und, expiry, is_call, strike = parsed
        spot = spots.get(und)
        if not spot or und not in UNIVERSE:
            return None
        premium, _ = bs_price_delta(spot, strike, max((expiry - today).days, 0),
                                    UNIVERSE[und]["iv"], is_call)
        return premium

    # -- one tick ----------------------------------------------------------
    def tick(self) -> None:
        now = self.now_utc()
        now_et = now.astimezone(ET)
        today = now_et.date()
        phase = self.phase(now_et)
        if now >= HARD_STOP_UTC:
            log("race window over; no further orders")
            return
        if phase == "closed":
            log(f"market closed ({now_et:%a %Y-%m-%d %H:%M} ET); waiting for a race session")
            return

        equity, held, marks = self.account()
        if equity <= 0:
            log("equity unavailable; skipping tick")
            return

        # NYSE-session split bookkeeping (one split per session date).
        day_key = today.isoformat()
        if self.state.day_key != day_key:
            self.state.day_key = day_key
            self.state.day_start_equity = equity
            self.state.day_locked = False
            self.state.day_stopped = False
            self.state.save()
            log(f"new session split {day_key}; start equity ${equity:,.2f}")
        day_pnl = equity / self.state.day_start_equity - 1.0 if self.state.day_start_equity else 0.0
        if day_pnl <= DAY_STOP_PCT and not self.state.day_stopped:
            self.state.day_stopped = True
            self.state.save()
            log(f"day loss {day_pnl:+.2%} hit stop; flattening for this split")
        if day_pnl >= DAY_LOCK_PCT and not self.state.day_locked:
            self.state.day_locked = True
            self.state.save()
            log(f"day gain {day_pnl:+.2%} hit lock-in; flattening for this split")

        spots: dict[str, float] = {}
        signals: dict[str, tuple[int, float]] = {}
        for und in UNIVERSE:
            got = self.feed.bars(und)
            if got:
                spots[und] = got[0]
                signals[und] = trend_signal(got[0], got[1])
            else:
                log(f"no feed price for {und}; skipping it this tick")

        flattening = phase == "flatten" or self.state.day_stopped or self.state.day_locked

        # Exits first: flatten, trend flip, premium stop / take-profit.
        for symbol, qty in list(held.items()):
            parsed = parse_occ(symbol)
            est = self.est_premium_now(symbol, spots, marks, today) or 0.0
            if flattening:
                self.sell_all(symbol, qty, est,
                              "session flatten" if phase == "flatten" else "day lock/stop")
                held.pop(symbol, None)
                continue
            if not parsed:
                continue
            und, _expiry, is_call, _strike = parsed
            direction, _factor = signals.get(und, (0, 0.0))
            if direction != 0 and (direction > 0) != is_call:
                log(f"{symbol} trend flipped against the position; exiting")
                self.sell_all(symbol, qty, est, "trend flip")
                held.pop(symbol, None)
                continue
            entry = self.state.entries.get(symbol) or {}
            entry_premium = float(entry.get("premium") or 0.0)
            if entry_premium > 0 and est > 0:
                if est <= entry_premium * PREMIUM_STOP:
                    log(f"{symbol} premium stop: est {est:.2f} vs entry {entry_premium:.2f}")
                    self.sell_all(symbol, qty, est, "premium stop")
                    held.pop(symbol, None)
                elif est >= entry_premium * PREMIUM_TAKE:
                    log(f"{symbol} take-profit: est {est:.2f} vs entry {entry_premium:.2f}")
                    self.sell_all(symbol, qty, est, "take-profit")
                    held.pop(symbol, None)

        if self.dry:
            held = dict(self.sim_positions)

        # Current premium exposure across everything still held.
        def exposure_usd() -> float:
            total = 0.0
            for sym, qty in held.items():
                est = self.est_premium_now(sym, spots, marks, today)
                if est:
                    total += qty * est * 100.0
            return total

        # Entries: moderate clips inside the premium budget.
        if phase == "entries" and not flattening:
            budget = equity * MAX_PREMIUM_FRAC
            for und, cfg in UNIVERSE.items():
                if und not in spots or und in self.state.disabled:
                    continue
                direction, factor = signals.get(und, (0, 0.0))
                if direction == 0:
                    continue
                # One direction per underlying at a time.
                if any((parse_occ(s) or ("",))[0] == und for s in held):
                    continue
                last = self.state.last_entry_ts.get(und, 0.0)
                if time.time() - last < COOLDOWN_SEC and not self.dry:
                    continue
                target = budget * cfg["weight"] * factor
                room = budget - exposure_usd()
                order_cap = min(equity * MAX_ORDER_FRAC, target, room)
                if order_cap < MIN_ORDER_PREMIUM:
                    continue
                picked = self.pick_contract(und, spots[und], direction, today)
                if not picked:
                    continue
                symbol, premium, delta = picked
                if abs(target - 0.0) < REBALANCE_BAND_USD:
                    continue
                contracts = int(math.floor(order_cap / (premium * 100.0)))
                if contracts < 1:
                    continue
                if contracts * premium * 100.0 < MIN_ORDER_PREMIUM:
                    continue
                if not self.quoted_spread_ok(symbol):
                    continue
                why = (f"{'call' if direction > 0 else 'put'} trend factor={factor} "
                       f"delta~{delta:.2f} est premium {premium:.2f} "
                       f"target=${target:,.0f}")
                if self.order(symbol, "buy", contracts, premium, why):
                    held[symbol] = held.get(symbol, 0.0) + contracts
                    self.state.entries[symbol] = {
                        "premium": premium, "underlying": und,
                        "is_call": direction > 0,
                    }
                    self.state.last_entry_ts[und] = time.time()
                    self.state.save()

        held_now = dict(self.sim_positions) if self.dry else held
        exp = exposure_usd()
        log(f"tick done phase={phase} equity=${equity:,.2f} day_pnl={day_pnl:+.2%} "
            f"premium_exposure~${exp:,.0f} ({exp / equity:.1%} of equity, cap 15%) "
            f"orders_sent={self.state.orders_sent} held={held_now or '{}'}")


def main() -> int:
    bot = GarudaOptions()
    poll = max(60, int(env("POLL_INTERVAL_SEC") or "300"))
    log(f"Garuda Options starting dry_run={bot.dry} commit8={bot.commit8} "
        f"underlyings={','.join(UNIVERSE)} poll={poll}s")
    while True:
        try:
            bot.tick()
        except Exception as exc:
            log(f"tick error: {exc}")
        if env("ONCE") == "1":
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
