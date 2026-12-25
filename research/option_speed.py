"""
Do option trades need 1-second signals, or is 10 seconds enough? (SCRUM-381; the design, agreed on 25 Dec 2026 before any result was looked at, is
the ticket.)  Buying only.  The first study (research/cadence.py, SCRUM-364) could not settle this for options; this one asks 6 questions, on
sessions the first one never saw (from FIRST on), and can end with "10 s is enough".

  python -m research option-speed extract [--days D,D]                 ticks -> one file per session and index (research/cadence_tape.py)
  python -m research option-speed check --what stored --underlying U --days D,D,D    the 1 s values against the signal store
  python -m research option-speed check --what engine --underlying U --days D        the 10 s values against the engine run at 10 s (heavy)
  python -m research option-speed check --what random [--rehearse]     signals that know nothing: 1 s may not win
  python -m research option-speed check --what planted [--rehearse]    a signal with a known 1 s advantage is found, one worth 2 bp is not
  python -m research option-speed status
  python -m research option-speed width                                how wide the intervals are after 20 sessions, never which way they point
  python -m research option-speed run                                  once, and only after the four checks passed with this very code

Read-only on the lake and the store; it writes to <research dir>/option_speed/ and the session files to <research dir>/cadence/sessions/.
--rehearse runs a check on the sessions of the first study, with made-up signals only, and is not counted as passed.

Time is cut into blocks of 10 minutes per contract.  In each block each speed buys at most once: the first time its signal moves into its top fifth
(cut-offs from the 20 sessions before) while the option is within 1 % of the index.  Score of a trade, in bp of the option's price:

  mid 10 minutes after the decision - ask paid `delay` seconds after it - delta x (move of the front future from minute 1 to minute 10)

so what the index does in the first minute counts in full, and later index moves, which no 10 seconds of delay can earn, are taken out.  A session
is one number per question: the mean score of the 1 s trades less that of the 10 s trades, averaged over both indexes.

The verdict is given at four limits (LIMITS, owner), all read off one interval; DECIDES is the one that opens the result and decides on storage.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from research import cadence as cd, cadence_tape as tape
from research.cadence import UNDERLYINGS, Refused
from research.cadence_tape import NS, SessionData

FIRST = date(2026, 12, 24)                                   # the first session scored; earlier ones only give the cut-offs
HISTORY = cd.SESSIONS[-cd.MAX_BEFORE:]
SIGNALS = cd.OPT                                             # book_pressure, depth_features, fair_value_gap on the option's own row
SPEEDS = tape.CADENCES
FAST, SLOW = 1, 10                                           # the pair that decides
PAIRS = ((FAST, SLOW), (1, 5), (5, 10), (10, 60))            # the others are shown
DELAYS = cd.MAIN_DELAYS                                      # 2 s algorithmic, 30 s by hand
QUESTIONS = tuple((n, d) for n, _ in SIGNALS for d in DELAYS)
LIMITS = (10, 20, 50, 100)                                   # bp per trade: a gain below this is too small to matter
DECIDES = 10
SEED, LEVEL = 381, 0.90                                      # 5 % on each side, for the 6 questions together
LOOKS = (20, 40)                                             # sessions: opened at the first if the width allows an answer, else at the second
MAX_LOST = 15                                                # market minutes without a quote of the future, or of any option of the study
BLOCK = 600                                                  # seconds
MINUTE = 60                                                  # after this the index move is taken out
HORIZONS = (60, 600, 1800)
MAIN = 600
LAST = cd.LAST_ENTRY - 1800 * NS                             # every score then fits before the close
RATE = 0.065                                                 # for the delta only
MEASURES = ("score", "after_1_min", "after_30_min", "after_10_min_index_left_in", "after_30_min_index_left_in", "net_after_2_hours")
CHECKS = cd.CHECKS


# ---------------------------------------------------------------------------------------------- one trade
def expiry_ns(symbol: str) -> int:
    """The expiry in a contract's name (..._29_DEC_26), as the exchange's closing time of that day."""
    from signals.engine.state import EXPIRY_NS
    from signals.options.stream import MONTHS
    d, mon, yy = symbol.rsplit("_", 3)[1:]
    return pd.Timestamp(date(2000 + int(yy), MONTHS[mon], int(d))).value + EXPIRY_NS


def mid(q: tape.Quotes, at: np.ndarray) -> np.ndarray:
    b, a = cd.quote(q, at)
    return (b + a) / 2


def future_deltas(s: SessionData, wanted: dict) -> dict:
    """{contract: decision times} -> {contract: (sorted times, delta)}: what each option gains per point of the front future, by the quotes in force
    at the decision (Black-76; NaN where it has no volatility).  Solved for the whole session at once: many small solves cost far more."""
    from signals.engine.state import YEAR_NS
    wanted = {k: np.unique(np.concatenate(v)) for k, v in wanted.items()}
    wanted = {k: v for k, v in wanted.items() if len(v)}
    if not wanted:
        return {}
    at, n = np.concatenate(list(wanted.values())), [len(v) for v in wanted.values()]
    each = lambda f: np.repeat([f(k) for k in wanted], n)
    t, t_fut = (each(lambda k: expiry_ns(s.symbols[k])) - at) / YEAR_NS, (expiry_ns(s.symbols[0]) - at) / YEAR_NS
    fwd = mid(s.quotes[0], at) * np.exp(-RATE * (t_fut - t))
    price = np.nan_to_num(np.concatenate([mid(s.quotes[k], v) for k, v in wanted.items()]))
    d = tape._delta(price, fwd, each(lambda k: float(s.strike[k])), t, each(lambda k: bool(s.is_call[k])), RATE) * np.exp(-RATE * t_fut)
    return dict(zip(wanted, zip(wanted.values(), np.split(d, np.cumsum(n)[:-1]))))


def scores(s: SessionData, k: int, at: np.ndarray, delay: int, delta: np.ndarray) -> dict:
    """Every measure of buying option k on decisions `at`, in bp of the option's mid price at the fill."""
    q, fut, fill = s.quotes[k], s.quotes[0], at + delay * NS
    bid, ask = cd.quote(q, fill)
    price = (bid + ask) / 2
    raw = {h: mid(q, at + h * NS) - ask for h in HORIZONS}
    start = mid(fut, at + MINUTE * NS)
    out = {h: raw[h] - (delta * (mid(fut, at + h * NS) - start) if h > MINUTE else 0.0) for h in HORIZONS}
    close = pd.Timestamp(s.day).value + cd.CLOSE
    with np.errstate(divide="ignore", invalid="ignore"):
        bp = lambda x: 1e4 * x / price
        return {"score": bp(out[MAIN]), "after_1_min": bp(out[60]), "after_30_min": bp(out[1800]), "after_10_min_index_left_in": bp(raw[600]),
                "after_30_min_index_left_in": bp(raw[1800]), "ask": ask,
                "net_after_2_hours": cd.net(q, "opt", 1, fill, np.minimum(fill + cd.FULL * NS, close), float(s.lot[k]))}


