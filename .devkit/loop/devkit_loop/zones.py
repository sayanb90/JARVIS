"""Red or green, per path.

Patterns are repo-relative globs: `**` matches anything including `/`, `*` and `?` stay inside one path segment.  A pattern with no
wildcard matches that exact path.  When several patterns match, the most specific wins: an exact path beats any glob, then the one with
more literal characters.  If the most specific red and green matches are equally specific, the path is red.  A path no pattern matches
takes zones.default, which is always red.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable, Optional

WILDCARDS = set("*?[")


@lru_cache(maxsize=4096)
def _regex(pattern: str) -> re.Pattern:
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")          # zero or more whole directories
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(pattern: str, path: str) -> bool:
    return _regex(pattern.lstrip("/")).match(path.lstrip("/")) is not None


def specificity(pattern: str) -> tuple[int, int]:
    """(1 for an exact path else 0, number of literal characters): bigger is more specific."""
    exact = 0 if any(c in WILDCARDS for c in pattern) else 1
    return exact, sum(1 for c in pattern if c not in WILDCARDS)


@dataclass(frozen=True)
class Verdict:
    path: str
    zone: str                   # "red" or "green"
    pattern: Optional[str]      # the deciding pattern; None: nothing matched (default)

    def __str__(self) -> str:
        why = f"matches {self.pattern}" if self.pattern else "no pattern matches (default red)"
        return f"{self.zone:5}  {self.path}  ({why})"


def classify(path: str, zones: dict) -> Verdict:
    best: dict[str, tuple[tuple[int, int], str]] = {}
    for zone in ("red", "green"):
        for pattern in zones.get(zone, []):
            if matches(pattern, path):
                spec = specificity(pattern)
                if zone not in best or spec > best[zone][0]:
                    best[zone] = (spec, pattern)
    if not best:
        return Verdict(path, "red", None)          # zones.default is always red (config.validate)
    if "red" in best and ("green" not in best or best["red"][0] >= best["green"][0]):
        return Verdict(path, "red", best["red"][1])
    return Verdict(path, "green", best["green"][1])


def classify_all(paths: Iterable[str], zones: dict) -> list[Verdict]:
    return [classify(p, zones) for p in paths if p.strip()]


def red(paths: Iterable[str], zones: dict) -> list[Verdict]:
    return [v for v in classify_all(paths, zones) if v.zone == "red"]
