"""Unit and integration tests for charon_runtime.snapshot_lifecycle."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import gzip
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parent.parent
if (_REPO_ROOT / "charon_runtime").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from charon_runtime.mariadb_runner import SubprocessMariadbRunner
from charon_runtime.notify import IrisAlert
from charon_runtime.snapshot_lifecycle import (
    RestoreCancelledError,
    SnapshotConfig,
    SnapshotLifecycle,
    SnapshotTarget,
    SubprocessPostgresRunner,
    load_snapshot_targets,
    main as snapshot_main,
    resolve_db_password,
    resolve_postgres_password,
)


class _RecordingNotifier:
    def __init__(self) -> None:
        self.alerts: list[IrisAlert] = []

    def send(self, alert: IrisAlert) -> bool:
        self.alerts.append(alert)
        return True


class _FakePostgresRunner:
    def __init__(
        self,
        *,
        ready: bool = True,
        fail_dump: bool = False,
        fail_restore: bool = False,
        toc_entries: int = 14,
        fail_toc: bool = False,
    ) -> None:
        self.ready = ready
        self.fail_dump = fail_dump
        self.fail_restore = fail_restore
        self.toc_entries = toc_entries
        self.fail_toc = fail_toc
        self.calls: list[tuple[str, str, str]] = []

    def is_ready(self, target: SnapshotTarget, password: str) -> bool:
        self.calls.append(("is_ready", target.name, password))
        return self.ready

    def dump(self, target: SnapshotTarget, password: str, output_path: Path) -> None:
        self.calls.append(("dump", target.name, password))
        output_path.write_bytes(b"PGDMP-PARTIAL")
        if self.fail_dump:
            raise RuntimeError("pg_dump simulated failure")
        output_path.write_bytes(b"PGDMP-VALID-SNAPSHOT")

    def restore(self, target: SnapshotTarget, password: str, snapshot_path: Path) -> None:
        self.calls.append(("restore", target.name, f"{password}:{snapshot_path.name}"))
        if self.fail_restore:
            raise RuntimeError("pg_restore simulated failure")

    def list_toc_entries(self, snapshot_path: Path) -> int:
        self.calls.append(("list_toc_entries", snapshot_path.name, ""))
        if self.fail_toc:
            raise RuntimeError("invalid dump TOC")
        return self.toc_entries


class _FakeMariadbRunner:
    def __init__(
        self,
        *,
        ready: bool = True,
        fail_dump: bool = False,
        fail_restore: bool = False,
        table_count: int = 12,
        fail_verify: bool = False,
    ) -> None:
        self.ready = ready
        self.fail_dump = fail_dump
        self.fail_restore = fail_restore
        self.table_count = table_count
        self.fail_verify = fail_verify
        self.calls: list[tuple[str, str, str]] = []

    def is_ready(self, target: SnapshotTarget, password: str) -> bool:
        self.calls.append(("is_ready", target.name, password))
        return self.ready

    def dump(self, target: SnapshotTarget, password: str, output_path: Path) -> None:
        self.calls.append(("dump", target.name, password))
        output_path.write_bytes(b"PARTIAL-MARIADB")
        if self.fail_dump:
            raise RuntimeError("mariadb-dump simulated failure")
        with gzip.open(output_path, "wt", encoding="utf-8") as gz:
            gz.write("CREATE TABLE games (id INT);\n-- Dump completed\n")

    def restore(self, target: SnapshotTarget, password: str, snapshot_path: Path) -> None:
        self.calls.append(("restore", target.name, f"{password}:{snapshot_path.name}"))
        if self.fail_restore:
            raise RuntimeError("mariadb restore simulated failure")

    def verify_dump(self, snapshot_path: Path) -> int:
        self.calls.append(("verify_dump", snapshot_path.name, ""))
        if self.fail_verify:
            raise RuntimeError("invalid mariadb dump")
        return self.table_count


def _write_targets(path: Path, entries: list[dict[str, object]]) -> Path:
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def _create_sqlite_db(db_path: Path, rows: list[tuple[int, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, label TEXT NOT NULL)")
        conn.execute("DELETE FROM items")
        conn.executemany("INSERT INTO items (id, label) VALUES (?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


def _read_sqlite_rows(db_path: Path) -> list[tuple[int, str]]:
    conn = sqlite3.connect(str(db_path))
    try:
        return list(conn.execute("SELECT id, label FROM items ORDER BY id"))
    finally:
        conn.close()


class SnapshotTargetAndPasswordTests(unittest.TestCase):
    """Verify target loading, node filtering, and fail-loud password resolution."""

    def test_node_filtering_handles_gaia_muspelheim_wildcard_and_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            targets_file = _write_targets(
                Path(tmp) / "targets.json",
                [
                    {"name": "gaia_db", "type": "postgres", "node": "gaia"},
                    {"name": "musp_db", "type": "sqlite", "node": "muspelheim", "source": "/tmp/a.db"},
                    {"name": "shared_all", "type": "archive", "node": "*", "source_dir": "/tmp", "paths": ["x"]},
                    {"name": "default_null", "type": "sqlite", "source": "/tmp/b.db"},
                ],
            )
            gaia_names = [t.name for t in load_snapshot_targets(targets_file, node="gaia")]
            musp_names = [t.name for t in load_snapshot_targets(targets_file, node="muspelheim")]
            all_names = [t.name for t in load_snapshot_targets(targets_file, node=None)]

            self.assertEqual(gaia_names, ["gaia_db", "shared_all", "default_null"])
            self.assertEqual(musp_names, ["musp_db", "shared_all", "default_null"])
            self.assertEqual(all_names, ["gaia_db", "musp_db", "shared_all", "default_null"])

    def test_production_targets_json_parses_for_both_nodes(self) -> None:
        candidates = (
            _REPO_ROOT / "dumper" / "targets.json",
            Path("/etc/charon-dumper/targets.json"),
        )
        prod_targets = next((path for path in candidates if path.is_file()), candidates[0])
        gaia_targets = load_snapshot_targets(prod_targets, node="gaia")
        musp_targets = load_snapshot_targets(prod_targets, node="muspelheim")
        all_targets = load_snapshot_targets(prod_targets, node=None)
        self.assertGreater(len(gaia_targets), 0)
        self.assertGreater(len(musp_targets), 0)

        gaia_names = {t.name for t in gaia_targets}
        musp_by_name = {t.name: t for t in musp_targets}
        all_names = {t.name for t in all_targets}
        self.assertIn("plutus", gaia_names)
        self.assertIn("romm", musp_by_name)
        self.assertEqual(musp_by_name["romm"].kind, "mariadb")
        self.assertEqual(musp_by_name["romm"].host, "romm-db")
        self.assertEqual(musp_by_name["romm"].port, 3306)
        self.assertEqual(musp_by_name["romm"].user, "romm")
        self.assertEqual(musp_by_name["romm"].database, "romm")
        self.assertEqual(
            musp_by_name["romm"].password_file,
            Path("/run/secrets/charon_romm_db_password"),
        )
        self.assertNotIn("immich", all_names)
        self.assertNotIn("odin/mnemosyne", all_names)

    def test_mariadb_target_parsing_defaults_and_explicit_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            targets_file = _write_targets(
                Path(tmp) / "targets.json",
                [
                    {"name": "default_maria", "type": "mariadb", "node": "muspelheim"},
                    {
                        "name": "romm",
                        "type": "mariadb",
                        "node": "muspelheim",
                        "host": "romm-db",
                        "port": 3307,
                        "user": "romm",
                        "database": "romm",
                        "password_file": "/run/secrets/charon_romm_db_password",
                    },
                ],
            )
            loaded = load_snapshot_targets(targets_file, node="muspelheim")
            self.assertEqual(loaded[0].port, 3306)
            self.assertEqual(loaded[0].user, "root")
            self.assertEqual(loaded[0].database, "")
            self.assertEqual(loaded[1].host, "romm-db")
            self.assertEqual(loaded[1].port, 3307)
            self.assertEqual(loaded[1].user, "romm")
            self.assertEqual(loaded[1].database, "romm")

    def test_resolve_db_password_for_mariadb_file_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pw_file = Path(tmp) / "charon_romm_db_password"
            pw_file.write_text("  romm-secret \n", encoding="utf-8")
            target = SnapshotTarget(name="romm", kind="mariadb", password_file=pw_file)
            self.assertEqual(resolve_db_password(target, {}), "romm-secret")

            missing = SnapshotTarget(
                name="romm",
                kind="mariadb",
                password_file=Path(tmp) / "missing",
            )
            with self.assertRaises(ValueError) as ctx:
                resolve_db_password(missing, {})
            self.assertIn("MariaDB", str(ctx.exception))

    def test_resolve_postgres_password_uses_file_then_env_and_rejects_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pw_file = Path(tmp) / "secret"
            pw_file.write_text("  file-secret-123 \n", encoding="utf-8")

            from_file = SnapshotTarget(
                name="authentik",
                kind="postgres",
                password_file=pw_file,
                password_env="AUTH_PW",
            )
            self.assertEqual(
                resolve_postgres_password(from_file, {"AUTH_PW": "env-secret"}),
                "file-secret-123",
            )

            missing_file = SnapshotTarget(
                name="eir",
                kind="postgres",
                password_file=Path(tmp) / "does-not-exist",
                password_env="EIR_PW",
            )
            self.assertEqual(
                resolve_postgres_password(missing_file, {"EIR_PW": "$(echo unsafe)"}),
                "$(echo unsafe)",
            )

            empty_target = SnapshotTarget(name="broken", kind="postgres", password_env="MISSING")
            with self.assertRaises(ValueError):
                resolve_postgres_password(empty_target, {})


class SnapshotLifecycleSqliteAndArchiveTests(unittest.TestCase):
    """End-to-end tests for SQLite, Archive, retention, and safety rollback."""

    def test_sqlite_backup_verify_restore_and_corrupt_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live_db = root / "data" / "lldap" / "users.db"
            _create_sqlite_db(live_db, [(1, "alex"), (2, "sam")])
            targets_file = _write_targets(
                root / "targets.json",
                [{"name": "lldap", "type": "sqlite", "node": "gaia", "source": str(live_db)}],
            )
            backup_dir = root / "backups"
            heartbeat = root / "hb" / "charon_dumper_heartbeat"
            notifier = _RecordingNotifier()
            config = SnapshotConfig(
                targets_path=targets_file,
                backup_dir=backup_dir,
                node="gaia",
                keep_days=30,
                heartbeat_path=heartbeat,
            )
            lifecycle = SnapshotLifecycle(config, notifier, clock=lambda: 1700000000.0)

            report = lifecycle.backup_all()
            self.assertEqual(report.total, 1)
            self.assertEqual(report.failed, 0)
            self.assertTrue(heartbeat.is_file())
            self.assertEqual(len(notifier.alerts), 1)
            self.assertEqual(notifier.alerts[0].severity, "info")
            self.assertEqual(notifier.alerts[0].node, "gaia")

            verify_results = lifecycle.verify()
            self.assertEqual(len(verify_results), 1)
            self.assertTrue(verify_results[0].ok)
            self.assertEqual(verify_results[0].detail_count, 1)

            # Mutate live DB, then restore from valid snapshot and confirm Safety Snapshot deleted
            _create_sqlite_db(live_db, [(99, "mutated")])
            restored_path = lifecycle.restore("lldap", confirm=True)
            self.assertTrue(restored_path.is_file())
            self.assertEqual(_read_sqlite_rows(live_db), [(1, "alex"), (2, "sam")])
            self.assertFalse(Path(f"{live_db}.pre_restore_bak").exists())

            # Mutate live DB again and attempt restore from corrupt snapshot -> rollback preserves live DB
            _create_sqlite_db(live_db, [(42, "preserved-live")])
            corrupt_snapshot = backup_dir / "lldap" / "lldap_db_20990101_000000.sqlite"
            corrupt_snapshot.write_bytes(b"corrupted-not-a-sqlite-database")
            with self.assertRaises(RuntimeError):
                lifecycle.restore("lldap", requested_file=corrupt_snapshot.name, confirm=True)
            self.assertEqual(_read_sqlite_rows(live_db), [(42, "preserved-live")])
            self.assertFalse(Path(f"{live_db}.pre_restore_bak").exists())

    def test_sqlite_integrity_check_failure_rolls_back_safety_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live_db = root / "data" / "app.db"
            _create_sqlite_db(live_db, [(1, "healthy")])
            targets_file = _write_targets(
                root / "targets.json",
                [{"name": "app", "type": "sqlite", "node": "gaia", "source": str(live_db)}],
            )
            config = SnapshotConfig(targets_path=targets_file, backup_dir=root / "backups", node="gaia")
            lifecycle = SnapshotLifecycle(config, _RecordingNotifier(), clock=lambda: 1700000000.0)
            lifecycle.backup_all()

            _create_sqlite_db(live_db, [(7, "current-live")])
            with patch(
                "charon_runtime.snapshot_lifecycle._check_sqlite_integrity",
                side_effect=RuntimeError("Integrity check failed (malformed)"),
            ):
                with self.assertRaises(RuntimeError):
                    lifecycle.restore("app", confirm=True)

            self.assertEqual(_read_sqlite_rows(live_db), [(7, "current-live")])
            self.assertFalse(Path(f"{live_db}.pre_restore_bak").exists())

    def test_archive_backup_verify_restore_and_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "src" / "authentik"
            (src_dir / "media").mkdir(parents=True)
            (src_dir / "media" / "logo.txt").write_text("logo-v1\n", encoding="utf-8")

            targets_file = _write_targets(
                root / "targets.json",
                [
                    {
                        "name": "authentik/data",
                        "type": "archive",
                        "node": "gaia",
                        "source_dir": str(src_dir),
                        "paths": ["media", "custom-templates"],
                    }
                ],
            )
            backup_dir = root / "backups"
            config = SnapshotConfig(targets_path=targets_file, backup_dir=backup_dir, node="gaia")
            lifecycle = SnapshotLifecycle(config, _RecordingNotifier(), clock=lambda: 1700000000.0)

            report = lifecycle.backup_all()
            self.assertEqual(report.failed, 0)
            snap = report.results[0].snapshot_path
            assert snap is not None
            self.assertTrue(snap.name.startswith("data_config_"))
            self.assertTrue(snap.name.endswith(".tar.gz"))

            verify_res = lifecycle.verify("authentik/data")
            self.assertTrue(verify_res[0].ok)
            self.assertGreaterEqual(verify_res[0].detail_count, 2)

            (src_dir / "media" / "logo.txt").write_text("overwritten\n", encoding="utf-8")
            lifecycle.restore("authentik/data", confirm=True)
            self.assertEqual((src_dir / "media" / "logo.txt").read_text(encoding="utf-8"), "logo-v1\n")

            # Craft traversal tar.gz and verify restore rejects it without writing outside source_dir
            escaped_target = root / "escaped.txt"
            evil_tar = backup_dir / "authentik" / "data" / "data_config_20990101_000000.tar.gz"
            with tarfile.open(evil_tar, "w:gz") as tf:
                payload = b"pwned"
                info = tarfile.TarInfo(name="../../escaped.txt")
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            with self.assertRaises(ValueError):
                lifecycle.restore("authentik/data", requested_file=evil_tar.name, confirm=True)
            self.assertFalse(escaped_target.exists())

            # Craft symlink escape tar.gz and verify restore rejects it
            evil_sym = backup_dir / "authentik" / "data" / "data_config_20990101_000001.tar.gz"
            with tarfile.open(evil_sym, "w:gz") as tf:
                sym = tarfile.TarInfo(name="media/link")
                sym.type = tarfile.SYMTYPE
                sym.linkname = "../../../../etc/passwd"
                tf.addfile(sym)
            with self.assertRaises(ValueError):
                lifecycle.restore("authentik/data", requested_file=evil_sym.name, confirm=True)

    def test_archive_missing_source_dir_and_missing_paths_fail_loud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_dir = root / "empty_src"
            empty_dir.mkdir()
            targets_file = _write_targets(
                root / "targets.json",
                [
                    {
                        "name": "missing_dir",
                        "type": "archive",
                        "node": "gaia",
                        "source_dir": str(root / "nope"),
                        "paths": ["a"],
                    },
                    {
                        "name": "missing_paths",
                        "type": "archive",
                        "node": "gaia",
                        "source_dir": str(empty_dir),
                        "paths": ["does_not_exist"],
                    },
                ],
            )
            notifier = _RecordingNotifier()
            config = SnapshotConfig(targets_path=targets_file, backup_dir=root / "backups", node="gaia")
            report = SnapshotLifecycle(config, notifier).backup_all()

            self.assertEqual(report.total, 2)
            self.assertEqual(report.failed, 2)
            self.assertEqual(len(notifier.alerts), 1)
            self.assertEqual(notifier.alerts[0].severity, "warning")

    def test_retention_pruning_respects_clock_and_maxdepth_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backup_dir = root / "backups"
            auth_dir = backup_dir / "authentik"
            nested_dir = auth_dir / "data"
            nested_dir.mkdir(parents=True)

            now = 1_700_000_000.0
            old_dump = auth_dir / "authentik_db_20230101_000000.dump"
            fresh_dump = auth_dir / "authentik_db_20231110_000000.dump"
            nested_old_archive = nested_dir / "data_config_20230101_000000.tar.gz"
            old_dump.write_bytes(b"old")
            fresh_dump.write_bytes(b"fresh")
            nested_old_archive.write_bytes(b"nested-must-survive")

            os.utime(old_dump, (now - 40 * 86400, now - 40 * 86400))
            os.utime(fresh_dump, (now - 5 * 86400, now - 5 * 86400))
            os.utime(nested_old_archive, (now - 40 * 86400, now - 40 * 86400))

            targets_file = _write_targets(
                root / "targets.json",
                [
                    {
                        "name": "authentik",
                        "type": "postgres",
                        "node": "gaia",
                        "password_env": "AUTH_PW",
                    }
                ],
            )
            pg = _FakePostgresRunner()
            config = SnapshotConfig(targets_path=targets_file, backup_dir=backup_dir, node="gaia", keep_days=30)
            lifecycle = SnapshotLifecycle(
                config,
                _RecordingNotifier(),
                postgres=pg,
                env={"AUTH_PW": "pw"},
                clock=lambda: now,
            )

            listed = lifecycle.list_snapshots("authentik")["authentik"]
            self.assertEqual([item.name for item in listed], [fresh_dump.name, old_dump.name])

            report = lifecycle.backup_all()
            self.assertEqual(report.failed, 0)
            self.assertEqual(report.results[0].pruned_count, 1)
            self.assertFalse(old_dump.exists())
            self.assertTrue(fresh_dump.exists())
            self.assertTrue(nested_old_archive.exists())


class SnapshotLifecyclePostgresAndCliTests(unittest.TestCase):
    """Tests for Postgres runner, CLI subcommands, confirmation, and zero-target alert skip."""

    def test_postgres_unreachable_and_dump_failure_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            targets_file = _write_targets(
                root / "targets.json",
                [{"name": "eir", "type": "postgres", "node": "gaia", "password_env": "EIR_PW"}],
            )
            backup_dir = root / "backups"
            notifier = _RecordingNotifier()
            config = SnapshotConfig(targets_path=targets_file, backup_dir=backup_dir, node="gaia")

            unready_pg = _FakePostgresRunner(ready=False)
            report_unready = SnapshotLifecycle(
                config, notifier, postgres=unready_pg, env={"EIR_PW": "secret"}
            ).backup_all()
            self.assertEqual(report_unready.failed, 1)
            self.assertIn("Unreachable", report_unready.results[0].message)
            self.assertEqual(notifier.alerts[-1].severity, "warning")

            failing_pg = _FakePostgresRunner(ready=True, fail_dump=True)
            report_fail_dump = SnapshotLifecycle(
                config, notifier, postgres=failing_pg, env={"EIR_PW": "secret"}
            ).backup_all()
            self.assertEqual(report_fail_dump.failed, 1)
            self.assertEqual(list((backup_dir / "eir").glob("*.dump")), [])

    def test_postgres_verify_and_restore_fail_loud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            targets_file = _write_targets(
                root / "targets.json",
                [{"name": "kratos", "type": "postgres", "node": "gaia", "password_env": "KRATOS_PW"}],
            )
            backup_dir = root / "backups"
            config = SnapshotConfig(targets_path=targets_file, backup_dir=backup_dir, node="gaia")
            pg = _FakePostgresRunner(toc_entries=22)
            lifecycle = SnapshotLifecycle(config, _RecordingNotifier(), postgres=pg, env={"KRATOS_PW": "pw"})

            lifecycle.backup_all()
            verify_res = lifecycle.verify("kratos")
            self.assertTrue(verify_res[0].ok)
            self.assertEqual(verify_res[0].detail_count, 22)

            restored = lifecycle.restore("kratos", confirm=True)
            self.assertTrue(restored.name.startswith("kratos_db_"))

            pg.fail_restore = True
            with self.assertRaises(RuntimeError):
                lifecycle.restore("kratos", confirm=True)

            pg.ready = False
            with self.assertRaises(RuntimeError):
                lifecycle.restore("kratos", confirm=True)

    def test_cancelled_confirmation_and_zero_targets_skips_iris(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live_db = root / "db.sqlite"
            _create_sqlite_db(live_db, [(1, "keep")])
            targets_file = _write_targets(
                root / "targets.json",
                [{"name": "lldap", "type": "sqlite", "node": "gaia", "source": str(live_db)}],
            )
            notifier = _RecordingNotifier()
            gaia_cfg = SnapshotConfig(targets_path=targets_file, backup_dir=root / "backups", node="gaia")
            lifecycle = SnapshotLifecycle(gaia_cfg, notifier, confirm_fn=lambda _: False)
            lifecycle.backup_all()

            _create_sqlite_db(live_db, [(2, "untouched")])
            with self.assertRaises(RestoreCancelledError):
                lifecycle.restore("lldap", confirm=False)
            self.assertEqual(_read_sqlite_rows(live_db), [(2, "untouched")])

            other_notifier = _RecordingNotifier()
            musp_cfg = SnapshotConfig(targets_path=targets_file, backup_dir=root / "backups", node="muspelheim")
            empty_report = SnapshotLifecycle(musp_cfg, other_notifier).backup_all()
            self.assertEqual(empty_report.total, 0)
            self.assertEqual(other_notifier.alerts, [])

    def test_subprocess_postgres_runner_passes_pgpassword_and_flags(self) -> None:
        target = SnapshotTarget(
            name="eir",
            kind="postgres",
            host="eir-db",
            port=5432,
            user="eir",
            database="eir",
        )
        runner = SubprocessPostgresRunner(base_env={"PATH": "/usr/bin"})
        recorded: list[tuple[list[str], dict[str, str]]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            recorded.append((list(cmd), dict(kwargs["env"])))  # type: ignore[arg-type]
            stdout = "123; 1 TABLE\n; comment\n456; 2 INDEX\n" if "--list" in cmd else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        with patch("charon_runtime.snapshot_lifecycle.subprocess.run", side_effect=fake_run):
            self.assertTrue(runner.is_ready(target, "s3cr3t"))
            runner.dump(target, "s3cr3t", Path("/tmp/eir.dump"))
            runner.restore(target, "s3cr3t", Path("/tmp/eir.dump"))
            toc_count = runner.list_toc_entries(Path("/tmp/eir.dump"))

        self.assertEqual(toc_count, 2)
        self.assertEqual(recorded[0][0][0], "pg_isready")
        self.assertEqual(recorded[0][1]["PGPASSWORD"], "s3cr3t")
        self.assertIn("-F", recorded[1][0])
        self.assertIn("c", recorded[1][0])
        self.assertIn("--clean", recorded[2][0])
        self.assertIn("--if-exists", recorded[2][0])
        self.assertEqual(recorded[3][0][:2], ["pg_restore", "--list"])

    def test_cli_subcommands_backup_list_verify_and_restore_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live_db = root / "users.db"
            _create_sqlite_db(live_db, [(1, "initial")])
            targets_file = _write_targets(
                root / "targets.json",
                [{"name": "lldap", "type": "sqlite", "node": "gaia", "source": str(live_db)}],
            )
            backup_dir = root / "backups"
            heartbeat = root / "hb"
            env = {
                "NODE_HOSTNAME": "gaia",
                "TARGETS_CONFIG": str(targets_file),
                "BACKUP_DIR": str(backup_dir),
                "HEARTBEAT_PATH": str(heartbeat),
                "BACKUP_KEEP_DAYS": "30",
            }
            with patch.dict(os.environ, env, clear=True):
                with patch("charon_runtime.snapshot_lifecycle.HttpIrisNotifier.send", return_value=True):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(snapshot_main(["backup"]), 0)
                    self.assertIn("1 succeeded, 0 failed", out.getvalue())

                list_out = io.StringIO()
                with redirect_stdout(list_out):
                    self.assertEqual(snapshot_main(["list"]), 0)
                self.assertIn("lldap", list_out.getvalue())

                verify_out = io.StringIO()
                with redirect_stdout(verify_out):
                    self.assertEqual(snapshot_main(["verify", "--all"]), 0)
                self.assertIn("[PASS]", verify_out.getvalue())

                _create_sqlite_db(live_db, [(2, "overwritten")])
                restore_out = io.StringIO()
                with redirect_stdout(restore_out):
                    self.assertEqual(snapshot_main(["restore", "lldap", "--confirm"]), 0)
                self.assertIn("SUCCESS:", restore_out.getvalue())
                self.assertEqual(_read_sqlite_rows(live_db), [(1, "initial")])

            with patch.dict(os.environ, {"TARGETS_CONFIG": str(root / "missing.json")}, clear=True):
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(snapshot_main(["list"]), 1)
                self.assertIn("not found", err.getvalue())


class _FakePopenProc:
    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout_bytes: bytes = b"",
        stderr_bytes: bytes = b"",
        broken_pipe_on_write: bool = False,
    ) -> None:
        self.returncode = returncode
        self.stdout = io.BytesIO(stdout_bytes)
        self.stderr = io.BytesIO(stderr_bytes)
        self.written = bytearray()
        self.killed = False
        self._broken_pipe = broken_pipe_on_write
        self.stdin = self._make_stdin()

    def _make_stdin(self) -> io.BufferedIOBase:
        proc = self

        class _Stdin(io.BufferedIOBase):
            def write(self, b: bytes | bytearray | memoryview) -> int:
                if proc._broken_pipe:
                    raise BrokenPipeError("broken pipe")
                proc.written.extend(b)
                return len(b)

        return _Stdin()

    def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self.killed = True


class SnapshotLifecycleMariadbTests(unittest.TestCase):
    """Lifecycle and subprocess runner tests for MariaDB targets."""

    def _build_romm_lifecycle(
        self,
        root: Path,
        mariadb: _FakeMariadbRunner,
        *,
        now: float = 1700000000.0,
        keep_days: int = 30,
        confirm_fn: object = None,
    ) -> tuple[SnapshotLifecycle, _RecordingNotifier, Path]:
        pw_file = root / "charon_romm_db_password"
        pw_file.write_text("romm-secret\n", encoding="utf-8")
        targets_file = _write_targets(
            root / "targets.json",
            [
                {
                    "name": "romm",
                    "type": "mariadb",
                    "node": "muspelheim",
                    "host": "romm-db",
                    "port": 3306,
                    "user": "romm",
                    "password_file": str(pw_file),
                    "database": "romm",
                }
            ],
        )
        backup_dir = root / "backups"
        notifier = _RecordingNotifier()
        cfg = SnapshotConfig(
            targets_path=targets_file,
            backup_dir=backup_dir,
            node="muspelheim",
            keep_days=keep_days,
            heartbeat_path=root / "hb",
        )
        lifecycle = SnapshotLifecycle(
            cfg,
            notifier,
            mariadb=mariadb,
            clock=lambda: now,
            confirm_fn=confirm_fn,  # type: ignore[arg-type]
        )
        return lifecycle, notifier, backup_dir

    def test_mariadb_backup_list_verify_restore_and_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = _FakeMariadbRunner(table_count=18)
            lifecycle, notifier, _ = self._build_romm_lifecycle(root, runner)

            report = lifecycle.backup_all()
            self.assertEqual(report.total, 1)
            self.assertEqual(report.failed, 0)
            snap = report.results[0].snapshot_path
            assert snap is not None
            self.assertTrue(snap.name.startswith("romm_db_"))
            self.assertTrue(snap.name.endswith(".sql.gz"))
            self.assertEqual(notifier.alerts[0].severity, "info")
            self.assertIn("romm:", notifier.alerts[0].details)
            self.assertEqual(notifier.alerts[0].node, "muspelheim")

            listed = lifecycle.list_snapshots("romm")["romm"]
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0].name, snap.name)

            verified = lifecycle.verify("romm")
            self.assertTrue(verified[0].ok)
            self.assertEqual(verified[0].detail_count, 18)
            self.assertIn("18 tables, dump OK", verified[0].message)

            runner.fail_verify = True
            failed_verify = lifecycle.verify("romm")
            self.assertFalse(failed_verify[0].ok)
            self.assertIn("Verification failed", failed_verify[0].message)

            restored = lifecycle.restore("romm", confirm=True)
            self.assertEqual(restored, snap)
            self.assertIn(("restore", "romm", f"romm-secret:{snap.name}"), runner.calls)

    def test_mariadb_unreachable_dump_failure_and_restore_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unready = _FakeMariadbRunner(ready=False)
            lifecycle_unready, notifier, backup_dir = self._build_romm_lifecycle(root, unready)
            rep = lifecycle_unready.backup_all()
            self.assertEqual(rep.failed, 1)
            self.assertIn("Unreachable", rep.results[0].message)
            self.assertEqual(notifier.alerts[-1].severity, "warning")

            failing = _FakeMariadbRunner(ready=True, fail_dump=True)
            lifecycle_fail, _, _ = self._build_romm_lifecycle(root, failing)
            rep_fail = lifecycle_fail.backup_all()
            self.assertEqual(rep_fail.failed, 1)
            self.assertEqual(list((backup_dir / "romm").glob("*.sql.gz")), [])

            good = _FakeMariadbRunner(ready=True)
            lifecycle_ok, _, _ = self._build_romm_lifecycle(root, good, confirm_fn=lambda _: False)
            lifecycle_ok.backup_all()
            with self.assertRaises(RestoreCancelledError):
                lifecycle_ok.restore("romm", confirm=False)

            good.fail_restore = True
            with self.assertRaises(RuntimeError):
                lifecycle_ok.restore("romm", confirm=True)

    def test_mariadb_retention_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = 1_700_000_000.0
            runner = _FakeMariadbRunner()
            lifecycle, _, backup_dir = self._build_romm_lifecycle(root, runner, now=now, keep_days=30)
            romm_dir = backup_dir / "romm"
            romm_dir.mkdir(parents=True)
            old_dump = romm_dir / "romm_db_20230101_000000.sql.gz"
            fresh_dump = romm_dir / "romm_db_20231110_000000.sql.gz"
            old_dump.write_bytes(b"old")
            fresh_dump.write_bytes(b"fresh")
            os.utime(old_dump, (now - 40 * 86400, now - 40 * 86400))
            os.utime(fresh_dump, (now - 5 * 86400, now - 5 * 86400))

            report = lifecycle.backup_all()
            self.assertEqual(report.failed, 0)
            self.assertEqual(report.results[0].pruned_count, 1)
            self.assertFalse(old_dump.exists())
            self.assertTrue(fresh_dump.exists())

    def test_subprocess_mariadb_runner_ready_and_dump(self) -> None:
        target = SnapshotTarget(
            name="romm", kind="mariadb", host="romm-db", port=3306, user="romm", database="romm"
        )
        runner = SubprocessMariadbRunner(base_env={"PATH": "/usr/bin"})
        seen_run: list[tuple[list[str], dict[str, str]]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen_run.append((list(cmd), dict(kwargs["env"])))  # type: ignore[arg-type]
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("charon_runtime.mariadb_runner.subprocess.run", side_effect=fake_run):
            self.assertTrue(runner.is_ready(target, "s3cr3t"))
        self.assertEqual(seen_run[0][0][0], "mariadb-admin")
        self.assertIn("--skip-ssl", seen_run[0][0])
        self.assertEqual(seen_run[0][1]["MYSQL_PWD"], "s3cr3t")
        self.assertNotIn("s3cr3t", seen_run[0][0])

        with tempfile.TemporaryDirectory() as tmp:
            out_gz = Path(tmp) / "romm.sql.gz"
            seen_popen: list[tuple[list[str], dict[str, str]]] = []

            def fake_popen(cmd: list[str], **kwargs: object) -> _FakePopenProc:
                seen_popen.append((list(cmd), dict(kwargs["env"])))  # type: ignore[arg-type]
                return _FakePopenProc(
                    returncode=0,
                    stdout_bytes=b"CREATE TABLE games (id INT);\n-- Dump completed\n",
                )

            with patch("charon_runtime.mariadb_runner.subprocess.Popen", side_effect=fake_popen):
                runner.dump(target, "s3cr3t", out_gz)
            dump_cmd, dump_env = seen_popen[0]
            self.assertEqual(dump_cmd[0], "mariadb-dump")
            self.assertIn("--skip-ssl", dump_cmd)
            self.assertIn("--no-tablespaces", dump_cmd)
            self.assertIn("--single-transaction", dump_cmd)
            self.assertEqual(dump_env["MYSQL_PWD"], "s3cr3t")
            self.assertNotIn("s3cr3t", dump_cmd)
            self.assertEqual(runner.verify_dump(out_gz), 1)

    def test_subprocess_mariadb_runner_dump_failures(self) -> None:
        target = SnapshotTarget(
            name="romm", kind="mariadb", host="romm-db", port=3306, user="romm", database="romm"
        )
        runner = SubprocessMariadbRunner(base_env={"PATH": "/usr/bin"})
        with tempfile.TemporaryDirectory() as tmp:
            out_gz = Path(tmp) / "romm.sql.gz"
            fail_proc = _FakePopenProc(returncode=2, stderr_bytes=b"access denied")
            with patch("charon_runtime.mariadb_runner.subprocess.Popen", return_value=fail_proc):
                with self.assertRaises(RuntimeError) as ctx:
                    runner.dump(target, "s3cr3t", out_gz)
            self.assertIn("access denied", str(ctx.exception))

            empty_proc = _FakePopenProc(returncode=0, stdout_bytes=b"")
            with patch("charon_runtime.mariadb_runner.subprocess.Popen", return_value=empty_proc):
                with self.assertRaises(RuntimeError) as ctx:
                    runner.dump(target, "s3cr3t", out_gz)
            self.assertIn("empty output", str(ctx.exception))

    def test_subprocess_mariadb_runner_restore_and_verify_dump(self) -> None:
        target = SnapshotTarget(
            name="romm", kind="mariadb", host="romm-db", port=3306, user="romm", database="romm"
        )
        runner = SubprocessMariadbRunner(base_env={"PATH": "/usr/bin"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid_gz = root / "valid.sql.gz"
            with gzip.open(valid_gz, "wt", encoding="utf-8") as gz:
                gz.write("CREATE TABLE a (id INT);\nCREATE TABLE b (id INT);\n-- Dump completed\n")
            self.assertEqual(runner.verify_dump(valid_gz), 2)

            no_footer = root / "no_footer.sql.gz"
            with gzip.open(no_footer, "wt", encoding="utf-8") as gz:
                gz.write("CREATE TABLE a (id INT);\n")
            with self.assertRaises(RuntimeError):
                runner.verify_dump(no_footer)

            corrupt = root / "corrupt.sql.gz"
            corrupt.write_bytes(b"not-a-gzip-stream")
            with self.assertRaises(RuntimeError):
                runner.verify_dump(corrupt)

            ok_restore = _FakePopenProc(returncode=0)
            with patch("charon_runtime.mariadb_runner.subprocess.Popen", return_value=ok_restore):
                runner.restore(target, "s3cr3t", valid_gz)
            self.assertIn("CREATE TABLE a", ok_restore.written.decode("utf-8"))

            broken_restore = _FakePopenProc(
                returncode=1, stderr_bytes=b"syntax error", broken_pipe_on_write=True
            )
            with patch("charon_runtime.mariadb_runner.subprocess.Popen", return_value=broken_restore):
                with self.assertRaises(RuntimeError) as ctx:
                    runner.restore(target, "s3cr3t", valid_gz)
            self.assertIn("syntax error", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
