# Tasks: planning, deadlines and reminders

The record of the task module: how it behaves, why, how to check it with invented
data, and what is still missing. Update it when the behavior changes.

## Three dates, three questions

| Question | Field | Screen | Notifies |
|---|---|---|---|
| On which days will I work on it? | `planejamentos` | Hoje (badges on Prazos) | no |
| When is it due? | `prazo` | Prazos (badges on Hoje) | no |
| When should I be told? | `quando`, `lembrar`, `cobrar_em` | Lembretes | yes |

One never stands in for another. An old task with only `quando` has no deadline: it is
in *Prazos > Sem prazo* and in *Lembretes*. Hoje links to Lembretes while any is due by
today. `tasks.due_at` in SQLite is the next reminder and nothing else.

## Format

```yaml
tipo: tarefa
id: curso123
titulo: Estudar a seção 3
status: aberta            # aberta | aguardando | feita | cancelada
modo: unica               # unica | recorrente
categoria: prioritario    # absent = geral
prazo: 2027-01-08         # a day, no time
planejamentos:            # absent = not planned
  - id: curso123-plano001
    dia: 2027-01-05
    status: planejado     # planejado | concluido | cancelado | trabalhado (reserved)
```

- Categories, in the order lists use: `prioritario`, `importante`, `desejavel`,
  `rotina_casa`, `obrigacao_pagamento`, `geral`. Within a category, older first.
- Plan ids are unique in the task. Generated ones end in a random suffix: a merge deletes
  a plan, so a sequence would give its id to another. A plan typed without an id gets one
  on the next sync.
- At most one `planejado` per day. Days must exist. Statuses must be known.
- `tasks/planning.py` checks all this as well as the schema, since a vault's
  `_sistema/tipos/tarefa.json` replaces the bundled one and may be an older copy.
- The app and the MCP tools, note tools included, refuse to write invalid values. Wrong
  values typed by hand don't undo the task: it is in Atenção, keeps its reminder, is shown
  as needing a fix, and refuses changes to what can't be read until fixed.
- Edits change only the lines they are about (`tasks/document.py`). Comments, order,
  quotes and unknown keys stay. A list in braces becomes a block when changed, unless that
  would lose a comment: then the edit is refused.
- Obsidian's Properties panel doesn't edit nested lists: use source mode for
  `planejamentos`.

## Hoje

The first rule that fits decides, so a task shows once:

1. Unreadable `prazo` or `planejamentos`: *Precisam de correção*.
2. An active plan today: *Planejadas para hoje*, even if also late.
3. A past active plan, or due by today with no active plan: *Atrasados*.
4. An unreadable `categoria`: *Precisam de correção*.
5. Finished, with today's plan done: *Concluídas*.

A task overdue but replanned to a later day waits for that day, red on Prazos. Tasks
`aguardando` take part like open ones. Check-in routines take part in neither screen.
The home tab shows this same component.

## Actions

| Action | Effect |
|---|---|
| Quick add | `geral`, planned for today, no deadline, no reminder |
| Também planejar | Adds a day. A day already planned is a no-op |
| Mover | A free day keeps the plan's id. A planned day keeps its own plan and the moved one is removed |
| Replanejar | The oldest late plan moves, the other late ones are cancelled. With none, adds a plan |
| Cancelar planejamento | That plan becomes `cancelado` |
| Concluir | Today's plan is `concluido`, else the latest late one. The other active ones are `cancelado` |
| Cancelar tarefa | `cancelada` and its active plans cancelled. Closed plans stay. The reason is optional |
| Desfazer a conclusão | The previous status is back, with one active plan today. Other days don't return |

- Undo turns the plan that completion finished back to `planejado` when it is today's.
  A past one becomes `cancelado` ("conclusão desfeita"): that day wasn't what finished it.
- Every change is a line in `## Histórico`. A completion's line holds what undo needs
  (`tasks/history.py`). Free text is one line and comes last, so it can't forge facts.
- Actions on screen carry the occurrence they were shown for and notifications the one
  they announced, so a repeated tap or an old notification can't act on the next one.
- The title saves itself on leaving the field, Enter or closing the panel.
- A second click on the same spot within a moment is ignored, so that a double click
  can't act on the row that moved there. Selecting text or Esc never drops unsaved text.
- *Amanhã* keeps the reminder's time. On a waiting task the reminder's date is the
  follow-up's: changing it rewrites `cobrar_em`.
- Planning, categories and deadlines never touch a reminder or its nagging. An edit closes
  an open reminder only if it moved it.

## Recurrence

