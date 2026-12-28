#!/usr/bin/env python3
"""predicted-forex-week-01 live bot: a two-pair conviction desk.

Strategy (second draft, exactly as briefed):
  * Scan the five registered fx pairs on predicted.gg
    (EUR-USD.KRAKEN, GBP-USD.KRAKEN, AUD-USD.KRAKEN, USD-CAD.KRAKEN,
    USD-CHF.KRAKEN; shorting is supported).
  * Keep only pairs whose 4h and 24h momentum point the same way, rank
    those trending pairs by lowest realised volatility, and hold at most
    2 pairs, long or short following the momentum direction.
  * Notional per pair is 60% of equity, total gross capped at 120%.
    First tranche 40% of equity; add the remaining 20% only after price
    has moved at least 0.25% in our favour. Never average down.
  * Stop 0.6% from entry, take half off at +0.8%, then trail the rest
    0.35% behind the favourable peak.
  * Daily gate: losing 2.5% of equity within one split day (split at
    17:00 New York) bans new entries until the next split.
  * Peak-equity drawdown of 6% flattens everything, pauses 24 hours,
    and halves position size afterwards.
  * No orders at all when the price feed is stale by more than 180s.
  * Flatten before the 31 Dec 2026 17:00 New York close, hold nothing
    over the New Year / weekend gap, resume only after 3 Jan 17:00 New
    York, and finish the final flatten 6 hours before the deadline of
    5 Jan 2027 05:00 WIB. Target 14-26 fills for the week.

Like boats on the Kapuas in rainy season: only stack onto the two
currents already proven to flow the same way, and beach everything
while the river is closed for New Year.

Technical notes:
  * Standard library only.
  * Orders go through the predicted-forex helper
    (~/workspace/custom-connectors/custom.predicted-forex/bin/forex_helper.py)
    subcommands order/account/positions/fills, asset-class fx, market
    type, USD notional, client-order-id tags mf1.<commit8>.<n> with the
    commit from env RACE_COMMIT8 and a persistent counter in
    bot_state.json next to this file.
  * Every target order is split into chunks of at most 20% of equity
    (the API caps a single order at 25%), tags sequential. A failed
    chunk is recorded and never retried in a loop; a 429 is a hard stop
    for the whole cycle.
  * Prices come from the Yahoo chart API (hourly, 5d range) with a
    browser User-Agent, 3 retries with backoff except on 429.
    Freshness is checked against regularMarketTime.
  * Positions are read from the helper; bot_state.json stores entry
    price, favourable peak, tranche stage, split day, peak equity and
    the post-drawdown pause.
  * One cycle every 5 minutes, log lines timestamped in WIB.
  * BOT_MODE=dry (default) only logs decisions; BOT_MODE=live places
    real orders. BOT_ONCE=1 runs a single cycle.
"""

import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.environ.get("BOT_STATE_PATH") or os.path.join(BASE_DIR, "bot_state.json")
HELPER_PATH = os.environ.get(
    "FOREX_HELPER",
    os.path.expanduser(
        "~/workspace/custom-connectors/custom.predicted-forex/bin/forex_helper.py"
    ),
)
MODE = os.environ.get("BOT_MODE", "dry").strip().lower()
LIVE = MODE == "live"
COMMIT8 = (os.environ.get("RACE_COMMIT8") or "local000")[:8]

WIB = ZoneInfo("Asia/Jakarta")
NEW_YORK = ZoneInfo("America/New_York")

# Registered symbol -> Yahoo chart symbol.
PAIRS = {
    "EUR-USD.KRAKEN": "EURUSD=X",
    "GBP-USD.KRAKEN": "GBPUSD=X",
    "AUD-USD.KRAKEN": "AUDUSD=X",
    "USD-CAD.KRAKEN": "USDCAD=X",
    "USD-CHF.KRAKEN": "USDCHF=X",
}
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=1h"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

MAX_PAIRS = 2
PAIR_NOTIONAL_PCT = 0.60
TOTAL_CAP_PCT = 1.20
FIRST_TRANCHE_PCT = 0.40
ADD_TRANCHE_PCT = 0.20
ADD_TRIGGER_PCT = 0.0025
STOP_PCT = 0.006
HALF_TAKE_PCT = 0.008
TRAIL_PCT = 0.0035
CHUNK_PCT = 0.20
DAILY_LOSS_GATE_PCT = 0.025
PEAK_DRAWDOWN_PCT = 0.06
STALE_FEED_SECONDS = 180
TARGET_FILLS_MAX = 26
CYCLE_SECONDS = 300

