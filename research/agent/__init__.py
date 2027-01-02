"""
The weekly research agent (SCRUM-224): `python -m research agent-run`, from cron on Saturdays.

It runs Claude Code headless (`claude -p`) on the owner's plan (CLAUDE_CODE_OAUTH_TOKEN, made with `claude setup-token`, in .env), with:
  - one tool: the shell, and in it only `python -m research ...` (settings.json here; every other tool is refused, MCP servers are off);
  - a turn cap (--max-turns) and a wall-time cap (the process group is killed), which also ends the run before the next market session;
  - a working folder of its own, <research dir>/runs/<run id>/, and an environment of only what the tools need (no broker tokens).

The agent's answer is a JSON block in one of its messages.  The CLI streams every message (--output-format stream-json) and the harness reads
them all: the answer is the last block of the right kind in any message, not only the final one (5 Dec 2026, SCRUM-249: a background task that
ended after the answer woke the agent for one more turn, a recap, and the answer in the earlier message was lost).  Background tasks are off
and the shell's timeouts are long, so a slow research command runs in the foreground inside the run's own wall-time cap.  The harness checks it (research.tools.validate: every
cited trial exists, belongs to the proposal's settings, and every quoted number matches the trial log) and writes, in the run folder:
  recommendation.json   the agent's answer plus the harness's verdict (valid, errors, and per proposal: promotable from the log's walk-forward)
  recommendation.md     the same for a person
  meta.json             outcome, exit code, turns, duration and tokens over the whole run (every result event), the caps
  transcript.jsonl      every event the CLI streamed (the agent's messages, its commands and their output), for auditing the run
  claude.json, stderr.log   the CLI's last result event and its stderr
and appends an entry to the journal (<research dir>/journal.md), which the next run reads.  No file it writes contains the token.

Survey mode (SCRUM-237, `--mode survey`): the first pass, once, up to 150 turns.  Before the agent starts, the harness runs the audit, the screen
(both tracks) and the evidence update itself (prepare(): deterministic, no tokens), so the agent reads compact cached summaries.  The brief is
survey.md; the answer is the initial report (data to capture, signals to retune, ranked hypotheses, three to five seed strategies), checked by
research.tools.validate_report and written as report.json and report.md.  Same allow-list, caps, lock and redaction as the weekly run.

Campaign mode (SCRUM-239, research/campaign.py): one iteration of a campaign, up to 40 turns.  The brief is campaign.md with the campaign's
compact state (campaign.json: hypothesis backlog, what was tried, best results, open questions) in it; the answer is the weekly recommendation
plus the updated backlog, checked by research.tools.validate_iteration and written as iteration.json and iteration.md.  A CLI that stops on a
usage or rate limit gives outcome "limited" (with the reset time when the CLI printed one), so the campaign can pause and resume later.

Before anything starts, the harness checks there is data to research (data_check, SCRUM-250): some signal must cover at least one walk-forward
window (12 months of training, 3 of validation) of Track 1 in the signal store.  Without it the run is refused with outcome "no-data" (meta.json
and a journal line in its run folder, Claude never started): on 5 Dec 2026 the first VPS run spent 16 minutes finding out that the signal
history backfill had never run.  `--allow-thin-data` runs anyway.

Exit codes: 0 a valid answer (an empty one included), 1 no answer or an invalid one, 2 refused (market session, no token, another run, no
data), 3 the CLI failed or ran out of time.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import time as _time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from research import tools

HERE = Path(__file__).resolve().parent
PROMPT = HERE / "prompt.md"
SURVEY = HERE / "survey.md"
CAMPAIGN = HERE / "campaign.md"
SETTINGS = HERE / "settings.json"
ALLOWED = "Bash(python -m research *)"
DENIED = ("Read", "Write", "Edit", "NotebookEdit", "Glob", "Grep", "WebFetch", "WebSearch", "Agent", "Task")
TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
MODEL = "JARVIS_AGENT_MODEL"                                     # the Claude model every run asks for (SCRUM-360); the owner sets it in .env
MAX_TURNS = 150                                              # owner, 15 Dec 2026 (SCRUM-343): longer weekly runs and a larger budget
MAX_MINUTES = 360
MAX_COST_USD = 5.0                                           # the weekly run stops cleanly here (the CLI's --max-budget-usd)
MODES = {"weekly": {"brief": PROMPT, "max_turns": MAX_TURNS, "max_minutes": MAX_MINUTES, "max_cost_usd": MAX_COST_USD, "answer": "recommendation",
                    "key": "proposals"},
         "survey": {"brief": SURVEY, "max_turns": 150, "max_minutes": 360, "max_cost_usd": None, "answer": "report", "key": "hypotheses"},
         "campaign": {"brief": CAMPAIGN, "max_turns": 40, "max_minutes": 75, "max_cost_usd": None, "answer": "iteration", "key": "backlog"}}
RETRY_GRACE = timedelta(minutes=2)                            # after a usage limit resets, wait this much longer before the one retry
RETRY_WITHIN = timedelta(hours=6)                             # a reset further away than this is not waited for
NO_RESET_WAIT = timedelta(minutes=60)                         # the wait when the limit message gives no reset time
# For the CLI (also in settings.json): no background tasks (a task that ends after the answer wakes the agent again, SCRUM-249), and a shell
# timeout long enough for a walk-forward (the default is 2 minutes); the run's own wall-time cap still bounds everything.
CLI_ENV = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1", "BASH_DEFAULT_TIMEOUT_MS": str(30 * 60_000), "BASH_MAX_TIMEOUT_MS": str(60 * 60_000)}
LIMITED = re.compile(r"usage[ _]limit|hit your [\w -]{1,20}limit|rate[ _-]?limit|too many requests|\b429\b|overloaded", re.I)
RESET_AT = re.compile(r"limit[^|\n]{0,80}\|(\d{10})\b")
RESET_CLOCK = re.compile(r"\bresets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(([\w/+-]+)\)", re.I)       # "resets 11:20pm (UTC)"
SESSION_OPEN = (3, 40)                                        # UTC: the box's heavy-work curfew starts here on weekdays
PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
            "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "JARVIS_LAKE", "JARVIS_SIGNAL_STORE", "JARVIS_RESEARCH_DIR", "JARVIS_TEST_SET_FILE", "JARVIS_HOLDOUT_FILE")
EXAMPLE = tools.REPO / "backtester" / "examples" / "fut_noise_breakout.toml"
OPTION_EXAMPLE = tools.REPO / "backtester" / "examples" / "opt_call_up_2h.toml"


class Refused(tools.Refused):
    pass


# ---------------------------------------------------------------------------------------------- setup
CLAUDE_HOMES = (".local/bin/claude", ".claude/local/claude")    # where the Claude Code installers put it, under HOME; cron's PATH has neither


def find_claude(name: str = "claude") -> str | None:
    """The Claude Code executable to start: a path as given; a name found on PATH; else, for `claude`, the installers' places under HOME
    (5 Dec 2026, VPS: ~/.local/bin/claude, and cron's PATH is .venv/bin:/usr/local/bin:/usr/bin:/bin).  None when none is there."""
    if os.sep in name:
        return name
    hit = shutil.which(name)
    if hit or name != "claude":
        return hit
    return next((str(p) for p in (Path.home() / rel for rel in CLAUDE_HOMES) if p.is_file() and os.access(p, os.X_OK)), None)


def token() -> str | None:
    """The plan token: the environment first, then .env (read, not loaded: nothing else from .env reaches the agent)."""
    return os.getenv(TOKEN) or _dotenv(TOKEN)


def _dotenv(name: str) -> str | None:
    from dotenv import dotenv_values
    from data_layer import lake
    return dotenv_values(lake.ENV_FILE).get(name) if Path(lake.ENV_FILE).exists() else None


def pinned_model() -> str | None:
    """The model to ask for: the environment first (set but empty: none), then .env.  None: the CLI's own default, which can change unnoticed."""
    v = os.environ[MODEL] if MODEL in os.environ else _dotenv(MODEL)
    return (v or "").strip() or None


def minutes_until_session(now: datetime) -> float:
    """Minutes from `now` (UTC) to the next weekday 03:40 UTC."""
    t = now.replace(hour=SESSION_OPEN[0], minute=SESSION_OPEN[1], second=0, microsecond=0)
    if t <= now:
        t += timedelta(days=1)
    while t.weekday() >= 5:
        t += timedelta(days=1)
    return (t - now).total_seconds() / 60


def new_run_id(now: datetime, mode: str = "weekly") -> str:
    base = now.date().isoformat() + ("-survey" if mode == "survey" else "")
    runs = tools.research_dir() / "runs"
    if not (runs / base).exists():
        return base
    n = 2
    while (runs / f"{base}-{n}").exists():
        n += 1
    return f"{base}-{n}"


def last_next(before: str | None = None) -> str:
    """The `next` of the newest earlier weekly run that left an answer (SCRUM-342: the brief tells the agent to test it first)."""
    best = None
    base = tools.research_dir() / "runs"
    for f in base.glob("*/recommendation.json") if base.is_dir() else []:
        if f.parent.name == before:
            continue
        try:
            rec = json.loads(f.read_text())
            meta = json.loads((f.parent / "meta.json").read_text()) if (f.parent / "meta.json").exists() else {}
        except ValueError:
            continue
        if meta.get("mode", "weekly") == "weekly" and isinstance(rec.get("next"), str) and rec["next"].strip():
            key = str(meta.get("started") or f.parent.name)
            if best is None or key > best[0]:
                best = (key, f.parent.name, rec["next"].strip())
    return f"{best[2]} (run {best[1]})" if best else "none: this is the first run with an answer"


def prompt(run_id: str, max_turns: int, mode: str = "weekly", extra: dict | None = None) -> str:
    from backtester import spec
    ex = spec.load_dict(EXAMPLE)
    ts = tools.testset.load()
    values = {"run_id": run_id, "wf_budget": str(tools.WF_BUDGET), "from": "2024-01-01", "to": str(tools.default_end(date(2024, 1, 1))),
              "test_set": f"{ts.start} to {ts.end}" if ts else "none declared", "test_start": str(ts.start) if ts else "the test set",
              "track2_from": str(tools.testset.TRACK2_FROM), "max_turns": str(max_turns), "strategy_schema": spec.__doc__.strip(),
              "example": json.dumps(ex, indent=1), "example_grid": json.dumps({"exit.stop_loss_pct": [0.003, 0.004, 0.006]}),
              "underlyings": ", ".join(underlyings()), "opt_budget": str(tools.OPT_BUDGET), "iteration": "1", "iterations": "1", "patience": "2",
              "campaign_state": "{}", "last_next": last_next(run_id) if mode == "weekly" else "",
              "option_example": json.dumps(spec.load_dict(OPTION_EXAMPLE), indent=1) if mode == "weekly" else "", **(extra or {})}
    text = MODES[mode]["brief"].read_text()
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v)
    return text


