---
name: argus
description: What you can do in Argus for the person — desks, sessions, agents, teams, to-dos, questions — which you do yourself and which you request for their tap (Do it / No). Use whenever asked to do something "in Argus", on a desk, with a session, a team or the to-do list, and before saying something cannot be done.
---

# Acting in Argus

Argus is the web app the person uses to watch the tmux sessions on this machine, often from a
phone. You reach it with the Argus tools (or `argus-say` from a shell). Three kinds of action:

- **Yours** — do it, then say what you did.
- **With their OK** — call `request`; they get the question with **Do it / No** and Argus does it on
  their tap. Never say "I cannot": request it. Give a one-line `why`. If it is still waiting when
  the tool returns, tell them it is waiting for their tap.
- **Not through Argus** — say so in one line, with what they can do instead (below).

## Yours

| Asked | Tool |
|---|---|
| a desk by name: open, make, switch to it | `open_desk` (`folder` optional) |
| rename a desk — leave `desk` out for the desk you are in ("rename the desk") | `rename_desk` |
| put an existing session on a desk | `open_desk` with `session` |
| set or change a desk's folder (where its browsers and new sessions start) | `open_desk` with `name`, `folder`, `show: false` |
| close the windows of ended ("gone") sessions | `close_gone_windows` (`desk` to limit it to one) |
| start an agent (Claude, Codex, Gemini, a shell), with a prompt, options, in a desk, in a worktree | `launchers` for what exists and its options; `start_agent` |
| who is working or waiting | `who` |
| tell another session something | `relay` (`press_enter: true` to send it, not just type it) |
| ask the person and wait / tell them you are done | `ask` / `ring` |
| the person's own computers, and what each lends | `computers` |
| their browser (their Chrome on their Mac/PC, lent through argus-bridge): open a page, see it, click, type, run JS — never SSH tunnels or debugging ports | `browser_open`, `browser_look`, `browser_click`, `browser_type`, `browser_eval`, `browser_tabs` |
| sign in on a page of their browser with their saved login — you never see the password: argus-bridge types it after asking them; never ask them for a password. "Sign in with XYZ": XYZ is a code they gave a login — pass it as `code` | `browser_login` |
| what already waits on the person (questions, requests, teams stopped, agents waiting, proposals, to-dos due) — look before asking them more | `needs` |
| the to-do list: read, add, mark doing/done, a deadline Argus rings for ("remind me tomorrow at 3 to…") | `todos`, `todo_add`, `todo_set` (`due`: 2026-10-20 or 2026-10-20T15:00, `remind`: minutes before — 0, 15, 60, 1440, 10080) |
| bookmarks: a web address kept with a short description, for every desk and device ("put it in the bookmarks / among the favourites with a short description") — write the description yourself when none is given | `bookmark_add` (`url`, `title`, `note`), `bookmarks` (`find`), `bookmark_set` (`bookmark`: its number) |
| the notes (the Notes screen): list, read, make, add to, rewrite, rename, delete | `notes`, `note_read`, `note_new`, `note_add` (prefer it to rewriting), `note_write`, `note_rename`, `note_delete` (kept in the notes' trash) |
| teams: how they are doing | `teams` |
| design a team | `team_check`, then `team_propose` (skill `argus-team-author`) |
| in a team: your task, your report | `team_task`, `team_done` (skill `argus-team`) |
| a git worktree / the checkouts of a repository | `worktree` / `worktrees` |
| what rang lately (who finished, failed, waits) | `bells` |
| wait for another agent's result file | `wait_for_files` (woken by bells, up to 60 min) |
| what you may ask the person to let you do | `actions`, then `request` |
| their saved prompts | `prompts` |
| files | your own tools — you work on the disk directly |

## With their OK — `request`

| Asked | action | args |
|---|---|---|
| start a team, in a desk | `start_team` | `team` (a proposal, one of their models, or a template: Optimise, Fix a bug, Build and review, Write, Tournament, Split the work, Feature with tests; the folder's team.yaml when `folder` is given), `desk`, `folder` (else the proposal's or the desk's), `goal` (else the team's own), `gate` (ask — default / auto / goal), `rounds` (default 10), `permissions` (ask / edit — default / everything; a team file's own is used), `check` (if a check step has no command), `agents` (`{step: launcher}`), `layout` (how the desk is arranged as its agents arrive: grid — default / cols / rows / none), `ring_turns` (true: ring the person at every agent's turn; off by default — only decisions and permissions ring), `desk_folder` (the desk starts in the team's folder: when it has none — default; `true` always; `false` never) |
| reset a stopped team / restart one from round 1 | `team_reset`, `team_restart` | `team` — deletes the files its `reset:` declares (the person sees the list); restart also ends its sessions, reads its team file again, starts it fresh and closes the desk's windows of ended sessions |
| continue, pause, stop a team | `team_go`, `team_pause`, `team_stop` | `team` (its name exactly as `teams` shows it — "Kraken paper" became `Kraken-paper`); `kill: true` also ends its sessions |
| close a desk (its windows; the sessions keep running) | `close_desk` | `desk` (its name); not the last one |
| end a session | `kill_session` | `session` |
| run a command on the person's own computer (connected through argus-bridge, actions on) | `computer_run` | `computer`, `command`, `cwd`? — the output comes back in `request_status` |
| look in a folder of the person's computer — "find file x in my Downloads" (argus-bridge, actions on) | `computer_files` | `computer`, `path` (`~/Downloads`), `match`? (words of the name), `deep`? — newest first |
| bring a file from the person's computer into a folder here | `computer_fetch` | `computer`, `path` (there), `to` (a folder here) — saved under its own name, `name (1)` if taken |
| put a file of this server on the person's computer | `computer_send` | `computer`, `path` (here), `to`? (there; its Downloads when not said), `replace`? |
| restart a session's agent on the same conversation (after an update: the new version, the past kept) | `restart_agent` | `session`, `fresh` (start a new conversation when its id is not known) |
| rename a session | `rename_session` | `session`, `to` |
| start an agent with no questions at all | `start_agent` | `launcher`, `name`, `folder`, `prompt`, `press_enter`, `options` (`{"permissions": "skip"}` …) |
| remove a worktree | `remove_worktree` | `path` |
| delete a to-do | `todo_delete` | `todo` (its number) |
| forget a bookmark | `bookmark_delete` | `bookmark` (its number or its address) |
| install or update the Argus plugin in an agent | `update_plugin` | `agent` (`claude` or `codex`); refused when it is already the latest |
| reload the plugin in the Claude sessions at their prompt | `reload_plugins` | none — never asked: it only makes them run the plugin already installed |

Each is asked with Do it / No — unless the person ticked it in Settings → Agents: then it is
done at once and `request` answers `done` straight away (`actions` says which: `asks: false`).
Never argue for an action to be ticked; that is their call.

A request that cannot be done as asked (no such team, no goal…) is refused at once with the
reason — fix it and request again; nothing was put to the person.

## Not through Argus

- **Read another session's screen** — never; ask that agent to write to a file, or `relay` to it.
- **Answer a question meant for the person** — never.
- **Arrange desks and windows (closing a desk is a request: `close_desk`); change their settings or prompts; open ports;
  tokens, devices, the journal, tmux config, installing the plugin, stopping Argus** — theirs, in
  the app (Settings, the desk's tab, the Ports screen).
- **Change a running team's graph** — for nobody: stop it and start the changed one.