def entries(t: np.ndarray, v: np.ndarray, top: float, s: SessionData, k: int) -> tuple:
    """(decision time, block) of the trades of one speed: the first move of the signal into its top fifth in each block, near the money."""
    if not len(t):
        return t, t
    day = pd.Timestamp(s.day).value
    with np.errstate(invalid="ignore"):
        inside = v > top
    fresh = np.r_[True, np.diff(t) > cd.STALE]
    e = t[inside & (fresh | ~np.r_[False, inside[:-1]])]
    e = e[(e >= day + cd.FROM) & (e <= day + LAST)]
    if len(e):
        e = e[cd.in_money(s, e, k)]
    block, first = np.unique((e - (day + cd.FROM) + k * 37 % BLOCK * NS) // (BLOCK * NS), return_index=True)        # contracts do not share their block edges
    return e[first], block


# ---------------------------------------------------------------------------------------------- one session
def gaps(s: SessionData) -> dict:
    """Market minutes without a valid quote: of the front future, and of any option of the study."""
    first = pd.Timestamp(s.day).value + cd.OPEN
    n = int((cd.CLOSE - cd.OPEN) // (60 * NS))

    def lost(ts):
        seen = np.zeros(n, dtype=bool)
        for t in ts:
            i = (t - first) // (60 * NS)
            seen[i[(i >= 0) & (i < n)]] = True
        return int(n - seen.sum())
    return {"future": lost([s.quotes[0].t]), "options": lost([q.t for q in s.quotes[1:]])}


def unusable(s: SessionData) -> str | None:
    """Why a session is left out (for both indexes), by the rule fixed in the design."""
    g = gaps(s)
    if not s.has_book:
        return f"{s.underlying}: no 5-level book"
    if max(g.values()) > MAX_LOST:
        return f"{s.underlying}: minutes without quotes: future {g['future']}, options {g['options']}"
    return None


class Study:
    """Feed it the sessions of one index in date order: earlier ones for the cut-offs, then those that count."""

    def __init__(self, speeds: tuple = SPEEDS):
        self.speeds, self.pairs = speeds, tuple(p for p in PAIRS if set(p) <= set(speeds))
        self.cut = cd.CutOffs()
        self.rows: list = []

    def add(self, s: SessionData, change=None, score: bool = True, bonus: dict | None = None) -> None:
        """`change` replaces the signals and `bonus` ({column: bp}) makes every FAST trade of a signal better by a known amount (the checks)."""
        change = change or (lambda kind, col, k, c, t, v: v)
        at = cd.moments(s)
        inside = {k: cd.in_money(s, at, k) for k in range(1, len(s.symbols))}
        use = [k for k, x in inside.items() if x.any() and len(s.quotes[k].t)]
        r = {"day": str(s.day), "underlying": s.underlying, "mean": {}, "trades": {}, "matched": {}}
        when = np.argsort(np.concatenate([at[inside[k]] for k in use]), kind="stable") if use else []
        taken: dict = {}                                                            # (signal, contract, speed) -> decisions, blocks
        for name, col in SIGNALS if use else ():
            rows = {(k, c): cd._changed(s, change, col, k, c) for k in use for c in self.speeds}
            tops = {c: self.cut.of((name, c)) for c in self.speeds}
            for c in self.speeds:
                self.cut.add((name, c), np.concatenate([cd.offered(*rows[k, c], at[inside[k]]) for k in use])[when])
            if not score:
                continue
            if any(x is None for x in tops.values()):
                raise Refused(f"{s.underlying} {s.day}: fewer than {cd.MIN_BEFORE} earlier sessions for the cut-offs")
            taken.update({(name, k, c): entries(*rows[k, c], tops[c][1], s, k) for k in use for c in self.speeds})
        if not score:
            return
        deltas = future_deltas(s, {k: [e for (_, j, _), (e, _) in taken.items() if j == k] for k in use})
        for name, col in SIGNALS if use else ():
            for d in DELAYS:
                got = {c: self._trades(s, {k: taken[name, k, c] for k in use}, deltas, d) for c in self.speeds}
                if bonus and col in bonus:
                    got[FAST]["score"] += bonus[col]
                for c in self.speeds:
                    r["mean"][name, d, c] = {m: _mean(got[c][m]) for m in MEASURES}
                    r["trades"][name, d, c] = int((~np.isnan(got[c]["score"])).sum())
                for a, b in self.pairs:
                    r["matched"][name, d, a, b] = _matched(got[a], got[b])
        self.rows.append(r)

    @staticmethod
    def _trades(s: SessionData, taken: dict, deltas: dict, d: int) -> dict:
        parts = []
        for k, (e, block) in taken.items():
            if len(e):
                t, delta = deltas[k]
                parts.append({**scores(s, k, e, d, delta[np.searchsorted(t, e)]), "id": k * 1000 + block})
        if not parts:
            return {m: np.empty(0) for m in (*MEASURES, "ask", "id")}
        return {m: np.concatenate([p[m] for p in parts]) for m in parts[0]}


def _mean(x: np.ndarray) -> float:
    x = x[~np.isnan(x)]
    return float(x.mean()) if len(x) else np.nan


def _matched(a: dict, b: dict) -> dict:
    """Blocks in which both speeds buy: what the faster one saves on the entry price; and the score of the trades only one takes."""
    _, i, j = np.intersect1d(a["id"], b["id"], return_indices=True)
    with np.errstate(divide="ignore", invalid="ignore"):
        saved = 1e4 * (b["ask"][j] - a["ask"][i]) / b["ask"][j]
    alone = lambda x, both: np.delete(x["score"], both)
    return {"entry_bp": _mean(saved), "both": len(i), "only_faster": len(a["id"]) - len(i), "only_slower": len(b["id"]) - len(j),
            "score_only_faster": _mean(alone(a, i)), "score_only_slower": _mean(alone(b, j))}


# ---------------------------------------------------------------------------------------------- intervals and verdicts
def table(rows: list, pair=(FAST, SLOW), measure: str = "score") -> np.ndarray:
    """[index, session, question]: the gain of the faster speed."""
    days = sorted({r["day"] for r in rows})
    out = np.full((len(UNDERLYINGS), len(days), len(QUESTIONS)), np.nan)
    for r in rows:
        out[UNDERLYINGS.index(r["underlying"]), days.index(r["day"])] = [r["mean"][n, d, pair[0]][measure] - r["mean"][n, d, pair[1]][measure]
                                                                        if (n, d, pair[0]) in r["mean"] else np.nan for n, d in QUESTIONS]
    return out


def _interval(rows: list, draws: int):
    x = table(rows)
    both = x.mean(axis=0)                                                           # a session counts when both indexes have it
    return x, both, *cd.simultaneous(both, draws, SEED, LEVEL)


def width(rows: list, draws: int = cd.DRAWS) -> dict:
    """How wide the intervals are, and at which limits they would give a clear answer (80 % chance if the speeds are equal).  Never the gains."""
    x, both, _, se, crit = _interval(rows, draws)
    half = crit * se
    need = (crit + cd.POWER_Z) * se
    enough = (~np.isnan(both)).sum(axis=0).min() >= LOOKS[0]
    return {"sessions": both.shape[0], "half_width_bp": {f"{n}, {d} s": round(float(h), 1) for (n, d), h in zip(QUESTIONS, half)},
            "answers_at": {str(m): bool(enough and np.all(need <= m)) for m in LIMITS}}


def verdict(lo: float, hi: float, agree: bool, limit: float) -> str:
    if hi < limit:
        return "10 s is enough"
    return "1 s is needed" if lo > 0 and agree else "not settled"


def judge(rows: list, draws: int = cd.DRAWS) -> list:
    """One line per question: the gain of 1 s over 10 s, its interval, and the verdict at each limit."""
    x, both, mean, se, crit = _interval(rows, draws)
    out = []
    for i, (n, d) in enumerate(QUESTIONS):
        line = {"signal": n, "delay": d, "for": DELAYS[d]}
        got = np.flatnonzero(~np.isnan(both[:, i]))
        if len(got) < cd.MIN_BEFORE or not np.isfinite(crit) or not se[i] > 0:
            out.append({**line, "sessions": len(got), "verdict": dict.fromkeys(map(str, LIMITS), "not settled")})
            continue
        h, y = len(got) // 2, both[got, i]
        per, parts = [float(x[u, got, i].mean()) for u in range(len(UNDERLYINGS))], [float(y[:h].mean()), float(y[h:].mean())]
        lo, hi = float(mean[i] - crit * se[i]), float(mean[i] + crit * se[i])
        agree = min(per) > 0 and min(parts) > 0
        out.append({**line, "sessions": len(got), "gain_bp": float(mean[i]), "low": lo, "high": hi, "per_index": per, "halves": parts,
                    "verdict": {str(m): verdict(lo, hi, agree, m) for m in LIMITS}})
    return out


def storage(lines: list, limit: int = DECIDES) -> dict:
    """What follows for the stored history of each signal (SCRUM-380), at one limit.  Live stays at 1 s in every case."""
    out = {}
    for n, _ in SIGNALS:
        v = [x["verdict"][str(limit)] for x in lines if x["signal"] == n]
        out[n] = "stays at 1 s" if "1 s is needed" in v else "can move to 10 s" if set(v) == {"10 s is enough"} else "stays at 1 s; the owner decides"
    return out


def shown(rows: list) -> dict:
    """Shown, deciding nothing: each speed's own results, the other pairs and measures, the entry price alone and the trades only one speed takes."""
    days = lambda f: _mean(pd.DataFrame([(r["day"], f(r)) for r in rows], columns=["day", "x"]).groupby("day")["x"].mean().to_numpy(dtype=float))
    own = [{"signal": n, "delay": d, "speed": c, "trades": int(sum(r["trades"][n, d, c] for r in rows)),
            **{m: round(days(lambda r: r["mean"][n, d, c][m]), 2) for m in MEASURES}} for n, d in QUESTIONS for c in SPEEDS]
    others = []
    for p in PAIRS:
        for m in MEASURES:
            if (p, m) == ((FAST, SLOW), "score"):
                continue
            x = table(rows, p, m).mean(axis=0)
            for i, (n, d) in enumerate(QUESTIONS):
                y = x[~np.isnan(x[:, i]), i]
                if len(y) > 1:
                    others.append({"signal": n, "delay": d, "faster": p[0], "slower": p[1], "measure": m, "gain_bp": round(float(y.mean()), 2),
                                   "standard_error": round(float(y.std(ddof=1) / len(y) ** 0.5), 2)})
    match = [{"signal": n, "delay": d, "faster": a, "slower": b, **{k: int(sum(r["matched"][n, d, a, b][k] for r in rows)) for k in ("both", "only_faster", "only_slower")},
              **{k: round(days(lambda r: r["matched"][n, d, a, b][k]), 2) for k in ("entry_bp", "score_only_faster", "score_only_slower")}}
             for n, d in QUESTIONS for a, b in PAIRS]
    return {"own": own, "other_comparisons": others, "same_block": match}


# ---------------------------------------------------------------------------------------------- files and sessions
def folder() -> Path:
    from research.tools import research_dir
    return research_dir() / "option_speed"


def study_stamp() -> str:
    """The code a check vouches for: a changed line asks for the checks again."""
    h = hashlib.sha256()
    for n in ("cadence.py", "cadence_tape.py", "option_speed.py"):
        h.update((Path(__file__).parent / n).read_bytes())
    return h.hexdigest()[:16]


def _read(name: str) -> dict:
    f = folder() / name
    return json.loads(f.read_text()) if f.exists() else {}


def _write(name: str, doc: dict) -> None:
    f = folder() / name
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1, default=str))
    tmp.replace(f)


