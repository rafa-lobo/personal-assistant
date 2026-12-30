"""Command line: `python -m assistant <command>`.

serve                 run the web app (uvicorn)
reindex               drop and rebuild the index from the vault
check-daily <vault>   read-only round-trip test over every daily check-in file
finance-sync          fetch from the banks, for the accounts the owner connected
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run(
        "assistant.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        reload=args.reload,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
    return 0


def cmd_reindex(args: argparse.Namespace) -> int:
    from .app import Services
    from .config import get_settings

    services = Services(get_settings())
    if not services.storage_ready:
        print("OneDrive not connected yet: sign in and choose the vault folder in the app first.")
        return 1
    counts = services.indexer.reindex_all()
    for table, n in counts.items():
        print(f"{table}: {n}")
    return 0


def cmd_finance_sync(args: argparse.Namespace) -> int:
    from .app import Services
    from .config import get_settings
    from .finance.model import FinanceError

    services = Services(get_settings())
    try:
        services.finance.require()
        result = services.finance_sync.run()
        if services.shared_finance.enabled:
            services.sync_once()
    except FinanceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for key in ("added", "changed", "removed", "held"):
        print(f"{key}: {result[key]}")
    for error in result["errors"]:
        print(f"error: {error}", file=sys.stderr)
    return 1 if result["errors"] else 0


def cmd_shared_finance_export(args: argparse.Namespace) -> int:
    import json

    from .app import Services
    from .config import get_settings
    from .finance.model import FinanceError
    from .storage.base import StorageError

    services = Services(get_settings())
    if args.status:
        print(json.dumps(services.shared_finance.status(), ensure_ascii=False, indent=2))
        return 0
    if not services.storage_ready:
        print("Conecte o vault antes de executar a exportação.", file=sys.stderr)
        return 1
    try:
        services.indexer.sync()
    except StorageError:
        print("Falha ao atualizar o índice do vault.", file=sys.stderr)
        return 1
    try:
        result = services.export_shared_finances(args.month, dry_run=args.dry_run, force=args.force)
    except FinanceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["error"] else 0


def cmd_check_daily(args: argparse.Namespace) -> int:
    from .checkin.daily import apply_checkin, daily_path_regex, kind_status, prefill, read_daily
    from .checkin.form import AnswerError, build_submission, hidden_fields
    from .checkin.schema import CheckinSchema, SchemaError
    from .vault.config import CONFIG_PATH, ConfigError, VaultConfig
    from .vault.frontmatter import Document, FrontmatterError, normalize_newlines, values_equal

    root = Path(args.vault).resolve()
    if not root.is_dir():
        print(f"pasta não encontrada: {root}", file=sys.stderr)
        return 2
    cfg_file = root / CONFIG_PATH
    try:
        cfg = VaultConfig.load(cfg_file.read_text("utf-8") if cfg_file.exists() else None)
    except ConfigError as exc:
        print(f"config inválida: {exc}", file=sys.stderr)
        return 2
    schema = None
    schema_file = root / cfg.folder("schema_checkin")
    try:
        schema = CheckinSchema.from_json(schema_file.read_text("utf-8"))
    except (OSError, SchemaError) as exc:
        print(f"aviso: schema indisponível ({exc}); só o teste de ida e volta roda")

    regex = daily_path_regex(cfg.folder("checkins"))
    files = sorted(p for p in root.rglob("*.md") if regex.match(p.relative_to(root).as_posix()))
    failures = warnings = 0
    added: dict[str, int] = {}
    text_fields = (
        {f.name: f.type for k in schema.kinds.values() for f in k.fields} if schema else {}
    )
    for p in files:
        rel = p.relative_to(root).as_posix()
        text = normalize_newlines(p.read_text("utf-8"))
        doc = Document.parse(text)
        if doc.render() != text:
            failures += 1
            print(f"FALHA  {rel}: ida e volta alterou o conteúdo")
            continue
        try:
            data = doc.data()
        except FrontmatterError as exc:
            failures += 1
            print(f"FALHA  {rel}: {exc}")
            continue
        dupes = doc.duplicate_keys()
        if dupes:
            warnings += 1
            print(f"AVISO  {rel}: chaves repetidas: {', '.join(dupes)}")
        if schema is None or not args.reapply:
            continue
        # Re-submitting the answers already in the file should change nothing.
        for kind in schema.kind_names:
            if kind_status(schema, kind, data) != "completo":
                continue
            owns_mode = schema.mode_key in schema.kind(kind).field_names
            day_mode = None if owns_mode else data.get(schema.mode_key)
            answers = {
                k: v
                for k, v in prefill(schema, kind, data).items()
                if owns_mode or k != schema.mode_key or day_mode is None
            }
            try:
                sub = build_submission(schema, kind, answers, day_mode)
            except AnswerError as exc:
                warnings += 1
                print(f"AVISO  {rel} [{kind}]: valores fora do schema: {', '.join(exc.errors)}")
                continue
            stale = hidden_fields(schema, kind, sub, mode_known=day_mode is not None)
            after = read_daily(apply_checkin(schema, text, kind, sub, stale))
            # Keys missing from the file that a re-submission would add as null are
            # expected (fields added to the schema later): counted, not warned.
            for key in after.keys() - data.keys():
                if after[key] is None:
                    added[key] = added.get(key, 0) + 1
            changed = [
                k
                for k in after
                if (k in data and not values_equal(data[k], after[k]))
                or (k not in data and after[k] is not None)
            ]
            if changed:
                warnings += 1
                parts = []
                for k in changed:
                    f = text_fields.get(k)
                    if f == "texto":
                        parts.append(k)
                    else:
                        parts.append(f"{k} ({_show(data, k)} → {_show(after, k)})")
                print(f"AVISO  {rel} [{kind}]: reenvio mudaria: {', '.join(parts)}")

    if added:
        print("\nINFO   chaves ausentes que um reenvio gravaria como null (esperado):")
        for key, n in sorted(added.items(), key=lambda kv: -kv[1]):
            print(f"         {key}: {n} arquivo(s)")
    print(f"\n{len(files)} arquivos, {failures} falhas, {warnings} avisos")
    return 1 if failures else 0


def cmd_vapid_keys(args: argparse.Namespace) -> int:
    from .reminders.push import generate_vapid_keys

    public, private = generate_vapid_keys()
    print(f"VAPID_PUBLIC_KEY={public}")
    print(f"VAPID_PRIVATE_KEY={private}")
    print("VAPID_SUBJECT=mailto:<your e-mail>")
    return 0


def cmd_secrets(args: argparse.Namespace) -> int:
    """Fresh values for every secret the deployment needs, as .env lines."""
    import secrets

    from cryptography.fernet import Fernet

    from .reminders.push import generate_vapid_keys

    public, private = generate_vapid_keys()
    print("# Generated secrets: keep them out of git and out of chats.")
    print(f"SESSION_SECRET={secrets.token_urlsafe(32)}")
    print(f"ENCRYPTION_KEY={Fernet.generate_key().decode()}")
    print(f"VAPID_PUBLIC_KEY={public}")
    print(f"VAPID_PRIVATE_KEY={private}")
    print("VAPID_SUBJECT=mailto:<your e-mail>")
    return 0


def _show(data: dict, key: str) -> str:
    if key not in data:
        return "ausente"
    return "null" if data[key] is None else str(data[key])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m assistant")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the web app")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--reload", action="store_true")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("reindex", help="rebuild the index from the vault")
    p.set_defaults(func=cmd_reindex)

    p = sub.add_parser("check-daily", help="read-only round-trip test of daily files")
    p.add_argument("vault", help="path to the vault folder")
    p.add_argument(
        "--reapply",
        action="store_true",
        help="also check that re-submitting each completed check-in changes nothing",
    )
    p.set_defaults(func=cmd_check_daily)

    p = sub.add_parser("finance-sync", help="fetch from the banks (connected accounts only)")
    p.set_defaults(func=cmd_finance_sync)

    p = sub.add_parser("finance-export-shared", help="export the configured shared finances")
    p.add_argument("month", nargs="?", default="all", help="YYYY-MM, current, or all")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="rewrite even unchanged workbooks")
    p.add_argument("--status", action="store_true")
    p.set_defaults(func=cmd_shared_finance_export)

    p = sub.add_parser("vapid-keys", help="generate a VAPID key pair for web push")
    p.set_defaults(func=cmd_vapid_keys)

    p = sub.add_parser("secrets", help="generate SESSION_SECRET, ENCRYPTION_KEY and VAPID keys")
    p.set_defaults(func=cmd_secrets)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
