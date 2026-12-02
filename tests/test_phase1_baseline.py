"""Tests for Phase 1 baseline manifest, secret exclusion, and empty-dir restore drill."""

from pathlib import Path

from scripts.phase1_baseline import (
    create_baseline_manifest_and_backup,
    is_secret_file,
    run_restore_drill,
)


def test_secret_file_detection():
    assert is_secret_file(Path(".env")) is True
    assert is_secret_file(Path(".env.live")) is True
    assert is_secret_file(Path("certs/private.key")) is True
    assert is_secret_file(Path(".env.example")) is False
    assert is_secret_file(Path("config.py")) is False


def test_manifest_excludes_secrets_and_restore_drill_passes(tmp_path: Path):
    src = tmp_path / "src_proj"
    src.mkdir()
    (src / "config.py").write_text("VALUE = 42\n", encoding="utf-8")
    (src / ".env").write_text("ALPACA_SECRET_KEY=SUPER_SECRET_123\n", encoding="utf-8")
    (src / ".env.example").write_text("ALPACA_PAPER=true\n", encoding="utf-8")
    (src / "logs").mkdir()
    (src / "logs" / "bot_state.json").write_text('{"version": 1}\n', encoding="utf-8")

    backup = tmp_path / "backup"
    secrets = tmp_path / "secrets"
    restore = tmp_path / "restore_empty"

    manifest = create_baseline_manifest_and_backup(
        src, backup, secrets_backup_dir=secrets, include_venv_freeze=False
    )
    assert manifest["source_file_count"] == 2  # config.py + .env.example (no .env!)
    assert manifest["runtime_file_count"] == 1
    assert manifest["secrets"]["env_present"] is True
    assert manifest["secrets"]["backed_up_separately"] is True
    assert (secrets / "src_proj.env.bak").exists()
    assert "SUPER_SECRET_123" not in (backup / "manifest.json").read_text(encoding="utf-8")

    report = run_restore_drill(backup, restore, modules_to_import=("config",))
    assert report["status"] == "PASS"
    assert report["verified_source_files"] == 2
    assert report["verified_runtime_files"] == 1
    assert report["leaked_secrets"] == []
    assert report["import_results"] == {"config": "OK"}
    assert not (restore / ".env").exists()