def calendar(lake, until: date | None = None) -> list:
    """The NSE sessions from FIRST to yesterday."""
    from data_layer.market_calendar import holidays, load, session_days, utc_today
    until = until or utc_today() - timedelta(days=1)
    closed = holidays(Path(lake))
    return [d for d in session_days(FIRST, until, load(Path(lake))) if d not in closed]


def _have(underlying: str, day: date) -> bool:
    f = cd.session_file(underlying, day)
    return f.exists() and tape.stamp_of(f) == cd.tape_stamp()


def _notes(underlying: str) -> str:
    return f"sessions_{underlying}.json"                                           # one each: both indexes may be extracted at the same time


def sessions(lake) -> dict:
    """{"usable", "left_out", "missing"} in date order.  A day is left out for both indexes; a missing one has not been extracted yet."""
    notes, stamp = {k: v for u in UNDERLYINGS for k, v in _read(_notes(u)).items()}, cd.tape_stamp()
    out = {"usable": [], "left_out": {}, "missing": []}
    for d in calendar(lake):
        why = [notes.get(f"{u} {d}", {}) for u in UNDERLYINGS]
        if any(w.get("code") != stamp for w in why) or any(w["left_out"] is None and not _have(u, d) for u, w in zip(UNDERLYINGS, why)):
            out["missing"].append(d)
        elif any(w["left_out"] for w in why):
            out["left_out"][str(d)] = "; ".join(w["left_out"] for w in why if w["left_out"])
        else:
            out["usable"].append(d)
    return out


