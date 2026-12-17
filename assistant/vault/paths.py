"""Which vault paths may be written.

OneDrive ignores case, Unicode composition and spaces or dots around names, so
paths are compared in a canonical form: "_Sistema./Lixeira" is the trash too.

- Hidden paths (".obsidian/"...) are never written.
- The trash only receives what `Vault.trash` moves there; files can be moved out.
- Protected paths are changed by hand in the vault, or by the service that owns
  them: the AI instructions, the vault configuration and the finance data.
"""

from __future__ import annotations

import unicodedata

from ..storage.base import InvalidPath, is_ignored, normalize_path
from .config import CONFIG_PATH, VaultConfig

INVALID_CHARS = set(':*?"<>|')  # not allowed in OneDrive names


class ProtectedPath(InvalidPath):
    pass


def canonical(path: str) -> str:
    """A form for comparing paths, never for reading or writing them."""
    parts = []
    for part in path.replace("\\", "/").split("/"):
        name = unicodedata.normalize("NFKC", part).casefold().strip(" .")
        if name:
            parts.append(unicodedata.normalize("NFC", name))
    return "/".join(parts)


def within(path: str, folder: str) -> bool:
    """`path` is `folder` or is below it."""
    p, f = canonical(path), canonical(folder)
    return bool(f) and (p == f or p.startswith(f + "/"))


def is_hidden(path: str) -> bool:
    return is_ignored("/".join(part.lstrip(" ") for part in path.split("/")))


def in_trash(path: str, config: VaultConfig) -> bool:
    return within(path, config.folder("lixeira"))


def finance_data(config: VaultConfig) -> str:
    return f"{config.folder('financas')}/Dados"


def search_excluded(config: VaultConfig) -> list[str]:
    return [finance_data(config), *config.search_excluded]


def protected_roots(config: VaultConfig) -> list[str]:
    return [CONFIG_PATH, config.folder("instrucoes_ia"), finance_data(config)]


def check_changeable(path: str, config: VaultConfig, *, finance: bool = False) -> str:
    """Normalized path, or ProtectedPath if it must not be changed, moved or deleted.

    `finance` is for the finance service alone, and opens only the finance data folder."""
    rel = normalize_path(path)
    if is_hidden(rel):
        raise ProtectedPath(f"caminho oculto é protegido (como .obsidian): {rel}")
    if in_trash(rel, config):
        raise ProtectedPath(
            f"a lixeira ({config.folder('lixeira')}) é só leitura;"
            " para apagar use delete, para restaurar use move"
        )
    data = finance_data(config)
    roots = protected_roots(config)
    if finance and within(rel, data):
        roots = [root for root in roots if root != data]
    if any(within(rel, root) for root in roots):
        raise ProtectedPath(
            f"caminho protegido: {rel}; as instruções da IA, a configuração e os dados"
            " financeiros não são editados como notas (peça ao dono do vault)"
        )
    return rel


def check_writable(path: str, config: VaultConfig, *, finance: bool = False) -> str:
    """`check_changeable`, plus a name OneDrive accepts: for files being written."""
    rel = check_changeable(path, config, finance=finance)
    for part in rel.split("/"):
        if not part.strip(" .") or any(ord(c) < 32 or c in INVALID_CHARS for c in part):
            raise InvalidPath(f"nome inválido em {rel!r}")
    return rel
