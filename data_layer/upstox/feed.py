"""
Upstox v3 live market-data collector: WebSocket -> raw ticks -> Parquet.

  python -m data_layer.upstox.auth ...      # obtain a token (writes .env); expires daily (runbook O10)
  python -m data_layer.upstox.feed                 # daemon: waits for each NSE session
  python -m data_layer.upstox.feed --once          # run one session now (until close)
  python -m data_layer.upstox.feed --limit 20              # subscribe only the first N universe symbols

Every tick/L1 update is persisted as-is (full raw-tick precision; see SCRUM-77 and the JARVIS Runbook (Notion)
section 2.2/16). There is no 1-second bar aggregation in this path any more: that discarded real
sub-second detail that Upstox actually sends (ltt is epoch milliseconds, pushed per update, not per
second). 1-minute+ bars built from the REST candle API (data_layer/upstox/candles.py) are a separate,
unaffected pipeline. The query layer (data_layer/query.py) derives bars of any width from these raw
ticks on read.

Protocol (from the official SDK, upstox-python-sdk 2.30.0):
  wss://api.upstox.com/v3/feed/market-data-feed   header  Authorization: Bearer <token>
  subscribe  : binary frame, JSON {"guid", "method": "sub", "data": {"instrumentKeys": [...],
               "mode": "ltpc" | "full" | "option_greeks" | "full_d30"}}
  responses  : binary Protobuf FeedResponse (see decode.py)

Per-connection caps (Upstox V3 spec, see MODE_CAP): full 2,000 keys, ltpc 5,000, option_greeks 3,000,
full_d30 50; Plus accounts may open 5 connections.  Unverified against production (runbook Gate U1): that `ltt` is epoch milliseconds, and behaviour on NSE holidays.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import websockets
from dotenv import load_dotenv

from .. import market_calendar, tick_policy, tick_store
from ..lake import ENV_FILE
from ..live_book import BookStore, port_for, serve as serve_books
from ..tick_policy import TickPolicy, policy_from_env
from ..ticks import SESSION_CLOSE_UTC, SESSION_OPEN_UTC, Tick
from . import decode
from .instruments import segment_key_map

log = logging.getLogger(__name__)

FEED_URL = "wss://api.upstox.com/v3/feed/market-data-feed"
MODES = ("ltpc", "full", "option_greeks", "full_d30")
SUBSCRIBE_BATCH = 500            # keys per subscribe message (Upstox recommends 500 to 1,000)
# Upstox V3 per-connection caps when a connection uses a single mode (Plus tier: up to 5 connections)
MODE_CAP = {"ltpc": 5000, "option_greeks": 3000, "full": 2000, "full_d30": 50}
START_EARLY = timedelta(minutes=5)
STOP_LATE = timedelta(minutes=5)


def parse_shard(text: str | None) -> tuple[int, int]:
    """"2/3" -> (2, 3); empty -> (1, 1)."""
    if not text:
        return 1, 1
    i, n = (int(x) for x in str(text).split("/"))
    if not 1 <= i <= n:
        raise ValueError(f"bad shard {text!r}: expected I/N with 1 <= I <= N")
    return i, n


def shard_keys(key_map: dict[str, str], shard: int, shards: int) -> dict[str, str]:
    """The part of a subscription list one connection takes when the list is split over `shards` connections (SCRUM-194): instruments
    sorted by symbol and dealt round-robin, so every shard gets every expiry and a near-equal count, and the split is the same in every
    process that reads the same list."""
    if shards <= 1:
        return dict(key_map)
    ordered = sorted(key_map.items(), key=lambda kv: kv[1])
    return dict(kv for n, kv in enumerate(ordered) if n % shards == shard - 1)


def depth5_enabled(flag: bool | None = None, env=None, segment: str | None = None) -> bool:
    """Store order book levels 2 to 5: the --depth5 flag, else JARVIS_DEPTH5: 1/true/yes/on/all for every feed, or a segment name
    ("fo" or "eq", comma-separated) for only those feeds.  Off when unset."""
    if flag:
        return True
    v = (os.environ if env is None else env).get("JARVIS_DEPTH5", "").strip().lower()
    if v in ("1", "true", "yes", "on", "all"):
        return True
    return bool(segment) and segment in {x.strip() for x in v.split(",") if x.strip()}


def live_signals_enabled(env=None) -> bool:
    """Compute the futures order-book signals inside the feed (SCRUM-196): JARVIS_LIVE_SIGNALS=1.  Off when unset."""
    return (os.environ if env is None else env).get("JARVIS_LIVE_SIGNALS", "").strip().lower() in ("1", "true", "yes", "on")


def write_interval(env=None) -> float:
    """Seconds between tick writes: 15, or 5 when the live signals run at 10-second buckets (JARVIS_SIGNAL_CADENCE=10s), so the runner
    reading the tick files is at most one bucket behind."""
    cad = (os.environ if env is None else env).get("JARVIS_SIGNAL_CADENCE", "1m").strip().lower()
    return 5.0 if cad in ("10s", "10sec") else 15.0


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class FeedProcessor:
    """Synchronous core: frame bytes in, raw ticks out.  The async runner only moves data."""

    def __init__(self, key_map: dict[str, str], policy: TickPolicy | None = None,
                 books: BookStore | None = None, ext: bool = False, segment: str | None = None, depth: bool = False,
                 book_signals=None, publisher=None) -> None:
        self.key_map = key_map
        self.publisher = publisher                       # data_layer.bus.Publisher, or None (SCRUM-159: ticks to the in-memory bus)
        self.bus_errors = 0
        self.book_signals = book_signals                 # signals.options.stream.BookAccumulator, or None (SCRUM-196)
        self.signal_rows: list[dict] = []
        self.signal_errors = 0
        self.ext = ext                                   # extended fields and session events (off in production for now)
        self.depth = depth                               # order book levels 2 to 5 (SCRUM-193; JARVIS_DEPTH5=1, off by default)
        self.events: list[dict] = []
        self._event_state: dict[tuple, str] = {}
        self.books = books if books is not None else BookStore()   # live five-level books, memory only
        self.policy = policy or TickPolicy()             # default: keep every tick, every Greek
        self._ticks: list[Tick] = []
        self.status: dict[str, str] = {}
        self.frames = self.ticks = self.dropped_stale = self.dropped_future = self.quote_only = 0
        self._index_keys = {k for k, v in key_map.items() if tick_store.is_index(v)}
        self._index_seen: set[str] = set()

    def silent_index_keys(self) -> list[str]:
        """Index keys subscribed that have not sent a single frame: a wrong key name shows up here, not as an error from the server."""
        return sorted(self._index_keys - self._index_seen)

    def handle(self, data: bytes, now: datetime) -> None:
        resp = decode.parse_frame(data)
        self.frames += 1
        if resp.HasField("marketInfo") and resp.marketInfo.segmentStatus:
            st = decode.market_status(resp)
            if st != self.status:
                log.info("market status: %s", st)
            self.status = st
        if self.ext:
            for e in decode.events_from_response(resp):
                k = (e["kind"], e["segment"])
                if self._event_state.get(k) != e["status"]:       # record changes only
                    self._event_state[k] = e["status"]
                    self.events.append(e)
        if self._index_keys and len(self._index_seen) < len(self._index_keys):
            self._index_seen.update(self._index_keys.intersection(resp.feeds.keys()))
        for sym, ts, ltp, bids, asks in decode.books_from_response(resp, self.key_map):
            self.books.update(sym, ts, ltp, bids, asks)
        frame_ticks = [] if self.publisher is not None else None
        for t in decode.ticks_from_response(resp, self.key_map, ext=self.ext, depth=self.depth):
            t.rts = now                                  # when this process received the message (exact arrival order)
            if t.ts.date() != now.date():                # last trade from an earlier day: no trade yet today
                if t.fts is not None and t.fts.date() == now.date():
                    t.ts, t.ltp = t.fts, None            # keep the quote and Greeks as a quote-only row, timed by the message
                    self.quote_only += 1
                else:
                    self.dropped_stale += 1
                    continue
            if t.ts > now + timedelta(seconds=60):       # clock skew or wrong time unit
                self.dropped_future += 1
                if self.dropped_future in (1, 100, 10_000):
                    log.warning("tick timestamp %s is ahead of local clock %s "
                                "(is ltt really epoch ms?)", t.ts, now)
                continue
            self.ticks += 1
            if frame_ticks is not None:
                frame_ticks.append(t)
            if self.book_signals is not None and "_FUT_" in t.symbol:
                self._book_signal(t)
            kept = self.policy.apply(t)
            if kept is not None:
                self._ticks.append(kept)
        if frame_ticks:
            self._publish(frame_ticks)

    def _publish(self, ticks: list) -> None:
        """Every tick of the frame to the bus, before the storage policy (consumers see all of them).  Never raises."""
        from data_layer import bus
        try:
            self.publisher.publish("tick", list(bus.TICK_FIELDS), bus.tick_rows(ticks))
        except Exception:                                  # noqa: BLE001 -- the bus is optional; tick capture is not
            self.bus_errors += 1
            if self.bus_errors in (1, 100, 10_000):
                log.exception("publishing to the tick bus failed (%d so far); ticks are unaffected", self.bus_errors)

    def _book_signal(self, t: Tick) -> None:
        """Feed one futures tick to the order-book accumulator; a failure there is counted and never stops the tick capture."""
        from signals.options.stream import fut_meta
        try:
            meta = fut_meta(t.symbol)
            row = {f: getattr(t, f) for f in t.__slots__}
            row.update(underlying=meta[0] if meta else None, expiry=meta[1] if meta else None)
            self.signal_rows += self.book_signals.update(row)
        except Exception:                                  # noqa: BLE001
            self.signal_errors += 1
            if self.signal_errors in (1, 100, 10_000):
                log.exception("order-book signal update failed (%d so far); ticks are unaffected", self.signal_errors)

    def drain(self) -> list[Tick]:
        ticks, self._ticks = self._ticks, []
        return ticks

    def drain_signals(self, final: bool = False) -> list[dict]:
        if final and self.book_signals is not None:
            self.signal_rows += self.book_signals.flush()
        rows, self.signal_rows = self.signal_rows, []
        return rows

    def drain_events(self) -> list[dict]:
        ev, self.events = self.events, []
        return ev


def refused_text(code: int) -> str:
    """Upstox answers 401 or 403 for a bad token, but a working token was refused too (25 Dec 2026), so do not name one cause."""
    return (f"Upstox refused the connection (HTTP {code}): the token may be expired or replaced, or there may be too many connections. "
            "`python -m data_layer.upstox.auth check` tells whether the token is accepted")


class UpstoxFeed:
    def __init__(self, token: str, key_map: dict[str, str], *, url: str = FEED_URL,
                 mode: str = "full",
                 lake_dir: Path | None = None, flush_s: float = 2.0, write_s: float = 15.0,
                 stale_s: float = 120.0, batch: int = SUBSCRIBE_BATCH, clock=utcnow,
                 dump_frames: int = 0, dump_dir: Path | None = None,
                 token_provider=None, auth_retry_s: float | None = None, refusals_max: int | None = None, policy: TickPolicy | None = None,
                 books: BookStore | None = None, ext: bool = False, segment: str | None = None, depth: bool = False,
                 book_signals=None, signal_store: Path | None = None, publisher=None) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.token, self.url, self.mode, self.batch = token, url, mode, batch
        # when Upstox refuses the connection (401 or 403), wait auth_retry_s, re-read the token and try again (see runbook 0.9)
        self.token_provider, self.auth_retry_s = token_provider, auth_retry_s
        # --once: give up after this many refusals if no connection was ever accepted (a bad token should fail the job early).
        # After one accepted connection a refusal never ends the session (SCRUM-377).  None: never give up (daemon)
        self.refusals_max, self.refusals, self.accepted = refusals_max, 0, False
        self.keys = list(key_map)
        self.proc = FeedProcessor(key_map, policy, books, ext=ext, depth=depth, book_signals=book_signals, publisher=publisher)
        self.signal_store = signal_store
        self.lake_dir, self.flush_s, self.write_s, self.stale_s = lake_dir, flush_s, write_s, stale_s
        self.segment = segment                            # 'eq' or 'fo': the folder this feed owns and compacts at the end of the session (SCRUM-133)
        self.clock = clock
        self.dump_left, self.dump_dir = dump_frames, dump_dir or Path("logs/frames")
        self._last_frame = self.clock()
        self.write_dropped = 0

    # -- persistence -------------------------------------------------------
    def persist(self, final: bool = False) -> int:
        """Write what the feed holds.  If a write fails, what was drained goes back into memory so the next flush retries it
        (SCRUM-115): losing the drained ticks would turn one failed write into an hour of missing data."""
        ticks = self.proc.drain()
        events = self.proc.drain_events() if self.proc.ext else []
        try:
            n = self._write_ticks(ticks)
        except Exception:
            self.proc._ticks[:0] = ticks
            self.proc.events[:0] = events
            raise
        if events:
            try:
                tick_store.write_events(events, self.lake_dir)
            except Exception:
                self.proc.events[:0] = events
                raise
        if self.proc.book_signals is not None:
            rows = self.proc.drain_signals(final=final)
            try:
                from signals.options.stream import write_rows
                write_rows(rows, self.signal_store)
            except Exception:                              # noqa: BLE001 -- signals are best effort; ticks are what must not be lost
                self.proc.signal_rows[:0] = rows
                log.exception("could not write %d live signal rows; kept for the next write", len(rows))
        return n

    BISECT_BUDGET = 256               # write attempts one flush may spend isolating bad ticks

    def _write_ticks(self, ticks: list) -> int:
        """Write `ticks`.  If the batch cannot be written, find out whether the data or the disk is at fault (SCRUM-123): split the
        batch and write the halves.  Ticks that cannot be written alone are dropped, logged and counted (one bad tick must not hold
        up every later one, and a retry of the same batch would fail forever while the buffer grew: the F&O feed on 2026-11-03 held
        2.6 million ticks in memory, 5.5 GB, after its flush stopped).  If nothing at all can be written, the disk or the lake is at
        fault: raise, and the caller keeps the whole batch for the next flush."""
        try:
            return tick_store.write_ticks(ticks, self.lake_dir)
        except Exception as first:                                             # noqa: BLE001
            if len(ticks) < 2:
                raise
            budget = [self.BISECT_BUDGET]
            mid = len(ticks) // 2
            wa, ba, ua = self._bisect(ticks[:mid], budget)
            wb, bb, ub = self._bisect(ticks[mid:], budget)
            written, bad, untested = wa + wb, ba + bb, ua + ub
            if not written:
                raise first                                                    # nothing could be written: not a data problem
            self.proc._ticks[:0] = untested                                    # not tried this time (budget): next flush
            if bad:
                self.write_dropped += len(bad)
                log.error("first write failure: %r; dropped %d tick(s) that cannot be written (%d dropped so far), e.g. %r",
                          first, len(bad), self.write_dropped, bad[0])
            return written

    def _bisect(self, ticks: list, budget: list) -> tuple[int, list, list]:
        """(rows written, ticks that fail alone, ticks not tried because the attempt budget ran out)."""
        if not ticks:
            return 0, [], []
        if budget[0] <= 0:
            return 0, [], list(ticks)
        budget[0] -= 1
        try:
            return tick_store.write_ticks(ticks, self.lake_dir), [], []
        except Exception:                                                      # noqa: BLE001
            if len(ticks) == 1:
                return 0, list(ticks), []
            mid = len(ticks) // 2
            wa, ba, ua = self._bisect(ticks[:mid], budget)
            wb, bb, ub = self._bisect(ticks[mid:], budget)
            return wa + wb, ba + bb, ua + ub

    # -- one connection ----------------------------------------------------
    def _subscribe_msgs(self) -> list[bytes]:
        return [json.dumps({"guid": str(uuid.uuid4()), "method": "sub",
                            "data": {"instrumentKeys": self.keys[i:i + self.batch], "mode": self.mode}}
                           ).encode() for i in range(0, len(self.keys), self.batch)]

    async def _connect_once(self, stop: asyncio.Event) -> None:
        async with websockets.connect(self.url, additional_headers={"Authorization": f"Bearer {self.token}"},
                                      max_size=None, ping_interval=20) as ws:
            self.accepted, self.refusals = True, 0
            cap = MODE_CAP.get(self.mode)
            if cap and len(self.keys) > cap:
                log.warning("%d instruments exceed the %d-key cap for mode %s on one connection; "
                            "Upstox may refuse or drop the excess (shorten the list or split it)",
                            len(self.keys), cap, self.mode)
            for m in self._subscribe_msgs():
                await ws.send(m)                          # bytes -> binary frame, as the SDK does
            log.info("subscribed %d instruments in mode %s", len(self.keys), self.mode)
            self._last_frame = self.clock()
            aux = asyncio.create_task(self._housekeeping(ws, stop))
            aux.add_done_callback(self._housekeeping_ended)
            closer = asyncio.create_task(self._close_on_stop(ws, stop))
            try:
                async for msg in ws:
                    if stop.is_set():
                        break
                    if aux.done() and not aux.cancelled() and aux.exception() is not None:       # SCRUM-123: it died; ticks would pile up
                        log.error("restarting the housekeeping task (it died: %r)", aux.exception())
                        aux = asyncio.create_task(self._housekeeping(ws, stop))
                        aux.add_done_callback(self._housekeeping_ended)
                    if isinstance(msg, bytes):
                        self._last_frame = self.clock()
                        if self.dump_left > 0:                    # keep raw frames as real test fixtures
                            self.dump_dir.mkdir(parents=True, exist_ok=True)
                            (self.dump_dir / f"frame-{self._last_frame:%H%M%S}-{self.dump_left}.bin").write_bytes(msg)
                            self.dump_left -= 1
                        self.proc.handle(msg, self._last_frame)
                    else:
                        log.info("text frame from server: %s", msg[:200])
            finally:
                aux.cancel()
                closer.cancel()

    @staticmethod
    def _housekeeping_ended(task: asyncio.Task) -> None:
        """asyncio drops the exception of a task nobody awaits; say so, since this task flushes ticks and watches the feed."""
        if not task.cancelled() and task.exception() is not None:
            log.error("housekeeping task died: %r (ticks are no longer flushed and the silent-feed watchdog is off)", task.exception())

    @staticmethod
    async def _close_on_stop(ws, stop: asyncio.Event) -> None:
        await stop.wait()                                 # wake a receive loop that is waiting on a quiet feed
        await ws.close()

    async def _housekeeping(self, ws, stop: asyncio.Event) -> None:
        last_write = self.clock()
        while not stop.is_set():
            await asyncio.sleep(self.flush_s)
            now = self.clock()
            if (now - last_write).total_seconds() >= self.write_s:
                last_write = now
                try:
                    n = self.persist()
                except Exception:                              # noqa: BLE001 -- a failed flush must not end this loop
                    log.exception("flush failed; %d ticks are kept in memory and the next flush will retry", len(self.proc._ticks))
                else:
                    log.info("frames=%d ticks=%d ticks_written=%d policy_dropped=%d stale=%d future=%d quote_only=%d buffered=%d write_dropped=%d",
                             self.proc.frames, self.proc.ticks, n, self.proc.policy.dropped,
                             self.proc.dropped_stale, self.proc.dropped_future, self.proc.quote_only,
                             len(self.proc._ticks), self.write_dropped)
            if (now - self._last_frame).total_seconds() > self.stale_s:
                log.warning("no frames for %.0fs, reconnecting", (now - self._last_frame).total_seconds())
                await ws.close()
                return

    # -- reconnect loop ----------------------------------------------------
    async def run_session(self, stop: asyncio.Event) -> None:
        delay = 1.0
        while not stop.is_set():
            try:
                await self._connect_once(stop)
                delay = 1.0
            except websockets.exceptions.InvalidStatus as exc:
                code = exc.response.status_code
                if code in (401, 403):
                    self.refusals += 1
                    if not self.auth_retry_s or (self.refusals_max and not self.accepted and self.refusals >= self.refusals_max):
                        raise RuntimeError(refused_text(code)) from exc
                    log.error("%s; trying again in %.0fs", refused_text(code), self.auth_retry_s)
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=self.auth_retry_s)
                    except asyncio.TimeoutError:
                        pass
                    new = self.token_provider() if self.token_provider else self.token
                    if new and new != self.token:
                        log.info("picked up a new token")
                        self.token = new
                    continue
                log.error("handshake failed: HTTP %s", code)
            except (OSError, websockets.exceptions.WebSocketException) as exc:
                log.warning("connection lost: %r", exc)
            if stop.is_set():
                break
            log.info("reconnecting in %.0fs", delay)
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, 60.0)
        self.persist(final=True)


# ---------------------------------------------------------------------------
# Daily scheduling
# ---------------------------------------------------------------------------
def session_window(day: date) -> tuple[datetime, datetime]:
    return (datetime.combine(day, SESSION_OPEN_UTC) - START_EARLY,
            datetime.combine(day, SESSION_CLOSE_UTC) + STOP_LATE)


def next_window(now: datetime, holidays=frozenset()) -> tuple[datetime, datetime]:
    """Current or next session window: weekdays that are not in `holidays`."""
    d = now.date()
    while True:
        if d.weekday() < 5 and d not in holidays:
            start, end = session_window(d)
            if now < end:
                return start, end
        d += timedelta(days=1)


class _on_signals:
    """While active, SIGINT and SIGTERM call `callback` (Ctrl+C / systemctl stop).  The handlers are removed on exit: a handler
    left behind after the session made the process ignore SIGTERM while it waited for the next window, so every restart
    outside the session needed the 60 s stop timeout and a SIGKILL (SCRUM-118)."""

    def __init__(self, callback) -> None:
        self.callback, self.installed = callback, []

    def __enter__(self):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.callback)
                self.installed.append(sig)
            except (NotImplementedError, RuntimeError):      # non-main thread / Windows
                pass
        return self

    def __exit__(self, *exc) -> None:
        loop = asyncio.get_running_loop()
        for sig in self.installed:
            loop.remove_signal_handler(sig)


async def run_day(feed: UpstoxFeed, end: datetime) -> None:
    stop = asyncio.Event()

    async def stopper():
        await asyncio.sleep(max(0.0, (end - feed.clock()).total_seconds()))
        stop.set()
    t = asyncio.create_task(stopper())
    try:
        with _on_signals(stop.set):                      # save and compact on Ctrl+C / systemctl stop
            await feed.run_session(stop)
    finally:
        t.cancel()
    day = end.date()
    silent = feed.proc.silent_index_keys()
    if silent:
        log.warning("index keys that sent no frame this session (check the key names): %s", ", ".join(silent))
    rows = tick_store.compact_ticks_day(day, feed.lake_dir, feed.segment)
    log.info("session %s done: compacted %d ticks (every row of this feed's %s file)", day, rows, feed.segment or "folders")


async def run_forever(make_feed, once: bool = False) -> None:
    while True:
        now = utcnow()
        start, end = next_window(now, market_calendar.holidays()) if not once else (now, session_window(now.date())[1])
        if start > now:
            log.info("waiting for %s UTC", start)
            quit_ = asyncio.Event()
            with _on_signals(quit_.set):                 # stop at once while waiting; there is nothing to save
                try:
                    await asyncio.wait_for(quit_.wait(), timeout=(start - now).total_seconds())
                except asyncio.TimeoutError:
                    pass
            if quit_.is_set():
                log.info("stopped while waiting for the next session")
                return
            continue                                     # look again: a holiday may have been added to the calendar during the wait
        feed = make_feed()
        await run_day(feed, end)
        if once:
            if feed.refusals:                            # what was recorded is saved; the job must still show as failed (SCRUM-377)
                raise RuntimeError(f"the session ended while Upstox was refusing the connection ({feed.refusals} times in a row)")
            return


def current_token() -> str:
    """
    The token to use right now.  Re-reads .env every call (overriding what the process started with), so refreshing
    the token needs no restart.  UPSTOX_FEED_TOKEN (for example a long-lived extended token adopted by
    `auth check --adopt`) wins over the daily access token.
    """
    from dotenv import load_dotenv
    load_dotenv(ENV_FILE, override=True)
    return os.getenv("UPSTOX_FEED_TOKEN") or os.getenv("UPSTOX_ACCESS_TOKEN", "")


def start_sysmon(segment: str, env=None, logs_dir: Path | None = None, now: datetime | None = None):
    """With JARVIS_SYSMON=1, log CPU, memory, swap, disk and per-process use to logs/resources-<segment>-<date>.jsonl
    (every JARVIS_SYSMON_INTERVAL_S seconds, default 60).  Returns the running monitor, or None when off (SCRUM-109)."""
    env = os.environ if env is None else env
    if (env.get("JARVIS_SYSMON") or "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    from ..lake import LAKE_DIR, ROOT
    from ..sysmon import ResourceMonitor
    now = now or datetime.now(timezone.utc)
    out = (logs_dir or ROOT / "logs") / f"resources-{segment}-{now:%Y%m%d}.jsonl"
    mon = ResourceMonitor(out, float(env.get("JARVIS_SYSMON_INTERVAL_S") or 60), watch_paths=[LAKE_DIR, ROOT],
                          patterns=("data_layer.upstox.feed", "webapp", "uvicorn"))
    log.info("resource log: %s", out)
    return mon.start()


def stop_sysmon(mon) -> None:
    """Stop a monitor from start_sysmon and log its peaks."""
    if mon is None:
        return
    s = mon.stop()
    pk = s.get("peaks", {})
    log.info("resource summary: cpu avg %s%% peak %s%%, lowest available memory %s GB, swap peak %s GB, process rss peaks (MB) %s, "
             "lowest free disk (GB) %s", s.get("cpu_avg_pct"), pk.get("cpu_pct"), pk.get("mem_available_min_gb"), pk.get("swap_used_gb"),
             pk.get("process_rss_mb"), pk.get("disk_free_min_gb"))


def main() -> None:
    ap = argparse.ArgumentParser(description="Upstox v3 live feed collector (India)")
    ap.add_argument("--once", action="store_true", help="run one session now instead of daemon mode")
    ap.add_argument("--mode", choices=MODES, default="full")
    ap.add_argument("--segment", choices=["eq", "fo"], default="eq",
                    help="eq: the NSE equity universe; fo: the futures and options chosen by fo_instruments select")
    ap.add_argument("--fo-file", default=None, help="contract list for --segment fo (default data/fo_universe.csv)")
    ap.add_argument("--limit", type=int, default=None, help="subscribe only the first N universe symbols")
    ap.add_argument("--allow-stale-universe", action="store_true",
                    help="start the fo feed even when data/fo_universe.csv is not from today or has fewer expiries than "
                         "data/fo_watchlist.csv asks for (development only)")
    ap.add_argument("--dump-frames", type=int, default=0, metavar="N",
                    help="save the first N raw binary frames to logs/frames/ (test fixtures, market data only)")
    ap.add_argument("--url", default=FEED_URL)
    ap.add_argument("--tick-store", choices=[*tick_policy.MODES, "c", "b", "a"], default=None,
                    help="what to keep: full (every tick, default), throttle (one per symbol per interval), "
                         "changes (only when price, volume, quote or OI change); overrides JARVIS_TICK_STORE")
    ap.add_argument("--tick-min-interval", type=float, default=None, metavar="S", help="seconds for --tick-store throttle")
    ap.add_argument("--greeks", choices=tick_policy.GREEKS, default=None, help="option Greeks to keep (default all)")
    ap.add_argument("--greeks-decimals", type=int, default=None, metavar="N", help="round the Greeks to N digits")
    ap.add_argument("--ext-fields", action="store_true", default=None,
                    help="also store trade size, average price, book totals, previous close, auction fields and session "
                         "events (default off; or JARVIS_EXT_FIELDS=1)")
    ap.add_argument("--shard", default=None, metavar="I/N",
                    help="split the subscription list over N connections and take part I (SCRUM-194; e.g. two F&O processes with 1/2 and 2/2: "
                         "Upstox allows 2,000 instruments per connection in full mode and 5 connections on Plus)")
    ap.add_argument("--depth5", action="store_true", default=None,
                    help="also store order book levels 2 to 5 (full mode; default off; or JARVIS_DEPTH5=1; SCRUM-193)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_dotenv(ENV_FILE)
    closed = market_calendar.closed_today_line() if a.once else None
    if closed:                                          # a closed market sends the last prices at every connection: not a session
        log.info(closed)
        return
    policy_args = dict(mode=a.tick_store, min_interval_s=a.tick_min_interval, greeks=a.greeks, decimals=a.greeks_decimals)
    base = policy_from_env(a.segment)
    def new_policy() -> TickPolicy:
        return TickPolicy(**{**{"mode": base.mode, "min_interval_s": base.min_interval_s, "greeks": base.greeks,
                                "decimals": base.decimals}, **{k: v for k, v in policy_args.items() if v is not None}})
    log.info("tick storage: %s; order book levels 2-5: %s", new_policy().describe(), "on" if depth5_enabled(a.depth5, segment=a.segment) else "off")
    token = current_token()
    if not token and a.once:
        raise SystemExit("no token: set UPSTOX_ACCESS_TOKEN (see python -m data_layer.upstox.auth)")
    if not token:
        log.warning("no Upstox token yet: the daemon will keep retrying; run python -m data_layer.upstox.auth")
    shard, shards = parse_shard(a.shard)
    label = a.segment if shards == 1 else f"{a.segment}-{shard}of{shards}"

    listed: list[str] = []          # every symbol of the segment, on all connections: this one may hold only the next month's future

    def keys() -> dict[str, str]:
        everything = segment_key_map(a.segment, a.fo_file)
        if everything:              # an empty file keeps the last good list, as below
            listed[:] = everything.values()
        km = shard_keys(everything, shard, shards)
        km = dict(list(km.items())[: a.limit]) if a.limit else km
        cap = MODE_CAP.get(a.mode)
        if cap and len(km) > cap:
            log.error("%s: %d instruments exceed the %d-key cap of mode %s on one connection: split the list with --shard I/N",
                      label, len(km), cap, a.mode)
        return km

    if a.segment == "fo" and not a.fo_file:
        from .fo_instruments import check_universe
        check_universe(allow_stale=a.allow_stale_universe)
    key_map = keys()
    log.info("%s: %d instruments on this connection", label, len(key_map))
    if not key_map:
        raise SystemExit("no instruments to subscribe: " + ("run fo_instruments import and select" if a.segment == "fo"
                                                           else "no universe symbols with a usable ISIN"))

    def make() -> UpstoxFeed:
        # the subscription list is re-read at every session start, so a universe uploaded on the admin page takes
        # effect at the next open without a restart; a missing or empty file keeps the last good list
        nonlocal key_map
        try:
            fresh = keys()
        except (Exception, SystemExit) as exc:          # noqa: BLE001 -- never let a bad file stop the collector
            log.error("could not re-read the subscription list (%s); keeping %d instruments", exc, len(key_map))
            fresh = {}
        if fresh and fresh != key_map:
            log.info("subscription list changed: %d -> %d instruments", len(key_map), len(fresh))
            key_map = fresh
        acc = None
        if a.segment == "fo" and live_signals_enabled():
            from signals.options.stream import BookAccumulator, front_expiries
            acc = BookAccumulator(buckets=("1s", "10s", "1min"), front=front_expiries(listed, utcnow().date()))
        return UpstoxFeed(current_token(), key_map, url=a.url, mode=a.mode, dump_frames=a.dump_frames,
                          token_provider=current_token, auth_retry_s=60.0, refusals_max=5 if a.once else None,
                          policy=new_policy(), books=books,
                          ext=bool(a.ext_fields) or os.getenv("JARVIS_EXT_FIELDS", "").lower() in ("1", "true", "yes", "on"),
                          segment=a.segment, depth=depth5_enabled(a.depth5, segment=a.segment), book_signals=acc,
                          write_s=write_interval(), publisher=publisher)
    books = BookStore()
    publisher = None                                    # bound once for the life of the process; reconnects reuse it
    from data_layer import bus as _bus
    if _bus.bus_enabled():
        publisher = _bus.Publisher(f"ticks-{a.segment}-{shard}")
        log.info("publishing ticks on the bus as %s (%s)", publisher.name, _bus.endpoint(publisher.name))

    async def runner() -> None:
        server = await serve_books(books, port_for(a.segment, shard=shard))
        mon = start_sysmon(label)
        try:
            await run_forever(make, once=a.once)
        finally:
            stop_sysmon(mon)
            if server is not None:
                server.close()
    asyncio.run(runner())


if __name__ == "__main__":
    main()