# Calendar windows (New York wall clock).
NEW_YEAR_FLATTEN_FROM = datetime(2026, 12, 31, 16, 0, tzinfo=NEW_YORK)
RESUME_AFTER = datetime(2027, 1, 3, 17, 0, tzinfo=NEW_YORK)
# Deadline 5 Jan 2027 05:00 WIB; final flatten finished 6h before it.
DEADLINE = datetime(2027, 1, 5, 5, 0, tzinfo=WIB)
FINAL_FLATTEN_FROM = DEADLINE - timedelta(hours=6)


def log(message):
    stamp = datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")
    print(f"[{stamp}] {message}", flush=True)


class RateLimitStop(Exception):
    """A 429 anywhere stops the whole cycle immediately."""


class HelperError(Exception):
    pass


# ---------------------------------------------------------------- state

def default_state():
    return {
        "counter": 0,
        "positions": {},          # symbol -> meta dict
        "split_day": None,
        "day_start_equity": None,
        "peak_equity": None,
        "cooldown_until": None,   # ISO timestamp, post-drawdown pause
        "size_factor": 1.0,       # 0.5 after a 6% peak drawdown flatten
        "failed_chunks": [],
    }


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return default_state()
    merged = default_state()
    merged.update(state if isinstance(state, dict) else {})
    return merged


def save_state(state):
    if not LIVE and not os.environ.get("BOT_STATE_PATH"):
        return  # a plain dry run must not mutate the live state file
    tmp_path = STATE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp_path, STATE_PATH)


# ---------------------------------------------------------------- helper

