# assistant

A personal assistant that runs as a PWA on your phone and uses a markdown vault
(PARA method, Obsidian-compatible) as its source of truth:

- **Daily check-ins** by touch, with forms generated from a JSON schema in the vault.
- **Habit dashboards**: streaks, 8-week maps, 30-day trends.
- **Tasks and nagging reminders** with web push (one-off, recurring, waiting-for).
- *(in progress)* **OneDrive** storage and Microsoft sign-in.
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
        └─ index/    SQLite: files, full-text search, check-ins, problems
        └─ vault/    the single write path: version check, reindex, audit log, trash
             └─ checkin/  schema → form → daily file merge; habit stats
             └─ tasks/    task files (`tipo: tarefa`), validation, schedules
             └─ reminders/ due occurrences, nagging, quiet hours, web push
             └─ web/      FastAPI + Jinja + Alpine.js (no build step)
```

- **Files are the truth.** The SQLite database is an index plus machine state;
  `python -m assistant reindex` rebuilds the index from the files.
- **Edits are surgical.** Frontmatter is edited line by line: only the keys being
  written change, so comments, key order, quoting and unknown keys survive.
- **Nothing is deleted.** "Delete" moves files to `_sistema/lixeira/<date>/`.

## The vault

See [`example/vault/`](example/vault) for a complete fictional vault:

| Path | Purpose |
|---|---|
| `_sistema/config.yaml` | Timezone, quiet hours, folders, habits and scales shown on the dashboard |
| `_sistema/checkin/schema.json` | Check-in kinds, fields, conditions (`quando`), metadata keys |
| `_sistema/feriados.md` | Holidays (`feriados_AAAA`, `pessoais_AAAA`) used for working days |
| `_sistema/rotinas/*.md` | Check-in routines (recurring tasks with `formulario`) |
| `_sistema/tipos/tarefa.json` | JSON Schema for task files (a default is bundled) |
| `2. Areas/Hábitos/Check-ins/AAAA/AAAA-MM-DD.md` | One file per day, answers in frontmatter |
| `**/Tarefas/*.md`, Inbox | Task notes: frontmatter `tipo: tarefa` plus a description and history |

Field types: `pick`, `escala1a5`, `binario`, `gotas`, `texto`. A field with
`quando: {campo, em}` is shown only when the other field's answer is in `em`;
hidden fields write their `senao` value if they have one.

### Tasks

A task is any note with `tipo: tarefa`. Modes: `unica` (one-off, `quando`),
`recorrente` (`repetir` as an RRULE, or `intervalo_apos_conclusao` such as
`6 meses`) and `rotina` (check-in routines). Status `aguardando` tracks
waiting-for items with `aguardando_desde` and `cobrar_em`. Reminders repeat every
`insistir` (default `3 horas`) up to `insistir_max` times, never during quiet
hours unless `ignorar_silencio: true`. Tasks created in Obsidian without an `id`
get one on the next sync.

## Push notifications

Web push needs VAPID keys and HTTPS (localhost is fine on the same machine):

```bash
uv run python -m assistant vapid-keys   # prints VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY
```

Put them in `.env`, set `BASE_URL`, then enable notifications in *Ajustes*. To
test on a phone through a temporary tunnel, set `DEV_LOGIN_CODE` so the dev login
is not open to anyone holding the URL, and use the example vault.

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
uv run python -m assistant vapid-keys            # generate web push keys
```

`check-daily` is read-only: it checks that every daily check-in file survives a
read/write round trip byte for byte (after LF normalization), and with
`--reapply` reports what re-submitting each completed check-in would change.

## Development

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
pre-commit install            # gitleaks + ruff on every commit
```

Rules for this public repository: tests and examples use invented data only; no
personal values as defaults in code; logs show paths and error types, never note
contents. If a secret is ever committed, rotate it immediately.

## License

[MIT](LICENSE)
