"""The few GitHub REST calls the loop makes, with urllib (no third-party client).  Token from GITHUB_TOKEN or GH_TOKEN.

Every function takes `api`, a callable (method, path, body) -> parsed JSON, so tests pass a fake and never touch the network.
"""
from __future__ import annotations

import json
import os
import urllib.request
from typing import Any, Callable, Optional

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
Api = Callable[[str, str, Optional[dict]], Any]


def rest(method: str, path: str, body: Optional[dict] = None, token: Optional[str] = None) -> Any:
    token = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    req = urllib.request.Request(API + "/" + path.lstrip("/"), method=method,
                                 data=None if body is None else json.dumps(body).encode())
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def paged(api: Api, path: str, limit: int = 1000) -> list:
    """Every item of a list endpoint, 100 per page, at most `limit`."""
    out: list = []
    page = 1
    sep = "&" if "?" in path else "?"
    while len(out) < limit:
        items = api("GET", f"{path}{sep}per_page=100&page={page}", None) or []
        out.extend(items)
        if len(items) < 100:
            break
        page += 1
    return out[:limit]


def reviews(api: Api, repo: str, pr: int) -> list[dict]:
    return paged(api, f"repos/{repo}/pulls/{pr}/reviews")


def issue_comments(api: Api, repo: str, pr: int) -> list[dict]:
    return paged(api, f"repos/{repo}/issues/{pr}/comments")


def add_labels(api: Api, repo: str, pr: int, labels: list[str]) -> None:
    api("POST", f"repos/{repo}/issues/{pr}/labels", {"labels": labels})


class GraphQLError(RuntimeError):
    """GitHub answered a GraphQL call with errors; the message joins them."""


def graphql(api: Api, query: str, variables: dict) -> dict:
    """POST /graphql through the same `api` callable; raise GraphQLError when the answer carries errors."""
    out = api("POST", "graphql", {"query": query, "variables": variables}) or {}
    if out.get("errors"):
        raise GraphQLError("; ".join(str(e.get("message", e)) for e in out["errors"]))
    return out.get("data") or {}


def pull_files(api: Api, repo: str, pr: int) -> list[str]:
    """Every path a PR touches (a renamed file counts under both names), at most 3000 (the API's limit)."""
    out: list[str] = []
    for f in paged(api, f"repos/{repo}/pulls/{pr}/files", limit=3000):
        out.append(f["filename"])
        if f.get("previous_filename"):
            out.append(f["previous_filename"])
    return out
