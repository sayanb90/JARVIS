"""
What exactly a backtest ran (SCRUM-221): written as manifest.json beside its trades, so a result can be reproduced and two results compared.

  the strategy (its settings, and their hash), the date range, the code (git commit, and whether the working tree had uncommitted changes), the version
  of every signal it read, the cost rates (trading/costs.py: today's rates only), the lake and store, the command, when, and the library versions.
"""

from __future__ import annotations

import platform
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _git(*args) -> str:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=5, cwd=REPO).stdout.strip()
    except Exception:                                                   # noqa: BLE001 -- not a git checkout: recorded as empty
        return ""


def signal_versions(store, strategy) -> dict:
    """{signal id: the version folder read (v<n>, the newest present), or None when the store has none}."""
    from backtester.data import _version_dir
    out = {}
    for sid, _ in strategy.needs():
        v = _version_dir(Path(store), sid)
        out[sid] = v.name if v is not None else None
    return out


def build(strategy, d0: date, d1: date, lake, store, config_path=None, extra: dict | None = None) -> dict:
    from backtester.spec import config_hash
    from trading import costs
    import pandas as pd
    raw = getattr(strategy, "raw", None) or {}
    return {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "strategy": strategy.name, "underlying": strategy.underlying, "config_path": str(config_path) if config_path else None,
        "config_hash": config_hash(raw) if raw else None, "config": raw,
        "from": str(d0), "to": str(d1),
        "commit": _git("rev-parse", "--short", "HEAD"), "dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
        "signal_versions": signal_versions(store, strategy),
        "cost_rates": {"stt": costs.STT, "exchange": costs.EXCHANGE, "sebi": costs.SEBI_FEE, "stamp": costs.STAMP, "gst": costs.GST,
                       "brokers": costs.BROKERS, "broker": strategy.broker},
        "lake": str(lake), "store": str(store), "argv": sys.argv,
        "python": platform.python_version(), "pandas": pd.__version__,
        **(extra or {}),
    }
