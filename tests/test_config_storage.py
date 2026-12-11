import pytest

from assistant.storage.base import AlreadyExists, InvalidPath, NotFound, VersionConflict
from assistant.storage.local import LocalStorage
from assistant.vault.config import ConfigError, VaultConfig


def test_config_defaults_file_and_env_precedence():
    cfg = VaultConfig.load(None, environ={})
    assert cfg.data["fuso"] == "America/Sao_Paulo"
    cfg = VaultConfig.load("fuso: Europe/Lisbon\nsilencio:\n  inicio: '22:00'\n", environ={})
    assert cfg.data["fuso"] == "Europe/Lisbon"
    assert cfg.data["silencio"] == {"inicio": "22:00", "fim": "08:00"}  # deep merge
    env = {"ASSISTANT_CONFIG__FUSO": "UTC", "ASSISTANT_CONFIG__SILENCIO__FIM": '"06:00"'}
    cfg = VaultConfig.load("fuso: Europe/Lisbon\n", environ=env)
    assert cfg.data["fuso"] == "UTC"
    assert cfg.data["silencio"]["fim"] == "06:00"
    assert str(cfg.tz) == "UTC"


def test_config_errors():
    with pytest.raises(ConfigError):
        VaultConfig.load("fuso: Marte/Base\n", environ={})
    with pytest.raises(ConfigError):
        VaultConfig.load("- lista\n", environ={})


def test_local_storage_write_versions_and_conflicts(tmp_path):
    s = LocalStorage(tmp_path)
    meta = s.write("a/b.md", b"um", None)
    with pytest.raises(AlreadyExists):
        s.write("a/b.md", b"dois", None)
    with pytest.raises(VersionConflict):
        s.write("a/b.md", b"dois", "versao-velha")
    meta2 = s.write("a/b.md", b"dois", meta.version)
    assert meta2.version != meta.version
    assert s.read("a/b.md")[0] == b"dois"
    with pytest.raises(NotFound):
        s.read("nao/existe.md")


def test_local_storage_changes_and_move(tmp_path):
    s = LocalStorage(tmp_path)
    (tmp_path / "x.md").write_text("x")
    (tmp_path / ".obsidian").mkdir()
    (tmp_path / ".obsidian" / "app.json").write_text("{}")
    first = s.changes()
    assert [c.path for c in first] == ["x.md"]
    assert s.changes() == []
    s.move("x.md", "pasta/y.md")
    (tmp_path / "pasta" / "y.md").write_text("mudou")
    changes = s.changes()
    assert [(c.path, c.deleted) for c in changes] == [("pasta/y.md", False)]
    (tmp_path / "pasta" / "y.md").unlink()
    assert [(c.path, c.deleted) for c in s.changes()] == [("pasta/y.md", True)]


@pytest.mark.parametrize("bad", ["../fora.md", "/etc/passwd", "a/../../b", "C:/x", ""])
def test_paths_outside_vault_are_rejected(tmp_path, bad):
    with pytest.raises(InvalidPath):
        LocalStorage(tmp_path).read(bad)