def _look(lake, n: int) -> list:
    """The first n sessions that count; refused while there are fewer, or while an earlier day has not been extracted."""
    got = sessions(lake)
    days = got["usable"][:n]
    if len(days) < n:
        raise Refused(f"{len(days)} of {n} sessions are ready" + (f"; not extracted yet: {', '.join(map(str, got['missing'][:5]))}" if got["missing"] else ""))
    early = [d for d in got["missing"] if d < days[-1]]
    if early:
        raise Refused(f"not extracted yet: {', '.join(map(str, early))}; run `option-speed extract` first")
    return days


def extract(lake, underlyings, days: list, log=print) -> dict:
    """The missing files of the history and of the new sessions.  A day without usable ticks is noted with its reason and tried again next time."""
    from signals.lakeio import read_contracts, read_rates
    stamp, done = cd.tape_stamp(), []
    rates = read_rates(Path(lake))
    for u in underlyings:
        contracts, notes = read_contracts(Path(lake), u), _read(_notes(u))
        for d in days:
            key, note = f"{u} {d}", None
            if _have(u, d) and (d < FIRST or notes.get(key, {}).get("code") == stamp):
                continue
            t0 = datetime.now()
            if _have(u, d):
                s = tape.load(cd.session_file(u, d))
            else:
                try:
                    s = tape.session(lake, u, d, contracts=contracts, rates=rates)
                except (FileNotFoundError, ValueError) as exc:
                    if d < FIRST:
                        raise
                    s, note = None, f"{u}: {exc}"
                else:
                    tape.save(s, cd.session_file(u, d), stamp)
            note = note or unusable(s)
            if d >= FIRST:
                notes[key] = {"left_out": note, "code": stamp}
                _write(_notes(u), notes)
            done.append({"session": key, "left_out": note if d >= FIRST else None, "seconds": round((datetime.now() - t0).total_seconds())})
            log(f"option-speed extract: {done[-1]}")
    got = sessions(lake)
    return {"made": done, "usable": len(got["usable"]), "left_out": got["left_out"], "missing": [str(d) for d in got["missing"]]}


