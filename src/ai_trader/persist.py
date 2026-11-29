"""Free-host persistence for the paper ledger.

Render's free plan has no disk and sleeps when idle. The SQLite file and the
TERMINAL latch would vanish on every wake, which would silently reset the £100
book and resurrect a dead agent.

This module checkpoints the database onto the public ``worker-endpoint`` GitHub
branch (read with no token, write with ``GITHUB_TOKEN`` if present). A GitHub
Actions workflow also pulls ``GET /api/snapshot/meta`` and
``GET /api/snapshot.db.gz`` on a schedule so a worker without write credentials
still has a durable copy.

The checkpoint is a gzipped SQLite file (``snapshot.db.gz``) plus a small JSON
description (``snapshot.meta.json``). It is built on disk with SQLite's online
backup API and streamed everywhere: the ledger is never held in memory. The
earlier format, one JSON body carrying a full SQL dump (``snapshot.json``), grew
to 60 MB and its in-memory build crashed the 512 MB host; it is still read at
boot when it is the only checkpoint present.

Local tests never hit the network: restore only runs when ``RENDER`` is set
(or ``PERSIST_RESTORE=true``). A missing checkpoint is reported, never faked.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

DEFAULT_REPO = "charliebrock2004/ai-trader"
SNAPSHOT_BRANCH = "worker-endpoint"
#: Legacy checkpoint: one JSON body whose ``sql`` field is a full dump.
SNAPSHOT_PATH = "snapshot.json"
#: Current checkpoint: a gzipped SQLite file and its description.
SNAPSHOT_DB_NAME = "snapshot.db.gz"
SNAPSHOT_META_NAME = "snapshot.meta.json"
#: Ledger tables whose row counts decide whether a checkpoint may be published.
LEDGER_TABLES = ("agent_life", "decisions", "paper_fills")
_CHUNK = 1024 * 1024
_build_lock = threading.Lock()

_state: dict[str, Any] = {
    #: True once boot has decided what this process's ledger is (restored,
    #: deliberately fresh, or local). Until then nothing may be published: on
    #: 20 Sep 2026 a snapshot served mid-boot, before the database existed,
    #: published an empty ledger that every later boot restored, and the desk
    #: sat STOPPED on a blank book for seven weeks.
    "settled": False,
    "kind": "ephemeral",
    "durable": False,
    "restored": False,
    "updated_at": None,
    "warning": "No checkpoint has been loaded. A host restart would start a fresh £100 book.",
}
_lock = threading.Lock()


def persistence_status() -> dict[str, Any]:
    with _lock:
        return dict(_state)


def _repo() -> str:
    return (os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPO).strip()


def _token() -> str:
    return (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()


def _raw_url(name: str = SNAPSHOT_PATH) -> str:
    return f"https://raw.githubusercontent.com/{_repo()}/{SNAPSHOT_BRANCH}/{name}"


def _api_url(name: str = SNAPSHOT_PATH) -> str:
    return (
        f"https://api.github.com/repos/{_repo()}/contents/{name}"
        f"?ref={SNAPSHOT_BRANCH}"
    )


def should_restore() -> bool:
    flag = (os.environ.get("PERSIST_RESTORE") or "").strip().lower()
    if flag in {"0", "false", "no", "never"}:
        return False
    if flag in {"1", "true", "yes", "always"}:
        return True
    return bool(os.environ.get("RENDER") or os.environ.get("PERSIST_GITHUB"))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _set_state(**fields: Any) -> None:
    with _lock:
        _state.update(fields)


def _db_is_empty(path: Path) -> bool:
    if not path.exists() or path.stat().st_size < 64:
        return True
    try:
        conn = sqlite3.connect(str(path))
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "agent_life" not in tables:
                return True
            row = conn.execute("SELECT COUNT(*) FROM agent_life").fetchone()
            return not row or int(row[0]) == 0
        finally:
            conn.close()
    except sqlite3.Error:
        return True


#: Candle caches are rebuildable from public APIs. Dumping them would blow
#: past GitHub's file limits and is not the ledger.
_SKIP_DUMP_TABLES = frozenset({"market_series", "market_candles", "sqlite_stat1", "sqlite_stat4"})
_CACHE_TABLES = ("market_series", "market_candles")


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _count_ledger_rows(conn: sqlite3.Connection) -> dict[str, int]:
    tables = _table_names(conn)
    counts: dict[str, int] = {}
    for table in LEDGER_TABLES:
        if table in tables:
            counts[table] = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        else:
            counts[table] = 0
    return counts


def _agent_fields(conn: sqlite3.Connection, latch: Optional[dict[str, Any]]) -> dict[str, Any]:
    row = None
    for columns in (
        "desired_running, paper_equity, survival_state, terminated_at, last_processed_candle_ts",
        "desired_running, paper_equity, survival_state, terminated_at",
    ):
        try:
            row = conn.execute(f"SELECT {columns} FROM agent_life LIMIT 1").fetchone()
            break
        except sqlite3.Error:
            continue
    latched = bool(latch and latch.get("terminated"))
    if not row:
        return {
            "desired_running": False,
            "paper_equity": 100.0,
            "survival_state": "HEALTHY",
            "terminated": latched,
            "last_processed_candle_ts": None,
        }
    return {
        "desired_running": bool(row[0]),
        "paper_equity": row[1],
        "survival_state": row[2],
        "terminated": bool(row[3]) or latched,
        "last_processed_candle_ts": row[4] if len(row) > 4 else None,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _gzip_file(source: Path, target: Path) -> None:
    """Stream ``source`` into ``target``. mtime=0 keeps equal ledgers byte-identical."""
    with open(source, "rb") as raw, open(target, "wb") as out:
        with gzip.GzipFile(filename="", fileobj=out, mode="wb", compresslevel=6, mtime=0) as packed:
            shutil.copyfileobj(raw, packed, _CHUNK)


def _gunzip_file(source: Path, target: Path) -> None:
    with gzip.open(source, "rb") as packed, open(target, "wb") as out:
        shutil.copyfileobj(packed, out, _CHUNK)


def build_snapshot_file(
    db_path: Optional[Path] = None, out_dir: Optional[Path] = None
) -> dict[str, Any]:
    """Write ``snapshot.db.gz`` and ``snapshot.meta.json`` and return the meta.

    The live database is copied with SQLite's online backup API, so a writer is
    never blocked for long and "database is locked" cannot happen. The candle
    caches are dropped from the copy only, the copy is vacuumed, and the result
    is streamed through gzip. Nothing here holds the ledger in memory.
    """
    from ai_trader.config import get_settings

    path = Path(db_path) if db_path is not None else get_settings().resolve_database_path()
    target_dir = Path(out_dir) if out_dir is not None else path.parent
    latch = _latch_payload(path.parent)
    meta: dict[str, Any] = {
        "engine": "python-worker",
        "format": "sqlite-gzip-1",
        "live": False,
        "live_trading_allowed": False,
        "updated_at": _now(),
        "latch": latch,
        "sha": (os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("GITHUB_SHA") or "")
        or None,
        "ledger_rows": {table: 0 for table in LEDGER_TABLES},
        "sha256": None,
        "size": 0,
        "size_bytes": 0,
    }
    meta.update(_agent_fields_missing(latch))
    if not path.exists():
        return meta
    target_dir.mkdir(parents=True, exist_ok=True)
    with _build_lock:
        work = Path(tempfile.mkdtemp(prefix="snapshot-", dir=str(target_dir)))
        try:
            copy = work / "copy.db"
            source = sqlite3.connect(str(path), timeout=30.0)
            try:
                dest = sqlite3.connect(str(copy))
                try:
                    source.backup(dest, pages=2048, sleep=0.005)
                finally:
                    dest.close()
            finally:
                source.close()
            conn = sqlite3.connect(str(copy), isolation_level=None)
            try:
                # A rollback journal on disk; WAL would leave side files behind.
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.execute("PRAGMA temp_store=FILE")
                tables = _table_names(conn)
                # The caches are rebuilt from public APIs and the schema is
                # created again at boot (CREATE TABLE IF NOT EXISTS).
                for table in sorted(tables):
                    if table in _CACHE_TABLES or table.startswith("sqlite_stat"):
                        try:
                            conn.execute(f'DROP TABLE IF EXISTS "{table}"')
                        except sqlite3.Error:
                            conn.execute(f'DELETE FROM "{table}"')
                conn.execute("VACUUM")
                meta["ledger_rows"] = _count_ledger_rows(conn)
                meta.update(_agent_fields(conn, latch))
            finally:
                conn.close()
            packed = work / SNAPSHOT_DB_NAME
            _gzip_file(copy, packed)
            meta["sha256"] = _sha256_file(packed)
            meta["size"] = meta["size_bytes"] = packed.stat().st_size
            described = work / SNAPSHOT_META_NAME
            described.write_text(json.dumps(meta) + "\n", encoding="utf-8")
            packed.replace(target_dir / SNAPSHOT_DB_NAME)
            described.replace(target_dir / SNAPSHOT_META_NAME)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return meta


def _agent_fields_missing(latch: Optional[dict[str, Any]]) -> dict[str, Any]:
    return {
        "desired_running": False,
        "paper_equity": 100.0,
        "survival_state": "HEALTHY",
        "terminated": bool(latch and latch.get("terminated")),
        "last_processed_candle_ts": None,
    }


def snapshot_file_path(db_path: Optional[Path] = None) -> Path:
    from ai_trader.config import get_settings

    path = Path(db_path) if db_path is not None else get_settings().resolve_database_path()
    return path.parent / SNAPSHOT_DB_NAME


def recent_snapshot_meta(
    max_age_seconds: float, db_path: Optional[Path] = None
) -> Optional[dict[str, Any]]:
    """The meta of the checkpoint on disk if it was built within ``max_age_seconds``."""
    import time

    packed = snapshot_file_path(db_path)
    described = packed.with_name(SNAPSHOT_META_NAME)
    try:
        if time.time() - described.stat().st_mtime > max_age_seconds:
            return None
        meta = json.loads(described.read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or packed.stat().st_size != meta.get("size"):
            return None
        return meta
    except (OSError, ValueError):
        return None


def dump_sqlite(path: Path) -> str:
    """Legacy: the whole database as SQL text, in memory. Not used to checkpoint."""
    if not path.exists():
        return ""
    conn = sqlite3.connect(str(path))
    try:
        lines: list[str] = []
        for line in conn.iterdump():
            stripped = line.lstrip()
            if stripped.upper().startswith("INSERT"):
                skipped = False
                for table in _SKIP_DUMP_TABLES:
                    if f'INSERT INTO "{table}"' in line or f"INSERT INTO {table}" in line:
                        skipped = True
                        break
                if skipped:
                    continue
            lines.append(line)
        return "\n".join(lines)
    finally:
        conn.close()


def _apply_sql(path: Path, sql: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


def _latch_payload(data_dir: Path) -> Optional[dict[str, Any]]:
    latch = data_dir / "TERMINAL"
    if not latch.exists():
        return None
    try:
        return json.loads(latch.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"terminated": True, "reason": "Terminal latch file is unreadable."}


def build_snapshot(db_path: Optional[Path] = None) -> dict[str, Any]:
    """Legacy: the ledger as one JSON-able body with an in-memory SQL dump.

    Kept for one release behind ``LEGACY_SNAPSHOT_JSON`` and for restoring old
    checkpoints. Checkpoints are built by :func:`build_snapshot_file`.
    """
    from ai_trader.config import get_settings

    settings = get_settings()
    path = Path(db_path) if db_path is not None else settings.resolve_database_path()
    data_dir = path.parent
    latch = _latch_payload(data_dir)
    sql = dump_sqlite(path)
    meta: dict[str, Any] = {
        "engine": "python-worker",
        "live": False,
        "live_trading_allowed": False,
        "updated_at": _now(),
        "sql": sql,
        "latch": latch,
        "sha": (os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("GITHUB_SHA") or "")
        or None,
        #: Row counts the checkpoint job compares against the stored copy, so
        #: a ledger can only grow unless an operator explicitly resets it.
        "ledger_rows": ledger_row_counts(sql),
    }
    try:
        conn = sqlite3.connect(str(path))
        try:
            row = conn.execute(
                "SELECT desired_running, paper_equity, survival_state, terminated_at, "
                "last_processed_candle_ts "
                "FROM agent_life LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            try:
                row = conn.execute(
                    "SELECT desired_running, paper_equity, survival_state, terminated_at "
                    "FROM agent_life LIMIT 1"
                ).fetchone()
            except sqlite3.Error:
                row = None
        finally:
            conn.close()
        if row:
            meta["desired_running"] = bool(row[0])
            meta["paper_equity"] = row[1]
            meta["survival_state"] = row[2]
            meta["terminated"] = bool(row[3]) or bool(latch and latch.get("terminated"))
            meta["last_processed_candle_ts"] = row[4] if len(row) > 4 else None
        else:
            meta["desired_running"] = False
            meta["paper_equity"] = 100.0
            meta["survival_state"] = "HEALTHY"
            meta["terminated"] = bool(latch and latch.get("terminated"))
            meta["last_processed_candle_ts"] = None
    except Exception:  # noqa: BLE001
        meta["desired_running"] = False
        meta["paper_equity"] = 100.0
        meta["terminated"] = bool(latch and latch.get("terminated"))
    return meta


#: A slow read must not fail a restore: the checkpoint is tens of MB.
FETCH_TIMEOUT_SECONDS = 45.0
FETCH_ATTEMPTS = 3

_HEADERS = {"user-agent": "ai-trader-persist"}
_JSON_STRING_PIECE = re.compile(r'[^"\\]+|\\u[0-9a-fA-F]{4}|\\[^u]')
_HIGH_SURROGATE_TAIL = re.compile(r"\\u[dD][89abAB][0-9a-fA-F]{2}$")


def _download(url: str, target: Path) -> int:
    """Stream ``url`` to ``target``. Returns the HTTP status; the body is never in memory."""
    import httpx

    with httpx.stream(
        "GET", url, headers=_HEADERS, timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=True
    ) as response:
        if response.status_code != 200:
            return response.status_code
        with open(target, "wb") as out:
            for chunk in response.iter_bytes(_CHUNK):
                out.write(chunk)
    return 200


def _split_legacy_snapshot(json_path: Path, sql_path: Path) -> Optional[dict[str, Any]]:
    """Stream a legacy ``snapshot.json``: write its ``sql`` string to ``sql_path``
    and return the remaining (small) fields. ``None`` if it has no ``sql`` string.

    The legacy body is 60 MB, nearly all of it one JSON string. ``json.load``
    would hold it several times over, which is what crashed the host.
    """
    head = ""
    tail = ""
    with open(json_path, "r", encoding="utf-8") as source, open(
        sql_path, "w", encoding="utf-8"
    ) as out:
        buffer = ""
        start = None
        while start is None:
            chunk = source.read(_CHUNK)
            buffer += chunk
            found = re.search(r'"sql"\s*:\s*"', buffer)
            if found:
                head, buffer, start = buffer[: found.start()], buffer[found.end() :], found.end()
            elif not chunk or len(buffer) > 4 * _CHUNK:
                return None
        pos = 0
        while True:
            piece = _JSON_STRING_PIECE.match(buffer, pos)
            if piece:
                pos = piece.end()
                continue
            if pos < len(buffer) and buffer[pos] == '"':
                out.write(json.loads(f'"{buffer[:pos]}"'))
                tail = buffer[pos + 1 :] + source.read()
                break
            # End of what has been read, or an escape cut in half by the chunk
            # boundary. Anything else here is not valid JSON.
            if len(buffer) - pos >= 6:
                return None
            chunk = source.read(_CHUNK)
            if not chunk:
                return None
            # Decode what is whole. A high surrogate waits for its other half.
            cut = pos
            if _HIGH_SURROGATE_TAIL.search(buffer[max(0, cut - 6) : cut]):
                cut -= 6
            if cut > 0:
                out.write(json.loads(f'"{buffer[:cut]}"'))
            buffer = buffer[cut:] + chunk
            pos = 0
    try:
        rest = json.loads(f'{head}"sql": ""{tail}')
    except json.JSONDecodeError:
        return None
    if not isinstance(rest, dict):
        return None
    rest.pop("sql", None)
    return rest


def _packed_ledger_is_sound(packed: Path, scratch: Path) -> bool:
    """True if ``packed`` gunzips completely into an intact database holding a ledger."""
    try:
        _gunzip_file(packed, scratch)
        conn = sqlite3.connect(str(scratch))
        try:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return False
            return _count_ledger_rows(conn)["agent_life"] >= 1
        finally:
            conn.close()
    except (OSError, EOFError, sqlite3.Error, zlib.error):
        return False
    finally:
        scratch.unlink(missing_ok=True)


def _fetch_current(work: Path) -> tuple[str, Optional[dict[str, Any]]]:
    """The ``snapshot.db.gz`` + ``snapshot.meta.json`` pair."""
    meta_path = work / SNAPSHOT_META_NAME
    status = _download(_raw_url(SNAPSHOT_META_NAME), meta_path)
    if status == 404:
        return "absent", None
    if status != 200:
        log.warning("checkpoint meta fetch returned %s", status)
        return "failed", None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "invalid", None
    if not isinstance(meta, dict) or meta.get("live") is True:
        return "invalid", None
    if not isinstance(meta.get("sha256"), str) or not meta["sha256"]:
        return "invalid", None
    packed = work / SNAPSHOT_DB_NAME
    status = _download(_raw_url(SNAPSHOT_DB_NAME), packed)
    if status != 200:
        # The meta says there is a ledger. A missing file is a failed read.
        log.warning("checkpoint database fetch returned %s", status)
        return "failed", None
    if _sha256_file(packed) != meta["sha256"]:
        # The two files are separate commits behind a cache, so a meta can be
        # read one version away from its database, and a publish can stop
        # between them. Either version is a whole published ledger. Refusing it
        # would leave the desk on a temporary book, so it is accepted if the
        # file proves itself: gzip's own checksum, SQLite's integrity check and
        # an agent_life row.
        if not _packed_ledger_is_sound(packed, work / "verify.db"):
            log.warning("checkpoint database does not match its sha256 and is not a sound ledger")
            return "failed", None
        log.warning("checkpoint database is a different version from its meta; using the database")
        meta["updated_at"] = None
    meta["db_gz_path"] = str(packed)
    return "ok", meta


def _fetch_legacy(work: Path) -> tuple[str, Optional[dict[str, Any]]]:
    """The old single ``snapshot.json``, streamed to disk."""
    json_path = work / SNAPSHOT_PATH
    status = _download(_raw_url(SNAPSHOT_PATH), json_path)
    if status == 404:
        return "absent", None
    if status != 200:
        log.warning("checkpoint fetch returned %s", status)
        return "failed", None
    sql_path = work / "snapshot.sql"
    body = _split_legacy_snapshot(json_path, sql_path)
    json_path.unlink(missing_ok=True)
    if body is None or body.get("live") is True:
        return "invalid", None
    body["sql_path"] = str(sql_path)
    return "ok", body


def _fetch_checkpoint_detailed() -> tuple[str, Optional[dict[str, Any]]]:
    """Return ``("ok", body)``, ``("absent", None)`` or ``("failed", None)``.

    "absent" means GitHub answered that there is no checkpoint. "failed" means
    we could not find out, and the two must never be confused: treating a
    failed read as "no checkpoint" is how a real ledger gets replaced by a
    fresh one.

    The current pair is tried first; the legacy ``snapshot.json`` is used only
    when GitHub says the pair does not exist. A body returned as "ok" names
    files in a temporary directory (``work_dir``) that the caller removes.
    """
    import time

    for attempt in range(FETCH_ATTEMPTS):
        work = Path(tempfile.mkdtemp(prefix="checkpoint-"))
        try:
            status, body = _fetch_current(work)
            if status == "absent":
                status, body = _fetch_legacy(work)
            if status == "ok" and body is not None:
                body["work_dir"] = str(work)
                return "ok", body
            shutil.rmtree(work, ignore_errors=True)
            if status in {"absent", "invalid"}:
                return status, None
        except Exception:  # noqa: BLE001 — a failed restore must not crash boot
            shutil.rmtree(work, ignore_errors=True)
            log.exception("checkpoint fetch failed (attempt %s)", attempt + 1)
        if attempt + 1 < FETCH_ATTEMPTS:
            time.sleep(2.0 * (attempt + 1))
    return "failed", None


class CheckpointReadError(RuntimeError):
    """The checkpoint exists or might exist, but could not be read."""


def fetch_checkpoint() -> Optional[dict[str, Any]]:
    """The stored checkpoint, ``None`` if there genuinely is none.

    Raises :class:`CheckpointReadError` when GitHub could not be asked, so a
    network failure can never be mistaken for "there is no ledger".
    """
    status, body = _fetch_checkpoint_detailed()
    if status == "failed":
        raise CheckpointReadError("checkpoint could not be read")
    return body if status == "ok" else None


def ledger_row_counts(sql: str) -> dict[str, int]:
    """Rows per ledger table in a dump. Used to refuse a checkpoint that shrinks."""
    counts = {"agent_life": 0, "decisions": 0, "paper_fills": 0}
    for line in (sql or "").splitlines():
        for table in counts:
            if line.startswith(f'INSERT INTO "{table}"') or line.startswith(f"INSERT INTO {table} "):
                counts[table] += 1
    return counts


def snapshot_problem(snapshot: dict[str, Any]) -> Optional[str]:
    """Why this snapshot must not be published, or None if it may be.

    Accepts the meta of a ``snapshot.db.gz`` and the legacy JSON body.
    """
    if not persistence_status().get("settled"):
        return "The worker has not finished deciding its ledger yet (boot or restore in progress)."
    if persistence_status().get("kind") == "restore_failed":
        return (
            "The checkpoint could not be read at boot. Publishing this process's "
            "book would overwrite the real ledger."
        )
    if snapshot.get("live") is True:
        return "Snapshot claims live trading."
    if "sql" in snapshot:
        sql = snapshot.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            return "Snapshot has no ledger (empty database dump)."
        rows = ledger_row_counts(sql)
    else:
        if not snapshot.get("sha256") or not int(snapshot.get("size") or 0):
            return "Snapshot has no ledger (no database file)."
        rows = snapshot.get("ledger_rows")
        if not isinstance(rows, dict):
            return "Snapshot has no ledger row counts."
    if int(rows.get("agent_life") or 0) < 1:
        return "Snapshot has no agent_life row; it is not a ledger."
    return None


def _apply_sql_file(path: Path, sql_path: Path) -> None:
    """Run a SQL dump one statement at a time, reading it line by line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=OFF;")
        statement: list[str] = []
        with open(sql_path, "r", encoding="utf-8") as source:
            for line in source:
                statement.append(line)
                if line.rstrip().endswith(";") and sqlite3.complete_statement("".join(statement)):
                    conn.execute("".join(statement))
                    statement = []
        rest = "".join(statement).strip()
        if rest:
            conn.execute(rest)
        if conn.in_transaction:
            conn.execute("COMMIT")
        conn.execute("PRAGMA foreign_keys=ON;")
    finally:
        conn.close()


