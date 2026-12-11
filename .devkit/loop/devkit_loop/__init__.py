"""dev-kit agent loop core (SCRUM-286).

Standard library only: `loop/vendor.py` copies this package into each repo's `.devkit/loop/`, where CI and the deploy watcher run it.
Modules: config (extends, merge, validate), zones (red or green per path), pathguard, integrity, reviewgate, automerge,
dispatcher, author, digest, planner (goal epics), goals (their format), deps (merged and deployed), watcher, gh, jira.
"""
VERSION = "1.0.0"
MAJOR = int(VERSION.split(".")[0])