def _loaded(underlying: str, day: date) -> SessionData:
    if not _have(underlying, day):
        raise Refused(f"{underlying} {day}: no session file made by this code; run `option-speed extract` first")
    return tape.load(cd.session_file(underlying, day))


def _studies(history, days, changes: list, bonus: dict | None = None, log=None, speeds: tuple = SPEEDS) -> list:
    """The rows of one Study per change; every session is read once."""
    out = [[] for _ in changes]
    for u in UNDERLYINGS:
        st = [Study(speeds) for _ in changes]
        for d in (*history, *days):
            s = _loaded(u, d)
            for x, c in zip(st, changes):
                x.add(s, c(s) if c else None, d in days, bonus)
            if log:
                log(f"option-speed: {u} {d}")
        for o, x in zip(out, st):
            o += x.rows
    return out


# ---------------------------------------------------------------------------------------------- the four checks
def _record(what: str, out: dict) -> dict:
    out = {**out, "code": study_stamp(), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    c = _read("checks.json")
    if what in ("stored", "engine"):                                               # several sessions, each its own line
        old = c.get(what, {})
        out["sessions"] = {**(old.get("sessions", {}) if old.get("code") == out["code"] else {}), **out["sessions"]}
        need = {"stored": 3, "engine": 1}[what]
        per = {u: sum(k.startswith(u + " ") and v["passed"] for k, v in out["sessions"].items()) for u in UNDERLYINGS}
        out["passed"] = min(per.values()) >= need and all(v["passed"] for v in out["sessions"].values())
    c[what] = out
    _write("checks.json", c)
    return out


SOURCES = {f"{sid}.{col} (opt)": (sid, col) for sid, col in (cd.SOURCES["opt", c] for _, c in SIGNALS)}


def stored_rows(store, underlying: str, day: date, symbols: list) -> dict:
    """The stored 1 s rows of the three signals, in the version the store holds now."""
    from backtester.data import _layer_files, _version_dir
    out = {}
    for sid, col in SOURCES.values():
        v = _version_dir(Path(store), sid)
        f = _layer_files(v, "intraday/bucket=1s", underlying, day, day).get(day) if v is not None else None
        if f is not None:
            out[sid] = pd.read_parquet(f, columns=["known_at", "symbol", col], filters=[("symbol", "in", symbols)])
    return out


def check_values(what: str, lake, store, underlying: str, days: list) -> dict:
    lines = {}
    for d in days:
        s = _loaded(underlying, d)
        frames = stored_rows(store, underlying, d, s.symbols) if what == "stored" else cd.engine_rows(lake, underlying, d, "10s", s.symbols)
        none = sorted({sid for sid, _ in SOURCES.values()} - set(frames))
        if none and what == "stored":                                              # says nothing about the values: fair_value_gap v3 is stored from 28 Dec 2026 on
            raise Refused(f"{underlying} {d}: the store has no rows of {', '.join(none)} in its current version; take another session")
        got = cd.agreement(s, FAST if what == "stored" else SLOW, frames)
        got = {k: got.get(k, {"passed": False}) for k in SOURCES}
        lines[f"{underlying} {d}"] = {"passed": all(x["passed"] for x in got.values()), "columns": got}
    return _record(what, {"sessions": lines})


def _span(lake, rehearse: bool) -> tuple:
    """(history, sessions scored) of a check: the study's own, or, to rehearse, the first study's."""
    if rehearse:
        return cd.SESSIONS[:-LOOKS[0]], cd.SESSIONS[-LOOKS[0]:]
    return HISTORY, _look(lake, LOOKS[0])


def check_random(lake, runs: int = 20, rehearse: bool = False, log=None) -> dict:
    """On signals that know nothing: "1 s is needed" in at most 3 runs of 20, at any limit, and "10 s is enough" for most questions."""
    history, days = _span(lake, rehearse)
    got = _studies(history, days, [lambda s, i=i: cd.random_values(3000 + i, s) for i in range(runs)], log=log, speeds=(FAST, SLOW))
    lines = [judge(r, draws=2000) for r in got]
    wrong = sum(any("1 s is needed" in x["verdict"].values() for x in v) for v in lines)
    enough = {str(m): round(float(np.mean([x["verdict"][str(m)] == "10 s is enough" for v in lines for x in v])), 3) for m in LIMITS}
    limit = max(1, round(0.15 * runs))
    out = {"runs": runs, "sessions": len(days), "runs_with_a_false_win": wrong, "allowed": limit, "share_10_s_is_enough": enough,
           "half_width_bp": round(float(np.median([(x["high"] - x["low"]) / 2 for v in lines for x in v if "low" in x])), 1),
           "passed": wrong <= limit and enough[str(DECIDES)] > 0.5}
    return {**out, "rehearsal": True} if rehearse else _record("random", out)


PLANTED, SMALL = "buy_edge", {"depth_imb": 2.0}
NEWS_HOLDS = 30                                              # seconds


def planted_values(seed: int, s: SessionData):
    """PLANTED becomes news: the largest move from 2 to 12 seconds ahead seen in the last NEWS_HOLDS seconds, so both speeds act on the same news and
    the slower one after part of the move.  (The move itself, without the hold, is no 1 s advantage: 1 s would buy at the first weak sign of it, 10 s
    at a stronger one.)  The other signals know nothing."""
    other, news = cd.random_values(seed, s), {}
    first, n = pd.Timestamp(s.day).value + cd.OPEN - 900 * NS, int((cd.CLOSE - cd.OPEN) // NS) + 1801

    def change(kind, col, k, c, t, v):
        if col != PLANTED:
            return other(kind, col, k, c, t, v)
        if k not in news:
            grid = first + np.arange(n) * NS
            a, b = (mid(s.quotes[k], grid + x * NS) for x in (2, 12))
            move = np.nan_to_num(b / a - 1) + np.random.default_rng([seed, k]).normal(0, 1e-7, n)
            news[k] = np.lib.stride_tricks.sliding_window_view(np.r_[np.full(NEWS_HOLDS - 1, -1.0), move], NEWS_HOLDS).max(axis=1)
        return news[k][np.clip((t - first) // NS, 0, n - 1)]
    return change


def check_planted(lake, rehearse: bool = False, log=None) -> dict:
    """A signal that knows of a move 2 to 12 seconds ahead must be called "1 s is needed" at the 2 s delay; one whose 1 s trades are better by
    2 bp must not, and the third signal knows nothing."""
    history, days = _span(lake, rehearse)
    lines = judge(_studies(history, days, [lambda s: planted_values(4000, s)], SMALL, log, (FAST, SLOW))[0])
    name = {c: n for n, c in SIGNALS}[PLANTED]
    needed = {(x["signal"], x["delay"]) for x in lines if x["verdict"][str(DECIDES)] == "1 s is needed"}
    others = sorted({n for n, _ in needed} - {name})
    out = {"sessions": len(days), "found": (name, 2) in needed, "planted_gain_bp": next(x.get("gain_bp") for x in lines if (x["signal"], x["delay"]) == (name, 2)),
           "others_called": others, "passed": (name, 2) in needed and not others}
    return {**out, "rehearsal": True} if rehearse else _record("planted", out)


# ---------------------------------------------------------------------------------------------- opening the result
def _checks() -> dict:
    c, stamp = _read("checks.json"), study_stamp()
    return {n: "not run" if n not in c else "made with other code: run it again" if c[n]["code"] != stamp else "passed" if c[n]["passed"] else
            "not passed yet" for n in CHECKS}


def status(lake) -> dict:
    got = sessions(lake)
    f = folder() / "result.json"
    return {"sessions_ready": len(got["usable"]), "needed": LOOKS[0], "or_if_too_wide": LOOKS[1], "left_out": got["left_out"],
            "not_extracted": [str(d) for d in got["missing"]], "history_missing": sum(not _have(u, d) for u in UNDERLYINGS for d in HISTORY),
            "checks": _checks(), "limits_bp": LIMITS, "deciding_limit_bp": DECIDES, "code": study_stamp(), "result": str(f) if f.exists() else None}


def widths(lake, log=None) -> dict:
    """The width at the first look, without the gains."""
    return width(_studies(HISTORY, _look(lake, LOOKS[0]), [None], log=log, speeds=(FAST, SLOW))[0])


def already_seen(log=None) -> dict:
    """The same numbers on the sessions of the first study, computed only when the result opens.  They decide nothing: those sessions were looked at
    before this study was designed.  An unreadable old file must not keep the result closed."""
    history, days = cd.SESSIONS[:cd.MIN_BEFORE], cd.SESSIONS[cd.MIN_BEFORE:]
    try:
        rows = _studies(history, days, [None], log=log)[0]
    except Refused as exc:
        return {"not_shown": str(exc)}
    return {"note": "sessions of the first study, seen before: decides nothing", "sessions": [str(d) for d in days],
            "gains": [{k: v for k, v in x.items() if k != "verdict"} for x in judge(rows)], "shown": shown(rows)}


def run(lake, log=None) -> dict:
    """The study, once: on the first 20 sessions if their width allows an answer at the deciding limit, else on the first 40."""
    f = folder() / "result.json"
    if f.exists():
        raise Refused(f"the study has been run: {f}.  A second run with anything changed is a new study and needs the owner's OK")
    bad = {k: v for k, v in _checks().items() if v != "passed"}
    if bad:
        raise Refused(f"the result stays closed: checks {bad}")
    first = _look(lake, LOOKS[0])
    w = width(_studies(HISTORY, first, [None], log=log, speeds=(FAST, SLOW))[0])
    days = first
    if not w["answers_at"][str(DECIDES)]:
        try:
            days = _look(lake, LOOKS[1])
        except Refused as exc:
            raise Refused(f"the result stays closed: too noisy for an answer at {DECIDES} bp after {LOOKS[0]} sessions ({w['half_width_bp']}); it opens "
                          f"at {LOOKS[1]}: {exc}") from None
    rows = _studies(HISTORY, days, [None], log=log)[0]
    lines = judge(rows)
    out = {"ticket": "SCRUM-381", "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "code": study_stamp(), "seed": SEED, "buying_only": True,
           "sessions": sorted({r["day"] for r in rows}), "left_out": sessions(lake)["left_out"], "limits_bp": LIMITS, "deciding_limit_bp": DECIDES,
           "width_at_first_look": w, "main": lines, "storage": storage(lines), "storage_at_each_limit": {str(m): storage(lines, m) for m in LIMITS},
           "shown": shown(rows), "already_seen": already_seen(log)}
    _write("result.json", out)
    from research.tools import journal_path
    with journal_path().open("a") as fh:
        fh.write(f"\n## {out['at'][:10]} option speed study (SCRUM-381)\nOne study of {len(lines)} questions named in advance, over {len(out['sessions'])} "
                 f"sessions from {FIRST}, judged at {', '.join(map(str, LIMITS))} bp; no strategy backtest.  Result: {f}\n")
    return {"result": str(f), "main": lines, "storage": out["storage"]}


def _days(text: str | None, lake) -> list:
    from backtester import testset
    if not text:
        return [*HISTORY, *calendar(lake)]
    days, known = [date.fromisoformat(x.strip()) for x in text.split(",") if x.strip()], {*HISTORY, *calendar(lake)}
    for d in days:
        testset.check(d, d)                                                       # the sealed test set is refused before anything else
        if d not in known:
            raise Refused(f"{d} is not a session of the study: it takes the finished sessions from {FIRST} on, and the {len(HISTORY)} before for the cut-offs")
    return days


def command(a) -> dict:
    """`python -m research option-speed ...` (research/__main__.py)."""
    if os.getenv("JARVIS_AGENT_RUN"):
        raise Refused("the option speed study is the owner's: the research agent does not run it")
    from data_layer.lake import LAKE_DIR
    lake = Path(a.lake or os.getenv("JARVIS_LAKE") or LAKE_DIR)
    if a.action == "status":
        return status(lake)
    from research import tools
    tools.market_hours_guard()
    store = Path(a.store or os.getenv("JARVIS_SIGNAL_STORE") or "store")
    import sys
    log = lambda m: print(m, file=sys.stderr, flush=True)
    if a.action == "run":
        return run(lake, log)
    if a.action == "width":
        return widths(lake, log)
    us = [u.strip() for u in a.underlying.split(",") if u.strip()] if a.underlying else list(UNDERLYINGS)
    if set(us) - set(UNDERLYINGS):
        raise Refused(f"--underlying: {' or '.join(UNDERLYINGS)}")
    if a.action == "extract":
        return extract(lake, us, _days(a.days, lake), log)
    if a.what in ("stored", "engine"):
        days = _days(a.days, lake) if a.days else []
        if len(us) != 1 or not days or min(days) < FIRST:
            raise Refused(f"check --what {a.what} needs --underlying (one) and --days, from {FIRST} on")
        return check_values(a.what, lake, store, us[0], days)
    if a.what == "random":
        return check_random(lake, a.runs, a.rehearse, log)
    if a.what == "planted":
        return check_planted(lake, a.rehearse, log)
    raise Refused(f"check needs --what, one of {', '.join(CHECKS)}")