def _apply_snapshot(db_path: Path, snapshot: dict[str, Any]) -> bool:
    """Put a fetched checkpoint in place of an empty database. False if it holds no ledger."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    staged = db_path.with_name(db_path.name + ".restore")
    for stale in (staged, Path(str(staged) + "-journal")):
        stale.unlink(missing_ok=True)
    try:
        if snapshot.get("db_gz_path"):
            _gunzip_file(Path(snapshot["db_gz_path"]), staged)
        elif snapshot.get("sql_path"):
            if Path(snapshot["sql_path"]).stat().st_size == 0:
                return False
            _apply_sql_file(staged, Path(snapshot["sql_path"]))
        elif str(snapshot.get("sql") or "").strip():
            _apply_sql(staged, str(snapshot["sql"]))
        else:
            return False
        if _db_is_empty(staged):
            return False
        for side in ("-wal", "-shm"):
            Path(str(db_path) + side).unlink(missing_ok=True)
        staged.replace(db_path)
        return True
    finally:
        staged.unlink(missing_ok=True)


def _discard_fetched(snapshot: Optional[dict[str, Any]]) -> None:
    work = (snapshot or {}).get("work_dir")
    if work:
        shutil.rmtree(str(work), ignore_errors=True)


def restore_if_needed(db_path: Path) -> dict[str, Any]:
    """Overlay GitHub state onto an empty local database. Never clobbers a live db."""
    if not should_restore():
        _set_state(
            settled=True,
            kind="local",
            durable=False,
            restored=False,
            warning="Local process. Checkpoint restore is disabled.",
        )
        return persistence_status()
    if not _db_is_empty(db_path):
        _set_state(
            settled=True,
            kind="github-checkpoint",
            durable=True,
            restored=False,
            warning=None,
        )
        return persistence_status()
    try:
        snapshot = fetch_checkpoint()
        status = "ok" if snapshot else "absent"
    except CheckpointReadError:
        snapshot, status = None, "failed"
    if status == "failed":
        # We do not know what the ledger is. Run, but publish nothing: a fresh
        # £100 book written over the real checkpoint is unrecoverable from
        # here, while a missed checkpoint costs one wake's worth of history.
        _set_state(
            settled=True,
            kind="restore_failed",
            durable=False,
            restored=False,
            warning=(
                "The GitHub checkpoint could not be read. This process is running "
                "a temporary book and will not publish it, so the real ledger is "
                "not overwritten. The next wake retries the restore."
            ),
        )
        return persistence_status()
    try:
        restored = bool(snapshot) and _apply_snapshot(db_path, snapshot or {})
        if not restored:
            _set_state(
                settled=True,
                kind="ephemeral",
                durable=False,
                restored=False,
                warning=(
                    "No usable GitHub checkpoint. This free host has no disk; the "
                    "book starts at £100 and is published from the first checkpoint."
                ),
            )
            return persistence_status()
        latch = (snapshot or {}).get("latch")
        if isinstance(latch, dict) and latch.get("terminated"):
            (db_path.parent / "TERMINAL").write_text(
                json.dumps(latch, indent=2) + "\n", encoding="utf-8"
            )
        _set_state(
            settled=True,
            kind="github-checkpoint",
            durable=True,
            restored=True,
            updated_at=(snapshot or {}).get("updated_at"),
            warning=None,
        )
        log.info(
            "restored paper ledger from GitHub checkpoint %s", (snapshot or {}).get("updated_at")
        )
    except Exception:  # noqa: BLE001
        log.exception("checkpoint restore failed; continuing with a local book")
        _set_state(
            settled=True,
            kind="restore_failed",
            durable=False,
            restored=False,
            warning=(
                "Checkpoint restore failed. This process is using a temporary book "
                "and will not publish it."
            ),
        )
    finally:
        _discard_fetched(snapshot)
    return persistence_status()


#: The worker's own push goes through GitHub's contents API, which takes the
#: file base64-encoded in one request body. Above this size the worker leaves
#: publishing to the checkpoint workflow rather than build that body.
MAX_DIRECT_PUSH_BYTES = 20 * 1024 * 1024


def _put_file(name: str, content: bytes, headers: dict[str, str]) -> bool:
    import base64

    import httpx

    current = httpx.get(_api_url(name), headers=headers, timeout=8.0)
    sha = None
    if current.status_code == 200:
        body = current.json()
        if isinstance(body, dict):
            sha = body.get("sha")
    message = {
        "message": "paper ledger checkpoint [skip ci]",
        "content": base64.b64encode(content).decode("ascii"),
        "branch": SNAPSHOT_BRANCH,
    }
    if sha:
        message["sha"] = sha
    put = httpx.put(
        f"https://api.github.com/repos/{_repo()}/contents/{name}",
        headers=headers,
        json=message,
        timeout=60.0,
    )
    return put.status_code in {200, 201}


def _put_github(meta: dict[str, Any], packed: Path) -> bool:
    """Push the database, then its meta. A reader that sees a mismatched pair retries."""
    token = _token()
    if not token:
        return False
    try:
        if packed.stat().st_size > MAX_DIRECT_PUSH_BYTES:
            log.warning("checkpoint is too large to push directly; the workflow copies it")
            return False
        headers = {
            "authorization": f"Bearer {token}",
            "accept": "application/vnd.github+json",
            "user-agent": "ai-trader-persist",
        }
        if not _put_file(SNAPSHOT_DB_NAME, packed.read_bytes(), headers):
            return False
        return _put_file(SNAPSHOT_META_NAME, (json.dumps(meta) + "\n").encode("utf-8"), headers)
    except Exception:  # noqa: BLE001
        log.exception("checkpoint push failed")
        return False


def checkpoint(db_path: Optional[Path] = None) -> dict[str, Any]:
    """Write ``snapshot.db.gz`` + meta locally and, if a token exists, to GitHub."""
    from ai_trader.config import get_settings

    settings = get_settings()
    path = Path(db_path) if db_path is not None else settings.resolve_database_path()
    try:
        snapshot = build_snapshot_file(path)
    except Exception:  # noqa: BLE001 — a failed checkpoint must not stop the worker
        log.exception("local checkpoint failed")
        return {"live": False, "live_trading_allowed": False, "sha256": None, "size": 0}
    problem = snapshot_problem(snapshot)
    if problem:
        log.warning("checkpoint not published: %s", problem)
        return snapshot
    pushed = _put_github(snapshot, path.parent / SNAPSHOT_DB_NAME)
    _set_state(
        kind="github-checkpoint" if (pushed or persistence_status()["kind"] == "github-checkpoint") else "ephemeral",
        durable=bool(pushed) or persistence_status().get("durable") is True,
        updated_at=snapshot.get("updated_at"),
        warning=(
            None
            if pushed or persistence_status().get("durable")
            else (
                "Checkpoint is local only on this free host. A GitHub Actions "
                "job copies it off the box; until that runs, a restart could "
                "lose the latest bars."
            )
        ),
    )
    return snapshot


__all__ = [
    "ledger_row_counts",
    "snapshot_problem",
    "build_snapshot",
    "build_snapshot_file",
    "recent_snapshot_meta",
    "snapshot_file_path",
    "checkpoint",
    "persistence_status",
    "restore_if_needed",
    "should_restore",
]
