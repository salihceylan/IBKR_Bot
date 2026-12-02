"""Phase 1 baseline manifest, consistent snapshot backup, and empty-directory restore drill.

Freezes a running Alpaca deployment (both git-tracked and untracked working files,
venv packages, consistent logs/data snapshot) WITHOUT ever placing secrets (.env)
inside the source manifest or bundle, then proves recoverability by restoring into
an empty directory and verifying SHA-256 hashes, Python imports, and zero-order init.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional


EXCLUDED_DIRS = frozenset({
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".claude",
    ".tokenade",
    "node_modules",
    "logs",
    "data",
    "ibkr_bot",  # exclude any legacy scratch subfolder inside alpaca-py
})

SECRET_FILENAMES = frozenset({".env"})
SECRET_SUFFIXES = frozenset({".key", ".pem", ".p12", ".pfx"})

CORE_ALPACA_MODULES = (
    "config",
    "strategy",
    "risk",
    "cash_parking",
    "company_info",
    "peer_compare",
    "news_rules",
    "news_log",
    "news_ai",
    "profit_report",
    "trade_journal",
    "notifier",
    "telegram_commands",
    "alpaca_client",
    "bot_components",
    "bot",
    "dashboard",
)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def is_secret_file(rel_path: Path) -> bool:
    name = rel_path.name
    low = name.lower()
    if low == ".env.example":
        return False
    if low in SECRET_FILENAMES or low.startswith(".env."):
        return True
    if rel_path.suffix.lower() in SECRET_SUFFIXES:
        return True
    if "secret" in low and rel_path.suffix.lower() in (".json", ".txt", ".yaml", ".yml"):
        return True
    return False


def _run_cmd(args: list[str], cwd: Path, timeout: int = 30) -> tuple[int, str, str]:
    proc = subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _detect_venv_python(source_dir: Path) -> Optional[Path]:
    candidates = [
        source_dir / ".venv" / "Scripts" / "python.exe",
        source_dir / ".venv" / "bin" / "python",
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    return None


def _git_metadata(source_dir: Path) -> dict:
    if not (source_dir / ".git").exists():
        return {"is_git": False, "head": None, "branch": None, "dirty": False, "tracked": set()}
    rc_head, head, _ = _run_cmd(["git", "rev-parse", "HEAD"], source_dir)
    rc_branch, branch, _ = _run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], source_dir)
    rc_status, status_out, _ = _run_cmd(["git", "status", "--porcelain"], source_dir)
    rc_ls, ls_out, _ = _run_cmd(["git", "ls-files"], source_dir)
    tracked = {line.strip().replace("\\", "/") for line in ls_out.splitlines() if line.strip()} if rc_ls == 0 else set()
    return {
        "is_git": True,
        "head": head if rc_head == 0 else None,
        "branch": branch if rc_branch == 0 else None,
        "dirty": bool(status_out) if rc_status == 0 else False,
        "tracked": tracked,
    }


def _collect_source_files(source_dir: Path) -> list[Path]:
    collected: list[Path] = []
    for root, dirs, files in os.walk(source_dir):
        root_path = Path(root)
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS and not d.startswith(".pytest"))
        for fname in sorted(files):
            full = root_path / fname
            rel = full.relative_to(source_dir)
            if is_secret_file(rel):
                continue
            if rel.suffix.lower() in (".pyc", ".pyo"):
                continue
            collected.append(rel)
    return sorted(collected, key=lambda p: p.as_posix())


def _collect_runtime_files(source_dir: Path, subdirs: Iterable[str] = ("logs", "data")) -> list[Path]:
    collected: list[Path] = []
    for sub in subdirs:
        base = source_dir / sub
        if not base.exists():
            continue
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            root_path = Path(root)
            for fname in sorted(files):
                full = root_path / fname
                rel = full.relative_to(source_dir)
                if is_secret_file(rel):
                    continue
                collected.append(rel)
    return sorted(collected, key=lambda p: p.as_posix())


def create_baseline_manifest_and_backup(
    source_dir: Path,
    output_dir: Path,
    *,
    secrets_backup_dir: Optional[Path] = None,
    include_venv_freeze: bool = True,
) -> dict:
    """Create manifest.json, consistent source + state/log snapshot, and optional restricted .env backup."""
    source_dir = Path(source_dir).resolve()
    output_dir = Path(output_dir).resolve()
    if not source_dir.exists():
        raise FileNotFoundError(f"Source directory does not exist: {source_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)
    source_bundle = output_dir / "source_bundle"
    runtime_bundle = output_dir / "runtime_snapshot"
    source_bundle.mkdir(parents=True, exist_ok=True)
    runtime_bundle.mkdir(parents=True, exist_ok=True)

    git_info = _git_metadata(source_dir)
    tracked_set: set[str] = git_info["tracked"]

    # 1. Freeze source files (tracked + necessary untracked, zero secrets)
    file_entries: list[dict] = []
    for rel in _collect_source_files(source_dir):
        src = source_dir / rel
        dst = source_bundle / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        rel_posix = rel.as_posix()
        file_entries.append(
            {
                "path": rel_posix,
                "size": src.stat().st_size,
                "sha256": sha256_file(src),
                "git_tracked": rel_posix in tracked_set,
            }
        )

    # 2. Freeze consistent runtime snapshot (logs/ and data/)
    runtime_entries: list[dict] = []
    for rel in _collect_runtime_files(source_dir):
        src = source_dir / rel
        dst = runtime_bundle / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        runtime_entries.append(
            {
                "path": rel.as_posix(),
                "size": src.stat().st_size,
                "sha256": sha256_file(src),
            }
        )

    # 3. Record secret inventory WITHOUT exposing secret values; optionally copy to restricted backup dir
    env_file = source_dir / ".env"
    secret_meta = {
        "env_present": env_file.exists(),
        "env_sha256": sha256_file(env_file) if env_file.exists() else None,
        "backed_up_separately": False,
    }
    if env_file.exists() and secrets_backup_dir is not None:
        sec_dir = Path(secrets_backup_dir).resolve()
        sec_dir.mkdir(parents=True, exist_ok=True)
        sec_dst = sec_dir / f"{source_dir.name}.env.bak"
        shutil.copy2(env_file, sec_dst)
        if os.name != "nt":  # pragma: no cover - Linux permission hardening
            os.chmod(sec_dir, stat.S_IRWXU)
            os.chmod(sec_dst, stat.S_IRUSR | stat.S_IWUSR)
        secret_meta["backed_up_separately"] = True

    # 4. Freeze venv Python version & packages
    venv_py = _detect_venv_python(source_dir)
    venv_info = {"python_path": str(venv_py) if venv_py else None, "python_version": None, "packages": []}
    if include_venv_freeze and venv_py is not None:
        rc_v, py_ver, _ = _run_cmd([str(venv_py), "--version"], source_dir)
        rc_p, pip_out, _ = _run_cmd([str(venv_py), "-m", "pip", "freeze"], source_dir, timeout=60)
        venv_info["python_version"] = py_ver if rc_v == 0 else None
        venv_info["packages"] = sorted(line.strip() for line in pip_out.splitlines() if line.strip()) if rc_p == 0 else []

    manifest = {
        "schema_version": 1,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_name": source_dir.name,
        "git": {
            "is_git": git_info["is_git"],
            "head": git_info["head"],
            "branch": git_info["branch"],
            "dirty": git_info["dirty"],
        },
        "venv": venv_info,
        "secrets": secret_meta,
        "source_file_count": len(file_entries),
        "runtime_file_count": len(runtime_entries),
        "files": file_entries,
        "runtime_files": runtime_entries,
    }

    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    return manifest


def run_restore_drill(
    backup_dir: Path,
    restore_target: Path,
    *,
    python_exe: Optional[Path] = None,
    modules_to_import: Iterable[str] = CORE_ALPACA_MODULES,
) -> dict:
    """Restore backup into an empty directory, verify SHA-256 hashes, imports, and zero-order init."""
    backup_dir = Path(backup_dir).resolve()
    restore_target = Path(restore_target).resolve()
    manifest_path = backup_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    if restore_target.exists() and any(restore_target.iterdir()):
        raise ValueError(f"Restore target directory must be empty: {restore_target}")
    restore_target.mkdir(parents=True, exist_ok=True)

    source_bundle = backup_dir / "source_bundle"
    runtime_bundle = backup_dir / "runtime_snapshot"

    # 1. Restore source files & verify hashes
    hash_mismatches: list[str] = []
    missing_files: list[str] = []
    verified_source = 0
    for entry in manifest["files"]:
        rel = Path(entry["path"])
        src = source_bundle / rel
        dst = restore_target / rel
        if not src.exists():
            missing_files.append(entry["path"])
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        actual = sha256_file(dst)
        if actual != entry["sha256"]:
            hash_mismatches.append(entry["path"])
        else:
            verified_source += 1

    # 2. Restore runtime state/logs snapshot & verify hashes
    verified_runtime = 0
    for entry in manifest.get("runtime_files", []):
        rel = Path(entry["path"])
        src = runtime_bundle / rel
        dst = restore_target / rel
        if not src.exists():
            missing_files.append(entry["path"])
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        actual = sha256_file(dst)
        if actual != entry["sha256"]:
            hash_mismatches.append(entry["path"])
        else:
            verified_runtime += 1

    # 3. Verify zero .env secret leaked into restored source tree
    leaked_secrets = [
        p.relative_to(restore_target).as_posix()
        for p in restore_target.rglob("*")
        if p.is_file() and is_secret_file(p.relative_to(restore_target))
    ]

    # 4. Run isolated import + zero-order dry-init check in the restored directory
    py_path = python_exe
    if py_path is None and manifest.get("venv", {}).get("python_path"):
        cand = Path(manifest["venv"]["python_path"])
        if cand.exists():
            py_path = cand
    if py_path is None:
        py_path = Path(sys.executable)

    existing_mods = [
        m
        for m in modules_to_import
        if (restore_target / f"{m}.py").exists() or (restore_target / m / "__init__.py").exists()
    ]

    import_results: dict[str, str] = {}
    dry_init_ok = False
    dry_init_detail = ""

    if existing_mods:
        probe_code = (
            "import importlib, json, os, sys\n"
            "sys.path.insert(0, os.getcwd())\n"
            "mods = json.loads(sys.argv[1])\n"
            "res = {}\n"
            "for m in mods:\n"
            "    try:\n"
            "        importlib.import_module(m)\n"
            "        res[m] = 'OK'\n"
            "    except Exception as exc:\n"
            "        res[m] = f'ERR: {type(exc).__name__}: {exc}'\n"
            "dry_ok = False\n"
            "dry_msg = 'bot module not present'\n"
            "if 'bot' in mods and res.get('bot') == 'OK':\n"
            "    import bot, config\n"
            "    class _NoOrderBroker:\n"
            "        def __init__(self): self.calls = []\n"
            "        def __getattr__(self, name):\n"
            "            def _blocked(*a, **k):\n"
            "                self.calls.append(name)\n"
            "                raise AssertionError(f'Unexpected broker call on startup: {name}')\n"
            "            return _blocked\n"
            "    cfg = config.Config(api_key='DRY', secret_key='DRY', paper=True)\n"
            "    broker = _NoOrderBroker()\n"
            "    instance = bot.TradingBot(broker=broker, cfg=cfg, notifier=None, commands=None)\n"
            "    dry_ok = (len(broker.calls) == 0)\n"
            "    dry_msg = f'initialized with {len(broker.calls)} broker calls (paper={instance.cfg.paper})'\n"
            "print(json.dumps({'imports': res, 'dry_init_ok': dry_ok, 'dry_init_detail': dry_msg}))\n"
        )
        env = dict(os.environ)
        env["ALPACA_PAPER"] = "true"
        env["ALPACA_API_KEY"] = "DRY_RUN_ONLY"
        env["ALPACA_SECRET_KEY"] = "DRY_RUN_ONLY"
        env["TELEGRAM_BOT_TOKEN"] = ""
        env["TELEGRAM_CHAT_ID"] = ""
        proc = subprocess.run(
            [str(py_path), "-c", probe_code, json.dumps(existing_mods)],
            cwd=str(restore_target),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            last_line = proc.stdout.strip().splitlines()[-1]
            parsed = json.loads(last_line)
            import_results = parsed.get("imports", {})
            dry_init_ok = bool(parsed.get("dry_init_ok", False))
            dry_init_detail = str(parsed.get("dry_init_detail", ""))
        else:
            dry_init_detail = f"probe exited {proc.returncode}: {proc.stderr.strip()}"

    all_imports_ok = all(v == "OK" for v in import_results.values()) and bool(import_results)
    passed = (
        not missing_files
        and not hash_mismatches
        and not leaked_secrets
        and verified_source == manifest["source_file_count"]
        and verified_runtime == manifest["runtime_file_count"]
        and (all_imports_ok if existing_mods else True)
        and (dry_init_ok if "bot" in existing_mods else True)
    )

    report = {
        "status": "PASS" if passed else "FAIL",
        "verified_at_utc": datetime.now(timezone.utc).isoformat(),
        "restore_target": str(restore_target),
        "verified_source_files": verified_source,
        "expected_source_files": manifest["source_file_count"],
        "verified_runtime_files": verified_runtime,
        "expected_runtime_files": manifest["runtime_file_count"],
        "missing_files": missing_files,
        "hash_mismatches": hash_mismatches,
        "leaked_secrets": leaked_secrets,
        "import_results": import_results,
        "dry_init_ok": dry_init_ok,
        "dry_init_detail": dry_init_detail,
    }
    report_path = backup_dir / "restore_report.json"
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return report


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Phase 1 baseline manifest and empty-directory restore drill")
    parser.add_argument("--source", required=True, help="Source Alpaca project directory")
    parser.add_argument("--output", required=True, help="Backup/manifest output directory")
    parser.add_argument("--secrets-dir", default=None, help="Optional restricted directory for separate .env backup")
    parser.add_argument("--restore-dir", default=None, help="Optional empty directory to run restore & import drill")
    parser.add_argument("--python", default=None, help="Optional Python executable for restore drill imports")
    args = parser.parse_args()

    manifest = create_baseline_manifest_and_backup(
        Path(args.source),
        Path(args.output),
        secrets_backup_dir=Path(args.secrets_dir) if args.secrets_dir else None,
    )
    print(
        f"[OK] Manifest created: source_files={manifest['source_file_count']} "
        f"runtime_files={manifest['runtime_file_count']} git_head={manifest['git']['head']} "
        f"dirty={manifest['git']['dirty']} venv_pkgs={len(manifest['venv']['packages'])}"
    )

    if args.restore_dir:
        report = run_restore_drill(
            Path(args.output),
            Path(args.restore_dir),
            python_exe=Path(args.python) if args.python else None,
        )
        print(
            f"[{report['status']}] Restore drill: source={report['verified_source_files']}/{report['expected_source_files']} "
            f"runtime={report['verified_runtime_files']}/{report['expected_runtime_files']} "
            f"leaked_secrets={len(report['leaked_secrets'])} dry_init={report['dry_init_ok']} ({report['dry_init_detail']})"
        )
        return 0 if report["status"] == "PASS" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