def underlyings() -> list:
    from research.evidence import env_underlyings
    return env_underlyings()


def prepare(log=None) -> dict:
    """The survey's deterministic first step: audit, screen (Track 1 and Track 2) and the evidence update per underlying, cached under the
    research folder.  A step that fails is recorded and the run goes on: the agent reads what exists."""
    from data_layer.lake import LAKE_DIR
    lake = Path(os.getenv("JARVIS_LAKE") or LAKE_DIR)
    store = Path(os.getenv("JARVIS_SIGNAL_STORE") or "store")
    out: dict = {}
    for u in underlyings():
        steps = {"audit": lambda: tools.survey("audit", lake, store, u, date(2024, 1, 1), None),
                 "screen_track1": lambda: tools.survey("screen", lake, store, u, date(2024, 1, 1), None),
                 "screen_track2": lambda: tools.survey("screen", lake, store, u, tools.testset.TRACK2_FROM, None),
                 "evidence": lambda: tools.evidence(lake, store, u)}
        for name, fn in steps.items():
            t0 = _time.monotonic()
            try:
                r = fn()
                out[f"{u}.{name}"] = {"ok": True, "seconds": round(_time.monotonic() - t0, 1),
                                      **{k: r.get(k) for k in ("folder", "cached", "tests", "significant_q05", "rows", "file") if k in r}}
            except Exception as exc:                                  # noqa: BLE001 -- recorded; the agent works with what exists
                out[f"{u}.{name}"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
            if log:
                log(f"{u}.{name}: {out[f'{u}.{name}']}")
    return out


def command(claude: str, max_turns: int, max_cost_usd: float | None = None, model: str | None = None) -> list:
    cap = ["--max-budget-usd", f"{max_cost_usd:g}"] if max_cost_usd else []
    return [claude, "-p", "--output-format", "stream-json", "--verbose", "--max-turns", str(max_turns), *cap,
            *(["--model", model] if model else []), "--permission-mode", "dontAsk",
            "--settings", str(SETTINGS), "--allowedTools", ALLOWED, "--disallowedTools", ",".join(DENIED),
            "--strict-mcp-config", "--no-session-persistence"]


def lake_and_store() -> tuple:
    """The lake and the signal store the research tools read, as absolute paths: the agent's commands run in its own folder, where a relative
    default ("store") would point at nothing."""
    from data_layer.lake import LAKE_DIR
    return (Path(os.getenv("JARVIS_LAKE") or LAKE_DIR).resolve(), Path(os.getenv("JARVIS_SIGNAL_STORE") or "store").resolve())


def data_check(underlyings_: list | None = None, d0: date = date(2024, 1, 1)) -> dict:
    """Is there anything to research?  For each underlying and registered signal, the days its newest version has in Track 1 (from d0 to the
    day before the test set; folder listings only, no data read): ok when some signal's days hold at least one walk-forward window.  Only the
    days a signal can have count (signals.eligibility, the coverage report's definition, SCRUM-296): a basket signal's days before the index
    weights exist are not history.  Returns {"ok", "detail", "best": {"underlying", "signal", "days", "windows"} or None, "range", "store",
    "eligible": {signal: first day it can have, when after d0}, "not_available": [signals with no day it can have in the range]}."""
    from backtester.walkforward import windows
    from signals import catalogue as _registered                      # noqa: F401 -- registers every signal
    from signals.eligibility import eligible_from
    from signals.framework import specs
    _, store = lake_and_store()
    d0, d1 = tools.span(d0, None)
    best = None
    first = {s.id: eligible_from(s.id, d0) for s in specs()}
    eligible = {k: str(v) for k, v in first.items() if v > d0}
    not_available = sorted(k for k, v in first.items() if v > d1)
    for u in underlyings_ or underlyings():
        for s in specs():
            if s.id in not_available:
                continue
            have = [date.fromisoformat(x) for x in tools.signal_days(store, s.id, u, first[s.id], d1)]
            if best is None or len(have) > best["days"]:
                best = {"underlying": u, "signal": s.id, "days": len(have), "windows": len(windows(have)) if len(have) > 1 else 0}
    ok = bool(best and best["windows"] > 0)
    rng = f"{d0} to {d1}"
    detail = (None if ok else
              f"no data to research: in {store}, Track 1 ({rng}) "
              + (f"has at most {best['days']} days for one signal ({best['signal']}, {best['underlying']})" if best and best["days"] else
                 "has no signal days at all")
              + ", fewer than one walk-forward window (12 months of training and 3 of validation) needs.  Build the history first: "
                "python -m signals backfill status (the signal-backfill job, 16:00 UTC), or run with --allow-thin-data")
    return {"ok": ok, "detail": detail, "best": best, "range": rng, "store": str(store), "eligible": eligible,
            "not_available": not_available}


def refuse_no_data(run_id: str, now: datetime, mode: str, chk: dict) -> None:
    """Records a run refused for want of data, so the journal and the Research tab show why nothing ran."""
    from backtester.manifest import _git
    folder = tools.research_dir() / "runs" / run_id
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"run_id": run_id, "started": now.isoformat(timespec="seconds"), "commit": _git("rev-parse", "--short", "HEAD"), "mode": mode,
            "outcome": "no-data", "exit_code": 2, "detail": chk["detail"], "data": chk, "duration_s": 0.0, "num_turns": 0,
            "proposals": 0, "promotable": 0}
    (folder / "meta.json").write_text(json.dumps(meta, indent=1, default=str))
    with open(tools.journal_path(), "a") as fh:
        fh.write(f"\n## Run {run_id} ({meta['started'][:16]} UTC): no-data\n- refused before starting: {chk['detail']}\n")


