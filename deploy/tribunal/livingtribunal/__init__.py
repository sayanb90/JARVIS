"""TheLivingTribunal (SCRUM-416): timed sessions in which Vision and tradestone work through tasks together, with an orchestrator.

The design, approved by the owner on 31 Dec 2026, is the Notion page "TheLivingTribunal - Multi Agent workflow".  deploy/tribunal/setup.sh
installs a root-owned copy of this package, so no agent can change the program that limits it.  Standard library only, on purpose.

  rules     the numbers: times, turns, tasks, models, what a task script may write
  box       runs one command as one user in a systemd sandbox
  messages  the message forms, their checks, and the folder where every message is kept
  selector  which model answers a message
  turns     one agent turn: one fresh `claude -p` run on one message, which returns one message
  session   the session: plan, work, close, summary to the phone
  runner    runs a merged task script on production, inside the limits
  selfcheck proves on the server that the sandbox holds
  cli       the `tribunal` command
"""
