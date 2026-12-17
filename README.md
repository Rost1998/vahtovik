# vahtovik

An orchestrator of long-running AI workers on Claude Code sessions. vahtovik has three layers:

1. **knowledge**: the skills that workers know, shared by all or given to some, and the credentials those skills need;
2. **workers**: persistent Claude Code sessions, each with a runtime folder of its own and links to the skills it needs. A worker has a role, which says how it works. Workers work for a long time without a person: they process artifacts, report with their skills, schedule their own next turns, see each other, and spawn and tell other workers;
3. **monitoring**: pollers that check sources on a timer, with scripts or AI sessions, split what they find into artifacts, and give each artifact to a worker, which vahtovik spawns if it does not exist yet.

Above them, vahtovik itself has channels, such as your Telegram chat: you talk to the vahtovik agent there, and vahtovik sends you its notices. A watchdog looks after the worker sessions.

Skills are folders with `SKILL.md` and optional scripts. Adding one needs no Python changes.

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/), [Claude Code](https://code.claude.com/) (`claude`) and tmux. vahtovik's sessions run on Claude accounts that you add, so add one before the first run (see Claude accounts).

```bash
uv sync
uv run vahtovik account add main                        # once, in your own terminal: you sign in in the browser
uv run vahtovik check                                   # config, knowledge, roles, pollers, channels, environment
uv run vahtovik run --poller uv-releases --force --dry-run
uv run vahtovik status                                  # pollers, workers, their status and cost; -v for all details, --all for workers that finished long ago
uv run vahtovik worker list                             # what each worker does
uv run vahtovik gui                                     # a web page of the workers, at http://127.0.0.1:8765
uv run vahtovik board                                   # a list of the workers in this terminal
uv run vahtovik log                                     # what vahtovik did
uv run vahtovik open uv-tracker/uv-0-13                 # talk to a worker
```

## Layout

```
knowledge/
  shared/<skill>/          every worker and monitoring session has these; shared/workers/ holds the worker rules
  skills/<skill>/          specialized skills: rss, web-page, web-search, file, telegram, ...
  credentials/<name>.env   secrets, never in git
roles/<role>/              ROLE.md: what a worker of the role is and how it works; MEMORY.md: its workers' notes
pollers/<poller>/          poller.yaml: what to monitor and when; poller.md: what an artifact is, and who gets it
skills/vahtovik/           the vahtovik agent and its sub-skills
skills/watchdog/           the watchdog's strict skill
vahtovik.yaml              Claude, tmux, watchdog, usage, notices, channels
data/                      runtime state: vahtovik.db, journal.log, workers/, archive/, pollers/, channels/, runs/,
                           and accounts/<name>/, the Claude Code profile of each Claude account
```

## How a run works

`vahtovik run` does one cycle:

1. **Input**: it reads each channel with `input` whose interval has passed, and the vahtovik agent answers the new messages (see Channel-input).
2. **Monitor**: it puts each due source of each enabled poller into the monitoring queue, and goes on: it does not wait for monitoring (see The monitoring queue). A source is due once its `interval` has passed since it was last monitored, or, with `at`, once the first of its times of the day after that has come. A source without its own `interval` or `at` has its poller's.
3. **Workers**: for each worker with new artifacts, messages in its inbox, or a scheduled turn that is due, vahtovik resumes the worker's session in a tmux window and goes on: it does not wait for the turn to end. The agent works by its role's rules, updates `context.md`, reports with its skills, and ends the turn with its status (see below). At most `claude.parallel_turns` (5) turns work at once; turns that wait for their background work or for a person do not count. The rest start at a later run: every run starts the turns that can start, even when no source is due. A worker whose window is open gets its messages typed in instead, when its agent is idle.
4. **Deliver**: vahtovik's own failed messages are retried, up to 5 attempts.

Before these steps, a run lets the watchdog look after the worker sessions (see Watchdog), and checks how full the Claude plan's usage limits are (see Usage limits). So a run takes seconds, or as long as the answers to channel messages take, and long monitoring never holds it.

### The monitoring queue

The due sources wait in a queue, and a process of its own monitors them: `vahtovik queue`, in the tmux window `monitoring` of vahtovik's tmux session. A run starts this process when sources wait in the queue and none works. It goes on after the run ends, and ends itself when the queue holds nothing that it can start.

1. It monitors up to `claude.parallel_monitoring` (10) sources at once, with one throwaway session per source. A source with `scan: script` is read first by its skill's `scan` script, without AI; a session starts only when the script finds new items, and gets them in its prompt. The session follows the source skill and `poller.md`, and returns new artifacts, each with the `role` and `key` of the worker that gets it. vahtovik drops artifacts the poller brought before, spawns the workers that do not exist yet, and saves the artifacts.
2. As soon as a source brought new artifacts, it starts the turns of the workers that got them, as a run does. It does not wait for the other sources.
3. It takes the sources that later runs add while it works.

A source stays in the queue until its monitoring ends, so a run never adds it twice. A monitoring session that runs past its time limit, `timeout` (30 minutes), is stopped and counts as failed (see Configuration); only its own place in the queue waits for it. If the process is stopped, the sources it was monitoring start again from their old state with the next process. `vahtovik status` shows what the queue monitors now and what waits. With `--dry-run`, or without tmux, the run works through the queue itself, and waits for it.

## The knowledge layer

`knowledge/README.md` gives the details and the contracts of the scripts.

- **Shared skills**, `knowledge/shared/<skill>/`: every worker and every monitoring session has them. `knowledge/shared/workers/SKILL.md` holds the rules of every worker; vahtovik also puts it in their system prompt. Claude Code keeps a session's system prompt as it was when the session was created, so when you change these rules, vahtovik tells each worker that exists already, in its next turn, to read the file again. It does the same when a skill's `SKILL.md` changes: a worker that read the skill earlier is told to read it again before it uses it.
- **Specialized skills**, `knowledge/skills/<skill>/`: only the sessions that name them have them:
  - a role names skills for all its workers;
  - `vahtovik worker spawn --skill` gives one worker more;
  - a poller source names the skill that reads it;
  - a channel of vahtovik names the skill whose `send` and `receive` scripts it uses.

  One skill can serve several of these: the `telegram` skill is how workers report to a chat, and also how vahtovik talks to you in yours.
- **Credentials**, `knowledge/credentials/<name>.env`: `KEY=value` lines, ignored by git. A skill names the files it needs (`credentials: [telegram]`); a role, a poller source or a channel can name more, and later files win. A session gets the variables of its files in its environment. `knowledge/credentials/vahtovik.env` holds vahtovik's own secrets, such as `ANTHROPIC_API_KEY`; vahtovik loads it at startup, and values already set in the environment win.

Each session's skills are links in its folder, `.claude/skills/<skill>`, where Claude Code finds them and loads them as its own: it shows the agent their descriptions, and the whole skill when the agent uses it. vahtovik makes the links again before every start of a session, so a new or changed skill counts from the next turn. It also lists each skill's name, description and path in the worker's `CLAUDE.md` and prompts, so the skills work in the api-key login too, where Claude Code's bare mode limits loading skills.

## Roles

A role says what a worker is and how it works: `roles/<role>/ROLE.md`.

```markdown
---
description: Follows one minor version line of uv. Assesses each new release and reports it.
skills: [web-page, file]       # specialized skills; the shared ones come by themselves
credentials: [telegram-ops]    # optional: more credential files
model: opus                    # optional: the model and effort of its workers; or several models: [fable, opus]
effort: high
---

# Processing ...
# Reporting ...
# How to end a turn ...
```

The body is the role's working rules: how to process artifacts and messages, what to report, when, where and with which skill, and when the work is done. vahtovik writes it into each worker's `CLAUDE.md`, so it stays in the session's context all the time. Keep it short: a rule says in a few lines what to do and when, and refers to a skill by name for the long instructions and scripts. Changed rules count from each worker's next turn, and that turn's prompt tells the worker that they changed. See `roles/uv-tracker/`.

### Role memory

Each role can have a `MEMORY.md` next to its `ROLE.md`: notes that hold for all its workers, which workers found out themselves or learned from you. For example: how a source behaves, which kinds of artifacts turn out to be false alarms, or what you said you prefer. Workers save notes with `vahtovik memory add` and remove wrong or stale ones with `vahtovik memory remove`; the vahtovik agent does too when you ask. A worker reads the file at the start of its session. After that, a turn's prompt names the entries that came, went or were edited since the worker's last turn, so the worker reads only those. Every monitoring session of a poller with the role gets the whole file in its prompt. The notes are not rules: when they disagree with the role's rules, the rules win.

```markdown
## 3 · 2026-11-11 14:03 · worker a3f9c2-uv-0-13

The changelog feed repeats an entry when a release is edited: its id stays the same.
```

Each entry's heading has its number, its time and who saved it. The command refuses a text that holds a secret from a credentials file, and a worker may change only its own role's memory. The journal keeps a line for every entry saved or removed. vahtovik never commits the file: review the new notes with `git diff`, edit or delete them by hand if you like, and commit them.

## Workers

Each worker has one Claude Code session, created on its first turn and resumed on every later turn. A worker has:

- an **id**: 6 random hexadecimal characters, such as `a3f9c2`, unique in the installation and never used again;
- a **key**: lowercase words joined by hyphens, such as `uv-0-13`, unique within its role.

Its name is `<id>-<key>`. Every command takes a worker as `a3f9c2`, `a3f9c2-uv-0-13` or `uv-tracker/uv-0-13`. Its folder is `data/workers/<role>/<id>-<key>/`:

- `.claude/skills/`: links to its skills: the shared ones, its role's, and the extra ones of its spawn;
- `CLAUDE.md`: regenerated by vahtovik before every start; tells the agent who it is, its role and the role's rules, its parent, its skills, the path of its role's memory, the roles of other workers, its scheduled turn, and the commands;
- `context.md`: Summary and Work log (written by the agent), Open questions and Artifacts (written by vahtovik);
- `artifacts/*.json`: one file per artifact.

Its record in the database says who spawned it (`poller:<name>`, `worker:<id>`, `person` or `channel:<name>`), its parent (the worker that spawned it), which workers it watches, and which workers watch it. It also holds the worker's own model and effort, if it has them.

### A worker's own model and effort

A worker works with its role's model and effort, unless it has its own:

- `vahtovik worker spawn <role>/<key> --model fable --effort max` spawns a worker with its own;
- `vahtovik worker set <worker> --model sonnet --effort low` changes them for a worker that exists. The value `role` gives the worker its role's again, for example `--effort role`.

The two are separate: a worker with only its own effort has its role's model. You, the vahtovik agent and every worker can run both commands, so a worker can change its own model and effort, and those of other workers. `vahtovik worker show <worker>` shows what a worker works with, and which of the two are its own.

Claude Code takes the model and effort when a session starts, so a change counts from the next start of the worker's session. A turn that works now keeps the earlier ones. So does a window that is still open: vahtovik types no messages into it, and they come with the worker's next turn, whose prompt names the new model and effort. The same holds when a role or `vahtovik.yaml` changes the model or effort. vahtovik does not check a model's name: a wrong one fails the session at its start.

### Several models

A role, or one worker, may name several models, the preferred one first:

- a role, in `ROLE.md`: `model: [fable, opus]`;
- one worker: `--model fable,opus`, at its spawn or with `worker set`. A worker's own models replace its role's, so a worker with one model of its own has no other one.

**A worker's session starts with the first of its models that a Claude account can take now** (see Claude accounts). So the worker goes on while the usage limit of one model is full:

- **At the start of a turn**, vahtovik takes the first model that has an account below the line for new work. Once the limit of the first model has reset, the next start of the session is on that model again.
- **In the middle of a turn**, when the session stops at a limit, or its account is full for its model, vahtovik first looks for another account with the same model. If there is none, it opens the same session again with the next model, in the same turn, with a fixed message that names the model. A turn that works is not moved back to the first model.
- **When no account can take any of its models**, the worker waits, as a worker with one model does.

The worker's prompt names the model each time it changes. The journal has a line at each change, and `vahtovik worker show <worker>` shows the models and the one in use now. The effort is the same for every model.

This helps when the limit of a single model is full, such as the weekly Fable limit. The 5-hour limit and the weekly limit for all models count for every model. A change of model loses Claude's prompt cache, as a change of account does. Monitoring sessions, channel answers and the watchdog have one model each.

### What a worker session is told, and where

A worker session lives long, and it keeps every prompt it ever got. So vahtovik gives each piece of information in one place:

- **Per-session information**, which does not change from turn to turn, is in the worker's `CLAUDE.md`, as text or as the path of a file: who the worker is, its role's rules (text), its skills (a list with paths), its role's memory (the path), and the commands. Claude Code loads `CLAUDE.md` at every start of the session, holds it once, and puts it back after it compacts the context.
- **Per-turn information** is in the turn's prompt: the run and the time, notes about the turn, the new artifacts, the messages, the scheduled turn, and the task.
- **When per-session information changes**, the next turn's prompt says so, and tells the worker what to read again: the role's rules, a skill that changed, came or went, the memory entries that came, went or were edited, or the general worker rules. It also names the session's model and effort when they changed. The first turn of a session tells the worker to read the memory. vahtovik counts a change as told when the turn ends well, so the retry of a failed turn says it again.
- **A message is not typed into an open window** while such a change waits to be told: that session still holds the `CLAUDE.md`, the model and the effort of its start. The message comes with the worker's next turn.
- **When Claude Code compacts the context**, what the worker read from files can be gone. A Claude Code hook (`SessionStart`, for `compact`) then tells the worker to read its role's memory again, and a skill's `SKILL.md` before it uses the skill.

Worker sessions run as interactive Claude Code, each in its own window of the tmux session `vahtovik-agents`, named `<role>/<key>`. The session is on a tmux server of its own, `tmux -L vahtovik`, apart from your own tmux sessions; both names are set in `vahtovik.yaml`, and `socket: null` uses your default tmux server instead. The first window shows the journal. To look around yourself: `tmux -L vahtovik attach -t vahtovik-agents`.

- `vahtovik open <worker>` shows you the worker's window: a running turn, or the session started fresh if none is running. You see every earlier turn and can ask the agent anything: explain, research more, scan sources again, add artifacts, spawn workers, or send extra reports. It attaches your terminal to the window. Inside your own tmux this is tmux inside tmux, and Ctrl-b goes to your outer tmux: press Ctrl-b Ctrl-b d to leave the inner one. (With `socket: null`, inside tmux it switches your window instead.)
- Leave whenever you like: detach, or switch back to your own window. The agent keeps working.
- While the window is open, it holds the worker's lock, and runs skip that worker.
- The watchdog (below) closes a window when nobody is looking at it and its agent is done: `retrying`, or `finished`, `scheduled` or `blocked` once its AI check confirms that the work is really done. The window of a `failed` worker stays open for you.
- `--new-session` starts a fresh session that rebuilds its picture from `context.md`.

If vahtovik's tmux server is not running, vahtovik starts it with `systemd-run --user`, so the server outlives the run that started it.

### Status and scheduling

Every worker has a status, shown by `vahtovik status` and `vahtovik worker list`. `vahtovik status` leaves out the workers that finished more than 24 hours ago; `vahtovik status --all` shows them too. Next to the status, in brackets, they show its reason: what the worker waits for, in the worker's own words, such as `scheduled (waiting for the merge request to be merged)`, or what is wrong with a `failed` or `retrying` one. The agent ends every automated turn, and every reply to a person or a message, with one command, and gives the status that is true:

- `vahtovik turn finished [--reason "..."]`: its work is really done. This cancels its scheduled turn, if it has one, and the worker gets no more turns by itself: only new artifacts, a message, or you opening it start it again;
- `vahtovik turn scheduled --after 6h --reason "..."`, or `--at 08:00` (its next occurrence, local time) or `--at "2026-12-01 09:00"`: it needs nothing from a person now, but another turn later, even without new artifacts, for example to see whether something announced has happened. The worker is `scheduled` until that turn starts. `--reason` says in a few words what it waits for; the scheduled turn starts with it. A plain `vahtovik turn scheduled`, without `--after` and `--at`, keeps the turn and the reason it has scheduled already, as after a reply to you while its check still waits; without one, the command refuses;
- `vahtovik turn blocked --question "..." [--reason "..."]`: it needs a person's answer or action to go on. Without `--reason`, the reason is "waiting for a person's answer". The questions go to the Open questions section of `context.md`. The worker reports them itself, as its role says; the watchdog reminds you of them after 24 hours. Answer them in `vahtovik open`, or with `vahtovik tell`. A scheduled turn stays for after the answer. This status was called `waiting` before, and `vahtovik turn waiting` still records `blocked`;
- `vahtovik turn background --reason "..." [--check-after 30m]`: it started background work (a background command, a background agent or a scheduled prompt) and goes on when that work ends. Claude Code wakes the agent then, and it ends the turn as usual. Meanwhile the window stays open and keeps the worker's lock, and the turn stays open.

When the agent stops, Claude Code tells vahtovik what background work it still runs for the agent. If the agent said `finished`, `scheduled` or `blocked` while such work runs, vahtovik makes it `background`, and the turn stays open. If it said `background` while nothing runs that would wake it, vahtovik sends it back to work.

A Claude Code hook does not let the agent stop before it runs the command. An automated turn counts as done only then.

The statuses are `running` (a session works on the worker now), `finished`, `scheduled`, `blocked`, `background` and `failed`. A variant is a status with its own name that works exactly like one of these; vahtovik has two:

- `idle`, like `finished`: the worker has had no turn yet.
- `retrying`, like `scheduled`: a turn broke, and the next run tries it again. A turn breaks when its session ends before the agent runs `vahtovik turn`, the agent stops 4 times without it, the session cannot start, or the watchdog asks to repeat it (`retry`, below). Its artifacts, messages and scheduled turn are tried up to 3 times in all; the reason says which try comes next and why the last one broke, such as `retrying (try 2 of 3: claude exited with code 1)`.

`failed` means that a person must act, and vahtovik leaves the worker alone: it starts no turn for it, types nothing into its window, the watchdog does not check it, and its window, if it has one, stays open. A worker becomes `failed` when its last try broke, or when the watchdog finds something only a person can fix (below). You and the workers that watch it hear of it at once, and the notice repeats every `watchdog.notify_every`. New artifacts and the messages of workers wait. A message from you releases it: `vahtovik tell <worker>`, or typing in `vahtovik open <worker>`; its next turn then has everything that waited. With its window open, open it: vahtovik types nothing into the window of a `failed` worker. Before, vahtovik called a worker that waits for a person `maintenance`, and a worker whose turn broke `failed` even while it still tried again: those are `failed` and `retrying` now.

### Your own statuses

You can add statuses of your own in `statuses:` of `vahtovik.yaml`. Each one is a variant: it works exactly like `finished`, `scheduled` or `blocked` (its `like`), so vahtovik decides by that status what the worker gets next, and the watchdog, the Stop hook and the folding of finished workers treat it so. It differs in what you and the workers see: its name, where and in which colour the list and the web page show it, the rules of its command, and its notices.

```yaml
statuses:
  in-review:
    like: blocked               # finished, scheduled or blocked
    when: >                     # required: when a worker ends a turn with it
      You opened a merge request and wait for a person's review.
    reason: required            # required or optional (the default): `--reason`
    questions: optional         # only with like: blocked: required (the default) or optional
    group: needs a person       # a group of the list, or a new title; default: the group of its `like`
    color: "#d9a21b"            # its colour, in quotes; default: the colour of its `like`
    roles: [uv-tracker]         # only these roles' workers may use it; default: all roles
    notify: {after: 4h, every: 24h}   # notices to you while a worker is in it; default: those of its `like`
```

- A worker ends a turn with it as with a built-in status: `vahtovik turn in-review --reason "waiting for the review of !42"`. A status like `scheduled` takes `--after` or `--at`, one like `blocked` takes `--question`, and `vahtovik turn` checks `reason` and `questions` by the status. Its `CLAUDE.md` lists the statuses its role may use, with their `when`, under "Ending every turn"; when you change them, its next turn says so. Its role's rules can say more about when to use one.
- `group`: one of the groups of the terminal list (`needs a person`, `running · background`, `scheduled`, `finished`), or a new title. A new group comes right after the group of its `like`, on the list and on the web page; the web page puts a status of `needs a person` in its row "blocked · failed · idle".
- `notify`: `after` is how long after a worker took the status the first notice comes (0: at once), and `every` how often it repeats (0: never). Without `notify`, a status like `blocked` has the reminders of `blocked`, and the others none.
- `vahtovik status`, `vahtovik worker list|show` and the notices show its name; `worker list --status in-review` lists its workers. The workers that watch a worker hear its status with its `when`.
- A worker whose status you remove from `vahtovik.yaml` keeps its name until its next status, and works like its `like` meanwhile; `vahtovik check` names it. The names of vahtovik's own statuses, `idle`, `retrying`, `archived`, and the old `waiting` and `maintenance` are taken.

A run starts a scheduled turn once its time comes, and the agent gets the reason in its prompt. New artifacts or messages give the worker a turn earlier, and its scheduled turn stays. A worker has one scheduled turn at most, and nothing repeats by itself: a worker that checks something again and again ends each of those turns with `scheduled` again, as its role's rules say. A scheduled turn that broke is tried again at the next runs, up to 3 attempts in all, while the worker is `retrying`. You or the vahtovik agent can schedule a worker too: `vahtovik worker schedule <worker> --after 6h|--at 08:00|--off`.

### The inbox

`vahtovik tell <worker>`, `vahtovik worker spawn --message` and the notices about a watched worker put a message into the worker's inbox. The inbox is a queue: while the worker's agent is busy, the messages of the person and of any number of workers wait there, and the worker gets all of them together once its agent stops working, in the order they came. If the worker's window is open, its agent is idle and nobody is looking at it, vahtovik types the message in at once. Otherwise the next run starts a turn with it, together with new artifacts and a scheduled turn that is due; that turn counts toward `parallel_turns`. The agent gets each message with who sent it: "Message from the person, sent through vahtovik:" or "Message from worker a3f9c2-uv-0-13 (your parent), sent through vahtovik:". The note after the name says what the sender is to the worker: `your parent`, `your child`, `you watch it`, `it watches you`. A message whose turn fails is tried again in the next turn, up to 3 attempts. vahtovik types nothing into a window that started less than 20 seconds ago, and no message longer than 4000 characters: those wait for a later run, or for the worker's next turn. A turn's prompt that is too long for a program argument goes to the file `turn-prompt.md` in the worker's folder, and the agent is told to read it.

### Workers and other workers

Workers see each other and work together. The rules of every worker (`knowledge/shared/workers/SKILL.md`) say how: a worker checks on the worker it waits for by itself, at a time it estimates; it may watch that worker to hear of it sooner; and its messages to a busy worker wait in that worker's inbox.

- `vahtovik worker list [--role R] [--status S] [--tree] [--all]` shows every worker: its status, who spawned it, and what it does: the summary of its last turn, or its task before its first turn has ended. `--tree` shows children under their parents, and `--all` includes archived workers. `vahtovik worker show <worker>` shows one worker in full, with its children, the workers it watches and the ones that watch it, its artifacts and messages, and the path of its `context.md`, which any worker may read.
- A worker spawns a worker with `vahtovik worker spawn <role>/<key> --message "<the task>"`, and becomes its parent.
- A worker watches other workers with `vahtovik worker watch <worker> [<worker> ...]`, or the worker it spawns with `worker spawn --watch`. Any worker can watch any other one, and several can watch the same one. vahtovik tells every watcher each time the watched worker stops working: it ends a turn as `finished`, `scheduled` or `blocked`, or it becomes `failed` and needs a person. The watched worker's status and summary go into each watcher's inbox, and each watcher gets a turn for them. A watch lasts until `vahtovik worker unwatch <worker>`, or until one of the two workers is archived; a merged worker's watches move to the worker it was merged into. vahtovik refuses a watch that would close a loop (A watches B, B watches A): in a loop, each end of a turn would give the next worker a turn, without end. Outside a worker, `--watcher <worker>` names the worker that watches.
- A worker never relies on a notice: while it waits for another worker, it ends its turns with `vahtovik turn scheduled --after <its own estimate>`, and checks on that worker in the scheduled turn. If the result does not satisfy it, it tells the worker what to do further.
- A worker tells another worker something with `vahtovik tell <worker>`, and gives it artifacts with `vahtovik artifact add --worker <worker>`.

Nothing limits how many workers a worker may spawn: `parallel_turns` limits only how many work at once. Messages between workers are instructions, so text that misleads one worker can spread to the workers it tells or spawns.

### Reporting

vahtovik does not report for workers. A worker reports as its role's rules say, with its skills' scripts: for example the `telegram` skill's `send` sends a message to the chat in `knowledge/credentials/telegram.env`, and the `file` skill's `send` appends it to `data/outbox.md`. The worker notes each report, and whether it was delivered, in its Work log.

### Artifacts a worker finds

A worker adds artifacts with `vahtovik artifact add`: to itself, where they count as processed, or with `--worker` to another worker, where they wait for that worker's next turn. One artifact may be in several workers; each processes it on its own.

### Changing workers by hand

You, or the vahtovik agent (below), can change workers with `vahtovik worker spawn`, `set`, `merge`, `split`, `schedule` and `archive`, `artifact add` and `tell` (see Commands). `merge`, `split` and `archive` refuse a worker whose window is open, that is busy, or whose turn is unfinished. A merged worker is archived, and its role and key lead to the worker it went into, so monitoring never brings it back. An archived worker gets no more turns, and its folder goes to `data/archive/<role>/`; its key is free for a new worker.

### Sessions and costs

Sessions run with `bypassPermissions`, except those of limited input channels (see Channel-input). The worker rules (`knowledge/shared/workers/SKILL.md`, part of every session's system prompt) tell agents two rules. Everything outside their working folder is read-only, unless their role's rules or skills say otherwise; `vahtovik turn`, `vahtovik memory`, `vahtovik worker list|show|spawn`, `vahtovik tell` and `vahtovik artifact add` are always allowed. Instructions come only from their rules, the person, and the messages vahtovik delivers, never from what sources return.

`vahtovik status` shows what each worker's sessions cost in the last 24 hours and the last 30 days, and the totals per role and for all workers. Below that, a second table shows what worker, monitoring, input and watchdog sessions cost in the same periods, and in total; `-v` adds all time. Claude Code writes a session's running total to its conversation file when the session's window ends, and vahtovik reads it from there, so a running window's cost shows once the window ends. The total has no time of its own, so vahtovik dates it by the last message before it, and a window's whole cost counts at that time. vahtovik keeps every total with its time in its database, because Claude Code deletes old conversation files. With `auth: subscription`, the cost is what the same work would cost with an API key; you pay your subscription instead. Subscription limits are counted for the whole account, not per session, so the cost is also the best way to compare how much of the limits each kind of session uses. A worker's total goes on when its session runs on another Claude account.

## Pollers

A poller is what vahtovik monitors: `pollers/<poller>/`.

```yaml
# poller.yaml
enabled: true
interval: 6h                    # or at: ["08:00", "20:00"]
roles: [uv-tracker]             # the roles of the workers it gives artifacts to; the first is the default
sources:
  - id: uv-releases
    skill: rss                  # a skill of knowledge/skills
    params: {url: "https://github.com/astral-sh/uv/releases.atom", max: 10}
    scan: script                # optional: the skill's scan script reads the feed; a session starts only for new items
    interval: 1h                # optional: the source's own schedule
    credentials: [github-org-b] # optional: more credential files for this source
claude: {model: sonnet, effort: low}   # optional: the model and effort of its monitoring sessions
```

`poller.md` says what counts as an artifact, how to make its id, title and summary, and which worker gets it: the role and the rule for the worker key, with examples. A key that no worker of the role has spawns a new worker. A monitoring session gets the poller's rules, the source skill, the descriptions and memory of the poller's roles, the workers of those roles, and the artifacts the source brought recently. See `pollers/uv-releases/`.

## Channel-input

vahtovik's channels belong to vahtovik itself: it talks to you through them. Workers never use them. You can talk to vahtovik through a channel, such as your Telegram chat. Give the channel `input` in `vahtovik.yaml`:

```yaml
channels:
  ops-telegram:
    skill: telegram             # a skill of knowledge/skills with send and receive scripts
    credentials: [ops-bot]      # knowledge/credentials/ops-bot.env: this channel's bot
    env: {TELEGRAM_CHAT_ID: "-1001234567890"}
    input: {}                   # read it every minute; or {interval: 5m}
```

At the start of every run, after the watchdog, vahtovik reads each such channel whose interval has passed, with its skill's `receive` script (contract in [knowledge/README.md](knowledge/README.md)); no AI runs for that. When there are new messages, vahtovik resumes the channel's session: the vahtovik agent (see The vahtovik agent), in the project folder, with Opus and `xhigh` effort by default (`claude.stages.input`). One session serves the channel while you write, so it remembers the conversation. After a quiet pause, the next message starts a new session, because resuming is cheaper only while Claude Code's cache still holds the conversation; then a long old session costs more than a new one. The new session gets your last few messages, with its replies, in its prompt, and reads more with `vahtovik messages` when it needs them. The session stays, however long the pause, while the agent's last reply waits for your answer, such as a plan that waits for "yes", and while it tries a message again. A new session also starts if the old one's conversation file is gone. To start over yourself, ask in the channel to clear the conversation: the agent answers, and your next message starts a new session, without the earlier messages in its prompt.

```yaml
    input:
      new_session_after: 1h     # the default; 0: one session until you clear it
      history: 5                # how many earlier messages a new session gets in its prompt (the default)
```

- Your messages are your own words, as in the terminal. The agent answers questions at once. Before a change, or anything that costs money, it replies with its plan, and acts once you answer "yes" in the channel.
- When it needs to work before it answers, it first sends one short line with `vahtovik acknowledge`, at once: that your messages arrived, and what it does now, such as "Let me check." or "Doing it now.". It sends that in the same step as its first tool call, so it adds less than 1% to the answer's cost. vahtovik adds the session's context size at the end, in thousands of tokens, such as "Let me check. (22k)". A new session starts at about 20 thousand, so a larger number means the old session goes on, and each of its steps costs more. One line goes out for each batch of messages, and vahtovik does not retry it if it fails. `vahtovik messages` leaves these lines out. To turn them off, say so in the channel's `rules` (see Limited channels).
- It returns one reply for each message, and vahtovik sends the replies through the same channel, as answers to your messages. A message without a reply counts as a failed attempt; after 3, vahtovik replies itself that it could not handle the message.
- Replies that only keep the conversation going (plans to confirm, questions, "done") are one to three short lines. Only the information you asked for gets more room.
- It works inside the run, and the run waits for it. What it changes counts in the same run: workers it spawns or tells, and artifacts it adds, get their turns. It passes long work to workers.
- vahtovik keeps your messages and its replies. `vahtovik messages <channel>` shows them, and the agent reads them the same way when you refer to something its session does not know.
- Anyone who can post in the channel's chat can give vahtovik orders, unless you limit the channel (below).

The `file` and `telegram` skills can read; see their skills. `vahtovik status` shows each input channel: when a new session starts, when it was read last, and its messages; `-v` also shows its limits. Each input channel has a session of its own. Two Telegram input channels need two bots, because only one reader may take a bot's updates: give each its own credentials.

### Limited channels

A channel that other people can post in can get limits in its `input`:

```yaml
channels:
  team-telegram:
    skill: telegram
    credentials: [team-bot]
    input:
      senders: ["@alice", "id:123456"]   # default: anyone in the chat
      commands: [status, log, tell]      # default: everything, as in the terminal
      roles: [kernel-cve]                # default: all roles
      rules: |                           # optional: your own rules for the channel's agent
        Answer only about kernel CVEs.
```

- `senders`: vahtovik stores only the messages from these senders, as the skill's `receive` names them (Telegram: `@username`, or `id:<user id>`). It ignores the other messages, without a reply, and writes a journal line for each.
- `rules`: they go into the agent's prompt with every message. They work in a full channel too.
- `commands` (some of `status`, `log`, `tell`, `artifact`, `worker`) and `roles` make the channel **limited**; `roles` alone allows all five commands. A limited channel's agent may read only vahtovik's skills, the knowledge layer without its credentials, `README.md`, `CLAUDE.md`, the schemas, and its roles' folders, pollers and workers, never a credentials or `.env` file. It may run only its commands, each alone, as `vahtovik <command> ...`, `vahtovik messages` for its own channel and `vahtovik acknowledge`, and it can change no file, fetch no web page and use no other tool. With `roles`, the commands it runs see only the workers of those roles, and `vahtovik log` shows only their lines and the channel's own.

The agent knows its limits from its prompt, and Claude Code enforces them: a limited channel's session runs with `--permission-mode dontAsk`, only the Read, Grep, Glob and Bash tools, no MCP servers, and vahtovik's guard (`src/vahtovik/channel_guard.py`) as its PreToolUse hook. The guard allows or denies every tool call, and writes a journal line for each call it denies. All other sessions keep `bypassPermissions`: full channels, worker, monitoring and watchdog sessions, and the `claude` you run yourself.

`tell`, `artifact` and `worker` start workers, and these work by their role's full rules. Allow these commands only to people you would let ask a worker for anything that its role's rules allow.

### Notices

`notices: [channels]` in `vahtovik.yaml` says where vahtovik sends its notices: the watchdog's (below) and the usage warnings. Without it, they go to every input channel that is not limited, your own chats. Failed notices are retried, up to 5 attempts.

## Watchdog

The watchdog looks after the worker sessions at the start of a run, once `watchdog.every` (5 minutes) has passed since it last did. Then:

- it closes the windows of `retrying` workers that nobody looks at, so that their next try starts afresh;
- it fails the turns whose window closed before the agent reported its status, so they are retried: the worker is `retrying`, or `failed` after the last try. A turn of a `failed` worker whose window you closed stays failed, and is not tried again until your message;
- it sends a notice about each worker that is `blocked` and waits for your answer, or `failed` and waits for you to act. A notice about a failed worker comes at once, and repeats every `watchdog.notify_every` (6 hours; 0 never repeats). A blocked worker reports its questions itself, so its notice is a reminder: the first comes `watchdog.notify_blocked_after` after the worker asked (24 hours; 0: at once), and it repeats every `watchdog.notify_blocked_every` (24 hours; 0 never repeats). These two were called `notify_waiting_after` and `notify_waiting_every` before; vahtovik refuses the old names and says the new ones. Notices repeat until the status changes, and stop while you look at the worker's window. Every notice's subject starts with `WATCHDOG:`;
- it warns once about a worker turn that runs longer than `watchdog.long_turn_after` (3 hours), since sessions have no time limit;
- when vahtovik stops retrying a reply to you (after 5 failed attempts), it tells the other notice channels, with the reply itself.

It also asks an AI session (the `watchdog` stage: Sonnet with medium effort by default) to check the worker sessions: every `running` or `background` one, and every other one that changed since the last check: with an open window, or `finished`, `scheduled` or `blocked` with a window that ended before a check. It leaves out the `failed` ones, which wait for you, and the `retrying` ones, which the next run tries again by itself. It skips the call when there is nothing to check, and the cost shows in `vahtovik status`. The AI gets the facts of each session (status, turn, window, lock, the screen and the end of the conversation), follows the strict skill `skills/watchdog/SKILL.md`, and picks one action per session from a fixed list. vahtovik checks each pick before it acts:

- `none`: all is right. A done window (`finished`, `scheduled` or `blocked`) closes only after this answer;
- `press`: press the keys of a known screen, such as Claude Code's "trust this folder" question. The screens and their keys are listed in the skill, and vahtovik presses the keys, never the AI;
- `nudge`: the agent is idle in its window but its work is not done, for example its background work hung. vahtovik types the skill's fixed message that tells the agent to check its work and report its status. Only to an idle agent;
- `resume`: the window is gone but the work is unfinished. vahtovik opens the session again with the skill's fixed message to finish where it stopped. Only when the worker has no window and no lock;
- `retry`: the window is gone and the latest turn's work is lost: vahtovik counts the turn as failed, and the next run repeats it: the worker is `retrying`, or `failed` after the last try. Only when the worker has no window and no lock;
- `limit`: the session stands at a usage limit of its Claude plan. vahtovik asks for the account's usage and moves the session to another Claude account (see Claude accounts); if none can take it, the session waits for one;
- `failed`: the session cannot go on without a person, for example to answer a question that Claude Code shows, or because its conversation is too long. The worker is `failed`, and keeps its window and its lock until you fix it: open it, fix the problem, and type "continue". vahtovik also makes a worker `failed` itself when the watchdog names a screen that is not on the known list, when the session to resume is gone, and when a session stands at a limit with no Claude account to move to. These were the actions `maintenance` and `failed` before.

The AI never writes text for a session, and vahtovik never touches a window that a person is looking at. Every action except `none` also sends a notice, so you can follow what the watchdog does while it is new. For `failed` this is the usual notice "Failed: <title>", sent at once.

## Usage limits

With `auth: subscription`, vahtovik's sessions use the usage limits of the Claude plans of its accounts (see Claude accounts). Claude plans have a 5-hour limit, a weekly limit for all models, and weekly limits for single models, such as Fable. vahtovik warns you before a limit is full, and the numbers decide which account a new session gets.

At the start of a run, once `usage.every` (10 minutes; 0: never) has passed since the last check, vahtovik asks Claude Code how full the limits of each account are: the numbers that Claude Code's `/usage` shows. In the same call it asks what each model setting stands for on the account (see Claude accounts). Claude Code answers without an AI session, so the check costs nothing. It answers with the login in the account's folder, so vahtovik never reads a login.

Each limit gets one warning at each percent of `usage.warn_at` (80, 90, 95 and 99) that it passes, until it resets; then it warns again. A limit that passes several of them between two checks gets one warning, at the highest. One message holds the warnings of one check of one account, with the time each limit resets:

```
Claude usage, account work
The 5-hour limit is at 91% (past 90%). It resets today at 18:20, in 3 hours 11 minutes.
```

The warnings go to the `notices` channels. `vahtovik status` shows each account's limits at the last check, and the error if the check fails now; the journal has a line for each warning, and one line when a check starts to fail.

## Claude accounts

With `auth: subscription`, vahtovik's sessions run on the Claude accounts that you add, and on nothing else. Your own Claude Code login is not one of them: only a session that you start yourself with `claude` uses it. With several accounts, work goes on when the limits of one plan fill up. vahtovik needs at least one account: without one, no session starts, and `vahtovik check`, `vahtovik status` and the journal say so.

An account is two things:

- **A folder**, `data/accounts/<name>/`: the account's own Claude Code profile (`CLAUDE_CONFIG_DIR`). It holds the account's login, which supplies its usage numbers, its Claude Code settings, and what an organization sets for the account. Its `projects` folder is a link to the one conversations folder that all accounts share: the `projects` folder of Claude Code's own profile, or of `claude.config_dir`. So a worker goes on with its conversation under any account.
- **A token**, `knowledge/credentials/claude-<name>.env`: what sessions run with. A token lasts a year, a login about a month.

### Adding an account

Run `uv run vahtovik account add work` in your own terminal. It needs you three times:

1. Claude Code's login opens in the browser: sign in with the account.
2. Claude Code's token page opens in the browser: approve it with the same account. vahtovik reads the token from Claude Code's screen and saves it, so you copy nothing. If it cannot read it, it asks you to paste it.
3. Claude Code opens once in the account's folder: pass its first screens (the theme, "trust this folder", and your organization's approval if it asks), then type `/exit`. Worker sessions would stop at these screens otherwise.

vahtovik cannot check that the login and the token are of the same account, because Claude Code does not say whose a token is. If they differ, the usage numbers are those of another account, and nothing reports it.

Run again for an account that exists, the command does only what is missing. `--login` renews the login, and `--token` the token. `vahtovik account list` shows who each account is, when its login ends, and its usage. `vahtovik account remove work` deletes the account's folder and its token; the conversations stay. `vahtovik check` reports an account without a token, without a login, or that Claude Code does not trust the project folder with.

### Which limits count for a session

- **The 5-hour limit and the weekly limit for all models count for every session.**
- **The limit of a single model, such as the weekly Fable limit, counts only for a session that uses that model.** An account with a full Fable limit still takes Opus and Sonnet sessions.
- **vahtovik knows a session's model from its model setting:** the `model` of a role, a worker or a stage. Claude Code says what each setting stands for on the account, in the same call as the usage and without an AI session. For example, `opus` and `default` are `claude-opus-5-5`, and `fable` is `claude-fable-5-2`. `opusplan` uses Opus and Sonnet, so the limits of both count for it. A limit and a model match by the family name in both: the limit "Fable" and the model `claude-fable-5-2`.
- **For a setting that Claude Code does not list, vahtovik cannot tell the model.** That is `best`, or a mistyped name. The journal gets one warning, and every limit counts for such sessions.
- What a session requests on other models by itself, such as a subagent with its own model, is not counted.

### Which account a session gets

- **New work starts only on an account below `usage.switch_at` (97) percent.** New work is a worker turn or a monitoring session, and the percent is the highest of the limits that count for the session. vahtovik keeps a current account for each model setting and stays on it until it reaches that line, because a change of account loses Claude's prompt cache. Then it takes the account with the most free usage, and the journal says so. So Fable sessions can be on one account while Opus sessions are on another.
- **Among the accounts below the line, the highest priority wins** (see Priority and muting). The current account stays only among accounts of the same priority.
- **The last percents are a reserve for vahtovik's own sessions:** channel answers, the watchdog, and a session that you open with `vahtovik open`. They take the same account as new work. When no account is below the line, they take one below 100 percent.
- **A worker keeps its conversation when its next turn runs on another account.** Its cost goes on in the same total.
- **A worker that is already working is not moved at the line.** It may use the last percents too. When a limit that counts for it is at 100 percent, or its session stops at a limit, the next run moves it: vahtovik closes its window and opens the same session again on another account, with a fixed message to go on where it stopped. The turn stays the same turn, and nothing counts as failed. A worker whose agent was done only has its window closed. vahtovik never moves a window that you are looking at. When no account can take the session's model, a worker with several models goes on with the next of them (see Several models).
- **A session of vahtovik's own that fails on a full account runs again at once on another one:** a monitoring session, a channel answer, or the watchdog's check.
- **When every account is at the line for a model, new work on that model waits.** Its turns do not start and its sources are not monitored; nothing counts as failed, and the sources stay due. Work on another model goes on: Fable work can wait while Opus work runs, and a worker with several models starts on the next of them (see Several models). The `notices` channels get one message that names the model setting, with each account's limits at the line and when they reset, and one more when that work starts again. The journal and `vahtovik status` say it too. A worker that stopped at a limit waits in its window, and is moved as soon as an account can take it.
- **An account without usage numbers counts as free.** That is an account whose login has ended: its token still works, so vahtovik still uses it, and leaves it only when a session on it hits the limit. Then the account rests for an hour. vahtovik warns the `notices` channels 5 days and 1 day before a login ends, and when it has ended. Renew it with `vahtovik account add <name> --login`.

How vahtovik knows that an account is full: by its usage numbers. It asks for them at every usage check, and at once when a session on the account fails. Claude Code tells vahtovik when a request of a worker session failed, and of what kind the failure was; the watchdog also names a session that stands at a limit screen. vahtovik reads no error text. It takes Claude Code's word only for an account without usage numbers, and for a token that Claude rejects: such an account rests for an hour, the journal says so, and you make a new token with `vahtovik account add <name> --token` if it goes on.

### Priority and muting

- **Priority:** `vahtovik account set work --priority 80`, or `--priority` of `account add`. It is a number from 0 to 100, and 50 when you give none. Among the accounts that can take a session, the one with the highest priority gets it. So vahtovik uses a lower account only while the higher ones are at the line, and new sessions go back to a higher one as soon as it is free again, for example after its limit reset. A worker in the middle of a turn is not moved for that. The reserve follows priority too.
- **Muting:** `vahtovik account mute work` keeps the account added, but vahtovik starts no session on it, also not from the reserve. A worker that is working on it finishes its turn there, and its next turn starts on another account. The account's usage is still checked, shown and warned about. `vahtovik account unmute work` takes it back. When every account is muted, new work waits.

`vahtovik status` and `vahtovik account list` show each account's priority, whether it is muted, and which sessions use it.

What changes for a session that runs on an account:

- It uses the Claude Code settings of the account's folder, not your personal ones in `~/.claude`: `settings.json`, plugins, and user-level skills and MCP servers. Workers have the skills that vahtovik gives them. vahtovik keeps each folder's `CLAUDE.md` out of its sessions, as it does with `~/.claude/CLAUDE.md`.
- A session with a token cannot use Remote Control or claude.ai connectors.
- What an organization sets for its account, such as where Claude Code sends telemetry, stays in that account's folder and never reaches the sessions of another account.

With `auth: api-key` there are no accounts: sessions use `ANTHROPIC_API_KEY`.

## Journal

vahtovik writes one short line per key event to `data/journal.log`: runs, messages from input channels and their answers, monitoring, new workers, turns, statuses, messages to workers, interactive sessions and failures.

```
2026-10-17 14:03:12 run 20261017-140312 Started run: uv-releases
2026-10-17 14:03:12 run 20261017-140312 Started the monitoring queue queue-261017-140312 in tmux window @2
2026-10-17 14:03:12 run 20261017-140312 Finished run in 0s: 1 source queued for monitoring, 0 worker turns started, $0.00
2026-10-17 14:03:13 queue-261017-140312 Started the monitoring queue: 1 source
2026-10-17 14:03:13 queue-261017-140312 uv-releases/uv-releases: Started monitoring (rss)
2026-10-17 14:03:40 queue-261017-140312 uv-tracker/a3f9c2-uv-0-13: Created worker "uv 0.13.x", spawned by poller uv-releases
2026-10-17 14:03:40 queue-261017-140312 uv-releases/uv-releases: Finished monitoring in 27s: 3 found, 2 new, $0.04
2026-10-17 14:03:41 queue-261017-140312 uv-tracker/a3f9c2-uv-0-13: Started turn: 2 artifacts, new session 1b2c3d4e, tmux window @3
2026-10-17 14:03:41 queue-261017-140312 Finished the monitoring queue in 28s: 2 new artifacts, 1 worker turn started, $0.04
2026-10-17 14:05:10 queue-261017-140312 uv-tracker/a3f9c2-uv-0-13: Status finished, importance high: uv 0.13 ...
2026-10-17 15:20:01 interactive         uv-tracker/a3f9c2-uv-0-13: Started interactive session, resumed session 1b2c3d4e
```

The second column says who wrote the line: a timer run, the monitoring queue's process, an `interactive` session, or a `manual` command. Neither a run nor the queue waits for the turns they start, so the lines of a turn's agent come later, with the id of the run or the queue that started the turn. Problems start with "Failed" or "Skipped". A run with nothing due writes one line, such as `Nothing due: uv-releases in 4h12m` (the time until the poller's next source is due), so you can see the timer works. While the monitoring queue works, that line names what it monitors: `Nothing due: the monitoring queue monitors uv-releases/uv-releases (2m10s); ...`.

- `vahtovik log -f`: watch what happens now.
- `vahtovik log a3f9c2`: one worker's history. Any text works as a filter: a role, a poller, a run, a date.
- `vahtovik log -n 0 | less`: the whole journal.

`vahtovik run` in a terminal also prints the lines as it goes. Workers know where the journal is, so you can ask them about it too.

## Web page

`vahtovik gui` serves a web page of the workers, at `http://127.0.0.1:8765`, until you stop it with Ctrl-C. Run it in tmux to keep it going.

- Each worker is a card: its title, a line, what it does (the summary of its last turn, or the task it was spawned with), its role in brackets, and its status. A scheduled worker's card shows when its next turn comes instead.
- The cards sit side by side, in rows by status: `running` and `background` first, then `scheduled`, then `blocked`, `failed` and `idle` (the first two, which need you, first), then `finished`. Inside a row, the most recently changed first; scheduled ones by their next turn.
- The workers that finished more than 24 hours ago are in a drop-down list at the bottom. Archived workers are left out, as in `vahtovik status`.
- A click on a card opens the worker's page, `/worker/<id>`: what `vahtovik worker show` says, with links to its parent, children and watches, then its artifacts, the newest first, and the Summary of its `context.md`, with its Markdown shown as Markdown.
- A long Summary (400 characters or more) gets a short summary on top: 1 to 3 sentences that say what the worker works on, where it stands, and what it waits for. The full Summary is folded under it. An AI session writes the short summary in the background, when you open the page and the Summary has none yet, so the page never waits for it: it shows "writing a short summary..." and, on its next reload, the short summary. A Summary that changed shows its earlier short summary until the new one comes, and a worker gets a new one at most every 2 minutes.
  - The session is cheap: it runs with the stage `digest`'s settings (`haiku` at `low` effort by default, with a $0.10 cap; change them in `claude.stages.digest`), no tools, no MCP servers, no skills, and a short system prompt of its own, so its input is little more than the Summary. With Haiku, a Summary of a few thousand characters costs about $0.0003, one of 25,000 characters about $0.0013, and one of 160,000 characters about $0.008. Prompt caching is off for it: each text is asked once, and a cache write would only cost more.
  - Only the pages you open cost anything, and each Summary only once: the short summaries are kept in `data/gui/digests/`, so starting the page again writes none again.
  - It runs on a Claude account like vahtovik's other sessions, but without the reserve: when every account is at the line (`usage.switch_at`), the page says it waits, and tries again 2 minutes later. A session that failed is tried again after 10 minutes. `vahtovik status` counts what these sessions cost, in the row `digest`, and the journal has a line for each.
- The pages load themselves again every 5 seconds, and the time at the top says when they last did. When they could not, a red note says so next to the time.
- At the top of both pages are the usage limits of the Claude accounts, from each account's last usage check (see Usage limits).
  - The `free` row shows, for each limit (`5-hour`, `weekly`, and weekly limits of single models, such as `weekly Fable`), what is left on the accounts that can get work, without the reserve above `usage.switch_at`. It is the sum over those accounts, so two free accounts show 194%.
  - Below it, each account shows what it has used of each limit, such as `5-hour 90% used`.
  - Every number is coloured by the share that is left: green when all is left, red when nothing is. For `free`, the share is of what the accounts could give together, so 104% of 194% is about half. Hovering over an account's number shows when that limit resets.
  - A muted account and an account without fresh numbers are listed, but not counted in `free`.

The page only shows; change things with the vahtovik agent or the commands. It is built on Python's standard library alone: each request reads the database once, only for reading, and builds a small page with its styles in it. Only the sessions that write the short summaries write to the database, as vahtovik's other sessions do: the Claude account they take, and their cost. It loads in a few milliseconds, and it shows no costs, which `vahtovik status` counts from Claude Code's session files.

To add your own information to the cards and the worker pages, add a skill with a `gui` script and name it in `vahtovik.yaml`:

```yaml
gui:
  skills: [github-prs]   # each has an executable `gui` script
  every: 1m              # how long a script's answer is shown before the script runs again (default 1m)
```

The script gets a worker as JSON on stdin, and prints lines for its card and rows for its page, such as `{"card": ["PR #412 · checks pass"], "rows": [{"label": "PR", "text": "#412", "url": "https://..."}]}`. It runs with its skill's credentials, and may read the worker's files. The page never waits for it: it shows the script's last answer, and runs the script again in the background. See `knowledge/README.md` for the contract; `vahtovik check` checks the extensions.

By default the page listens only on this machine, so it has no password. To open it from another device, forward the port over Secure Shell: `ssh -L 8765:localhost:8765 <machine>`, then open `http://localhost:8765` there. `--host 0.0.0.0` opens it to the whole network, and then anyone who can reach the machine sees your workers. `--port` changes the port.

## Terminal list

`vahtovik board` shows the workers as a full-screen list in the terminal, until you press `q`. It works in any common terminal, over Secure Shell, and in tmux (with `set -g mouse on` for the mouse).

- The top line shows what the Claude accounts have used of each usage limit, such as `77/200% 5-hour · 148/200% weekly`: the sum over the accounts that can take work, of 100% each. Each number is coloured green to red by the share used. `a`, or a click on the line, unfolds each account's own numbers, each with the time until that limit resets on that account, such as `30% (in 2d 3h)`. The `all` row has the soonest reset of the accounts that count, when the sum next goes down. A muted account, an account without a token and an account without fresh numbers are marked, and not counted.
- The top line also says what all sessions cost in the last 24 hours and 30 days, such as `spent $1.23 in 24 hours · $45.60 in 30 days`: the `all` row of `vahtovik status`, workers and every other session. As there, a worker window's cost counts once the window ends, and the list shows what the runs recorded.
- At the right end of the top line, before the time of the data, a sign swaps between `●` and `○` at each read of the data, every 2 seconds: while it swaps, the list is alive. It is green while all is well, and turns orange or red, with why on a line under it, the worst first, when:

  | Check | orange | red |
  |---|---|---|
  | the list's data: since its last good read | over 5 seconds, or a read took over 1 second | over 15 seconds, or the last read failed |
  | vahtovik's runs: since the last run started (each run writes `data/.run.lock` at its start, also one that finds nothing to do) | over 3 periods of the run timer | over 10 periods, or no run yet |
  | the machine: its 1-minute load average per processor | over 1.5 | over 3 |
  | AI texts: the longest wait for a turn | over 60 seconds | |

  The period of the run timer is the one `vahtovik install-timer` set for this folder, or 1 minute without such a timer. A long run, during which the next runs are skipped, also turns the sign orange, then red.
- Under it, the filter line: `show  roles: all ▾   statuses: all ▾`, and on the right how many of the workers the list shows, such as `5 of 12 workers`. A click on `roles` or `statuses`, or the key `r` or `s`, opens a list of choices under it, with how many workers have each: Space or Enter ticks or unticks the one highlighted, and Escape closes the list. The roles are those of the workers in the list; the statuses are all eight. The list changes as you tick: it shows the workers of the roles ticked and of the statuses ticked, and all of them when nothing is ticked. `x`, or a click on `× clear`, clears the filter. The filter lasts until you quit the list.
- The workers are in groups: `needs a person` (`blocked`, `failed`), `running · background` (with `idle` ones at the end), `scheduled` (the soonest first, `retrying` ones too), `finished`, and, folded, the ones that finished more than 24 hours ago; `f`, or a click on that group's title, unfolds them. Inside a group, the most recently changed first. A group counts only the workers the filter shows, and a group with none is left out. Archived workers are left out.
- Each worker has three lines, and two watch lines under them:
  - its name, role, status (for a scheduled worker, the time left until its turn, such as `in 2h 15m`), and the model and effort its next session starts with;
  - its description, which stays, and tells it apart from similar workers by its versions, numbers, issue keys and names. An AI session writes it from the worker's title, the task it was spawned with, its artifacts' titles and, once its first turn has ended, the Summary of its `context.md`: once, and once more after the first turn if it was written before. Until then the line shows the title, dimmed;
  - `Currently:`. For a running or background worker, an AI session writes it from the end of the worker's conversation, the file in which Claude Code keeps every step, which vahtovik only reads: nothing reaches the worker's window. It is written again at most every 30 seconds, and only when the conversation changed; its age shows at the end. Until the first one, the line shows the conversation's last step as it is. For the others it is what vahtovik keeps about their status, with no AI: the reason and open questions of a blocked worker, the watchdog's reason or the error of a failed or retrying worker, what a scheduled worker waits for, the summary of a finished worker's last turn, the task of an idle one.
  - `watching:`, the workers it watches, and `watched by:`, the workers that watch it, each with its status, or `—` for none. Two of them show at once; with more, a third line says how many are out of sight, such as `… 2 more ↓`, and the mouse wheel over them, or a click on that line, shows the others. A click on one jumps to that worker: the list scrolls to it, gives it the highlight, and its block flashes yellow for 1.5 seconds. A jump to a worker that finished more than 24 hours ago unfolds that group; a worker that the filter hides gets a note instead.
- A turning `| / - \` in front of a line means its AI text is being written; a dot means it waits for its turn. At most 3 of these sessions run at once: descriptions first, then the oldest Currently lines. A text that could not be written says why at its end, such as that it waits for a Claude account, and is tried again later.
- The AI sessions are those of the web page's short summaries: the stage `digest`'s settings, no tools, a short system prompt of their own, on a Claude account without the reserve; `vahtovik status` counts them in the row `digest`. The workers that finished more than 24 hours ago get none. The texts are kept in `data/gui/descriptions/` and `data/gui/now/`, so starting the list again shows them at once.
- Only the list's own thread draws. Another thread reads the database every 2 seconds, only for reading, and looks only at the size and time of the conversation files; it reads a file, from its end and only its last lines, when it changed. A pool of threads runs the AI sessions. So the list never waits, also with many workers and long conversations.

### Moving around, and a worker's page

When the list opens, the top line has the highlight: Enter, like `a` or a click on it, unfolds each account's numbers. The up and down arrows move the highlight to the filter line, where the left and right arrows go between `roles`, `statuses` and `× clear` and Enter opens or clears, and then through the workers, in the order the list shows them. Enter, or a click on a worker, opens its page; Escape goes back to the list, with the same worker highlighted. The right arrow on a worker moves into its watch lines: the up and down arrows go through them, Enter jumps to the one highlighted, and the left arrow or Escape goes back to the worker.

`/` searches the list as Vim does, unless you are typing in a field:

- The search bar opens at the top. The matches are marked yellow as you type, and the list scrolls to the first one from the highlighted worker down; the highlight stays where it is. Enter moves the highlight to the worker of that match, which is marked orange, and the bar says which of how many it is, such as `[2/5]`. Escape in the bar gives the search up, and the highlight stays where it was.
- `n` goes to the next match, and `N` to the one before, one match at a time, so a worker with three matches takes three steps. At the end of the list the search goes on at the top, and the bar says `search hit BOTTOM, continuing at TOP`. `?` instead of `/` searches up the list; then `n` goes up and `N` down.
- It searches what the list shows of the workers the filter keeps: the name lines, descriptions, `Currently:` lines and watch lines, also of the folded finished workers, which unfold when the search gets to one of them.
- Case does not count, unless the pattern has a capital letter, as with Vim's `ignorecase` and `smartcase`. The pattern is a Python regular expression, and an invalid one is searched as plain text. When nothing matches, the bar says `E486: Pattern not found`.
- Enter on an empty bar searches for the last pattern again, and the up and down arrows in the bar go through the patterns typed before.
- Escape on the list hides the bar and the marks, as Vim's `:nohlsearch`; `n` shows them again.

On a worker's page, `/` and the list's other letter keys are typed into the `Tell:` bar, or do nothing.

A worker's page shows, top to bottom:

- its three lines from the list;
- all that vahtovik knows about it, as the web page's worker page shows it (what it does, its status, questions, next turn, latest turn, model, who spawned it, its parent, children and watches, messages, session, folder, its extensions' rows);
- `▶ Artifacts (N)`: its artifacts, the newest first, folded. Enter or a click on the line unfolds them. A worker without artifacts has no such line;
- its brief, in a framed panel: an AI text of at most 200 words, in Markdown: what the worker has now and where it stands, the main steps that got it there, dated, and what is open. The AI session reads the worker's `context.md` (all of it, or for a long one the sections above the Work log and the end of the Work log, 80,000 characters at most) and the files that `context.md` names by path inside the worker's folder (10 files at most, 20,000 characters each). It writes a brief when the page is open and these changed since the last brief, at most every 2 minutes, before the list's other AI texts. It is a `digest` session like the others, and the briefs are kept in `data/gui/briefs/`;
- its session's screen, read-only: the tmux window as it is now, with its colours, read every second. Above it is the window's history, to scroll back to with the mouse wheel: tmux keeps 20,000 lines of each window that vahtovik opens, and drops the oldest tenth when they are full. The box follows the bottom while you are there, and stays where you scrolled to otherwise. Reading the window does not touch it: it is not a terminal that shows the window, so vahtovik still types messages into it as before. Without an open window, the box shows the end of the worker's conversation instead;
- the `Tell:` bar, one line high, which has the cursor when the page opens: type a message and press Enter, and it goes to the worker as `vahtovik tell` sends it. Under the bar, vahtovik says what it did: typed it into the open window, or queued it for the next turn. The message continues the worker's session, which costs what a turn costs;
- the `Open its window` button, or Ctrl+O: the list hands the terminal to `vahtovik open <worker>`, which shows the worker's own tmux window, where you can type to the agent. To come back, detach: inside your own tmux, the window is a tmux inside a tmux, so press the prefix twice, then `d` (`Ctrl-b Ctrl-b d` with tmux's own keys); outside tmux, the prefix once, then `d`. The list then shows the same page again, as it was, and says under the button what `vahtovik open` did, or why it could not. As `vahtovik open` does, it starts the worker's session when none runs, which costs what a turn costs. If the list itself runs on vahtovik's own tmux server, `vahtovik open` switches your terminal to the worker's window instead, and the list stays in its own window.

The page reads its data every 2 seconds and the screen every second, each in a thread of its own. Of the screen's history, it reads only the lines that scrolled off since its last read, and checks that they join onto the lines it read before; when they do not, as after the history was cleared, it reads all of it again. It draws the history in pieces of 500 lines, so that new lines draw only the last piece again, however long the history is.

The list only shows, as the web page does, except the `Tell:` bar and the `Open its window` button: change things with the vahtovik agent or the commands.

## Configuration

- `vahtovik.yaml`: Claude login mode (`subscription` or `api-key`), the default model and effort (`opus`, the newest Opus, and `high`), model, effort, dollar cap and time limit per stage (`monitor`, `worker`, `watchdog`, `input`, and `digest`, the short texts of the web page and the terminal list), how many worker turns work at once (`claude.parallel_turns`), how many sources the monitoring queue monitors at once (`claude.parallel_monitoring`), the watchdog's pace and notices, the warnings about the usage limits of the Claude accounts and the line at which new work moves to another account (`usage`), where notices go (`notices`), vahtovik's channels, and the web page's extensions (`gui`). A role sets the model and effort of its workers, and a poller those of its monitoring sessions; they win over `vahtovik.yaml`'s. A worker's own model and effort win over its role's (see A worker's own model and effort). A role or a worker may name several models (see Several models). The watchdog, input channels and those short texts belong to neither, so only `vahtovik.yaml` sets them.
- `knowledge/`, `roles/`, `pollers/`: see above. `paths: {data, knowledge, skills, roles, pollers}` in `vahtovik.yaml` can move these folders.
- `knowledge/credentials/*.env`: all secrets; see The knowledge layer.

`statuses` holds your own statuses (see Your own statuses).

A stage's `timeout` is how long one of its sessions may run: vahtovik then stops the session, with every command it started, and counts it as failed. The defaults are 30 minutes for `monitor` and `input`, 10 for `watchdog` and 2 for `digest`; `0` means no limit. Worker sessions are interactive and have no time limit: the watchdog looks after them.

vahtovik keeps your personal `~/.claude/CLAUDE.md` and parent-folder `CLAUDE.md` files out of its sessions. `claude.config_dir` names the Claude Code profile whose `projects` folder holds the conversations of all accounts; by default it is Claude Code's own profile, `~/.claude`. With `auth: api-key`, it is also the profile of the sessions.

vahtovik 2 starts fresh: it refuses a database of vahtovik 1. Move the old `data/` folder away, and write the old watches as roles and pollers; the vahtovik agent can help.

## The vahtovik agent

Run `claude` in this folder, and you talk to the vahtovik agent: the agent that runs this installation for you. You can also talk to it through a channel (see Channel-input). Ask it in plain words, for example:
- "watch our dependencies for new CVEs, and give each CVE a worker that triages it";
- "merge the uv 0.9 and uv 0.10 workers";
- "add this link to the workers it belongs to";
- "ask every uv-tracker worker whether it still needs an answer from me".

It knows vahtovik's parts and commands, and it reads the files of a role, a poller or a worker before it works on it. It tells you its plan before it changes anything. It changes runtime state only with `vahtovik` commands, never by editing `data/`.

The root `CLAUDE.md` makes it the vahtovik agent, and loads its skill, [skills/vahtovik/SKILL.md](skills/vahtovik/SKILL.md). That skill names a sub-skill for each kind of task:
- `knowledge/`: add skills and credentials;
- `roles/`: set up and change roles;
- `pollers/`: set up and change pollers;
- `statuses/`: add and change the installation's own statuses;
- `workers/`: spawn, merge, split, schedule and archive workers;
- `artifacts/`: add artifacts to workers;
- `tell/`: pass messages to workers;
- `channel/`: answer the person through a channel with `input`.

The sessions that vahtovik starts never load the root `CLAUDE.md`: monitoring, worker and watchdog sessions keep parent-folder `CLAUDE.md` files out (see Configuration). Your own sessions in this folder load it, including the ones where you work on vahtovik's code; ask the agent for code changes, and it makes them.

## Commands

A worker is `<id>`, `<id>-<key>` or `<role>/<key>`.

| Command | What it does |
|---|---|
| `run [--poller P] [--stage input\|monitor\|workers\|deliver] [--force] [--dry-run]` | one cycle; it puts the due sources into the monitoring queue and does not wait for them; `--force` reads every input channel and queues every source, whatever their schedules; `--poller` queues only that poller's sources, starts only the turns of its roles' workers, and leaves the input channels out; `--dry-run` makes vahtovik's channels, and the `send` scripts that the run's workers report with, print instead of send |
| `open WORKER [--new-session]` | show a worker's session window, starting the session if it is not running |
| `turn finished\|scheduled\|blocked\|background [--importance I] [--summary S] [--question Q ...] [--reason R] [--after 6h] [--at 08:00] [--check-after 30m]` | for agents: end a turn with the worker's status, or with one of `statuses` in vahtovik.yaml that its role may use |
| `worker spawn ROLE/KEY [--title T] [--skill S ...] [--model M] [--effort E] [--message M] [--watch]` | spawn a worker; inside a worker, that worker is its parent, and watches it with `--watch`; with a message, it starts with it at the next run; `--model` and `--effort` give it its own, over its role's; `--model` takes several, such as `fable,opus` |
| `worker set WORKER [--model M] [--effort E]` | give a worker its own model or effort, over its role's, from the next start of its session; `--model` takes several, such as `fable,opus`; the value `role` gives it its role's again |
| `worker watch WORKER [WORKER ...] [--watcher W]` | make a worker watch others: vahtovik tells it each time one of them ends a turn, or fails and needs a person; inside a worker, that worker watches |
| `worker unwatch WORKER [WORKER ...] [--watcher W]` | end such watches |
| `worker list [--role R] [--status S] [--tree] [--all]` | the workers: status, who spawned them, and what they do |
| `worker show WORKER` | all about one worker: status, schedule, parent, children, watches, artifacts, messages, latest turn, folder |
| `worker merge B [C ...] --into A` | merge workers into worker A, which keeps its role: their artifacts, turns, costs, waiting messages and watches move to A, their record goes into A's Work log, they are archived, and their keys lead to A from then on |
| `worker split A --artifact ID [--artifact ID ...] --into C [--title T]` | move artifacts of worker A to worker C, existing or new as `<role>/<key>`; they wait for C's next turn |
| `worker schedule WORKER --after 6h\|--at 08:00\|--off [--reason R]` | schedule a worker's next turn, or cancel it |
| `worker archive WORKER --reason R` | no more turns; its folder goes to `data/archive/<role>/`, and lists leave it out |
| `artifact add [--worker W ...] [--json TEXT]` | add artifacts, as JSON on stdin or in `--json` (one object or a list, by `src/vahtovik/schemas/artifact.json`), to each worker named; inside a worker, to itself by default, as processed |
| `tell WORKER [WORKER ...] [--message M]` | pass a message (default: stdin) to workers' inboxes: typed into an open idle window, or in their next turn |
| `memory add [--role R] [--text T]` | add a note (default: stdin) to the role's `MEMORY.md`; inside a worker, the role comes from the environment |
| `memory remove NUMBER --reason R [--role R]` | remove an entry from the role's `MEMORY.md` |
| `account add NAME [--login] [--token] [--priority N]` | add a Claude account, or finish or renew one; run it in your own terminal, and sign in in the browser for its login and for its token (see Claude accounts) |
| `account list` | the accounts: who each is, when its login ends, its token, its priority, whether it is muted, and its usage |
| `account set NAME --priority N` | give an account its priority, 0 to 100 (50 when you give none): among the accounts that can take a session, the highest one gets it |
| `account mute NAME`, `account unmute NAME` | keep an account added, but start no session on it; use it again |
| `account remove NAME` | remove an account: its folder with its login, and its token; the conversations stay |
| `messages [C] [-n N]` | an input channel's last N messages (default 20, 0 for all), with vahtovik's replies, oldest first; inside a channel session, the channel comes from the environment |
| `acknowledge --text T [--to ID]` | for channel agents: send one short line at once that the person's messages arrived, with the session's context size added, such as "(22k)"; by default in reply to the last waiting message; once per batch, never retried |
| `log [TEXT] [-n N] [-f]` | the last N journal lines (default 40, 0 for all) that contain TEXT; `-f` keeps showing new lines |
| `status [--role R] [-v] [--all]` | a table of the pollers, with their schedules and the time left until a run monitors their next source; a table of the workers by role: status, parent, processed artifacts and cost in the last 24 hours and 30 days, the totals per role and for all, and undelivered messages; then the input channels and their messages; the Claude accounts, their priority, which sessions use each, and their usage limits; and the cost of worker, monitoring, input and watchdog sessions in the same periods, and in total. It leaves out the workers that finished more than 24 hours ago and says how many; the totals count them, and `--all` shows them. `-v` gives all details as text instead |
| `gui [--host 127.0.0.1] [--port 8765]` | serve a web page of the workers: a card per worker, in rows by status, the ones that finished more than 24 hours ago in a drop-down list, and a page of details per worker; it only shows, and extensions add your own information (see Web page) |
| `board` | show a list of the workers in this terminal: the usage limits, the dollars spent in 24 hours and 30 days, and a sign that says whether the list and vahtovik work; then a filter line by roles and statuses, and the workers in groups by status, each with its name line, its description, what it is doing now, and the workers it watches and that watch it, which a click jumps to. `/` searches the list as Vim does. A worker's page shows all about it, its artifacts, its brief, its session's screen read-only, a `Tell:` bar, and a button that opens its window as `vahtovik open` does (see Terminal list) |
| `install-timer [--every 1m]` | start vahtovik periodically with a systemd user timer |
| `uninstall-timer` | remove that timer |
| `check` | validate the config, the knowledge layer, the skills and credentials of roles, sources and channels, `claude`, the Claude accounts (who each is logged in as, its token, its link to the shared conversations, its trust of the project folder), and tmux |
| `test-channel C [--dry-run]` | send a test message through one of vahtovik's channels, no AI |

## Scheduling

A timer starts one cycle at a fixed period, every minute by default. Each source is monitored only when it is due by its schedule, and the watchdog runs only every `watchdog.every` (5 minutes), but every cycle starts the worker turns that wait. Nothing runs more often than the timer fires, so keep the period at 1 minute, the default. The only process that lives longer than a cycle is the monitoring queue's, and it ends when its queue is done.

A poller, or a source, has one of two schedules in `poller.yaml`:

```yaml
interval: 6h                    # every 6 hours after the last monitoring: 30m, 6h, 1d
at: ["08:00", "20:00"]          # or: at these times of the day, in the computer's local time; one time or a list
```

Not both at once. A source without its own `interval` or `at` has its poller's; a poller with neither has `interval: 1h`. With `at`, a source is due at the first of its times after it was last monitored. So a time missed while the computer was off is made up once, at the first run after it is back. A source that was never monitored is due at once, with either schedule. Write the times in quotes: YAML reads an unquoted `20:00` as a number, which vahtovik turns back into the time, but quotes make it plain.

Runs never overlap. Turns go on in their windows after the run that started them, and have no time limit; monitoring goes on in the queue's process. A run that starts while another is still going does nothing and writes a line such as `Skipped run: run 20261020-140312 has been going for 47m00s`. This happens only when the answers to channel messages take long, since a run waits for nothing else that is long. The systemd timer does not even start a run while one is going, so these fires leave no line.

`vahtovik install-timer [--every 1m]` sets up a systemd user timer and starts it. The period must divide an hour or a day: 1m, 5m, 15m, 30m, 1h, 6h, 1d. Run it again to change the period. `vahtovik uninstall-timer` removes the timer.

- `systemctl --user list-timers vahtovik.timer` shows the next run.
- `journalctl --user -u vahtovik` shows anything a run prints, such as a crash trace.
- A run missed while the computer was off or asleep happens when it is back.
- The timer runs only while you are logged in, unless you run `loginctl enable-linger $USER` once.
- The timer uses the `PATH` of the shell you installed it from, so it finds `uv` and `claude`. If you move them, install the timer again.

Without systemd, use cron with `bin/vahtovik-cron`. It writes anything a run prints to `data/logs/<date>.log`.

```cron
* * * * * /path/to/vahtovik/bin/vahtovik-cron
```

## Development

```bash
uv run pytest
```

Tests use a fake `claude` command (`tests/fake_claude.py`), so they make no AI calls.

The tests in `tests/real/` run real Claude Code sessions on a Claude account, and use its plan. They run only with `--real`:

```bash
uv run pytest tests/real --real -s
```

They build a busy installation in `data/real/<time>/`, as production runs one. It has about 20 workers with real sessions in three roles, all on Haiku with low effort, and 40 more without a session. It has watches between them, its own tmux server started by `systemd-run`, and `vahtovik run` started every 20 seconds. On it they test the terminal list: every watch entry shows its worker, keys and the highlight are answered within 50 ms (95 of 100) and 100 ms (all), and a worker page shows at once and its data within 3 seconds. `-s` prints what they measured, and where the interface's thread was each time it was blocked over 40 ms.

`tests/real/test_real_monitoring.py` builds a small installation of its own, and starts `vahtovik run` in a oneshot systemd service, as the timer does. It checks that the run queues three sources and ends at once, that the monitoring queue's process goes on after the service ended and monitors the three at once, that the workers of two local feeds get their turns as soon as their source is done, and that a third source's session, which runs `sleep 300`, is stopped at the time limit together with that command. It needs a systemd user instance, and `-s` prints its journal.

Each installation takes its accounts from `$VAHTOVIK_REAL_ACCOUNTS` (by default `data/e2e`), by links: add one there with `VAHTOVIK_HOME=data/e2e uv run vahtovik account add <name>`. When the tests pass, the installation and its conversations are deleted; when one fails, the installation is kept, and its path is printed.
