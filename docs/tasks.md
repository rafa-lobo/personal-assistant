# Tasks: planning, deadlines and reminders

The record of the task module: how it behaves, why, how to check it with invented
data, and what is still missing. Update it when the behavior changes.

## Three dates, three questions

| Question | Field | Screen | Notifies |
|---|---|---|---|
| On which days will I work on it? | `planejamentos` | Hoje, Amanhã, Semana (badges on Prazos) | no |
| When is it due? | `prazo` | Prazos (badges on Hoje) | no |
| When should I be told? | `quando`, `lembrar`, `cobrar_em` | Lembretes | yes |

Plans and deadlines apply to one-off tasks. Existing notes without a planning list
and recurring tasks keep their previous schedule in Hoje through `quando`. An old
one-off with only `quando` has no deadline and also appears in *Prazos > Sem prazo*.
`tasks.due_at` in SQLite stores the next reminder.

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
    status: planejado     # planejado | concluido | cancelado | trabalhado
  - id: curso123-plano002
    dia: 2027-01-04
    status: trabalhado    # worked on that day, and the task went on
    minutos: 90           # these three are optional
    nota: Li os capítulos 1 a 3
    checklist: 3/8        # how it was when the day ended
# only while status is aguardando:
aguardando_desde: 2027-01-05
aguardando_por: resposta da escola   # optional: who or what
cobrar_em: 2027-01-12     # a day, a duration from aguardando_desde ("3 dias") or não
```

The body has the notes, then `## Checklist`, then `## Histórico`:

```markdown
Free notes.

## Checklist
- [x] Capítulo 1
- [ ] Capítulo 2
```

- Only that section counts as subtasks. Checkboxes elsewhere are ordinary text. A checklist
  edit carries the text and version the caller read. For repeated labels, it also carries
  the item's number in that version of the list.
- *Notas* edits the opening text or the text under `## Notas` when that heading exists.
  A separate Markdown heading, link on its own line, or comment block ends that text.
  Use the vault note directly to edit those blocks.
- `minutos`, `nota` or `checklist` typed in another format are ignored and stay in the note.
- `cobrar_em` absent still means the config's default, as in older notes. The app writes
  `não` for no follow-up.

- Categories, in the order lists use: `prioritario`, `importante`, `desejavel`,
  `rotina_casa`, `obrigacao_pagamento`, `geral`. Within a category, older first.
- Plan IDs are required and unique within the task. Generated IDs never reuse an ID
  removed by a merge. If a hand-edited plan lacks an ID, the index reports the problem
  and leaves the file alone. Older task notes can still receive a missing task ID.
- A new one-off explicitly captured without a day writes `planejamentos: []`. A note
  with no planning property can still use the legacy schedule.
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
2. `aguardando`, with its follow-up day or its deadline come: *Aguardando: verificar hoje*.
3. An active plan or legacy execution today: *Planejadas para hoje*, even if also late.
4. A past active plan or pending legacy execution: *Atrasados*.
5. Worked today and not finished: *Trabalhadas hoje*, even if due by today.
6. An open task due by today: *Atrasados*.
7. An unreadable `categoria`: *Precisam de correção*.
8. Finished today: *Concluídas*.

`aguardando` are in *Outras > Aguardando* and Prazos, and Hoje links to them. One whose
deadline has come stays in *verificar hoje* until it is resumed or the deadline changes.
*Aguardando* is grouped by the day to ask again. There and on Hoje, a waiting task's bell opens
both answers (*Já posso continuar*, *Ainda esperando*), and `aguardando_por` is plain text.
The half moon (end the day) is only on Hoje. Check-in routines take part in neither screen.
Prazos shows every active planning day and flags days after the deadline. The home tab uses
the same section alongside habits and finance.

## Amanhã

Each task once: planned for tomorrow; due tomorrow but not planned for it; other reminders and
follow-ups of that day. *Ainda abertas hoje* (closed at first) has today's and late tasks, each
with a button that moves it to tomorrow. It is always the next day, also on a Friday.

## Semana

Today and the next 7 days, so the next Monday is always there (`tasks/week.py`). Only open
tasks: what is waiting, finished or already worked today isn't planned here.

- A task is in every day it is planned for. *Para planejar* has the others: *Atrasadas* (as in
  Hoje), *Sem dia* (nearest deadline first) and *Mais adiante*. A recurring task without a day
  shows only when its deadline or reminder is within these days.
- *Próxima semana* marks the next Monday, or the first working day after it when that is a
  holiday (`feriados_AAAA` or `pessoais_AAAA`) and it is in sight. It is only a place to drop
  "some day next week": the plan is a normal one for that day. The day buttons mark it too.
- A mouse drags. The calendar icon does the same by tap or keyboard: on a touch screen the
  gesture would fight with scrolling.

| Drag | Action |
|---|---|
| A day to another | Mover |
| With Ctrl (Option on a Mac) | Também planejar |
| *Sem dia* to a day | Planejar |
| *Atrasadas* to a day | Replanejar |
| *Mais adiante* to a day | Mover, the next planned day |
| A day to *Para planejar* | Cancelar planejamento, that day only |

