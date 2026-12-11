# AGENTS.md

Instructions for AI coding agents working on this repository. Read `README.md`
for what the app does, how it runs and how it is deployed.

## Commands

```bash
uv run pytest                                      # all tests (must pass)
uv run ruff format . && uv run ruff check .        # format and lint (must be clean)
uv run python -m assistant serve --reload          # local app with the example vault
```

## Public repository

This repo is public. Never commit real vault content, secrets, personal names,
emails, domains or machine names, not even in tests, examples or comments. Tests
and `example/vault/` use invented data. Personal specs live in the gitignored
`.context/` folder: read them, never copy from them into tracked files.

## Language

- UI text (templates, messages shown to the user, vault content the app writes):
  Portuguese (Brazil).
- Code, comments, docs, commit messages, logs, and AI-facing text (MCP tool
  descriptions, server instructions): English.

## Vault safety

The vault (Obsidian, PARA layout) is the source of truth; SQLite is an index
that can be rebuilt from it.

- Never delete vault files: move them to `_sistema/lixeira/`.
- Write through `assistant/vault/service.py`, so writes keep eTag/conflict
  checks, preserve frontmatter formatting and land in the audit log with an
  actor. Never write files directly from routes or tools.
- Never touch `.obsidian/`.
- Logs show paths and error types, never note contents.

## Shipping a feature

1. **MCP parity.** Anything a user can do in the app should also be possible for
   an AI. Add or extend tools in `assistant/mcp_server/tools.py` (logic) and
   register them in `assistant/mcp_server/server.py` (descriptions,
   read/write annotations). Tools call the same services as the web routes,
   never duplicate logic. Raise `ToolError` with an actionable message for
   expected failures. If the change affects how an AI should behave, update
   `DEFAULT_INSTRUCTIONS` in `server.py` and
   `example/vault/_sistema/instrucoes-ia.md`.
2. **Schema changes** go in a new numbered migration
   (`assistant/migrations/NNN_name.sql`). Never edit an applied migration.
3. **Tests** for the feature and its MCP tool (`tests/test_mcp_tools.py`).
   OneDrive behaviour is tested against `tests/fake_graph.py`, never the real
   Graph API.
4. **UI** works on a phone (390 px, bottom tab bar, at most 4 tabs) and on
   desktop, in light and dark mode.
5. **Docs:** update `README.md` (and the MCP tool list there) when behaviour,
   configuration or the vault format changes.

## Commits

Small, focused commits with an English message explaining why. Pushing to `main`
deploys to production, so push only when tests and lint pass.
