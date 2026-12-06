"""
JARVIS intraday viewer: a small read-only web app over the Parquet lake.

  python -m webapp                      # http://127.0.0.1:8000, lake from $WEBAPP_LAKE / $JARVIS_LAKE / ./lake
  python -m webapp --lake lake_demo     # synthetic demo data (see webapp/demo.py)

API (JSON):
  GET /api/meta                                    days available, demo flag, allowed precisions (width 0 = raw ticks, else bar seconds)
  GET /api/symbols?date=YYYY-MM-DD                 equities with bars that day (F&O contracts are listed under /api/fo/*)
  GET /api/day?date=&symbol=&width=1&vol_window=300   summary + chart series for one instrument (equity or F&O); width=0 returns every tick
  GET /api/candles/symbols?date=                   equities with minute candles that day, and from which source (live feed, REST candle API)
  GET /api/candles?date=&symbol=&minutes=1&bins=40&source=auto   candles, summary and volume profile for one equity (Candles section)
  GET /api/overview?date=                          one row per equity: volume, spread, volatility, ...
  GET /api/fo/meta?date=                           underlyings with derivative bars that day
  GET /api/fo/chain?date=&underlying=&expiry=      futures + option chain snapshot (section 17)
  GET /api/coverage                                what the lake holds per dataset, gaps, historical run, snapshot, storage (Data tab)
  GET /api/coverage/signals                        the signal store's history per signal: Track 1 / Track 2 days, gaps, backfill (Data tab)
  GET /api/coverage/markets                        per-market ranges of the daily candles and 1-minute bars (slower, cached)
  GET /api/history/instruments                     instruments with daily candles or 1-minute bars (History tab)
  GET /api/history/bars?symbol=&tf=&span=|start=&end=  candles and volume for one instrument (tf 1d, 1m, 5m, 15m, 60m)
  GET /api/history/volume?market=&date=&sort=&n=   the most traded tickers on a day
  GET /api/signals/live?underlying=&date=          latest bucket of every live signal, today's series, the daily signals (Signals tab)

Admin (data browser, read-only SQL, subscription list) is at /admin, behind the same login as the viewer (WEBAPP_USER/WEBAPP_PASSWORD;
ADMIN_USER/ADMIN_PASSWORD still work when those are not set); it is never served without a login;
see webapp/admin.py.  The app never writes to the lake (job control, off by default, only starts or stops the crontab's own jobs).  It binds to 127.0.0.1 by default; put a reverse proxy with TLS in front of it
for remote access, and/or set WEBAPP_USER and WEBAPP_PASSWORD to require HTTP Basic auth.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import time
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse

from analytics.microstructure import day_summary, rolling_realised_vol, series_payload, to_ist_strings
from analytics.profile import candle_summary, candles_payload, volume_profile
from . import markets as mkt
from data_layer import live_book
from data_layer.lake import LAKE_DIR
from data_layer import tick_store
from data_layer.query import Lake
from . import coverage as coverage_mod
from . import history as history_mod

STATIC = Path(__file__).parent / "static"
WIDTHS = (0, 1, 5, 15, 30, 60, 300)              # precision offered in the UI: 0 = raw ticks (no aggregation), else a bar width in seconds
VOL_WINDOWS = (60, 300, 900, 1800)
CANDLE_MINUTES = (1, 3, 5, 15, 30, 60)           # candle size offered in the Candles section
LIVE_ANSWER_S = 120.0                            # a running day's overview or chain is kept this long (computing it takes 20 to 80 s)
PROFILE_BINS = (20, 40, 60, 100)                 # about how many price levels the volume profile is split into
SYMBOL_RE = re.compile(r"^[A-Za-z0-9&._-]{1,32}$")
UNDERLYING_RE = re.compile(r"^[A-Za-z0-9&]{1,20}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _json_safe(obj):
    """Replace NaN/inf with None recursively (browsers reject NaN in JSON)."""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, float) and not np.isfinite(obj):
        return None
    if isinstance(obj, (np.floating, np.integer)):
        return _json_safe(obj.item())
    return obj


def overview_fingerprint(q: Lake, lake_path: Path, date: str, interval: str) -> tuple:
    if interval == "1s":
        return q.fingerprint(date)                             # the day's tick files (what the collector writes) and any legacy bars
    folder = lake_path / "bars" / f"interval={interval}" / f"date={date}"
    return tuple(("bars", f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in sorted(folder.glob("*.parquet")))


def overview_payload(q: Lake, lake_path: Path, date: str, interval: str) -> list:
    """One row per equity for the Market tab.  A finished day is computed once and kept on disk (webapp/daycache.py): 67 s on the VPS."""
    from . import daycache

    def compute():
        rows = q.day_overview(date, interval, equities_only=True)      # futures and options are left out before any bar is built
        rows = rows[~rows["symbol"].isin(q.fo_symbols())]
        return _json_safe(rows.to_dict("records"))
    return daycache.cached(lake_path, "overview", (date, interval), overview_fingerprint(q, lake_path, date, interval), compute)


def chain_payload(q: Lake, lake_path: Path, date: str, underlying: str, expiry, interval: str) -> dict:
    """The F&O chain snapshot (20 s on the VPS); a finished day is kept on disk."""
    from . import daycache
    return daycache.cached(lake_path, "chain", (date, underlying, expiry or "", interval), overview_fingerprint(q, lake_path, date, interval),
                           lambda: _json_safe(q.fo_chain(date, underlying, expiry, interval)))


def _repo_root() -> str:
    return str(Path(__file__).resolve().parent.parent)


def _via_child(action: str, lake_path: Path, args: list):
    """A heavy whole-day call computed in a child process that exits (webapp/worker.py, webapp/heavy.py): the viewer stays small.  503 when the child could not
    answer (busy, over its time or memory cap): the page shows 'try again' and nothing else is lost."""
    from . import heavy
    res = heavy.run_child(["-m", "webapp.worker", action, "--lake", str(lake_path), *[str(a) for a in args]], timeout_s=600, cwd=_repo_root())
    if not res.ok:
        raise HTTPException(503, f"the {action} could not be computed ({res.killed or 'exit ' + str(res.returncode)}); try again in a minute",
                            headers={"Retry-After": "30"})
    return json.loads(res.stdout)


def _check_date(d: str) -> str:
    if not DATE_RE.match(d):
        raise HTTPException(422, "date must be YYYY-MM-DD")
    try:
        date.fromisoformat(d)
    except ValueError:
        raise HTTPException(422, "not a real calendar date")
    return d


def _check_symbol(s: str) -> str:
    if not SYMBOL_RE.match(s):
        raise HTTPException(422, "invalid symbol")
    return s


def create_app(lake_dir: Path | str | None = None, interval: str = "1s") -> FastAPI:
    lake_path = Path(lake_dir or os.getenv("WEBAPP_LAKE") or os.getenv("JARVIS_LAKE") or LAKE_DIR)
    user, password = os.getenv("WEBAPP_USER"), os.getenv("WEBAPP_PASSWORD")

    def auth(request: Request) -> None:
        if not (user and password):
            return                                   # the viewer is open; /admin is then served only with ADMIN_USER/ADMIN_PASSWORD (webapp/admin.py)
        header = request.headers.get("authorization", "")
        ok = False
        if header.lower().startswith("basic "):
            try:
                u, _, p = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(u, user) & secrets.compare_digest(p, password)
            except Exception:
                ok = False
        if not ok:
            raise HTTPException(401, "authentication required", headers={"WWW-Authenticate": 'Basic realm="JARVIS"'})

    app = FastAPI(title="JARVIS intraday viewer", docs_url=None, redoc_url=None, dependencies=[Depends(auth)])
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.state.lake_path = lake_path
    timing: dict[str, dict] = {}                     # route -> {n, total, max, last, bytes}: what /api/perf reports (SCRUM-206: "the viewer loads forever")

    @app.middleware("http")
    async def time_requests(request: Request, call_next):
        from .signals_store import rss_mb
        t0, m0 = time.perf_counter(), rss_mb()
        resp = await call_next(request)
        dt = time.perf_counter() - t0
        path = request.url.path
        if path.startswith("/api/") and path != "/api/perf":
            st = timing.setdefault(path, {"n": 0, "total": 0.0, "max": 0.0, "last": 0.0, "slowest_query": "", "rss_max": 0.0, "grow_max": 0.0})
            st["n"] += 1; st["total"] += dt; st["last"] = dt
            m1 = rss_mb()
            st["rss_max"], st["grow_max"] = max(st["rss_max"], m1), max(st["grow_max"], m1 - m0)       # the process's memory after, and the most one call added
            if dt >= st["max"]:
                st["max"], st["slowest_query"] = dt, request.url.query[:200]
            if dt >= 1.0:
                logging.getLogger("webapp").warning("slow request: %s?%s took %.1f s (status %s)", path, request.url.query[:200], dt, resp.status_code)
        resp.headers["Server-Timing"] = f"app;dur={dt * 1000:.0f}"
        return resp

    from data_layer.query import QueryBusy

    @app.exception_handler(QueryBusy)
    async def query_busy(request: Request, exc: QueryBusy):
        return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "10"})

    @app.get("/api/perf")
    def perf():
        from .signals_store import rss_mb
        """How long each API route has taken since the viewer started: calls, mean, slowest (and its query), last."""
        return {"routes": sorted(({"route": k, "calls": v["n"], "mean_s": round(v["total"] / v["n"], 3), "max_s": round(v["max"], 3), "last_s": round(v["last"], 3),
                                   "slowest_query": v["slowest_query"], "rss_mb_max": round(v["rss_max"]), "most_added_mb": round(v["grow_max"])}
                                  for k, v in timing.items()), key=lambda r: -r["max_s"]), "rss_mb_now": round(rss_mb())}
    from .admin import admin_router
    admin = admin_router(lake_path)
    if admin is not None:                            # only when a login exists: WEBAPP_USER/PASSWORD (also covers the viewer) or ADMIN_USER/PASSWORD
        app.include_router(admin)
    app.state.admin_enabled = admin is not None
    overview_cache: dict[tuple, tuple] = {}
    chain_cache: dict[tuple, tuple] = {}

    def lake() -> Lake:
        return Lake(lake_path)            # cheap: registers views over parquet files, reads nothing

    @app.get("/api/meta")
    def meta():
        q = lake()
        return {"admin": app.state.admin_enabled, "demo": (lake_path / "DEMO").exists(), "interval": interval, "days": q.bar_days(interval), "candle_days": q.candle_days(interval),
                "widths": list(WIDTHS), "vol_windows": list(VOL_WINDOWS), "candle_minutes": list(CANDLE_MINUTES), "profile_bins": list(PROFILE_BINS)}

    @app.get("/api/symbols")
    def symbols(date: str):
        _check_date(date)
        q = lake()
        df = q.bar_symbols(date, interval)
        if df.empty:
            raise HTTPException(404, f"no bars for {date}")
        df = df[~df["symbol"].isin(q.fo_symbols()) & ~df["symbol"].map(tick_store.is_index)]   # stocks only; F&O has its own tab
        if df.empty:
            raise HTTPException(404, f"no equity bars for {date}")
        return df.to_dict("records")

    @app.get("/api/day")
    def day(date: str, symbol: str, width: int = Query(1), vol_window: int = Query(300)):
        _check_date(date); _check_symbol(symbol)
        if width not in WIDTHS:
            raise HTTPException(422, f"width must be one of {WIDTHS}")
        if vol_window not in VOL_WINDOWS:
            raise HTTPException(422, f"vol_window must be one of {VOL_WINDOWS}")
        q = lake()
        if width == 0:                                              # ticks: the raw rows, no aggregation (SCRUM-131)
            df = q.day_ticks(date, symbol)
            if df.empty:
                raise HTTPException(404, f"no raw ticks for {symbol} on {date} (precision Ticks needs the day's raw ticks)")
            series = series_payload(df, vol_window, ms=True)
            summary = day_summary(df)
            one = q.day_bars(date, symbol, interval, 1)             # volatility is estimated from 1-second bars, then shown at each tick
            if not one.empty:
                one = one.sort_values("ts").reset_index(drop=True)
                vol = pd.DataFrame({"ts": pd.to_datetime(one["ts"]).astype("datetime64[ns]"), "v": rolling_realised_vol(one, vol_window) * 100})
                at = pd.DataFrame({"ts": pd.to_datetime(df.sort_values("ts")["ts"]).astype("datetime64[ns]")})
                mapped = pd.merge_asof(at, vol, on="ts")["v"]
                series["vol_ann"] = [None if np.isnan(v) else round(float(v), 6) for v in mapped]
                summary["realised_vol_pct"] = day_summary(one).get("realised_vol_pct")
        else:
            df = q.day_bars(date, symbol, interval, width)
            if df.empty:
                raise HTTPException(404, f"no bars for {symbol} on {date}")
            series, summary = series_payload(df, max(vol_window, width * 2)), day_summary(df)
        return JSONResponse(_json_safe({
            "symbol": symbol, "date": date, "width": width, "vol_window": vol_window,
            "summary": summary,
            "has_book": bool(df[["bid", "ask"]].notna().all(axis=1).any()),
            "has_oi": bool("oi" in df.columns and df["oi"].notna().any()),
            "series": series}))

    @app.get("/api/candles/symbols")
    def candle_symbols(date: str):
        _check_date(date)
        q = lake()
        skip = q.fo_symbols()
        live, rest = q.bar_symbols(date, interval), q.bar_symbols(date, "1m")
        have = {s: {"symbol": s, "live": False, "rest": False} for s in set(live["symbol"]) | set(rest["symbol"])}
        for s in live["symbol"]:
            have[s]["live"] = True
        for s in rest["symbol"]:
            have[s]["rest"] = True
        info = cached("universe-info", 600, mkt.universe_info)
        rows = []
        for s, r in sorted(have.items()):
            if s in skip or tick_store.is_index(s):
                continue
            u = info.get(s) or {}
            market = u.get("market") or mkt.market_of(s)
            rows.append({**r, "market": market, "name": u.get("name", ""), "group": u.get("sector") or "Other"})
        if not rows:
            raise HTTPException(404, f"no minute candles for {date}")
        return rows

    @app.get("/api/candles")
    def candles(date: str, symbol: str, minutes: int = Query(1), bins: int = Query(40), source: str = Query("auto")):
        _check_date(date); _check_symbol(symbol)
        if minutes not in CANDLE_MINUTES:
            raise HTTPException(422, f"minutes must be one of {CANDLE_MINUTES}")
        if bins not in PROFILE_BINS:
            raise HTTPException(422, f"bins must be one of {PROFILE_BINS}")
        if source not in ("auto", "live", "rest"):
            raise HTTPException(422, "source must be auto, live or rest")
        df, used = lake().minute_candles(date, symbol, minutes, source, interval)
        if df.empty:
            raise HTTPException(404, f"no {'minute ' if source == 'auto' else source + ' '}candles for {symbol} on {date}")
        u = (cached("universe-info", 600, mkt.universe_info)).get(symbol) or {}
        ex = mkt.exchange_for(symbol, u.get("market"))
        return JSONResponse(_json_safe({
            "symbol": symbol, "date": date, "minutes": minutes, "bins": bins, "source": used, "name": u.get("name", ""),
            "exchange": mkt.public(ex, date),
            "summary": candle_summary(df, minutes, ex["tz"], mkt.session_minutes(ex)), "series": candles_payload(df, ex["tz"]),
            "profile": volume_profile(df, bins)}))

    @app.get("/api/overview")
    def overview(date: str):
        _check_date(date)
        key_fp = overview_fingerprint(lake(), lake_path, date, interval)
        if not key_fp:
            raise HTTPException(404, f"no bars for {date}")
        from . import daycache, heavy
        if not heavy.children_enabled():
            key = (date, key_fp)
            if key not in overview_cache:
                overview_cache.clear()          # keep only the latest day in memory
                overview_cache[key] = overview_payload(lake(), lake_path, date, interval)
            return overview_cache[key]
        done = daycache.settled(key_fp)
        hit = overview_cache.get((date, interval))
        if hit and ((done and hit[1] == key_fp) or time.time() - hit[0] < LIVE_ANSWER_S):
            return hit[2]
        payload = daycache.get(lake_path, "overview", (date, interval), key_fp) if done else None      # a finished day's answer is on disk: no child
        if payload is None:
            payload = _via_child("overview", lake_path, ["--date", date, "--interval", interval])
        overview_cache.clear()              # keep only the latest day in memory
        overview_cache[(date, interval)] = (time.time(), key_fp, payload)
        return payload

    @app.get("/api/fo/meta")
    def fo_meta(date: str):
        _check_date(date)
        return {"underlyings": lake().fo_underlyings(date, interval)}

    @app.get("/api/fo/chain")
    def fo_chain(date: str, underlying: str, expiry: str | None = None):
        _check_date(date)
        expiry = expiry or None               # an empty string means "no preference", same as omitting it
        if not UNDERLYING_RE.match(underlying):
            raise HTTPException(422, "invalid underlying")
        if expiry is not None and not DATE_RE.match(expiry):
            raise HTTPException(422, "expiry must be YYYY-MM-DD")
        from . import daycache, heavy
        if heavy.children_enabled():
            q = lake()
            fp = overview_fingerprint(q, lake_path, date, interval)
            done, ckey = daycache.settled(fp), (date, underlying, expiry or "", interval)
            hit = chain_cache.get(ckey)
            if hit and ((done and hit[1] == fp) or time.time() - hit[0] < LIVE_ANSWER_S):
                data = hit[2]
            else:
                data = daycache.get(lake_path, "chain", ckey, fp) if done else None
                if data is None:
                    data = _via_child("chain", lake_path, ["--date", date, "--underlying", underlying, *(["--expiry", expiry] if expiry else []), "--interval", interval])
                if len(chain_cache) >= 24:
                    chain_cache.pop(next(iter(chain_cache)))
                chain_cache[ckey] = (time.time(), fp, data)
        else:
            data = chain_payload(lake(), lake_path, date, underlying, expiry, interval)
        if not data:
            raise HTTPException(404, f"no derivatives for {underlying} on {date}")
        return JSONResponse(_json_safe(data))

    @app.get("/api/fo/greeks")
    def fo_greeks(date: str, symbol: str, width: int = Query(1)):
        _check_date(date); _check_symbol(symbol)
        if width not in WIDTHS:
            raise HTTPException(422, f"width must be one of {WIDTHS}")
        df = lake().greeks_series(date, symbol, width)
        if df.empty:
            return {"symbol": symbol, "date": date, "width": width, "available": False, "series": {}}
        series = {"ts": to_ist_strings(df["ts"], ms=(width == 0))}
        for g in Lake.GREEKS:
            series[g] = [None if pd.isna(v) else round(float(v), 6) for v in df[g]]
        return JSONResponse(_json_safe({"symbol": symbol, "date": date, "width": width, "available": True,
                                        "series": series, "computed": list(df.attrs.get("computed", []))}))

    @app.get("/api/live_book")
    def live_book_api(symbol: str):
        """Latest five bid and ask levels from the running collector (memory only, never stored)."""
        _check_symbol(symbol)
        if (lake_path / "DEMO").exists():
            from . import demo
            return demo.demo_book(lake(), symbol)
        book = live_book.fetch(symbol)
        if book is None:
            raise HTTPException(503, "no live book: the feed is not running, or this instrument is not subscribed")
        return JSONResponse(_json_safe(book))

    def _signal_store() -> Path:
        """$JARVIS_SIGNAL_STORE, else the checkout's own store/ when it holds live rows (the viewer service runs in the checkout but reads only .env,
        not the crontab's settings: on 18 Nov 2026 it looked in /srv/jarvis-research/store, which does not exist there), else the research default."""
        env = os.getenv("JARVIS_SIGNAL_STORE")
        if env:
            return Path(env)
        local = Path.cwd() / "store"
        return local if (local / "live").is_dir() else Path("/srv/jarvis-research/store")

    def _sg_args(underlying: str, date: str | None = None, signal: str | None = None, bucket: str | None = None):
        if not re.fullmatch(r"[A-Z]{2,20}", underlying):
            raise HTTPException(400, "bad underlying")
        day = None
        if date:
            try:
                day = pd.Timestamp(date).date()
            except ValueError:
                raise HTTPException(400, "bad date")
        if signal is not None and not re.fullmatch(r"[a-z0-9_]{2,60}", signal):
            raise HTTPException(400, "bad signal")
        if bucket is not None and not re.fullmatch(r"[0-9]{1,3}(s|min)", bucket):
            raise HTTPException(400, "bad bucket")
        return day

    @app.get("/api/signals/live")
    def signals_live(underlying: str = "NIFTY", date: str | None = None):
        """The live signal table of a day (signals/live_runner.py and the feed's order-book signals), read only."""
        from . import signals_view
        day = _sg_args(underlying, date)
        store = _signal_store()
        out = signals_view.summary(store, underlying, day)
        out["store"] = {"path": str(store), "exists": store.is_dir(), "from_env": bool(os.getenv("JARVIS_SIGNAL_STORE"))}
        if day is None or day == datetime.utcnow().date():
            live = _signal_bus()
            if live is not None:                          # engine v2 on the bus: the forming bucket, not only the stored rows
                out = live.overlay(out)
        return JSONResponse(_json_safe(out))

    @app.get("/api/signals/series")
    def signals_series(underlying: str, signal: str, bucket: str, date: str | None = None, columns: str | None = None):
        """One signal's day: every numeric column with its time-of-day z, and the previous session's series to compare."""
        from . import signals_view
        day = _sg_args(underlying, date, signal, bucket)
        cols = [c for c in (columns or "").split(",") if re.fullmatch(r"[A-Za-z0-9_]{1,40}", c)] or None
        return JSONResponse(_json_safe(signals_view.series(_signal_store(), underlying, signal, bucket, day, cols)))

    @app.get("/api/signals/contracts")
    def signals_contracts(underlying: str, signal: str, bucket: str, date: str | None = None, expiry: str | None = None, column: str | None = None):
        """A per-contract signal by strike (newest snapshot) and as strike x time."""
        from . import signals_view
        day = _sg_args(underlying, date, signal, bucket)
        expiry, column = expiry or None, column or None
        if expiry is not None and not DATE_RE.match(expiry):
            raise HTTPException(400, "bad expiry")
        if column is not None and not re.fullmatch(r"[A-Za-z0-9_]{1,40}", column):
            raise HTTPException(400, "bad column")
        return JSONResponse(_json_safe(signals_view.contracts(_signal_store(), underlying, signal, bucket, day, expiry, column)))

    @app.get("/api/signals/chain")
    def signals_chain(underlying: str, date: str | None = None):
        """The chain signals (skew, curvature, risk reversal, term slope, PCR, GEX, VRP ...) as small series."""
        from . import signals_view
        day = _sg_args(underlying, date)
        return JSONResponse(_json_safe(signals_view.chain(_signal_store(), underlying, day)))

    @app.get("/api/signals/smile")
    def signals_smile(underlying: str, date: str | None = None, expiry: str | None = None):
        """The IV smile from the option ticks, by strike now and by strike over the last hours (cached 30 s: it scans tick files)."""
        from . import signals_view
        day = _sg_args(underlying, date)
        expiry = expiry or None
        if expiry is not None and not DATE_RE.match(expiry):
            raise HTTPException(400, "bad expiry")
        return JSONResponse(cached(f"sg-smile:{underlying}:{day}:{expiry}", 30, lambda: signals_view.smile(lake_path, underlying, day, expiry)))

    @app.get("/api/signals/history")
    def signals_history(underlying: str, signal: str, bucket: str = "1min"):
        """A signal across days from the nightly store."""
        from . import signals_view
        _sg_args(underlying, None, signal, bucket)
        return JSONResponse(_json_safe(signals_view.history(_signal_store(), underlying, signal, bucket)))

    bus_state: dict = {}

    def _signal_bus():
        """One bus subscriber for the viewer's lifetime, only when the tick bus is on (JARVIS_TICK_BUS=1)."""
        from data_layer import bus
        if not bus.bus_enabled():
            return None
        if "sub" not in bus_state:
            from . import signals_view
            try:
                bus_state["sub"] = signals_view.BusLatest()
            except Exception:                                 # noqa: BLE001 -- the tab still works from the store
                bus_state["sub"] = None
        return bus_state["sub"]

    cov_cache: dict[str, tuple[float, object]] = {}

    def cached(key: str, ttl: float, fn):
        now = time.monotonic()
        hit = cov_cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        val = _json_safe(fn())
        cov_cache[key] = (now, val)
        return val

    @app.get("/api/coverage")
    def coverage_api():
        """What the lake holds per dataset (first and last day, gaps, the last 60 days), the historical run, the research snapshot and storage.
        Reads folder names and a few small files only; cached for a minute."""
        return cached("coverage", 60.0, lambda: coverage_mod.coverage(lake_path))

    @app.get("/api/coverage/signals")
    def coverage_signals():
        """The signal store's history (SCRUM-251): per signal and underlying, days in Track 1 and Track 2, first and last day, gap days,
        coverage, whether the backfill can build it; the backfill's months; the newest weekly coverage report.  Folder listings and two
        small files only (signals/history_coverage.py); cached for a minute."""
        from signals import history_coverage
        return cached("signals-history", 60.0, lambda: history_coverage.viewer(_signal_store(), lake_path))

    @app.get("/api/coverage/markets")
    def coverage_markets():
        """Per-market ranges of the daily candles and the 1-minute bars (reads the bars tables with a memory cap; cached for ten minutes)."""
        return cached("markets", 600.0, lambda: coverage_mod.market_ranges(lake_path))

    def history_call(fn, *args, **kw):
        try:
            return fn(lake_path, *args, **kw)
        except history_mod.HistoryError as exc:
            raise HTTPException(404 if str(exc).startswith("no ") else 422, str(exc))

    @app.get("/api/history/instruments")
    def history_instruments():
        """Every instrument the History tab can chart (stocks with daily candles; stocks and indices with 1-minute bars)."""
        return cached("instruments", 600.0, lambda: history_mod.instruments(lake_path))

    @app.get("/api/history/bars")
    def history_bars(symbol: str, tf: str = "1d", start: str | None = None, end: str | None = None, span: int | None = Query(None, ge=1, le=40000)):
        """Candles and volume for one instrument: tf 1d, 1m, 5m, 15m or 60m, over `span` calendar days back from its last day (or start..end);
        an intraday range is clipped to what a chart can show."""
        return JSONResponse(_json_safe(history_call(history_mod.get_bars, symbol, tf, start, end, span)))

    @app.get("/api/history/volume")
    def history_volume(market: str | None = None, date: str | None = None, sort: str = "volume", n: int = 20):
        """The most traded tickers on a day (default: the latest), ranked by volume, relative volume, change or traded value."""
        return JSONResponse(_json_safe(history_call(history_mod.top_volume, market or None, date or None, n, sort)))

    from . import research_view

    def research_call(fn, *args):
        try:
            return JSONResponse(fn(*args))
        except research_view.NotFound as exc:
            raise HTTPException(404, str(exc))

    @app.get("/api/research/runs")
    def research_runs():
        """The weekly research agent's runs, newest first (SCRUM-225): outcome, accepted or rejected, proposals, turns, time and tokens."""
        return research_call(research_view.runs)

    @app.get("/api/research/runs/{run_id}")
    def research_run(run_id: str):
        """One agent run: the recommendation, the harness's verdict, and per proposal the cited trials (with a walk-forward's windows)."""
        return research_call(research_view.run, run_id)

    @app.get("/api/research/campaigns")
    def research_campaigns():
        """Research campaigns (SCRUM-239), newest first, and this week's usage against the cap."""
        return research_call(research_view.campaigns)

    @app.get("/api/research/campaigns/{campaign_id}")
    def research_campaign(campaign_id: str):
        """One campaign: iterations, the hypothesis leaderboard, rejected ideas, open questions, usage against the cap."""
        return research_call(research_view.campaign, campaign_id)

    @app.get("/api/backtests")
    def backtests_list():
        """The backtester's output folders (python -m backtester run | walkforward), newest first."""
        return research_call(research_view.backtests)

    @app.get("/api/backtests/{name}")
    def backtest_one(name: str):
        """One backtest: summary, manifest, daily P&L, trades (the last 5,000) and walk-forward windows."""
        return research_call(research_view.backtest, name)

    from . import paper_view

    @app.get("/api/paper")
    def paper_list():
        """Every strategy that has been live on the paper trader (SCRUM-155): totals since it went live against the backtest's range."""
        return JSONResponse(paper_view.strategies(lake_path, _signal_store()))

    @app.get("/api/paper/{sid}")
    def paper_one(sid: str, day: str | None = None):
        """One paper strategy: its days (gaps as gaps), the equity curve with the backtest band, the metrics, one day's trades on the price chart."""
        if day is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise HTTPException(400, "bad day")
        try:
            return JSONResponse(paper_view.strategy(sid, lake_path, _signal_store(), day))
        except paper_view.NotFound as exc:
            raise HTTPException(404, str(exc))

    @app.get("/vendor/plotly.min.js", include_in_schema=False)
    def plotly_js():
        import plotly
        f = Path(plotly.__file__).parent / "package_data" / "plotly.min.js"
        return FileResponse(f, media_type="application/javascript", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/", include_in_schema=False)
    def index():
        # no-cache (not no-store): the browser must revalidate via ETag/Last-Modified every time rather than
        # guess freshness heuristically, since this page and app.js change often -- a stale copy otherwise
        # survives reloads and silently keeps running old JS against a new API.
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/static/{name}", include_in_schema=False)
    def static_file(name: str):
        # explicit route (not a mounted sub-app) so the optional basic auth also covers it; no path separators allowed
        f = STATIC / name
        if "/" in name or "\\" in name or not f.is_file() or f.parent.resolve() != STATIC.resolve():
            raise HTTPException(404)
        return FileResponse(f, headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
