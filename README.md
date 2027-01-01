# assistant

A personal assistant that runs as a PWA on your phone and uses a markdown vault
(PARA method, Obsidian-compatible) as its source of truth:

- **Daily check-ins** by touch, with forms generated from a JSON schema in the vault.
- **Habit dashboards**: streaks, 8-week maps, 30-day trends.
- **Hoje**: check-ins, tasks, a preview of finances and the last 7 days of up to 5 habits.
- **Light or dark**, following the device unless one is chosen in *Ajustes → Aparência*.
- **Task planner**: the days to work on a task, its deadline and its reminder are
  independent, with *Hoje*, *Amanhã*, *Semana* and *Prazos* screens. A task has notes and a checklist (3/8), and
  a day's work can end without finishing it.
- **Nagging reminders** with web push (one-off, recurring, waiting-for).
- **OneDrive** storage and Microsoft sign-in (the vault stays editable in Obsidian).
- *(in progress)* An **MCP server** so AI assistants (Claude, Codex…) can read and
  manage the vault, tasks and reminders.

The UI is in Brazilian Portuguese; code and docs are in English. Nothing personal
lives in the code: questions, habits, schedules and rules all come from the vault's
`_sistema/` folder.

## Quick start (local, with the example vault)

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env          # STORAGE=local, LOCAL_VAULT_PATH=local-vault, DEV_MODE=true
cp -r example/vault local-vault
uv run python -m assistant serve
```

Open http://localhost:8000 and choose "Entrar (modo desenvolvimento)". Working on
a copy (`local-vault/`, git-ignored) keeps `example/vault/` clean, since the app
writes check-ins to the vault.

## How it works

```
vault (local folder or OneDrive)
   └─ storage/   one interface: list changes, read, write with version check, move
                 (OneDrive: Graph delta, eTag/If-Match, local mirror of text files)
        └─ index/    SQLite: files, full-text search, check-ins, problems
        └─ vault/    the single write path: version check, reindex, audit log, trash
             └─ checkin/  schema → form → daily file merge; habit stats
             └─ tasks/    task files (`tipo: tarefa`), planning, validation, schedules
             └─ reminders/ due occurrences, nagging, quiet hours, web push
             └─ web/      FastAPI + Jinja + Alpine.js (no build step)
