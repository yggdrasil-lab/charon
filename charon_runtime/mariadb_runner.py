"""MariaDB CLI protocol and subprocess adapter for Charon database snapshots."""

from __future__ import annotations

from collections.abc import Mapping
import gzip
import os
from pathlib import Path
import subprocess
from typing import IO, TYPE_CHECKING, Protocol
import zlib

if TYPE_CHECKING:
    from charon_runtime.snapshot_lifecycle import SnapshotTarget

_CHUNK_SIZE = 65536


class MariadbRunner(Protocol):
    """Port abstracting MariaDB CLI operations for testability."""

    def is_ready(self, target: SnapshotTarget, password: str) -> bool:
        """Return True if the target MariaDB instance accepts connections."""
        ...

    def dump(self, target: SnapshotTarget, password: str, output_path: Path) -> None:
        """Dump the target MariaDB database as gzipped SQL to output_path."""
        ...

    def restore(self, target: SnapshotTarget, password: str, snapshot_path: Path) -> None:
        """Restore the target MariaDB database from gzipped SQL snapshot_path."""
        ...

    def verify_dump(self, snapshot_path: Path) -> int:
        """Validate gzip integrity and dump footer, returning CREATE TABLE count."""
        ...


def _stream_to_gzip(stream: IO[bytes], output_path: Path) -> int:
    bytes_written = 0
    with gzip.open(output_path, "wb") as gz_out:
        while True:
            chunk = stream.read(_CHUNK_SIZE)
            if not chunk:
                break
            gz_out.write(chunk)
            bytes_written += len(chunk)
    return bytes_written


def _stream_gzip_to_stdin(snapshot_path: Path, stdin: IO[bytes]) -> None:
    try:
        with gzip.open(snapshot_path, "rb") as gz_in:
            while True:
                chunk = gz_in.read(_CHUNK_SIZE)
                if not chunk:
                    break
                stdin.write(chunk)
    except BrokenPipeError:
        pass
    finally:
        try:
            stdin.close()
        except BrokenPipeError:
            pass


def _decode_stream(stream: IO[bytes] | None) -> str:
    if stream is None:
        return ""
    return stream.read().decode("utf-8", errors="replace").strip()


def _scan_gzip_dump(snapshot_path: Path) -> tuple[bool, bool, int]:
    table_count = 0
    has_content = False
    saw_completed = False
    with gzip.open(snapshot_path, "rt", encoding="utf-8", errors="replace") as gz:
        for line in gz:
            has_content = True
            if line.lstrip().upper().startswith("CREATE TABLE"):
                table_count += 1
            if "-- Dump completed" in line:
                saw_completed = True
    return has_content, saw_completed, table_count


class SubprocessMariadbRunner:
    """Subprocess adapter invoking MariaDB client utilities."""

    def __init__(self, base_env: Mapping[str, str] | None = None) -> None:
        self._base_env = os.environ if base_env is None else base_env

    def _mariadb_env(self, password: str) -> dict[str, str]:
        env = dict(self._base_env)
        env["MYSQL_PWD"] = password
        return env

    def is_ready(self, target: SnapshotTarget, password: str) -> bool:
        """Probe MariaDB readiness via mariadb-admin ping."""
        cmd = [
            "mariadb-admin",
            "--protocol=TCP",
            "--skip-ssl",
            "-h",
            target.host,
            "-P",
            str(target.port),
            "-u",
            target.user,
            "ping",
        ]
        proc = subprocess.run(
            cmd,
            env=self._mariadb_env(password),
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0

    def dump(self, target: SnapshotTarget, password: str, output_path: Path) -> None:
        """Execute mariadb-dump streaming into gzip output_path."""
        cmd = [
            "mariadb-dump",
            "--protocol=TCP",
            "--skip-ssl",
            "-h",
            target.host,
            "-P",
            str(target.port),
            "-u",
            target.user,
            "--single-transaction",
            "--quick",
            "--add-drop-table",
            "--no-tablespaces",
            "--triggers",
            target.database,
        ]
        proc = subprocess.Popen(
            cmd,
            env=self._mariadb_env(password),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.stdout is None or proc.stderr is None:
            raise RuntimeError(f"mariadb-dump for '{target.name}' failed to open pipes")
        try:
            bytes_written = _stream_to_gzip(proc.stdout, output_path)
            stderr_text = _decode_stream(proc.stderr)
            proc.wait()
        except Exception:
            proc.kill()
            proc.wait()
            raise
        if proc.returncode != 0:
            detail = stderr_text or f"exit {proc.returncode}"
            raise RuntimeError(f"mariadb-dump for '{target.name}' failed: {detail}")
        if bytes_written == 0:
            raise RuntimeError(f"mariadb-dump for '{target.name}' produced empty output")

    def restore(self, target: SnapshotTarget, password: str, snapshot_path: Path) -> None:
        """Stream gzipped SQL snapshot into mariadb client."""
        cmd = [
            "mariadb",
            "--protocol=TCP",
            "--skip-ssl",
            "-h",
            target.host,
            "-P",
            str(target.port),
            "-u",
            target.user,
            target.database,
        ]
        proc = subprocess.Popen(
            cmd,
            env=self._mariadb_env(password),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.stdin is None:
            raise RuntimeError(f"mariadb restore for '{target.name}' failed to open stdin")
        try:
            _stream_gzip_to_stdin(snapshot_path, proc.stdin)
            stdout_text = _decode_stream(proc.stdout)
            stderr_text = _decode_stream(proc.stderr)
            proc.wait()
        except Exception:
            proc.kill()
            proc.wait()
            raise
        if proc.returncode != 0:
            detail = stderr_text or stdout_text or f"exit {proc.returncode}"
            raise RuntimeError(f"mariadb restore for '{target.name}' failed: {detail}")

    def verify_dump(self, snapshot_path: Path) -> int:
        """Stream full gzip dump to verify CRC, non-empty content, and completion footer."""
        try:
            has_content, saw_completed, table_count = _scan_gzip_dump(snapshot_path)
        except (OSError, EOFError, zlib.error) as exc:
            raise RuntimeError(f"Corrupt gzip dump '{snapshot_path.name}': {exc}") from exc
        if not has_content:
            raise RuntimeError(f"Empty dump '{snapshot_path.name}'")
        if not saw_completed:
            raise RuntimeError(f"Missing '-- Dump completed' footer in '{snapshot_path.name}'")
        return table_count
