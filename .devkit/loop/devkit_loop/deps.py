"""When is a ticket out of the way (SCRUM-302): merged, and deployed.

A ticket that blocks another is satisfied when it is Done in Jira, or when a PR whose title carries its key is merged and the
commit that is live in production contains that merge.  "Live in production" comes from GitHub Deployments: the repo's deploy
watcher reports every release (and every rollback) as a deployment to `plan.deploy_environment` with a success status
(`report_deployment`).  With `plan.require_deployed = false` a merge is enough.

    r = Resolver(api, repo, environment="production", require_deployed=True)
    r.state("SCRUM-310", jira_category="new")   -> TicketState(done=False, merged_sha=..., deployed=False, why="merged, not deployed")
"""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Optional

from . import gh


@dataclass
class TicketState:
    key: str
    done: bool                      # out of the way: Done in Jira, or merged (and deployed when that is required)
    merged_sha: Optional[str]
    deployed: bool
    why: str


def merged_pull(api: gh.Api, repo: str, key: str) -> Optional[dict]:
    """The newest merged PR whose title carries `key` as a whole word: {number, merge_sha, merged_at}, or None."""
    q = urllib.parse.quote(f'repo:{repo} is:pr is:merged in:title "{key}"')
    res = api("GET", f"search/issues?q={q}&sort=updated&order=desc&per_page=20", None) or {}
    word = re.compile(rf"(?<![A-Za-z0-9-]){re.escape(key)}(?![0-9])")
    for item in res.get("items", []):
        if word.search(str(item.get("title") or "")):
            pr = api("GET", f"repos/{repo}/pulls/{item['number']}", None) or {}
            if pr.get("merged_at") and pr.get("merge_commit_sha"):
                return {"number": int(item["number"]), "merge_sha": pr["merge_commit_sha"], "merged_at": pr["merged_at"]}
    return None


def deployed_sha(api: gh.Api, repo: str, environment: str) -> Optional[str]:
    """The commit of the newest deployment to `environment` whose latest status is success (what is live), or None."""
    env = urllib.parse.quote(environment)
    for d in api("GET", f"repos/{repo}/deployments?environment={env}&per_page=10", None) or []:
        statuses = api("GET", f"repos/{repo}/deployments/{d['id']}/statuses?per_page=1", None) or []
        if statuses and statuses[0].get("state") == "success":
            return str(d.get("sha") or "") or None
    return None


def contains(api: gh.Api, repo: str, commit: str, live: str) -> bool:
    """Does `live` include `commit` (the same commit, or a descendant of it)?"""
    if commit == live:
        return True
    res = api("GET", f"repos/{repo}/compare/{commit}...{live}", None) or {}
    return res.get("status") in ("ahead", "identical")


def report_deployment(api: gh.Api, repo: str, sha: str, environment: str, description: str = "") -> None:
    """Record that `sha` is live in `environment` (the deploy watcher calls this after a release, and after a rollback with the
    commit it rolled back to).  Needs a token with Deployments: write on the repo."""
    d = api("POST", f"repos/{repo}/deployments", {"ref": sha, "environment": environment, "auto_merge": False,
                                                  "required_contexts": [], "description": description[:140],
                                                  "production_environment": True}) or {}
    if d.get("id"):
        api("POST", f"repos/{repo}/deployments/{d['id']}/statuses", {"state": "success", "description": description[:140],
                                                                     "auto_inactive": True})


class Resolver:
    """Answers "is this ticket out of the way?" with as few calls as it can (results are cached for one run)."""

    def __init__(self, api: gh.Api, repo: str, *, environment: str = "production", require_deployed: bool = True):
        self.api, self.repo, self.environment, self.require_deployed = api, repo, environment, require_deployed
        self._live: Optional[str] = None
        self._live_read = False
        self._merged: dict[str, Optional[dict]] = {}

    def live(self) -> Optional[str]:
        if not self._live_read:
            self._live, self._live_read = deployed_sha(self.api, self.repo, self.environment), True
        return self._live

    def merged(self, key: str) -> Optional[dict]:
        if key not in self._merged:
            self._merged[key] = merged_pull(self.api, self.repo, key)
        return self._merged[key]

    def state(self, key: str, jira_category: str = "") -> TicketState:
        if jira_category == "done":
            return TicketState(key, True, None, False, "Done in Jira")
        pr = self.merged(key)
        if not pr:
            return TicketState(key, False, None, False, "not merged")
        if not self.require_deployed:
            return TicketState(key, True, pr["merge_sha"], False, f"merged in PR #{pr['number']}")
        live = self.live()
        if live and contains(self.api, self.repo, pr["merge_sha"], live):
            return TicketState(key, True, pr["merge_sha"], True, f"merged in PR #{pr['number']} and deployed")
        return TicketState(key, False, pr["merge_sha"], False,
                           f"merged in PR #{pr['number']}, not deployed yet" + ("" if live else " (no deployment reported)"))
