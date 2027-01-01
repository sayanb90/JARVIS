"""Hand an alert to the phone (ops/notify.py) and say what became of it (SCRUM-143).

`deliver` returns SENT, WOULD_SEND (no topic is set: the text goes to the log instead) or FAILED (a topic is set, the post did not work: the
caller should try again).  It never raises, and it logs the error's type only: the text of a URL error can hold the topic, which is a secret.
"""
from __future__ import annotations

import logging
from typing import Callable, Optional

from ops import notify

log = logging.getLogger(__name__)

SENT, WOULD_SEND, FAILED = "sent", "would send", "failed"


def deliver(title: str, message: str, priority: str = "default", tags: tuple = (), cfg: Optional[dict] = None,
            send: Callable = notify.send) -> str:
    """`cfg` is the notify config; None reads it as notify.send() does (notify.json of the user running this)."""
    cfg = notify.load_config() if cfg is None else cfg
    if not cfg.get("ntfy"):
        log.info("would send: %s: %s", notify._redact(title), notify._redact(message))
        return WOULD_SEND
    try:
        ok = send(message, title, priority, tags, cfg)
    except Exception as exc:                                          # noqa: BLE001 -- a malformed topic URL raises with the URL in its text
        log.error("alert not sent (%s): %s", type(exc).__name__, notify._redact(title))
        return FAILED
    if not ok:
        log.error("alert not sent: %s", notify._redact(title))
        return FAILED
    log.info("sent: %s", notify._redact(title))
    return SENT