def child_env(run_id: str, tok: str) -> dict:
    env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
    lake, store = lake_and_store()
    env.setdefault("JARVIS_LAKE", str(lake))
    env.setdefault("JARVIS_SIGNAL_STORE", str(store))
    env.update({TOKEN: tok, "JARVIS_AGENT_RUN": run_id, "PYTHONPATH": str(tools.REPO), "JARVIS_RESEARCH_DIR": str(tools.research_dir()),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", **CLI_ENV})
    return env


# ---------------------------------------------------------------------------------------------- reading the answer
FENCE = re.compile(r"```(?:json)?\s*\n(.*?)\n\s*```", re.S)


def extract(text: str, key: str | None = None) -> dict | None:
    """The last JSON object in a fenced block of a message (or the whole message, if it is one); with `key`, the last one that has it."""
    for block in reversed(FENCE.findall(text or "")):
        try:
            d = json.loads(block)
        except ValueError:
            continue
        if isinstance(d, dict) and (key is None or key in d):
            return d
    try:
        d = json.loads(text)
        return d if isinstance(d, dict) and (key is None or key in d) else None
    except (TypeError, ValueError):
        return None


def read_stream(out: str) -> list:
    """The CLI's events, one JSON object per line (stream-json).  The older single-object output (--output-format json) is one event."""
    events = []
    for line in (out or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            events.append(e)
    return events


def _texts(e: dict) -> list:
    """The text an event carries from the agent: an assistant message's text blocks, or a result's final text.  Tool calls and tool output
    are not the agent's answer."""
    if e.get("type") == "result":
        return [e["result"]] if isinstance(e.get("result"), str) else []
    if e.get("type") == "assistant":
        content = (e.get("message") or {}).get("content")
        if isinstance(content, str):
            return [content]
        return [c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text"]
    return []


def answer_of(events: list, key: str | None) -> dict | None:
    """The last answer of the right kind (a JSON block with `key`) in any of the agent's messages; failing that, the last JSON block at all."""
    texts = [t for e in events for t in _texts(e)]
    for k in ((key, None) if key else (None,)):
        for t in reversed(texts):
            d = extract(t, k)
            if d is not None:
                return d
    return None


def no_answer_detail(events: list, key: str | None) -> str:
    """Why a run ended without an answer, for the cron line and the journal (SCRUM-319: the weekly job exited 1 and its log did not say why)."""
    msgs = len({t.strip() for e in events for t in _texts(e) if t.strip()})      # the result repeats the last message: counted once
    kind = f"a fenced json block with \"{key}\"" if key else "a fenced json block"
    return f"none of the agent's {msgs} distinct text message(s) held {kind}"


def invalid_detail(errors: list, show: int = 3, width: int = 160) -> str:
    """The harness's first validation errors, short enough for one cron log line (the full list is in the answer's .json)."""
    shown = "; ".join(e if len(e) <= width else e[:width - 3] + "..." for e in errors[:show])
    more = f" (+{len(errors) - show} more)" if len(errors) > show else ""
    return f"{len(errors)} validation error(s): {shown}{more}"


def models_used(events: list) -> list:
    """The models that answered, in order of first use, from the run's own output: each reply names its model.  Without replies in the output
    (the older single-object form), the models the result counts tokens for."""
    seen = [(e.get("message") or {}).get("model") for e in events if e.get("type") == "assistant" and isinstance(e.get("message"), dict)]
    seen = [m for m in seen if isinstance(m, str) and not m.startswith("<")]                   # <synthetic>: the CLI's own notices
    if not seen:
        seen = [m for e in events if e.get("type") == "result" and isinstance(e.get("modelUsage"), dict) for m in e["modelUsage"]]
    return list(dict.fromkeys(seen))


def model_record(asked: str | None, used: list) -> dict:
    """{asked, used, note}.  note: what a reader comparing runs must know, or None when the model asked for gave every reply.  A short name
    (an alias such as a family name) matches any model whose name contains it; a dated name matches the same name without its date."""
    def same(m: str) -> bool:
        want = re.sub(r"\[[^]]*\]$", "", asked)
        return m == want or m.startswith(want + "-") or (not re.search(r"\d", want) and want in m)
    note = None
    if not asked:
        note = f"not pinned: {MODEL} is not set, so the CLI's default model was used"
    elif not used:
        note = "the output names no model"
    elif other := [m for m in used if not same(m)]:
        note = f"answered by {', '.join(other)}, not only the model asked for ({asked})"
    return {"asked": asked, "used": used, "note": note}


def model_line(meta: dict) -> str:
    m = meta.get("model") or {}
    return f"Model: {', '.join(m.get('used') or []) or 'unknown'}" + (f" ({m['note']})" if m.get("note") else "") + "."


def totals(results: list) -> dict:
    """Turns, time and tokens over every result event of the run.  A run has more than one when the agent is woken again after its answer
    (5 Dec 2026: the second result said "1 turn, 8 s" for a 16-minute run).  Turns, duration and token usage are per result and add up; the
    cost is the session's running total (the 5 Dec second result carried the whole run's cost), so the last one is kept."""
    if not results:
        return {}
    last = results[-1]
    keys = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

    def add(vals):
        vals = [v for v in vals if isinstance(v, (int, float))]
        return sum(vals) if vals else None
    return {"subtype": last.get("subtype"), "num_turns": add(r.get("num_turns") for r in results),
            "cli_duration_ms": add(r.get("duration_ms") for r in results), "total_cost_usd": last.get("total_cost_usd"),
            "session_id": last.get("session_id"), "results": len(results),
            "tokens": {k: add((r.get("usage") or {}).get(k) for r in results) for k in keys}}


def render(run_id: str, meta: dict, rec: dict | None, verdict: dict | None) -> str:
    from backtester import spec
    lines = [f"# Research agent run {run_id}", "", f"Outcome: **{meta['outcome']}** (exit {meta['exit_code']}), {meta.get('num_turns')} turns, "
             f"{meta['duration_s'] / 60:.0f} min.", "", model_line(meta), ""]
    if rec is None:
        lines += ["No recommendation was returned.", ""]
        if meta.get("detail"):
            lines += [f"Detail: {meta['detail']}", ""]
        return "\n".join(lines)
    lines += ["## Summary", "", str(rec.get("summary", "")), ""]
    if verdict and verdict["errors"]:
        lines += ["## Rejected by the harness", ""] + [f"- {e}" for e in verdict["errors"]] + [""]
    checks = {p["config_hash"]: p for p in (verdict or {}).get("proposals", [])}
    for i, p in enumerate(rec.get("proposals") or [], 1):
        if not isinstance(p, dict):
            continue
        v = checks.get(spec.config_hash(p["config"])) if isinstance(p.get("config"), dict) else None
        lines += [f"## {i}. {p.get('title', '?')}", "", f"Hypothesis: {p.get('hypothesis', '')}", ""]
        if v:
            lines += [f"Promotable (from the trial log): **{'yes' if v['promotable'] else 'no'}**"
                      + ("" if v["promotable"] else f" ({'; '.join(v.get('gate_reasons') or [])})"), f"Config hash: `{v['config_hash']}`",
                      f"Walk-forward trial: `{v['oos_trial']}`", ""]
        for ev in p.get("evidence") or []:
            if isinstance(ev, dict):
                lines.append(f"- trial `{ev.get('trial_id')}`: " + ", ".join(f"{k} {x}" for k, x in (ev.get("metrics") or {}).items()))
        if p.get("risks"):
            lines += ["", f"Risks: {p['risks']}"]
        lines += ["", "```json", json.dumps(p.get("config"), indent=1), "```", ""]
    if rec.get("rejected"):
        lines += ["## Rejected ideas", ""] + [f"- {r.get('idea')}: {r.get('why')}" if isinstance(r, dict) else f"- {r}" for r in rec["rejected"]] + [""]
    if rec.get("next"):
        lines += ["## Next", "", str(rec["next"]), ""]
    return "\n".join(lines)


def render_report(run_id: str, meta: dict, rec: dict | None, verdict: dict | None) -> str:
    lines = [f"# Survey run {run_id}: the initial report", "", f"Outcome: **{meta['outcome']}** (exit {meta['exit_code']}), "
             f"{meta.get('num_turns')} turns, {meta['duration_s'] / 60:.0f} min.", "", model_line(meta), ""]
    if rec is None:
        return "\n".join(lines + ["No report was returned.", ""] + ([f"Detail: {meta['detail']}", ""] if meta.get("detail") else []))
    lines += ["## Summary", "", str(rec.get("summary", "")), ""]
    if verdict and verdict["errors"]:
        lines += ["## Rejected by the harness", ""] + [f"- {e}" for e in verdict["errors"]] + [""]
    lines += ["## Data to capture", ""] + [f"- **{d.get('what')}**: {d.get('why')} ({', '.join(map(str, d.get('evidence') or []))})"
                                            for d in rec.get("data_to_capture") or [] if isinstance(d, dict)] + [""]
    lines += ["## Signals to retune", ""] + [f"- **{d.get('signal')}**: {d.get('current')} -> {d.get('proposed')}"
                                              for d in rec.get("signals_to_retune") or [] if isinstance(d, dict)] + [""]
    weights = {h.get("rank"): h for h in (verdict or {}).get("hypotheses", [])}
    lines += ["## Hypotheses", ""]
    for h in sorted((h for h in rec.get("hypotheses") or [] if isinstance(h, dict)), key=lambda h: h.get("rank") if isinstance(h.get("rank"), int) else 99):
        tw = (weights.get(h.get("rank")) or {}).get("table_weight") or {}
        lines.append(f"{h.get('rank')}. (Track {h.get('track')}{', low confidence' if h.get('track') == 2 else ''}; evidence weight "
                     f"{h.get('evidence_weight')} quoted, {tw or 'no table'} in the table) {h.get('hypothesis')}")
    lines += ["", "## Seed strategies", ""]
    for sd in rec.get("seed_strategies") or []:
        if isinstance(sd, dict):
            lines += [f"### {sd.get('title')} (Track {sd.get('track')})", "", "```json", json.dumps(sd.get("config"), indent=1), "```", ""]
    if rec.get("rejected"):
        lines += ["## Rejected ideas", ""] + [f"- {r.get('idea')}: {r.get('why')}" if isinstance(r, dict) else f"- {r}" for r in rec["rejected"]] + [""]
    if rec.get("next"):
        lines += ["## Next", "", str(rec["next"]), ""]
    return "\n".join(lines)


def journal_entry(run_id: str, meta: dict, rec: dict | None, verdict: dict | None) -> str:
    if meta.get("mode") == "survey":
        head = f"\n## Survey {run_id} ({meta['started'][:16]} UTC): {meta['outcome']}, {meta.get('num_turns')} turns\n- {model_line(meta)}\n"
        if rec is None:
            return head + f"- no report ({meta.get('detail') or meta['outcome']})\n"
        body = [f"- summary: {rec.get('summary', '')}"]
        body += [f"- hypothesis {h.get('rank')} (Track {h.get('track')}): {h.get('hypothesis')}" for h in rec.get("hypotheses") or [] if isinstance(h, dict)]
        body += [f"- seed: {sd.get('title')} (Track {sd.get('track')})" for sd in rec.get("seed_strategies") or [] if isinstance(sd, dict)]
        if verdict and verdict["errors"]:
            body.append(f"- the harness rejected the report: {'; '.join(verdict['errors'][:5])}")
        return head + "\n".join(body) + "\n"
    props = (verdict or {}).get("proposals", [])
    head = (f"\n## Run {run_id} ({meta['started'][:16]} UTC): {meta['outcome']}, {len(props)} proposals, "
            f"{sum(p['promotable'] for p in props)} promotable, {meta.get('num_turns')} turns\n- {model_line(meta)}\n")
    if rec is None:
        return head + f"- no recommendation ({meta.get('detail') or meta['outcome']})\n"
    body = [f"- summary: {rec.get('summary', '')}"]
    body += [f"- proposed: {p['title']} (`{p['config_hash']}`), promotable: {'yes' if p['promotable'] else 'no'}" for p in props]
    body += [f"- rejected: {r.get('idea')}: {r.get('why')}" for r in (rec.get("rejected") or []) if isinstance(r, dict)]
    if verdict and verdict["errors"]:
        body.append(f"- the harness rejected the answer: {'; '.join(verdict['errors'][:5])}")
    if rec.get("next"):
        body.append(f"- next: {rec['next']}")
    return head + "\n".join(body) + "\n"


# ---------------------------------------------------------------------------------------------- the run
def _redactor(secrets):
    secrets = [s for s in secrets if s and len(s) >= 8]

    def red(text: str) -> str:
        for s in secrets:
            text = text.replace(s, "[redacted]")
        return text
    return red


def _kill(p: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            return
        try:
            p.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            continue


def in_curfew(t: datetime) -> bool:
    """The box's heavy-work curfew: 03:40-10:05 UTC, Monday to Friday."""
    t = t.astimezone(timezone.utc)
    m = t.hour * 60 + t.minute
    return t.weekday() < 5 and SESSION_OPEN[0] * 60 + SESSION_OPEN[1] <= m < 10 * 60 + 5


def retry_plan(meta: dict, now: datetime) -> dict:
    """When a run stopped on the plan's usage limit: retry once after it resets ({"retry": True, "at", "wait_s"}), unless the reset is too far
    away or the retry would start inside the weekday curfew ({"retry": False, "why"})."""
    reset = datetime.fromisoformat(meta["reset_at"]) if meta.get("reset_at") else now + NO_RESET_WAIT
    at = max(reset, now) + RETRY_GRACE
    if at - now > RETRY_WITHIN:
        return {"retry": False, "at": at.isoformat(timespec="seconds"), "why": f"the limit resets more than {RETRY_WITHIN} away"}
    if in_curfew(at):
        return {"retry": False, "at": at.isoformat(timespec="seconds"), "why": "the retry would start inside the 03:40-10:05 UTC curfew"}
    return {"retry": True, "at": at.isoformat(timespec="seconds"), "wait_s": round((at - now).total_seconds())}


def run(run_id: str | None = None, claude: str = "claude", max_turns: int | None = None, max_minutes: float | None = None,
        mode: str = "weekly", allow_thin_data: bool = False, retry_limited: bool = True, sleep=None) -> dict:
    """One agent run; returns its meta (with 'exit_code').  Raises Refused before anything starts.  A run stopped by the plan's usage limit is
    retried once after the limit resets (retry_plan), as a new run id; both meta.json files record the other attempt."""
    meta = _run_once(run_id, claude, max_turns, max_minutes, mode, allow_thin_data)
    if not (retry_limited and meta.get("outcome") == "limited"):
        return meta
    plan = retry_plan(meta, tools._now())
    first = tools.research_dir() / "runs" / meta["run_id"] / "meta.json"
    meta["retry"] = plan
    first.write_text(json.dumps(meta, indent=1, default=str))
    if not plan["retry"]:
        return meta
    (sleep or _time.sleep)(plan["wait_s"])
    second = _run_once(None, claude, max_turns, max_minutes, mode, allow_thin_data)
    second["previous_attempt"] = {"run_id": meta["run_id"], "outcome": meta["outcome"], "reset_at": meta.get("reset_at")}
    (tools.research_dir() / "runs" / second["run_id"] / "meta.json").write_text(json.dumps(second, indent=1, default=str))
    meta["retry"] = {**plan, "run_id": second["run_id"], "outcome": second.get("outcome")}
    first.write_text(json.dumps(meta, indent=1, default=str))
    return second


def _run_once(run_id, claude, max_turns, max_minutes, mode, allow_thin_data) -> dict:
    now = tools._now()
    max_turns, max_minutes = max_turns or MODES[mode]["max_turns"], max_minutes or MODES[mode]["max_minutes"]
    tools.market_hours_guard()
    if os.getenv("JARVIS_RESEARCH_FORCE") != "1":
        left = minutes_until_session(now) - 10
        if left < 15:
            raise Refused(f"only {left:.0f} minutes before the next market session")
        max_minutes = min(max_minutes, left)
    tok = token()
    if not tok:
        raise Refused(f"no {TOKEN}: run `claude setup-token` on the box and put the token in .env (never in the crontab or a log)")
    with locked():
        run_id = run_id or new_run_id(now, mode)
        if not allow_thin_data:
            chk = data_check()
            if not chk["ok"]:
                refuse_no_data(run_id, now, mode, chk)
                raise Refused(chk["detail"])
        return _run(run_id, claude, max_turns, max_minutes, tok, now, mode)


@contextlib.contextmanager
def locked():
    """One agent at a time (a weekly run, a survey or a whole campaign): <research dir>/agent.lock, or Refused."""
    rdir = tools.research_dir()
    rdir.mkdir(parents=True, exist_ok=True)
    lock = open(rdir / "agent.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise Refused("another agent run holds the lock") from None
    try:
        yield
    finally:
        lock.close()


def reset_time(events: list | None, blob: str, now: datetime) -> datetime | None:
    """When the usage limit that stopped the run resets, or None when the CLI does not say.  First its rate_limit_event (the latest of the
    limits that refused; a limit that still allows work also carries a reset time, which means nothing here), then the older
    "limit reached|<epoch>", then the clock time in the message, which is the next one after `now`."""
    for e in reversed(events or []):
        info = e.get("rate_limit_info") if e.get("type") == "rate_limit_event" else None
        if not isinstance(info, dict):
            continue
        windows = info.get("unifiedWindows")
        full = [w for w in (info, *(windows.values() if isinstance(windows, dict) else ())) if isinstance(w, dict) and w.get("status") == "rejected"]
        at = [w["resetsAt"] for w in full if type(w.get("resetsAt")) in (int, float)]
        if at:
            return datetime.fromtimestamp(max(at), timezone.utc)
    m = RESET_AT.search(blob)
    if m:
        return datetime.fromtimestamp(int(m.group(1)), timezone.utc)
    m = RESET_CLOCK.search(blob)
    if not m or not 1 <= int(m.group(1)) <= 12 or int(m.group(2) or 0) > 59:
        return None
    try:
        local = now.astimezone(ZoneInfo(m.group(4)))
    except (ZoneInfoNotFoundError, ValueError):
        return None
    at = local.replace(hour=int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0), minute=int(m.group(2) or 0), second=0, microsecond=0)
    return (at if at > local else at + timedelta(days=1)).astimezone(timezone.utc)


def limited(res, text: str | None, err: str | None, returncode, events: list | None = None, now: datetime | None = None) -> dict | None:
    """{"reset_at": ISO or None} when the CLI stopped on a usage or rate limit (only read when the run failed: a number in an answer is no
    limit), else None."""
    failed = (isinstance(res, dict) and res.get("is_error")) or (returncode or 0) != 0 or res is None
    blob = "\n".join(x for x in (text, err, json.dumps(res) if isinstance(res, dict) else None) if x)
    if not failed or not LIMITED.search(blob):
        return None
    at = reset_time(events, blob, now or tools._now())
    return {"reset_at": at.isoformat(timespec="seconds") if at else None}


def _run(run_id: str, claude: str, max_turns: int, max_minutes: float, tok: str, now: datetime, mode: str = "weekly",
         extra: dict | None = None) -> dict:
    red = _redactor([tok])
    folder = tools.research_dir() / "runs" / run_id
    folder.mkdir(parents=True, exist_ok=True)

    def write(name: str, text: str) -> None:
        (folder / name).write_text(red(text))

    from backtester.manifest import _git
    meta = {"run_id": run_id, "started": now.isoformat(timespec="seconds"), "commit": _git("rev-parse", "--short", "HEAD"),
            "max_turns": max_turns, "max_minutes": round(max_minutes, 1), "detail": None, "mode": mode,
            "model": model_record(pinned_model(), [])}
    t0 = _time.monotonic()
    if mode == "survey":
        meta["prepared"] = prepare()
        write("meta.json", json.dumps({**meta, "outcome": "running"}, indent=1, default=str))
        max_minutes = max(1.0, max_minutes - (_time.monotonic() - t0) / 60)
    out, err, timed_out = "", "", False
    try:
        p = subprocess.Popen(command(find_claude(claude) or claude, max_turns, MODES[mode].get("max_cost_usd"), meta["model"]["asked"]),
                             cwd=folder, env=child_env(run_id, tok), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
    except FileNotFoundError:
        p = None
        meta["detail"] = (f"{claude!r} not found on PATH or in ~/{' or ~/'.join(CLAUDE_HOMES)}: install Claude Code on the box, "
                          "or set JARVIS_CLAUDE_BIN to its path in the crontab")
    if p is not None:
        try:
            out, err = p.communicate(prompt(run_id, max_turns, mode, extra), timeout=max_minutes * 60)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill(p)
            out, err = p.communicate()
            meta["detail"] = f"killed after {max_minutes:.0f} minutes"
    meta["duration_s"] = round(_time.monotonic() - t0, 1)
    meta["returncode"] = None if p is None else p.returncode
    events = read_stream(red(out or ""))
    results = [e for e in events if e.get("type") == "result"]
    meta["model"] = model_record(meta["model"]["asked"], models_used(events))
    write("transcript.jsonl", "".join(json.dumps(e, default=str) + "\n" for e in events))
    write("claude.json", json.dumps(results[-1], default=str) if results else (out or ""))
    write("stderr.log", (err or "")[-20000:])

    res = results[-1] if results else None
    if out.strip() and not events:
        meta["detail"] = meta["detail"] or "the CLI printed something that is not JSON"
    meta.update(totals(results))
    text = res.get("result") if isinstance(res, dict) else None
    rec = answer_of(events, MODES[mode]["key"])
    verdict = None
    answer = MODES[mode]["answer"]
    if rec is not None:
        rec["run_id"] = run_id
        verdict = (tools.validate_report(rec) if mode == "survey" else tools.validate_iteration(rec) if mode == "campaign" else
                   tools.validate(rec, rejected_rule=True))
        write(f"{answer}.json", json.dumps({**rec, "harness": verdict}, indent=1, default=str))

    capped = isinstance(res, dict) and "budget" in str(res.get("subtype") or "")
    if capped:
        meta["stopped"] = "cost cap"
    lim = None if timed_out or p is None or capped else limited(res, text, err, p.returncode, events)
    if lim is not None and rec is None:
        meta["outcome"], code = "limited", 3
        meta["reset_at"] = lim["reset_at"]
        meta["detail"] = "the plan's usage or rate limit was reached" + (f"; it resets at {lim['reset_at']}" if lim["reset_at"] else "")
    elif timed_out and rec is None:
        meta["outcome"], code = "timeout", 3
    elif p is None or (res is None and rec is None and (p.returncode or 0) != 0):
        meta["outcome"], code = "cli-failed", 3
        meta["detail"] = meta["detail"] or f"exit {p.returncode}: {red(err or '')[-500:].strip()}"
    elif rec is None:
        meta["outcome"], code = "no-recommendation", 1
        if isinstance(res, dict) and res.get("subtype") == "error_max_turns":
            meta["detail"] = f"the turn cap ({max_turns}) was reached before an answer"
        elif capped:
            meta["detail"] = f"the cost cap (USD {MODES[mode]['max_cost_usd']:g}) was reached before an answer"
        else:
            meta["detail"] = no_answer_detail(events, MODES[mode]["key"])
    elif not verdict["valid"]:
        meta["outcome"], code = "invalid", 1
        meta["detail"] = invalid_detail(verdict["errors"])
    else:
        meta["outcome"], code = "valid", 0
    meta["exit_code"] = code
    meta["proposals"] = len((verdict or {}).get("proposals", []))
    meta["promotable"] = sum(p["promotable"] for p in (verdict or {}).get("proposals", []))
    if mode == "survey":
        meta["hypotheses"] = len((verdict or {}).get("hypotheses", []))
        meta["seed_strategies"] = len((verdict or {}).get("seed_strategies", []))
    write(f"{answer}.md", (render_report if mode == "survey" else render)(run_id, meta, rec, verdict))
    write("meta.json", json.dumps(meta, indent=1, default=str))
    j = tools.journal_path()
    with open(j, "a") as fh:
        fh.write(red(journal_entry(run_id, meta, rec, verdict)))
    return meta