```

- **Files are the truth.** The SQLite database is an index plus machine state;
  `python -m assistant reindex` rebuilds the index from the files.
- **Edits are surgical.** Frontmatter is edited line by line: only the keys being
  written change, so comments, key order, quoting and unknown keys survive.
- **Nothing is deleted.** "Delete" moves files to `_sistema/lixeira/<date>/`. Tasks
  there stop being tasks until they are moved back.
- **Some folders stay out of search.** Finance data, plus any folder listed in
  `busca.excluir` in the config. They can still be read by path.
- **Some paths are protected.** Neither the app's note tools nor the task tools write
  to hidden folders, the trash, `_sistema/config.yaml`, the AI instructions or
  `<pastas.financas>/Dados/` (default `2. Areas/Finanças Pessoais/Dados/`). The check
  ignores case, accent composition and stray dots or spaces, as OneDrive does. Edit
  the config and the instructions by hand in the vault.
- **Finance notes keep their properties.** The frontmatter of account and category notes
  decides totals and dates, so only the finance service changes it (with the approval
  described under *Finance*). Everything else that writes to the vault, the note tools
  included, may edit their text but can't change, create, move or delete such a note.
  Obsidian edits them as before.

## The vault

See [`example/vault/`](example/vault) for a complete fictional vault:

| Path | Purpose |
|---|---|
| `_sistema/config.yaml` | Timezone, quiet hours, folders, habits and scales shown on the dashboard |
| `_sistema/checkin/schema.json` | Check-in kinds, fields, conditions (`quando`), metadata keys |
| `_sistema/feriados.md` | Holidays (`feriados_AAAA`, `pessoais_AAAA`) used for working days |
| `_sistema/rotinas/*.md` | Check-in routines (recurring tasks with `formulario`) |
| `_sistema/tipos/tarefa.json` | JSON Schema for task files (a default is bundled) |
| `_sistema/instrucoes-ia.md` | Instructions added to the MCP server's built-in ones |
| `2. Areas/Hábitos/Check-ins/AAAA/AAAA-MM-DD.md` | One file per day, answers in frontmatter |
| `<pastas.financas>/` | Finance: account notes, `Categorias.md`, ledgers in `Dados/` (see *Finance*) |
| `**/Tarefas/*.md`, Inbox | Task notes: frontmatter `tipo: tarefa` plus a description and history |

Field types: `pick`, `escala1a5`, `binario`, `gotas`, `texto`. A field with
`quando: {campo, em}` is shown only when the other field's answer is in `em`;
hidden fields write their `senao` value if they have one.

### Finance

Off by default. Turn it on by hand in `_sistema/config.yaml`:

```yaml
financas:
  ativo: true
  inicio: "2026-01-01"   # optional: first day to import
  revisao: { lembrar: "19:00", dias: 3 }
```

Files live in `pastas.financas` (default `2. Areas/Finanças Pessoais`):

| Path | Content |
|---|---|
| `Contas/<nome>.md` | `tipo: conta`, `id`, `nome`, `tipo_conta`, `espaco`, card `fechamento` and `vencimento` days, optionally dated `ciclos` and `espacos` |
| `Categorias.md` | `tipo: categorias`, one `- {id, grupo, nome, natureza, essencial}` line per category, optionally `icone` |
| `Dados/Lançamentos/AAAA/AAAA-MM.csv` | One row per transaction, in the file of the month it was created for |
| `Dados/Saldos/AAAA.csv` | Balance snapshots |
| `Dados/Faturas/AAAA.csv` | Card bills, with the payments and charges the bank lists (JSON cells) and any accepted difference (`aceite_*`) |
| `Dados/Conexões.csv` | Which bank account feeds which account |

- Amounts are negative for money out, in every account type.
- The bank's mark is a logo from `assistant/web/static/banks/`, named by Pluggy's connector
  ID. The account note's `logo` wins (pick it in *gear > Contas*, or `nenhum` for none), else
  the connector of the account's connection, which each sync saves. With neither, or with an
  ID that has no file, it is an initial from `sigla` (1-2 characters), `instituicao` or the
  account's name. Meu Pluggy's own connector has no logo, so pick those by hand. An old
  `cor` key is ignored and kept.
- A category's icon comes from `icone`, else from its name. Valid icons and logos are in
  `assistant/finance/looks.py`.
- Left of the bank's mark is the payment type: a solid card (credit), a barcode (boleto,
  convênio), a % (fees, interest, charges) or arrows (everything else, Pix included). A
  card purchase still pending at the bank has a small clock before it, meaning *fatura
  aberta*, or *parcela futura* for an installment of a month to come. Other accounts say
  "pendente no banco". A transaction's page says all of it in words.
- Only the owner confirms a category. AIs and rules leave `sugerida` or `duvida`.
- `Dados/` is written only by the finance service. A row nobody changed keeps its bytes,
  and malformed rows are kept and reported in Atenção.
- `competencia` is the month of the expense, `data_caixa` when it leaves the account.
  See *Card cycles and spaces* for how a card's dates are derived.
- `hora` is the time of `data` in the banks' time zone (`America/Sao_Paulo`), shown on the
  transaction's page. Banks don't always say it: a midnight counts as none.
- `data_banco` is the bank's date when it isn't `data`, as with installments. `saldo_apos`
  is the balance after the transaction, when the bank sends it, and `descricao_banco` its
  raw wording, when that differs from `descricao`.
- `descricao` stays as the bank sent it. `descricao_editada` is the owner's name for the
  row, with `descricao_editada_por`. A screen shows that name, else the counterparty of a
  transfer, else `descricao`. Search covers all of them and the note, without case or accents.
- Totals leave out removed rows and rows replaced by a split. Undoing a split marks its
  parts `removido` (with `desfeita_por`, `desfeita_em`, `desfeita_aprovacao`), and the
  original row counts again as it was. A part that changed since it was shown refuses
  the whole undo.
- The statement switches between Tudo, Conta and Crédito (cards), and its totals follow.
  `list_transactions` takes the same filter as `account_kind` (`conta` or `credito`).
- Totals change with a link only once it is confirmed. See *Links*.
- With finance on, the Finanças tab replaces Hábitos, which moves to Mais.
- Hoje shows the month's expenses (and what still has no category) and up to 3 purchases
  waiting for review, or the latest 3 when none is. It loads them from `/financas/resumo`
  after it opens, so they are never in the offline copy of Hoje.

#### Card cycles and spaces

An account note may date both. Notes without these lists keep working as they are.

```yaml
espaco: pessoal        # before the first of `espacos`
fechamento: 25         # before the first of `ciclos`
vencimento: 3
ciclos:
  - {desde: "2027-03", fechamento: 20, vencimento: 28}
espacos:
  - {espaco: casal, desde: "2027-03-15"}
```

- A cycle starts with the bill that closes in its month, so each month has one closing. A
  purchase is on the first bill that closes after its day: what is bought on the closing day
  is on the next one. An installment is placed by the purchase's day in its own month.
- A due date on a weekend or on a date in `feriados_AAAA` moves to the next business day.
  `pessoais_AAAA` doesn't move it. The app knows no other holidays.
- The bank's bill dates always win, also after it stops listing that bill, and a closing
  it gave places the rows not on a bill yet. Without days or with an invalid list, a new
  date stays empty and the screen says it is unknown.
- `fechamento`, `data_caixa` and `espaco` in a ledger row are what was known when it was
  written. Screens and tools derive all three when they read, so a change in the note or
  in the holidays reaches existing rows without rewriting them. A sync brings the two date
  cells of the rows the bank still lists along.
- A row's space is its `espaco_editado`, else its account's on the row's `data`. `espaco`
  in the row is used only when the account's note is gone.
- Lists, searches and totals show one space. With several, the default is `pessoal` (else
  the first by name) and the statement links to the others. Revisar lists every space.
- The owner changes kind, space and cycles in *Contas*, and a row's space or a split on
  its page. An AI needs the versions it showed and the owner's words, recorded with
  `usuario via ia:<connection>` in the note or the row.

#### Review

*Finanças > Revisar* lists what isn't confirmed. Nothing is confirmed automatically.

- The app suggests without AI, from confirmed history only: same description and
  counterparty (digits and accents ignored) in the same direction. One category gives
  `sugerida`, several give `duvida` with up to 3 options. A description like "Pix enviado"
  without a counterparty gets no suggestion.
- A category may have `proprio_banco: "001"` (edit `Categorias.md`): money sent to the
  owner's own account at that bank gets that category suggested.
- *Confirmar N* sends the checked suggestions and the rows where the owner picked a
  category, each with its own, as they were shown. Picking alone saves nothing. A row
  without a category is never sent. A doubt goes in only with a category picked on it, and
  a row with an alert is decided only by its own button. Confirmations can be undone.
- With JavaScript nothing reloads: a confirmed row stays in place with *Desfazer*, and
  checks and picks survive other confirmations, failures and a reload (the tab keeps only
  IDs, in sessionStorage, until logout). A confirmation that changes another row's
  suggestion shows it unchecked. A row changed elsewhere is refused and shown again.
  Without JavaScript it is one plain form, and picks not sent are lost when it reloads.
- An AI confirms only with the owner's words, recorded in `aprovacao` and as
  `usuario via ia:<connection>`: `confirm_transactions` for suggestions the owner was
  shown, `categorize_transactions` for a category the owner named, in one step. A category
  the AI works out itself stays a suggestion. The server can't verify that the owner
  said them, hence the separate actor and the undo.
- *Histórico* holds purchases from before a bank was connected, including installments of
  them still to come.
- A suggested link is one item in *Vínculos*, at the top of Revisar, and one in the tab's
  count, whatever rows it decides.
- A purchase in installments is one item in Revisar, in the tab's count and in the reminder,
  when its rows agree (account, purchase date, description, similar amount, each number
  once). Anything ambiguous stays as separate rows. The MCP tools keep one item per row.
- One button confirms what is selected on that page, up to 200 rows at a time, and a page
  doesn't cut a group up to 200. *Ver mais* goes on with what wasn't shown yet, so rows
  confirmed meanwhile make it neither skip nor repeat.
- Once a day at `financas.revisao.lembrar` (19:00), while something outside Histórico is
  unconfirmed `financas.revisao.dias` (3) days after its date, a notification shows how many.
  It respects quiet hours and the hourly limit.

#### Links

A link says that two rows are one fact. It is written in `vinculo` (`kind:id`), only on
the row that points, so it is one write even across monthly files. Both rows show it.

| Kind | Points from | To | Category |
|---|---|---|---|
| `transferencia` | money out | the same amount into another of the owner's accounts, in the same space | one of nature `movimentacao`, for both rows |
| `pagamento_fatura` | money out of an account | a bill in `Dados/Faturas/` (several payments may point at one) | one of nature `movimentacao` |
| `estorno`, `reembolso` | money in | a purchase in the same space (several, up to its value or that of all its installments) | the purchase's confirmed category |

- A link and its category are one decision, refused whole if either side changed since it
  was shown. While linked, the category changes only by undoing the link, which gives back
  the category and state from before (`vinculo_antes`). A row is in one link as the one
  that points, or is pointed at, never both.
- The received side of a transfer is never written: it reads as confirmed while the link
  holds. A refund follows its purchase's category while that is confirmed, and counts in
  its own month.
- The app suggests, and never picks between options. A transfer: exact amount, up to 3 days
  apart, between own accounts. A payment: the exact amount left on a bill, from its closing
  to 5 days after it is due. An `estorno`: exact amount, same account and merchant or
  counterparty, up to 90 days later. A `reembolso` is only linked by hand or suggested by
  an AI. Suggestions by rule are not stored. Anything else is linked on the row's page.
- A removed, split or changed side shows in *Conferir vínculos*. A link that no longer
  holds stops changing the other side, and the pointing row keeps the category that was
  confirmed. One that only changed keeps its effect until the owner undoes or keeps it
  (`vinculo_base` holds the facts it was confirmed on).
- An AI suggests with `link_transactions` without approval. Linking, unlinking or turning
  down a suggestion needs the owner's words and both versions, like a confirmation.

#### Shared finance workbooks

The owner enables this in the private vault's `_sistema/config.yaml`. Merge the
following keys into its existing `financas` block. The example uses fictional
accounts and an example cutoff.

```yaml
financas:
  ativo: true
  exportacao_compartilhada:
    ativa: true
    espaco: casal
    contas: [banco-exemplo, cartao-exemplo]
    inicio: "2026-12-01"
    pasta: Compartilhado
```

- Use the account **IDs** from the account notes or `list_accounts`. Include only
  the shared checking account and card, or other accounts approved for this
  audience. Investment accounts are excluded. A row needs both an allowed account
  and the configured effective space (including its manual override). The original
  purchase date must be on or after `inicio`, even for later installments.
- Create the subfolder under `pastas.financas` in OneDrive. Its name is the workbook
  prefix, e.g. `Compartilhado-2026-12.xlsx`. The vault sync processes the export
  after applying index changes, using the existing sync interval. A bank import
  in progress defers it to the next pass. No new bank read or scheduled job is needed.
- The exporter reads a consistent SQLite snapshot with the same live-row, space,
  cycle and link rules as finance. A split uses its eligible parts. Removed rows,
  replaced parents, possible duplicates and ambiguous rows are excluded. It compares
  the shareable content for each month and the stored file version, so a retroactive
  change or removal updates every affected workbook, including an existing month that
  becomes empty. Unchanged files keep their generation time. Failures preserve the
  last successful file and are retried on the next sync.
- The four sheets are **Resumo**, **Compras e movimentações**, **Despesas por
  competência**, and **Parcelas futuras**. Outgoing rows are negative and incoming
  rows positive. Expense totals in the summary show positive magnitudes. The net
  expense subtracts linked refunds and reversals in their own competence. Bank-tagged
  or linked bill payments, own-account transfers and movement categories are kept
  out of consumption. Incoming rows with the category `<space>.minha-contribuicao`
  are contributions. Positive amounts outside those rules are shown as income until
  a refund link or movement classification identifies them. Uncategorized outflows
  are included with a pending label unless the movement is already identified.
- Operations use the purchase date. Competence uses the month stored by finance,
  with card due dates derived through its usual rules. Future installments show
  known amounts and the bank's pending or posted status. A row without a posted
  bank status appears as projected in this sheet. No missing installment amount or purchase time is inferred.
- To group installments with a verified purchase identity, the owner can add the
  optional CSV column `compra_grupo` to the source ledger and set the same unique
  key on every installment of the purchase. Match the account, original date and
  installment count. The exporter refuses ambiguous groups with repeated installment
  numbers from different source rows. It totals the known cents, flags incomplete
  groups and marks varying amounts. Bank records without a shared purchase key
  appear separately, including when their descriptions and amounts match.
- The workbook receives only the display fields listed in its sheets, with literal
  text cells and no workbook formulas or external connections. Review owner-curated
  display descriptions and category labels for the intended recipient. Raw bank
  wording is reduced to known generic descriptions so free-text payee and account
  information stays private. The configured folder stays out of the index and
  search. Excel edits are ignored by finance and are overwritten on regeneration.
  Any existing CSV in the folder is preserved.
- If an authorized account stops being valid, the next pass scrubs its rows from
  existing workbooks and reports a configuration error. If an export fails, check
  the status, validate the config and folder access, and retry. Use one running
  instance per vault as for the existing scheduler. Use MCP when the app is running,
  or run the CLI against the same vault and database with the app stopped.
- Verify the workbooks, the manual CSV and the folder's **Manage access** view
  before sharing. Use the folder's **Share** action with **Specific people**,
  grant view access to the intended recipient and verify the resulting access list.
  The app does not change OneDrive permissions. If you move or disable the export
  or need to revoke previously published data, manage the old folder, existing
  copies and OneDrive version history directly. Replacing a workbook does not
  retract a copy already downloaded.

Use `export_shared_finances` with `month="YYYY-MM"`, `"current"` or `"all"`
and optional `dry_run=true`. Use `shared_finances_export_status` for the result
of the last run. Neither tool accepts accounts or paths. The CLI equivalents are:

```sh
uv run python -m assistant finance-export-shared 2026-12 --dry-run
uv run python -m assistant finance-export-shared current
uv run python -m assistant finance-export-shared all
uv run python -m assistant finance-export-shared --status
```

Use `--force` on the CLI to recreate a workbook even when its contents are unchanged.

#### Bank sync (Pluggy)

For personal use through [Meu Pluggy](https://docs.pluggy.ai/en/docs/guides/meu-pluggy-personal-use.md).
Set `PLUGGY_CLIENT_ID`, `PLUGGY_CLIENT_SECRET` and `PLUGGY_ITEM_IDS`, then open
*Finanças > Conexões*.

- **Nothing is imported until the owner connects each account there.** An AI can only
  propose a connection.
- It only reads: `POST /auth` and an allow-list of GET paths. It runs every 6 hours, or
  with *Sincronizar agora*, `sync_finance_now` or `python -m assistant finance-sync`.
- An error, an item that isn't up to date, an empty or incomplete read, or one invalid
  record changes nothing in that account.
- It writes bank facts only, never category, state or notes of an existing row. A changed
  amount on a confirmed row is flagged.
- A row keeps its id when the bank's id changes. An ambiguous match becomes a new row
  flagged as a possible duplicate.
- The bank lists 365 days by its own date. A row older than that which stops coming has
  aged, not vanished: it stays, and still counts in its bill's items.
- A vanished row is marked `removido` after a second bank refresh agrees. More than 10
  rows or 20% vanishing at once waits for the owner, and accepting never removes more
  rows than the number that was waiting.
- Documents, account and card numbers, payment messages and raw payloads are not stored.
- A card credit typed `PAGAMENTO` is a bill payment (`PAGAMENTO_FATURA`) when a bill lists
  a payment of that amount within 2 days. Otherwise it stays a credit, like a refund.
- A bill's payments and charges are kept as the bank lists them. Charges are informational
  and may also be items, so they never become transactions.
- Each card bill keeps the bank's total and the sum of its items.
- *Cartões* shows each card's open, closed and coming bills. A closed bill from the bank is
  checked: previous bill + items + charges not among them - payments of the cycle = the
  bank's total, with 1 cent taken as rounding. A difference stays visible until the owner
  accepts it with a reason, which holds while the difference is the same. The app never
  adds a transaction to close a bill. Installments the bank hasn't posted are shown as
  *prevista* and never stored.
- Money moved from one space into another (a transfer into one of its accounts, or the
  payment of one of its cards' bills) is suggested as `<space>.minha-contribuicao`, when
  that category exists: a group named like the space with a *Minha contribuição* category.
  A transfer naming someone else, or one of several that could be the same money, gets
  no such suggestion.
- Recurrences: what comes back every month (3 regular months) or year (2 times) is
  suggested; card installments and bill payments don't count. The owner confirms, changes
  or ignores each one, or creates one from a transaction. Payments are matched by who is
  paid (else by the description without month names) and amount. Confirmed ones are notes in
  `Recorrências/` (`tipo: recorrencia`). The app shows each period as paid, coming or not
  seen in the bank, lists the next 7 days on Hoje, and a confirmed one settles the category
  suggestion. A button creates one monthly task to pay or schedule the month's bills.
- A local vault inside this repository (such as the example one) never syncs, so real
  bank data can't be committed. To try it locally, use a copy outside the repository.

### Tasks

A task is any note with `tipo: tarefa`. It has three dates that never stand in for one
another:

- `planejamentos`: the days to work on it (*Tarefas > Hoje*, also on the home tab);
- `prazo`: the day it is due (*Tarefas > Prazos*);
- `quando`: when to be notified (*Tarefas > Lembretes*). Only this one sends pushes.

`categoria` is the colored circle, which finishes the task with a tap: `prioritario`,
`importante`, `desejavel`, `rotina_casa`, `obrigacao_pagamento` or `geral` (the default).
Subtasks are the checkboxes under `## Checklist`. *Encerrar por hoje* (the half moon on Hoje)
marks the day as `trabalhado`, with optional time and note, and the task stays open.
*Notas* edits the opening text or the `## Notas` block and preserves other sections of the note.
Typing a title is enough to add a one-off task: Geral, planned for today, no reminder.
A quick capture can also use a selected day or explicitly remain unscheduled.
Use the plan ID and the last read day when moving or replanning an existing plan.
The format, every rule, and how to migrate or roll back are in
[`docs/tasks.md`](docs/tasks.md).

Modes: `unica` (one-off), `recorrente` (`repetir` as an RRULE, or
`intervalo_apos_conclusao` such as `6 meses`) and `rotina` (check-in routines). Status
`aguardando` tracks what depends on someone or something, with `aguardando_desde`,
`aguardando_por` and `cobrar_em` (a day, a duration or `não`). It has no planned days until
it is resumed. Reminders
repeat every `insistir` (default `3 horas`) up to `insistir_max` times, never during quiet
hours unless `ignorar_silencio: true`. Recurring tasks still use `quando`. Legacy task
notes without an `id` get one on the next sync. New plan entries require their own ID.

## Push notifications

Web push needs VAPID keys and HTTPS (localhost is fine on the same machine):

```bash
uv run python -m assistant vapid-keys   # prints VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY
```

Put them in `.env`, set `BASE_URL`, then enable notifications in *Ajustes*. To
test on a phone through a temporary tunnel, set `DEV_LOGIN_CODE` so the dev login
is not open to anyone holding the URL, and use the example vault.

## Offline

The service worker keeps the app's static files, Hoje and the check-ins that were
opened (one copy per day and kind). Any other page says "Sem conexão", never shows
another page in its place. The kept pages are cleared on logout and whenever the login
page is shown. The push subscription survives both. What a page fetches, like the
finance preview on Hoje, is never kept.

## OneDrive and Microsoft sign-in

1. Register an app in Microsoft Entra (Azure portal → App registrations) with
   **Personal Microsoft accounts only**, a **Web** redirect URI
   `<BASE_URL>/auth/callback` (add `http://localhost:8000/auth/callback` for local
   runs), delegated Microsoft Graph permissions `Files.ReadWrite`,
   `offline_access` and `User.Read`, and a client secret.
2. Generate the secrets: `uv run python -m assistant secrets`.
3. In `.env`: `STORAGE=onedrive`, `DEV_MODE=false`, `MS_CLIENT_ID`,
   `MS_CLIENT_SECRET`, `ALLOWED_USERS` (your Microsoft e-mail), `ENCRYPTION_KEY`
   and `SESSION_SECRET`.
4. Start the app, choose "Entrar com Microsoft", then pick the vault folder.

The first allowed account to sign in becomes the vault owner; its tokens are stored
encrypted in SQLite. **Only the owner can use the app and its MCP server**, even if
`ALLOWED_USERS` lists other accounts (with local storage, the owner is the first
account listed). Another person needs their own deployment. The vault folder can also be fixed with
`ONEDRIVE_VAULT_PATH` (e.g. `Documentos/MyVault`). A deployment serves one vault.

## AI access (MCP)

The app serves an MCP server (streamable HTTP) at `<BASE_URL>/mcp`, so AI clients can
read and edit the vault, manage tasks and reminders, and record check-ins. Every
write goes through the same code as the web app (validation, eTag checks, audit
log with the connection's name), deletes move files to `_sistema/lixeira/`, and
protected paths (see *How it works*) are never writable. Tools: `list_files`, `read_file`,
`search`, `read_document` (PDF text), `create_note`, `edit_note`, `append`,
`rewrite_note`, `move`, `delete`; `create_task`, `list_tasks`, `get_task`, `update_task`,
`plan_task`, `move_task_plan`, `replan_task`, `cancel_task_plan`, `undo_task_planning`,
`week_plan`, `tomorrow_plan`, `end_task_day`,
`undo_task_day`, `update_work_log`, `add_subtasks`, `update_subtask`, `remove_subtask`, `complete_task`,
`undo_task_completion`, `snooze_task`, `mark_waiting`, `still_waiting`, `resume_task`,
`cancel_task`;
`record_checkin`, `get_checkins`, `habits_summary`, `status`; finance:
`finance_guide`, `list_accounts`, `save_account`, `record_balance`, `list_categories`,
`save_category`, `list_transactions`, `create_transaction`, `update_transaction`,
`split_transaction`, `undo_split`, `set_transaction_space`, `list_statements`, `accept_difference`, `list_recurrences`, `save_recurrence`, `finance_sync_status`, `sync_finance_now`, `export_shared_finances`, `shared_finances_export_status`, `map_account`, `review_queue`,
`suggest_categories`, `flag_doubt`, `confirm_transactions`, `categorize_transactions`, `undo_confirmation`,
`link_transactions`, `unlink_transactions`.

Use the versions returned by `get_task` to edit the notes or checklist and to end a specific
plan. Read the task again if a version conflict occurs, and check whether the edit still applies.

- **Claude (web, desktop, mobile):** add a custom connector with the URL
  `<BASE_URL>/mcp`. The app is its own OAuth authorization server (dynamic client
  registration, PKCE): Claude opens a consent page where you sign in with the
  usual account and press *Permitir*. Access tokens last 1 hour; refresh tokens
  rotate and expire after 90 days without use.
- **Claude Code, Codex and other clients with a fixed header:** generate a token
  in *Ajustes → Conexões de IA*. It is shown once and lasts until revoked:

  ```bash
  claude mcp add --transport http assistente <BASE_URL>/mcp \
    --header "Authorization: Bearer <token>"
  ```

  ```toml
  # ~/.codex/config.toml (token in the ASSISTENTE_TOKEN environment variable)
  [mcp_servers.assistente]
  url = "<BASE_URL>/mcp"
  bearer_token_env_var = "ASSISTENTE_TOKEN"
  ```

Every connection is listed in *Ajustes* with its last use and can be revoked
there. Only token hashes are stored. The server always sends its built-in instructions to the AI,
followed by `_sistema/instrucoes-ia.md` from the vault (reloaded on each sync).

## Deploy (Railway or any container host)

The `Dockerfile` runs the app on `$PORT`. Requirements:

- **One replica**: reminders and sync run inside the process.
- A **volume at `/data`** with `DATA_DIR=/data` (SQLite index, tokens, mirror).
- HTTPS (push notifications need it); health check on `/health`.
- Environment: the variables in [`.env.example`](.env.example), with
  `BASE_URL=https://<your domain>`, `STORAGE=onedrive` and `DEV_MODE=false`.

On Railway, `railway.toml` sets the build and health check; add the variable
`RAILWAY_RUN_UID=0` (Railway mounts volumes as root) and the redirect URI
`https://<domain>/auth/callback` in Entra.

Losing the volume loses no notes: sign in again, pick the folder, re-enable push.

## Configuration

Process settings come from environment variables (see [`.env.example`](.env.example)).
Vault settings come from `_sistema/config.yaml`, and **any key can be overridden by
the environment** with `ASSISTANT_CONFIG__<KEY>[__<SUBKEY>]` (value parsed as YAML):

```bash
ASSISTANT_CONFIG__FUSO=Europe/Lisbon
ASSISTANT_CONFIG__SILENCIO__INICIO="22:30"
```

The default timezone is `America/Sao_Paulo`.

## Commands

```bash
uv run python -m assistant serve [--reload]      # web app
uv run python -m assistant reindex               # rebuild the index from the vault
uv run python -m assistant check-daily <vault> [--reapply]
uv run python -m assistant finance-sync          # fetch from the banks (connected accounts)
uv run python -m assistant vapid-keys            # generate web push keys
```

`check-daily` is read-only: it checks that every daily check-in file survives a
read/write round trip byte for byte (after LF normalization), and with
`--reapply` reports what re-submitting each completed check-in would change.

## Security

- One deployment, one owner: see *OneDrive and Microsoft sign-in*.
- State-changing requests from browsers on other sites are refused (`Origin` and
  `Sec-Fetch-Site`). The MCP and OAuth endpoints accept other origins, as they never
  use cookies. Behind a proxy, keep the `Host` header or set `BASE_URL` correctly.
- Writes to protected paths are refused: see *How it works*.
- Real bank data stays out of git: exports (OFX, QFX, spreadsheets, CSV, PDF) and
  `/imports/` are ignored, except CSV fixtures in `tests/` and `example/`. gitleaks
  also flags CPF numbers; use `000.000.000-00` as a placeholder.

## Development

```bash
uv run pytest
uv run --with playwright pytest tests/test_task_browser.py   # clicks and keys, needs Chromium
uv run ruff check . && uv run ruff format --check .
pre-commit install            # gitleaks + ruff on every commit
```

Rules for this public repository: tests and examples use invented data only; no
personal values as defaults in code; logs show paths and error types, never note
contents. If a secret is ever committed, rotate it immediately.

## License

[MIT](LICENSE), except the bank logos in `assistant/web/static/banks/`: they are
trademarks of their owners, shown only to identify a bank, and are not covered by it.
