"""CLI parser, command and non-interactive rendering tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from vaultsync import __version__
from vaultsync.cli import App, build_parser, main
from vaultsync.git import Git

from tests.helpers import make_config, write_file


def test_parser_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    parser = build_parser()
    args = parser.parse_args(["sync", "--source", "a", "--source", "b", "--dry-run"])
    assert args.command == "sync"
    assert args.source == ["a", "b"]
    assert args.dry_run is True
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_init_non_interactive(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    vault = tmp_path / "vault"
    vault.mkdir()
    code = main(
        [
            "--config",
            str(config_path),
            "init",
            "--vault",
            str(vault),
            "--device",
            "Test Phone",
            "--branch",
            "main",
            "--no-encryption",
        ]
    )
    assert code == 0
    assert config_path.exists()
    data = json.loads(config_path.read_text(encoding="utf-8"))
    assert data["vault"] == str(vault)
    assert data["device_id"] == "Test-Phone"
    assert data["repository_id"]
    assert data["encryption"]["enabled"] is False
    assert (vault / ".git").exists()


def test_status_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "hello")
    code = main(["--config", str(config.path), "status", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["vault"] == str(config.vault)
    assert payload["repository_id"] == config.repository_id
    assert payload["device_id"] == "desktop"
    assert payload["sources"][0]["name"] == "memory"


def test_status_unconfigured(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--config", str(tmp_path / "missing.json"), "status"])
    assert code == 1
    assert "not configured" in capsys.readouterr().err


def test_log_diff_and_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "one")
    assert main(["--config", str(config.path), "commit", "-m", "first commit"]) == 0
    capsys.readouterr()

    assert main(["--config", str(config.path), "log", "-n", "5"]) == 0
    assert "first commit" in capsys.readouterr().out

    write_file(config, "note.md", "two")
    assert main(["--config", str(config.path), "diff"]) == 0
    assert "two" in capsys.readouterr().out

    assert main(["--config", str(config.path), "commit", "-m", "second commit"]) == 0
    assert "Committed" in capsys.readouterr().out
    assert Git(config.vault).log(1)[0].subject == "second commit"


def test_restore_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = make_config(tmp_path, "desktop")
    write_file(config, "note.md", "original")
    Git(config.vault).commit_all("original")
    write_file(config, "note.md", "modified")
    monkeypatch.setattr("vaultsync.ui.confirm", lambda *args, **kwargs: True)
    assert main(["--config", str(config.path), "restore", "note.md"]) == 0
    assert (config.vault / "note.md").read_text() == "original"
    assert "Restored" in capsys.readouterr().out


def test_recover_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = make_config(tmp_path, "desktop")
    names = ("a.md", "b.md", "c.md", "d.md")
    for name in names:
        write_file(config, name, name)
    git = Git(config.vault)
    git.commit_all("full vault")
    for name in names:
        (config.vault / name).unlink()
    git.commit_all("lost vault")

    assert main(["--config", str(config.path), "recover", "--dry-run"]) == 0
    assert "missing" in capsys.readouterr().out
    assert not any((config.vault / name).exists() for name in names)

    assert main(["--config", str(config.path), "recover", "-y"]) == 0
    assert "Restored 4 file(s)" in capsys.readouterr().out
    for name in names:
        assert (config.vault / name).read_text() == name

    assert main(["--config", str(config.path), "recover", "-y"]) == 0
    assert "No missing files" in capsys.readouterr().out


def test_sources_and_accounts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = make_config(tmp_path, "desktop")
    assert main(["--config", str(config.path), "sources"]) == 0
    output = capsys.readouterr().out
    assert "memory" in output
    assert "s3" in output

    assert main(["--config", str(config.path), "accounts"]) == 0
    assert "Telegram" in capsys.readouterr().out


def test_sync_dry_run_with_no_sources(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = make_config(tmp_path, "desktop")
    config.data["sources"] = []
    config.save()
    write_file(config, "note.md", "dry")
    assert main(["--config", str(config.path), "sync", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "DRY-RUN" in output
    assert not Git(config.vault).has_commits()


def test_sync_unknown_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = make_config(tmp_path, "desktop")
    assert main(["--config", str(config.path), "sync", "--source", "missing"]) == 1
    assert "Unknown source" in capsys.readouterr().out


def test_doctor_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = make_config(tmp_path, "desktop")
    code = main(["--config", str(config.path), "doctor", "--json"])
    assert code in {0, 1}
    checks = json.loads(capsys.readouterr().out)
    assert isinstance(checks, list)
    names = {check["name"] for check in checks}
    assert "Python" in names
    assert "Configuration" in names
    assert "Git executable" in names


def test_app_load_and_summary(tmp_path: Path) -> None:
    config = make_config(tmp_path, "desktop")
    app = App.load(config.path)
    assert app.config.vault == config.vault
    assert app.status().branch == "main"
    assert app.git().is_repo()
    assert app.require_repo().is_repo()