On a computer there are two looks, and each device keeps its own (cookie `semana`):

- *Duas colunas* (the default): the days as a list and *Para planejar* beside them. The strip of
  days on top stays in sight: a click goes to a day, and a task can be dropped on it.
- *Grade*: every day in sight. From Monday to Friday today is a tall column and Saturday and
  Sunday share a block; on a weekend it is a grid of 2 by 4. No project or area on the cards.

Narrower windows always have the two columns, and on a phone the days and *Para planejar* are
two views. Titles wrap and are cut at 120 characters. Today has the blue border, the next week's
day only a light background.

Below 900 px the sections are Hoje, Amanhã, Semana and a menu with the others, which takes the
name of the one on screen.

## Actions

| Action | Effect |
|---|---|
| Quick add | `geral`, planned for today or the selected day, with no deadline or reminder. Sem dia saves an empty list |
| Também planejar | Adds a day. A day already planned is a no-op |
| Mover | A free day keeps the plan's id. A planned day keeps its own plan and the moved one is removed |
| Replanejar | Hoje selects the oldest late plan. With no plan and a deadline due, adds a plan |
| Cancelar planejamento | That plan becomes `cancelado` |
| Desfazer a mudança de dias | After any of the above, until those days change again: they are as before, also past ones, and the added ones are `cancelado` |
| Encerrar por hoje | That day's plan is `trabalhado` and the task stays open. Without one, the oldest late plan is brought to the day worked; other late ones are cancelled. An unplanned day gets a plan. Chosen days are added, and those already planned stay |
| Desfazer o encerramento | Same day only, before the task or those days change: plans are as before, and the days it added are `cancelado`. Time and note stay in the plan: they fill the form of the next *Encerrar* (which says the total of the day) or go with the day if the task is finished. *Mover* clears them |
| Aguardar dependência | `aguardando`, active plans cancelled. *Trabalhei nela hoje* makes today's `trabalhado` |
| Ainda esperando | A new `cobrar_em`. `aguardando_desde` stays |
| Retomar | `aberta`, planned for the chosen day. The cancelled ones don't return |
| Concluir | Today's plan becomes `concluido` if it exists. The other active plans are `cancelado` |
| Cancelar tarefa | `cancelada` and its active plans cancelled. Closed plans stay. The reason is optional |
| Desfazer a conclusão | Restores the previous status and the IDs and states of the plans closed by that completion |

- Undo checks the note's version. It preserves previously worked or voluntarily
  cancelled days, and notifications already handled stay resolved.
- A move preserves concurrent edits to other fields. If the selected plan or a plan at
  its destination changes during the write, reload the task and confirm the new dates.
- Every change is a line in `## Histórico`. A completion's line holds what undo needs
  (`tasks/history.py`). Free text is one line and comes last, so it can't forge facts.
- Actions on screen carry the occurrence they were shown for and notifications the one
  they announced, so a repeated tap or an old notification can't act on the next one.
- *Mover* means the day wasn't worked. *Encerrar por hoje* means it was. Neither touches the
  deadline or the reminder, so a reminder set for today still comes.
- Ending a late task asks which day was worked: today, or a day it was planned for.
  Reload the task if a planning change makes that form stale. Undo is available when the
  affected plans can still be restored safely. Older history without the resulting dates
  can lack enough information to reverse a change to the next planned day.
- Checking every subtask finishes nothing. Finishing a recurring task unchecks them for the
  next occurrence, and undoing checks them back unless the list changed.
- Checking, adding or renaming a subtask is not a line in the history. Removing one is, with
  its text.
- The title, and who or what a task waits for, save themselves on leaving the field, Enter or
  closing the panel. Both are one line in the note, however they wrap on screen.
- The notes save themselves after a pause in typing, on leaving the field and on closing. A
  run of saves on one day is one line in the history. If the notes changed elsewhere since
  they were opened, the save is refused and the text stays on screen.
- A second click on the same spot within a moment is ignored, so that a double click
  can't act on the row that moved there. Selecting text or Esc never drops unsaved text.
- *Amanhã* keeps the reminder's time. On a waiting task the reminder's date is the
  follow-up's: changing it rewrites `cobrar_em`.
- Planning, categories and deadlines never touch a reminder or its nagging. An edit closes
  an open reminder only if it moved it.

## Recurrence

Recurring tasks use the existing schedule. Their execution and reminders follow
`quando`. Completing one updates `ultima_conclusao` and advances `quando` through
the existing RRULE or interval-after-completion calculation. Progress, plans and
deadlines for individual occurrences are outside this version.

## Migrating and rolling back

Nothing in the vault is converted. Migration `014` adds index columns and `task_plans`, and
`015` the checklist's progress, `aguardando_por` and minutes.
Each start re-indexes typed notes, because OneDrive only reports changed files.

- **Vault schema:** copy the bundled `assistant/tasks/tarefa.schema.json` over
  `_sistema/tipos/tarefa.json` if the vault has one. The code validates without it.