def run_helper(*args):
    """Run one helper subcommand and return parsed JSON (or raw text)."""
    cmd = [sys.executable, HELPER_PATH, *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HelperError(f"helper {' '.join(args)} failed to run: {exc}") from exc
    output = (proc.stdout or "") + (proc.stderr or "")
    if "429" in output:
        raise RateLimitStop(f"helper {' '.join(args)} returned 429: {output.strip()[:200]}")
    if proc.returncode != 0:
        raise HelperError(
            f"helper {' '.join(args)} exit {proc.returncode}: {output.strip()[:300]}"
        )
    text = (proc.stdout or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text}


def _first_number(mapping, keys):
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                continue
    return None


def fetch_equity():
    account = run_helper("account")
    if isinstance(account, dict):
        for container in (account, account.get("account") or {}, account.get("data") or {}):
            if isinstance(container, dict):
                equity = _first_number(
                    container,
                    ("equity", "portfolio_value", "portfolioValue", "balance",
                     "cash", "buying_power", "net_liquidation_value"),
                )
                if equity is not None and equity > 0:
                    return equity
    raise HelperError(f"could not read equity from account reply: {str(account)[:200]}")


def fetch_positions():
    """Return {symbol: {qty, side_sign, avg_price, market_value}} for fx pairs."""
    reply = run_helper("positions")
    rows = []
    if isinstance(reply, list):
        rows = reply
    elif isinstance(reply, dict):
        for key in ("positions", "data", "items", "results"):
            if isinstance(reply.get(key), list):
                rows = reply[key]
                break
    positions = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol") or row.get("asset") or row.get("ticker") or ""
        if symbol not in PAIRS:
            continue
        qty = _first_number(row, ("qty", "quantity", "shares", "amount", "units")) or 0.0
        side = str(row.get("side") or row.get("direction") or "").lower()
        sign = -1 if (qty < 0 or side in ("short", "sell")) else 1
        market_value = _first_number(
            row, ("market_value", "marketValue", "notional", "value", "exposure")
        )
        avg_price = _first_number(
            row, ("avg_entry_price", "avgEntryPrice", "average_price",
                  "entry_price", "avg_price", "cost_basis_price")
        )
        if abs(qty) == 0 and not market_value:
            continue
        positions[symbol] = {
            "qty": abs(qty),
            "sign": sign,
            "avg_price": avg_price,
            "market_value": abs(market_value) if market_value else None,
        }
    return positions


def fetch_fills_count():
    try:
        reply = run_helper("fills")
    except HelperError:
        return None
    if isinstance(reply, list):
        return len(reply)
    if isinstance(reply, dict):
        for key in ("fills", "data", "items", "results"):
            if isinstance(reply.get(key), list):
                return len(reply[key])
        count = _first_number(reply, ("count", "total"))
        if count is not None:
            return int(count)
    return None


# ---------------------------------------------------------------- feed

def fetch_yahoo(yahoo_symbol):
    """Hourly closes plus regularMarketPrice/Time; 3 retries, 429 stops."""
    url = YAHOO_URL.format(symbol=yahoo_symbol)
    last_error = None
    for attempt in range(3):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise RateLimitStop(f"Yahoo 429 for {yahoo_symbol}") from exc
            last_error = exc
        except (urllib.error.URLError, ValueError, TimeoutError) as exc:
            last_error = exc
        if attempt < 2:
            time.sleep(2 ** attempt)
    else:
        raise HelperError(f"Yahoo fetch failed for {yahoo_symbol}: {last_error}")

    result = payload["chart"]["result"][0]
    meta = result.get("meta") or {}
    timestamps = result.get("timestamp") or []
    closes = (
        ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    )
    series = [
        (int(ts), float(close))
        for ts, close in zip(timestamps, closes)
        if close is not None
    ]
    price = meta.get("regularMarketPrice")
    if price is None and series:
        price = series[-1][1]
    market_time = meta.get("regularMarketTime")
    if market_time is None and series:
        market_time = series[-1][0]
    return {
        "price": float(price),
        "market_time": int(market_time),
        "series": series,
    }


def momentum(series, price, now_ts, hours):
    """Fractional move versus the close at or before now - hours."""
    target = now_ts - hours * 3600
    past = None
    for ts, close in series:
        if ts <= target:
            past = close
        else:
            break
    if not past:
        return None
    return price / past - 1.0


def realised_vol(series, now_ts):
    """Stdev of hourly log returns over the last 24 hours."""
    window = [close for ts, close in series if ts >= now_ts - 24 * 3600]
    if len(window) < 3:
        window = [close for _, close in series][-25:]
    returns = [
        math.log(window[i] / window[i - 1])
        for i in range(1, len(window))
        if window[i] > 0 and window[i - 1] > 0
    ]
    if len(returns) < 2:
        return float("inf")
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(variance)


def scan_pairs(now_ts):
    """Feed snapshot per pair with momentum, vol and freshness."""
    snapshot = {}
    for symbol, yahoo_symbol in PAIRS.items():
        try:
            feed = fetch_yahoo(yahoo_symbol)
        except HelperError as exc:
            log(f"feed {symbol}: {exc}")
            continue
        age = now_ts - feed["market_time"]
        snapshot[symbol] = {
            "price": feed["price"],
            "age_seconds": age,
            "fresh": age <= STALE_FEED_SECONDS,
            "mom4": momentum(feed["series"], feed["price"], now_ts, 4),
            "mom24": momentum(feed["series"], feed["price"], now_ts, 24),
            "vol": realised_vol(feed["series"], now_ts),
        }
    return snapshot


# ---------------------------------------------------------------- orders

def next_tag(state):
    state["counter"] = int(state.get("counter") or 0) + 1
    return f"mf1.{COMMIT8}.{state['counter']}"


def place_chunk(state, symbol, side, notional):
    """One chunk order (or a dry log line). Returns True on success."""
    tag = next_tag(state)
    if not LIVE:
        log(f"DRY order {side} {symbol} notional ${notional:,.2f} tag {tag}")
        return True
    save_state(state)  # persist the counter before spending the tag
    try:
        reply = run_helper(
            "order",
            "--asset-class", "fx",
            "--symbol", symbol,
            "--side", side,
            "--type", "market",
            "--notional", f"{notional:.2f}",
            "--client-order-id", tag,
        )
    except RateLimitStop:
        raise
    except HelperError as exc:
        log(f"chunk FAILED {side} {symbol} ${notional:,.2f} tag {tag}: {exc}")
        state.setdefault("failed_chunks", []).append(
            {"tag": tag, "symbol": symbol, "side": side,
             "notional": round(notional, 2), "error": str(exc)[:200],
             "at": datetime.now(timezone.utc).isoformat()}
        )
        save_state(state)
        return False
    log(f"order ok {side} {symbol} ${notional:,.2f} tag {tag}: {str(reply)[:160]}")
    return True


def place_target(state, symbol, side, target_notional, equity):
    """Split a target notional into chunks of at most 20% of equity."""
    if target_notional <= 0:
        return 0.0
    chunk_cap = CHUNK_PCT * equity
    remaining = target_notional
    filled = 0.0
    while remaining > 0.01:
        chunk = min(chunk_cap, remaining)
        if place_chunk(state, symbol, side, chunk):
            filled += chunk
        # A failed chunk is recorded and skipped, never retried in a loop.
        remaining -= chunk
    return filled


def position_notional(position, price):
    if position.get("market_value"):
        return position["market_value"]
    if position.get("qty") and price:
        return position["qty"] * price
    if position.get("qty") and position.get("avg_price"):
        return position["qty"] * position["avg_price"]
    return 0.0


def close_position(state, symbol, position, price, equity, fraction=1.0, reason=""):
    notional = position_notional(position, price) * fraction
    if notional <= 0:
        log(f"close {symbol}: cannot size position, skipping ({reason})")
        return 0.0
    side = "sell" if position["sign"] > 0 else "buy"
    log(f"close {fraction:.0%} {symbol} ({reason}) target ${notional:,.2f}")
    return place_target(state, symbol, side, notional, equity)


def flatten_all(state, positions, snapshot, equity, reason):
    if not positions:
        log(f"flatten ({reason}): already flat")
        return
    for symbol, position in sorted(positions.items()):
        price = (snapshot.get(symbol) or {}).get("price")
        close_position(state, symbol, position, price, equity, 1.0, reason)
        state["positions"].pop(symbol, None)
    save_state(state)


# ---------------------------------------------------------------- cycle

def split_day_key(now_ny):
    """Trading day that starts at the 17:00 New York split."""
    return (now_ny - timedelta(hours=17)).date().isoformat()


def run_cycle(state):
    now_utc = datetime.now(timezone.utc)
    now_ny = now_utc.astimezone(NEW_YORK)
    now_ts = int(now_utc.timestamp())
    log(f"cycle start mode={MODE} ny={now_ny.strftime('%Y-%m-%d %H:%M %Z')}")

    snapshot = scan_pairs(now_ts)
    for symbol in PAIRS:
        info = snapshot.get(symbol)
        if info:
            log(
                f"{symbol} price {info['price']:.5f} mom4 "
                f"{(info['mom4'] or 0) * 100:+.3f}% mom24 "
                f"{(info['mom24'] or 0) * 100:+.3f}% vol {info['vol'] * 100:.3f}% "
                f"feed age {info['age_seconds']}s"
            )

    try:
        equity = fetch_equity()
    except HelperError as exc:
        if LIVE:
            log(f"account read failed, aborting cycle: {exc}")
            return
        equity = 100000.0
        log(f"DRY account unavailable ({exc}); sizing on placeholder $100,000")
    log(f"equity ${equity:,.2f}")

    try:
        positions = fetch_positions()
    except HelperError as exc:
        if LIVE:
            log(f"positions read failed, aborting cycle: {exc}")
            return
        positions = {}
        log(f"DRY positions unavailable ({exc}); assuming flat")

    fills = fetch_fills_count()
    if fills is not None:
        log(f"fills so far {fills} (target 14-{TARGET_FILLS_MAX})")

    # Split-day bookkeeping for the 2.5% daily loss gate.
    today_key = split_day_key(now_ny)
    if state.get("split_day") != today_key:
        state["split_day"] = today_key
        state["day_start_equity"] = equity
        log(f"new split day {today_key}, day-start equity ${equity:,.2f}")
    day_start = state.get("day_start_equity") or equity
    daily_loss = 1.0 - equity / day_start if day_start else 0.0
    daily_gate_hit = daily_loss >= DAILY_LOSS_GATE_PCT
    if daily_gate_hit:
        log(f"daily gate: down {daily_loss * 100:.2f}% this split day, "
            "no new entries until the next 17:00 New York split")

    # Peak-equity drawdown gate.
    peak = state.get("peak_equity")
    if peak is None or equity > peak:
        state["peak_equity"] = equity
        peak = equity
    drawdown = 1.0 - equity / peak if peak else 0.0

    # Calendar flatten outranks the stale-feed rule: closing size comes
    # from the helper's position values, not from the Yahoo price, and
    # holding over the New Year gap is the bigger risk.
    in_new_year_gap = NEW_YEAR_FLATTEN_FROM <= now_ny < RESUME_AFTER
    in_final_flatten = now_utc >= FINAL_FLATTEN_FROM
    if in_new_year_gap or in_final_flatten:
        reason = ("New Year gap: flat before 31 Dec 17:00 NY, resume after "
                  "3 Jan 17:00 NY" if in_new_year_gap else
                  "final flatten, done 6h before 5 Jan 05:00 WIB deadline")
        flatten_all(state, positions, snapshot, equity, reason)
        save_state(state)
        return

    fresh = {s: i for s, i in snapshot.items() if i["fresh"]}
    if not fresh:
        log("feed stale on every pair (>180s); no orders this cycle")
        save_state(state)
        return

    if drawdown >= PEAK_DRAWDOWN_PCT:
        log(f"peak drawdown {drawdown * 100:.2f}% >= 6%: flatten, pause 24h, "
            "half size afterwards")
        flatten_all(state, positions, snapshot, equity, "6% peak drawdown")
        state["cooldown_until"] = (now_utc + timedelta(hours=24)).isoformat()
        state["size_factor"] = 0.5
        state["peak_equity"] = equity  # restart the peak after the flatten
        save_state(state)
        return

    cooldown_until = state.get("cooldown_until")
    in_cooldown = bool(
        cooldown_until
        and now_utc < datetime.fromisoformat(cooldown_until)
    )
    if in_cooldown:
        log(f"post-drawdown pause until {cooldown_until}; exits only")

    size_factor = float(state.get("size_factor") or 1.0)

    # Adopt any held position the state file does not know about, at
    # stage 2 so we never add to a position we did not open ourselves.
    for symbol, position in positions.items():
        if symbol not in state["positions"]:
            entry = position.get("avg_price") or (snapshot.get(symbol) or {}).get("price")
            state["positions"][symbol] = {
                "sign": position["sign"],
                "entry_price": entry,
                "peak_price": entry,
                "tranche": 2,
                "half_taken": False,
                "adopted": True,
            }
            log(f"adopted existing {symbol} sign {position['sign']} entry {entry}")
    for symbol in list(state["positions"]):
        if symbol not in positions:
            state["positions"].pop(symbol, None)

    # Manage open positions: stop, half-take, trailing, add-on.
    for symbol in sorted(list(positions)):
        info = snapshot.get(symbol)
        if not info or not info["fresh"]:
            log(f"{symbol}: feed stale, holding without orders")
            continue
        meta = state["positions"][symbol]
        sign = meta["sign"]
        entry = meta["entry_price"] or info["price"]
        price = info["price"]
        favourable = sign * (price / entry - 1.0)
        peak_price = meta.get("peak_price") or entry
        if sign * (price - peak_price) > 0:
            peak_price = price
            meta["peak_price"] = price
        peak_favourable = sign * (peak_price / entry - 1.0)
        retrace = sign * (peak_price - price) / entry
        log(f"hold {symbol} {'long' if sign > 0 else 'short'} entry {entry:.5f} "
            f"price {price:.5f} favourable {favourable * 100:+.3f}% "
            f"peak {peak_favourable * 100:+.3f}% tranche {meta['tranche']}")

        if favourable <= -STOP_PCT:
            close_position(state, symbol, positions[symbol], price, equity,
                           1.0, "0.6% stop")
            state["positions"].pop(symbol, None)
            positions.pop(symbol, None)
            continue
        if favourable >= HALF_TAKE_PCT and not meta.get("half_taken"):
            close_position(state, symbol, positions[symbol], price, equity,
                           0.5, "half off at +0.8%")
            meta["half_taken"] = True
            continue
        if peak_favourable >= TRAIL_PCT and retrace >= TRAIL_PCT:
            close_position(state, symbol, positions[symbol], price, equity,
                           1.0, "0.35% trailing stop")
            state["positions"].pop(symbol, None)
            positions.pop(symbol, None)
            continue
        if meta["tranche"] == 1 and favourable >= ADD_TRIGGER_PCT:
            # Add only into strength; never average down.
            target = ADD_TRANCHE_PCT * equity * size_factor
            gross = sum(
                position_notional(p, (snapshot.get(s) or {}).get("price"))
                for s, p in positions.items()
            )
            target = min(target, max(0.0, TOTAL_CAP_PCT * equity - gross))
            if target > 0:
                side = "buy" if sign > 0 else "sell"
                log(f"add tranche {symbol} +0.25% confirmed, target ${target:,.2f}")
                place_target(state, symbol, side, target, equity)
                meta["tranche"] = 2
    save_state(state)

    # New entries.
    if daily_gate_hit or in_cooldown:
        log("new entries blocked by gate; cycle done")
        return
    if fills is not None and fills >= TARGET_FILLS_MAX:
        log(f"fills {fills} reached target ceiling {TARGET_FILLS_MAX}; no new entries")
        return
    slots = MAX_PAIRS - len(positions)
    if slots <= 0:
        log(f"already holding {len(positions)} pairs (max {MAX_PAIRS}); cycle done")
        return

    candidates = []
    for symbol, info in fresh.items():
        if symbol in positions:
            continue
        mom4, mom24 = info["mom4"], info["mom24"]
        if mom4 is None or mom24 is None or mom4 == 0 or mom24 == 0:
            continue
        if (mom4 > 0) != (mom24 > 0):
            continue  # 4h and 24h momentum must agree
        candidates.append((info["vol"], symbol, 1 if mom24 > 0 else -1, info))
    candidates.sort(key=lambda item: item[0])  # lowest realised vol first
    if not candidates:
        log("no pair with 4h/24h momentum in agreement; staying flat")
        return
    log("trending candidates by vol: " + ", ".join(
        f"{symbol} {'long' if sign > 0 else 'short'} vol {vol * 100:.3f}%"
        for vol, symbol, sign, _ in candidates
    ))

    gross = sum(
        position_notional(p, (snapshot.get(s) or {}).get("price"))
        for s, p in positions.items()
    )
    for vol, symbol, sign, info in candidates[:slots]:
        target = FIRST_TRANCHE_PCT * equity * size_factor
        target = min(target, max(0.0, TOTAL_CAP_PCT * equity - gross))
        if target <= 0:
            log(f"{symbol}: total cap 120% reached, skipping entry")
            continue
        side = "buy" if sign > 0 else "sell"
        log(f"enter {symbol} {'long' if sign > 0 else 'short'} first tranche "
            f"${target:,.2f} ({target / equity * 100:.0f}% equity), "
            f"second tranche +20% only after +0.25% favourable")
        filled = place_target(state, symbol, side, target, equity)
        if filled > 0:
            gross += filled
            state["positions"][symbol] = {
                "sign": sign,
                "entry_price": info["price"],
                "peak_price": info["price"],
                "tranche": 1,
                "half_taken": False,
                "opened_at": now_utc.isoformat(),
                "split_day": today_key,
            }
            save_state(state)
    log("cycle done")


def main():
    if MODE not in ("dry", "live"):
        log(f"unknown BOT_MODE={MODE!r}; use dry or live")
        return 2
    if LIVE and not os.environ.get("RACE_COMMIT8"):
        log("WARNING: RACE_COMMIT8 not set; tags will use local000")
    state = load_state()
    once = os.environ.get("BOT_ONCE") == "1"
    log(f"bot start mode={MODE} once={once} commit8={COMMIT8} "
        f"counter={state.get('counter')} helper={HELPER_PATH}")
    while True:
        try:
            run_cycle(state)
        except RateLimitStop as exc:
            log(f"429 hard stop for this cycle: {exc}")
        except Exception as exc:  # keep the desk alive across bad cycles
            log(f"cycle error: {type(exc).__name__}: {exc}")
        if once:
            return 0
        time.sleep(CYCLE_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