- Finishing early advances past the occurrence being finished.
- In a rule of weekdays (`BYDAY`, daily or weekly) `prazo` lands on the chosen days. In
  other rules it keeps its distance to the rule's day (on the 1st, due on the 5th).
  Finished late, it goes to the next deadline still to come.
- A monthly day from 29 to 31 is the last day of a shorter month. `BYMONTHDAY=31` is read
  that way, and a plain `FREQ=MONTHLY` gets `BYMONTHDAY` written when first finished, so
  that the 31st comes back after February. Other calendar apps read that rule as skipping
  those months.
- `quando` follows the rule. A task with a deadline and no reminder never gains one. A
  recurring task needs one of the two.
- An old recurring note with neither still gets `quando` when finished, as it always did.
- `intervalo_apos_conclusao` counts from the completion.
- `COUNT` is how many occurrences remain: each completion rewrites it one or more lower
  (skipped occurrences count too). A rule with its own `DTSTART` is left alone.
- Only the last completion can be undone, on the same day, before its dates are edited.

## Migrating and rolling back

Nothing in the vault is converted. Migration `014` adds index columns and `task_plans`.
Each start re-indexes typed notes, because OneDrive only reports changed files.

- **Vault schema:** copy the bundled `assistant/tasks/tarefa.schema.json` over
  `_sistema/tipos/tarefa.json` if the vault has one. The code validates without it.
- **Roll back:** deploy the previous version on the same database and vault. It ignores
  and keeps the new fields, but doesn't close plans when finishing. Tasks without
  `quando` are in its *Próximas* only.
- **Roll forward again:** the start rebuilds the index. Plans left active on finished
  tasks are never shown, and undoing cancels them.

## MCP

`list_tasks` `today` and `overdue` follow Hoje. Before, they followed `quando`: that view
is now `reminders`. `update_task` refuses `status` and `planejamentos` and names the tool
to use. Finishing a recurring task twice in a day needs `occurrence`.

## Acceptance check, with invented data

From the repository root, with port 8000 free:

```bash
demo=$(mktemp -d)
cp -r example/vault "$demo/vault"
echo "Vault: $demo/vault"
ASSISTANT_ENV_FILE=/dev/null STORAGE=local DEV_MODE=true \
  LOCAL_VAULT_PATH="$demo/vault" DATA_DIR="$demo/data" BASE_URL=http://localhost:8000 \
  uv run python -m assistant serve
```

It uses a new temporary vault and database each time and ignores `.env`, so it neither
needs nor changes your configuration, vault or `data/`. Open
http://localhost:8000/tarefas and choose "Entrar (modo desenvolvimento)". Then, at
390 px and on desktop, in light and dark:

1. Type a title in *Tarefas > Hoje*: it appears for today, Geral, without `quando`.
2. Open it: set a category, a deadline three days ahead, and *Também planejar* tomorrow.
3. *Prazos* has it once, under the deadline, with "Hoje / Amanhã".
4. *Mover* today to tomorrow: one plan is left, with tomorrow's id, and the history says so.
5. *Também planejar* today, tap the circle: it is in *Concluídas*, tomorrow is cancelled.
6. Tap the circle again: open, planned for today only.
7. In the task's note (`0. Inbox/Tarefas/` in the printed vault) change the `dia` of the
   active plan to yesterday, wait up to 35 seconds for the sync and reload the page:
   *Atrasados* with *Replanejar*.
8. *Lembretes* lists only tasks with `quando` or a follow-up.

Check on real devices, as automated tests can't:

- **Push:** create a task with a reminder two minutes ahead. Tap *Feito* on the
  notification: only that occurrence finishes. An older notification only opens the task.
- **OneDrive:** after a deploy, Prazos shows deadlines without editing any file. Move a
  plan in the app and see it in Obsidian. Change its day there and see it after a sync.
- **iOS Safari:** open and close the sheet with the back gesture, and type in quick add.

## Limitations

- Not built yet: partial progress (`trabalhado`), checklists, a weekly screen, new
  reminder features. Lembretes is a simple list.
- **For later:** a monthly rule on an early day with the deadline at the end of the month
  drifts. Repeating on the 1st and due on 31/01 is next due on 03/03, then 03/04: the
  distance in days doesn't fit February, and the note doesn't store the intended due day.
  A fix needs that day in the format. Until then, repeat on the due day itself (31 is the
  last day of shorter months).
- Changing a title or project doesn't move or rename the file, so links keep working.
- The first 7 days are buttons. Other days use the device's date picker, which follows
  the device's language.
- Hoje's offline copy is from the last time it was opened. Actions need a connection.
- Writes are serialized in one process, so the app must run as one replica.
- A note written with CRLF is saved with LF, like every note the app writes.
