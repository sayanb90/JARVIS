"""Task scripts: the only way an agent session can change something in production (SCRUM-416).

Vision writes one and opens a PR; once it is merged and live, a session can ask tradestone to run it.  The runner
(deploy/tribunal/livingtribunal/runner.py) starts it as  python -m ops.tasks <name> plan | apply | check  and holds it to its plan.

A task is a module ops/tasks/<name>.py (a-z, 0-9, _) with three functions and no arguments anywhere: a go-ahead is for exactly this script.

  plan()   -> dict   {"writes": [...], "minutes": 1-420, "heavy": bool, "text": "what will change, in one or two sentences"}
                     writes: existing folders or files of computed data, as store/signals/..., store/derived/..., store/reduced/...,
                     store/reports or store/viewer-cache; as narrow as possible, because each is backed up first
                     minutes: a safe upper limit; the run is stopped after it.  heavy: more than about 1 GB of memory, or a long read
                     Writes nothing: the sandbox would refuse it
  apply()  -> None   does the work; raises on failure.  Paths come from JARVIS_LAKE and JARVIS_SIGNAL_STORE
  check()  -> str    reads the result back and says what it found; raises when it is not right, and then the backup goes back

There is no network, no key and no admin right in there, and only the folders of `writes` can be written.
"""