- **Roll back:** deploy the previous version on the same database and vault. It ignores
  and keeps the new fields, but doesn't close plans when finishing. Tasks without
  `quando` are in its *Próximas* only.
- **Roll back to before worked days and checklists:** worked days, minutes and notes are
  kept. The checklist shows inside the description. But that version reads `cobrar_em` only
  as a duration: **a waiting task with a day or `não` leaves its lists, with no reminder, and
  is listed in Atenção** until edited. Before rolling back, find them with
  `grep -rlE "^cobrar_em: *['\"]?([0-9]{4}-|não)" <vault>` and write a duration instead, such
  as `cobrar_em: 5 dias` (counted from `aguardando_desde`), or delete the line for the default.
- **Roll forward again:** the start rebuilds the index. Plans left active on finished
  tasks are excluded from the active views.

## MCP

`list_tasks` `today` and `overdue` follow Hoje. Before, they followed `quando`: that view
is now `reminders`. `update_task` refuses `status` and `planejamentos` and names the tool
to use. Finishing a recurring task twice in a day needs `occurrence`.
`replan_task` requires `plan` when moving a late plan, so a retry targets the same plan.
Use `from_day` with `move_task_plan` or `replan_task` to check the day read by the caller.

`end_task_day`, `undo_task_day` and `update_work_log` are the day's work; `add_subtasks`,
`update_subtask` and `remove_subtask` the checklist. `list_tasks` has `worked_today` and
`follow_up`. `end_task_day` adds only the days it is given: `get_task` has
`suggested_next_day`, for the AI to offer. Pass `plans_version` from `get_task` when
ending a specific plan. Checklist edits, removals and insertions at a specific position
require `checklist_version`. To update the notes through `update_task`, pass `notes_version`
alongside `fields.descricao`. If a version is missing or stale, read `get_task` again and
verify that the change still applies before retrying.

`mark_waiting` cancels the plans and sets
no follow-up unless asked, `still_waiting` keeps `waiting_since`, and planning a waiting task
is refused. The follow-up notification offers *Retomar* (for today) and *Ainda esperando*
(after the usual interval). A recurring task resumed from a legacy follow-up keeps its
`quando` schedule.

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
6. Tap the circle again: both original plan IDs and days are active again.
7. In the task's note (`0. Inbox/Tarefas/` in the printed vault) change the `dia` of the
   active plan to yesterday, wait up to 35 seconds for the sync and reload the page:
   *Para revisar* or *Planejadas para hoje*, with *Replanejar*.
8. *Lembretes* lists only tasks with `quando` or a follow-up.
9. Create "Estudar a seção 3" for today, add 8 subtasks and check 3: the row shows 3/8. Write
   in *Notas*, wait for "Salvo" and reopen it.
10. Tap the half moon: tomorrow is chosen. Say 1h30 and end the day: it is in *Trabalhadas
    hoje*, the task has it in *Dias trabalhados*, and the note has `trabalhado`. *Desfazer*
    puts it back, and the half moon then opens with the same time and note.
11. *Aguardar dependência*, follow up tomorrow: it leaves Hoje and is in *Outras >
    Aguardando*. In the note change `cobrar_em` to today: after the sync it is in *verificar
    hoje*, and its bell opens both answers.

12. *Semana*, on a computer: drag a task to another day, another with Ctrl, one from *Sem dia*
    and one back to *Para planejar*. Undo each. Switch to the grid and back, and drop a task
    on the strip of days. On a phone use the calendar icon.
13. *Amanhã*: add a task, and in *Ainda abertas hoje* pass one to tomorrow.

Run `uv run pytest` and `uv run ruff check .` from the repository root. With a
Chromium browser available, `uv run --with playwright pytest tests/test_task_browser.py`
checks the task screens at 390 px and on desktop in light and dark mode.

Check on real devices, as automated tests can't:

- **Push:** create a task with a reminder two minutes ahead. Tap *Feito* on the
  notification: only that occurrence finishes. An older notification only opens the task.
  For a waiting task, set its `cobrar_em` in the note to today and `lembrar` to a few minutes
  ahead: *Retomar* on the notification plans it for today.
- **OneDrive:** after a deploy, Prazos shows deadlines without editing any file. Move a
  plan in the app and see it in Obsidian. Change its day there and see it after a sync.
- **iOS Safari:** open and close the sheet with the back gesture, and type in quick add.

## Limitations

- Not built yet: timers, estimates, reordering subtasks, a plan for "any day" of a week, new reminder
  features. A day recorded as worked by mistake can only be undone that day; later, edit the
  note. Lembretes is a simple list.
- Changing a title or project doesn't move or rename the file, so links keep working.
- The first 8 days are buttons. Other days use the device's date picker, which follows
  the device's language.
- Hoje's offline copy is from the last time it was opened. Actions need a connection.
- Writes are serialized in one process, so the app must run as one replica.
- A note written with CRLF is saved with LF, like every note the app writes.
