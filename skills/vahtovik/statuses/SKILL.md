---
name: statuses
description: Add or change a status of the installation's own, in `statuses` of vahtovik.yaml - what it means, when workers end a turn with it, where and in which colour the board shows it, and its rules and notices.
---

# The installation's own statuses

vahtovik has six built-in statuses: `running`, `background`, `finished`, `scheduled`, `blocked` and `failed`. A status of the person's own is a variant of `finished`, `scheduled` or `blocked`: vahtovik treats it exactly as that status, its `like`, and only its name, look, rules and notices differ. So a status never changes what vahtovik does with a worker: it tells the person and the other workers more about why the worker stopped. `README.md`, "Your own statuses", has every detail.

## 1. Agree on the plan

Read the roles whose workers will use it: their `ROLE.md`, the "Ending turns" part of their rules, and their `MEMORY.md`. Then settle with the person:

- its name: lowercase words joined by hyphens, such as `in-review`;
- `like`: `blocked` when the worker needs something from a person, `scheduled` when it comes back by itself at a set time, `finished` when nothing will give it a turn but new artifacts or messages;
- `when`: one or two sentences to the workers, saying when to end a turn with it rather than with its `like`. It goes into their `CLAUDE.md`, so keep it short and plain;
- whether `--reason` is required, and, for one like `blocked`, whether a question is;
- `group` and `color`: where the terminal list and the web page show it, and in which colour;
- `roles`: which roles' workers may use it, when not all;
- `notify`: whether and when the person hears of a worker in it.

Ask about anything unclear. Tell the person in a few lines what you will write, and write it once they agree.

## 2. `statuses` in `vahtovik.yaml`

```yaml
statuses:
  in-review:
    like: blocked
    when: >
      You opened a merge request and wait for a person's review.
    reason: required
    questions: optional
    group: needs a person
    color: "#d9a21b"
    roles: [uv-tracker]
    notify: {after: 4h, every: 24h}
```

Only `like` and `when` are required. Put a colour in quotes: `#` starts a comment in YAML. When the person wants workers to use the status in a case that only one role knows about, also add a line to that role's rules, in "Ending turns" (`skills/vahtovik/roles/SKILL.md`).

## 3. Check

1. `uv run vahtovik check`, and fix every problem it reports. It names the workers whose status the file no longer has.
2. Tell the person that each worker of the roles that may use it learns of it at its next turn, and that nothing costs money until then.

## Changing or removing a status

- Run `uv run vahtovik worker list --status <name>` first: those workers are in it now.
- A change of `when`, `reason`, `questions` or `roles` reaches each worker at its next turn. A change of `group`, `color` or `notify` counts at once.
- A removed status stays on its workers until their next status, and they work like its `like` meanwhile.
- A status cannot be renamed: add the new one, and remove the old one once no worker is in it.
