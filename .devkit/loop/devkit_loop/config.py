"""Load a repo's loop config: resolve `extends`, merge over the base, validate.

    cfg = load(Path(".devkit/loop.toml"))          # the base comes from the vendored .devkit/loop/base.toml

`extends = "dev-kit:loop/base.toml@v1"` names the base and its major version.  In a repo the base is the vendored copy next to the
package (`.devkit/loop/base.toml`); its major version must match the one named, so a repo cannot silently run a newer major.

Merge rules: tables merge key by key; every other value (lists included) replaces.  So a repo always states its full zone lists.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any, Optional

from . import MAJOR

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_BASE = PACKAGE_DIR.parent / "base.toml"          # dev-kit: loop/base.toml; vendored: .devkit/loop/base.toml
EXTENDS_RE = re.compile(r"^dev-kit:loop/base\.toml@v(\d+)$")

# Every key the loop understands, per table.  None: free-form (a mapping the repo fills, e.g. verify.on_change).
SCHEMA: dict[str, Optional[set[str]]] = {
    "project": {"owners", "base_branch", "jira", "epic", "label", "jira_site"},
    "zones": {"default", "red", "green"},
    "review": {"mode", "max_rounds", "reviewer_logins", "max_turns", "checklist", "only_authors"},
    "budget": {"reviews_per_day", "reviews_per_pr", "tokens_per_day", "tokens_per_pr", "authors_per_day",
               "max_concurrent_authors"},
    "dispatch": {"ready_label", "author_workflow", "author_logins", "restart_after_hours", "max_restarts", "followups_per_pr",
                 "max_turns"},
    "merge": {"method", "auto", "auto_authors"},
    "deploy": {"trigger", "runner", "max_consecutive_rollbacks", "blackout", "command", "check", "state_dir",
               "ignore_running"},
    "verify": {"on_change"},
    "find": {"sources"},
    "plan": {"goal_label", "approved_label", "goal_met_label", "vision_ready_label", "approvers", "writers", "checkers",
             "assignee", "max_tickets", "max_new_without_approval", "tokens", "max_days", "require_deployed",
             "deploy_environment", "replan_on_merge", "max_turns"},
}
TOP_LEVEL_VALUES = {"extends", "stages"}
STAGES = ["find", "author", "review", "merge", "deploy", "verify"]


class ConfigError(ValueError):
    """The config cannot be used: the message says which key and why."""


def merge(base: dict, override: dict) -> dict:
    """Tables merge key by key; every other value replaces."""
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def _is_str_list(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) and x for x in v)


def _int_in(cfg: dict, table: str, key: str, lo: int, hi: int) -> None:
    v = cfg.get(table, {}).get(key)
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise ConfigError(f"{table}.{key} must be a whole number from {lo} to {hi}, not {v!r}")


def validate(cfg: dict) -> dict:
    """Raise ConfigError on anything the loop would misread; return cfg unchanged."""
    for key, value in cfg.items():
        if key in TOP_LEVEL_VALUES:
            continue
        if key not in SCHEMA:
            raise ConfigError(f"unknown key '{key}' (known: {', '.join(sorted(set(SCHEMA) | TOP_LEVEL_VALUES))})")
        if not isinstance(value, dict):
            raise ConfigError(f"'{key}' must be a table")
        allowed = SCHEMA[key]
        if allowed is not None:
            unknown = sorted(set(value) - allowed)
            if unknown:
                raise ConfigError(f"unknown key(s) in [{key}]: {', '.join(unknown)}")
    if cfg.get("stages", STAGES) != STAGES:
        raise ConfigError(f"stages are fixed by dev-kit: {STAGES}")
    zones = cfg.get("zones", {})
    if zones.get("default", "red") != "red":
        raise ConfigError("zones.default must be \"red\": a path no list names always needs the owner")
    for k in ("red", "green"):
        if not isinstance(zones.get(k, []), list) or not all(isinstance(p, str) and p for p in zones.get(k, [])):
            raise ConfigError(f"zones.{k} must be a list of path patterns")
    if not _is_str_list(cfg.get("project", {}).get("owners", [])) and cfg.get("project", {}).get("owners", []) != []:
        raise ConfigError("project.owners must be a list of GitHub logins")
    review = cfg.get("review", {})
    if review.get("mode", "advisory") not in ("advisory", "gate"):
        raise ConfigError(f"review.mode must be \"advisory\" or \"gate\", not {review.get('mode')!r}")
    if "max_rounds" in review:
        _int_in(cfg, "review", "max_rounds", 1, 50)
    if "max_turns" in review:
        _int_in(cfg, "review", "max_turns", 1, 200)
    for k in ("reviewer_logins", "checklist", "only_authors"):
        if k in review and not (_is_str_list(review[k]) or review[k] == []):
            raise ConfigError(f"review.{k} must be a list of strings")
    for k in SCHEMA["budget"] or ():
        if k in cfg.get("budget", {}):
            _int_in(cfg, "budget", k, 0, 10**12)
    dispatch = cfg.get("dispatch", {})
    for k, lo, hi in (("restart_after_hours", 1, 24 * 14), ("max_restarts", 0, 10), ("followups_per_pr", 0, 100), ("max_turns", 1, 500)):
        if k in dispatch:
            _int_in(cfg, "dispatch", k, lo, hi)
    if "author_logins" in dispatch and not (_is_str_list(dispatch["author_logins"]) or dispatch["author_logins"] == []):
        raise ConfigError("dispatch.author_logins must be a list of GitHub logins")
    for k in ("ready_label", "author_workflow"):
        if k in dispatch and not (isinstance(dispatch[k], str) and dispatch[k]):
            raise ConfigError(f"dispatch.{k} must be a non-empty string")
    site = cfg.get("project", {}).get("jira_site", "")
    if site and not (isinstance(site, str) and site.startswith("https://")):
        raise ConfigError("project.jira_site must be an https:// URL")
    deploy = cfg.get("deploy", {})
    if deploy.get("trigger", "on_merge") not in ("on_merge", "manual"):
        raise ConfigError(f"deploy.trigger must be \"on_merge\" or \"manual\", not {deploy.get('trigger')!r}")
    if "max_consecutive_rollbacks" in deploy:
        _int_in(cfg, "deploy", "max_consecutive_rollbacks", 1, 10)
    if "ignore_running" in deploy and not (_is_str_list(deploy["ignore_running"]) or deploy["ignore_running"] == []):
        raise ConfigError("deploy.ignore_running must be a list of job names")
    on_change = cfg.get("verify", {}).get("on_change", {})
    if not isinstance(on_change, dict) or not all(isinstance(k, str) and isinstance(v, str) and v for k, v in on_change.items()):
        raise ConfigError("verify.on_change must map a path pattern to a command")
    if cfg.get("merge", {}).get("method", "squash") not in ("squash", "merge", "rebase"):
        raise ConfigError("merge.method must be squash, merge or rebase")
    merge_cfg = cfg.get("merge", {})
    if not isinstance(merge_cfg.get("auto", False), bool):
        raise ConfigError("merge.auto must be true or false")
    if "auto_authors" in merge_cfg and not (_is_str_list(merge_cfg["auto_authors"]) or merge_cfg["auto_authors"] == []):
        raise ConfigError("merge.auto_authors must be a list of GitHub logins")
    if merge_cfg.get("auto"):
        # Auto-merge trusts the reviewer's approval, so the reviewer must be able to give one (gate mode), and it is limited to
        # the loop's own bots: a human's PR is never merged by the loop.
        if review.get("mode", "advisory") != "gate":
            raise ConfigError('merge.auto = true needs review.mode = "gate": auto-merge waits for the reviewer\'s approval')
        if not merge_cfg.get("auto_authors"):
            raise ConfigError("merge.auto = true needs merge.auto_authors: the bot logins whose green PRs may merge themselves")
    plan = cfg.get("plan", {})
    for k, lo, hi in (("max_tickets", 1, 100), ("max_new_without_approval", 0, 100), ("tokens", 0, 10**12), ("max_days", 1, 365),
                      ("max_turns", 1, 500)):
        if k in plan:
            _int_in(cfg, "plan", k, lo, hi)
    for k in ("approvers", "writers", "checkers"):
        if k in plan and not (_is_str_list(plan[k]) or plan[k] == []):
            raise ConfigError(f"plan.{k} must be a list of Jira account ids")
    for k in ("goal_label", "approved_label", "goal_met_label", "vision_ready_label", "deploy_environment"):
        if k in plan and not (isinstance(plan[k], str) and plan[k] and " " not in plan[k]):
            raise ConfigError(f"plan.{k} must be a non-empty string without spaces")
    if "assignee" in plan and not isinstance(plan["assignee"], str):
        raise ConfigError("plan.assignee must be a Jira account id")
    for k in ("require_deployed", "replan_on_merge"):
        if k in plan and not isinstance(plan[k], bool):
            raise ConfigError(f"plan.{k} must be true or false")
    if plan.get("approved_label") and plan.get("approved_label") == dispatch.get("ready_label", "loop:ready"):
        raise ConfigError("plan.approved_label and dispatch.ready_label must differ")
    return cfg


def read_toml(path: Path) -> dict:
    try:
        return tomllib.loads(Path(path).read_text())
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML: {e}") from e


def resolve(repo_cfg: dict, base_path: Path = DEFAULT_BASE) -> dict:
    """Merge a repo's parsed config over the base it names; validate the result."""
    extends = repo_cfg.get("extends")
    if extends is None:
        raise ConfigError('the config must start with extends = "dev-kit:loop/base.toml@v1"')
    m = EXTENDS_RE.match(str(extends))
    if not m:
        raise ConfigError(f"extends must look like \"dev-kit:loop/base.toml@v{MAJOR}\", not {extends!r}")
    if int(m.group(1)) != MAJOR:
        raise ConfigError(f"the config extends v{m.group(1)} but the loop code here is v{MAJOR}: re-vendor dev-kit")
    base = read_toml(base_path)
    override = {k: v for k, v in repo_cfg.items() if k != "extends"}
    cfg = merge(base, override)
    cfg["extends"] = extends
    return validate(cfg)


def load(path: Path, base_path: Path = DEFAULT_BASE) -> dict:
    return resolve(read_toml(path), base_path)


def allowed_bots(cfg: dict) -> str:
    """The loop's own bots, for claude-code-action's allowed_bots (SCRUM-330): the action refuses any bot actor not named.
    github-actions[bot] (the dispatcher, workflow tokens), the reviewer logins and the author logins, with and without "[bot]";
    never "*", and anything that is not a plain login is dropped."""
    names: list[str] = []
    for login in ["github-actions[bot]", *cfg["review"]["reviewer_logins"], *cfg["dispatch"]["author_logins"]]:
        base = str(login).strip()
        base = base[:-5] if base.lower().endswith("[bot]") else base
        if not base or base == "*" or not base.replace("-", "").replace("_", "").isalnum():
            continue
        for n in (base, f"{base}[bot]"):
            if n not in names:
                names.append(n)
    return ",".join(names)
