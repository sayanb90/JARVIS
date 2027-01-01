#!/usr/bin/env python3
"""PreToolUse hook for the login `tribunal` (SCRUM-426): which connectors TheLivingTribunal may use when the owner talks to it.

The desktop app gives every session the owner's connectors, GitHub's merge and the mail among them.  TheLivingTribunal needs Jira and Notion, and it
may look at pull requests.  Everything else that comes from a connector is refused, a tool that is new included.  What it may do on the server is not
decided here but by the account: no admin rights, and no right to write anything of production.

Installed root-owned as /usr/local/lib/tribunal/login/guard.py and run by the managed settings (managed.json) for this account only.
"""
from __future__ import annotations

import json
import re
import sys

JIRA = ("atlassianUserInfo", "getAccessibleAtlassianResources", "discover", "search", "getJiraIssue", "listJiraIssueComments",
        "searchJiraIssuesUsingJql", "createJiraIssue", "editJiraIssue", "addOrEditJiraIssueComment", "transitionJiraIssue", "executeRead",
        "executeWrite", "getConfluenceContent", "searchConfluence")
NOTION = ("notion-search", "notion-fetch", "notion-query-data-sources", "notion-create-pages", "notion-update-page", "notion-create-comment",
          "notion-create-file-upload", "notion-create-attachment", "notion-get-[a-z-]+")
GITHUB = ("pull_request_read", "list_pull_requests", "search_pull_requests", "list_commits", "get_commit", "get_file_contents", "list_branches",
          "search_code")
APP = ("ccd_(?:turn|view|window|session)__[a-z_]+", "ccd_pr__get_status", "ccd_session_mgmt__(?:get|list)_[a-z_]+", "visualize__[a-z_]+")
# A connector's own name is no help: the app shows some of them as a number.  Names of the app's parts come first in the tool's name.
ALLOWED = re.compile(rf"mcp__(?:{'|'.join(APP)}|(?:(?!__).)+__(?:{'|'.join((*JIRA, *NOTION, *GITHUB))}))\Z")
WHY = ("TheLivingTribunal may use Jira and Notion and read pull requests, and no other connector. Work on code goes to Vision, work on production to "
       "tradestone; merging, mail and the other connectors are the owner's.")


def main(stdin=None, stdout=None) -> int:
    try:
        tool = json.load(stdin or sys.stdin)["tool_name"]
        ok = not tool.startswith("mcp__") or bool(ALLOWED.match(tool))
    except Exception:                           # noqa: BLE001 -- what cannot be read is refused
        ok = False
    if not ok:
        json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": WHY}},
                  stdout or sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
