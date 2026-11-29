from __future__ import annotations

import gzip
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import threading
import tracemalloc
from pathlib import Path

import pytest

from ai_trader import persist

from ai_trader.persist import (
    build_snapshot,
    dump_sqlite,
    restore_if_needed,
    should_restore,
)
from ai_trader.safety import LIVE_TRADING_ALLOWED


def test_should_restore_is_off_in_tests(isolated_env) -> None:
    assert should_restore() is False


def test_snapshot_round_trip_does_not_reset_equity(isolated_env, monkeypatch) -> None:
    db = isolated_env / "ai_trader.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE agent_life (
            id INTEGER PRIMARY KEY,
            desired_running INTEGER NOT NULL DEFAULT 0,
            paper_equity REAL,
            survival_state TEXT,
            terminated_at TEXT
        );
        INSERT INTO agent_life (id, desired_running, paper_equity, survival_state)
        VALUES (1, 1, 87.5, 'CAUTION');
        """
    )
    conn.commit()
    conn.close()

    snapshot = build_snapshot(db)
    assert snapshot["live"] is False
    assert snapshot["live_trading_allowed"] is False
    assert snapshot["paper_equity"] == 87.5
    assert snapshot["desired_running"] is True
    assert "INSERT INTO \"agent_life\"" in snapshot["sql"] or "INSERT INTO agent_life" in snapshot["sql"]
    assert LIVE_TRADING_ALLOWED is False

    copy = isolated_env / "restored.db"
    monkeypatch.setenv("PERSIST_RESTORE", "true")
    monkeypatch.setenv("RENDER", "true")

    # Restore uses GitHub. Force a local apply through dump_sqlite instead.
    sql = dump_sqlite(db)
    conn = sqlite3.connect(str(copy))
    conn.executescript(sql)
    conn.commit()
    row = conn.execute("SELECT paper_equity, desired_running FROM agent_life").fetchone()
    conn.close()
    assert row[0] == 87.5
    assert row[1] == 1

    # A populated local db is not clobbered even when restore is enabled.
    monkeypatch.setattr("ai_trader.persist.fetch_checkpoint", lambda: {"sql": "SELECT 1;", "live": False})
    result = restore_if_needed(copy)
    assert result["restored"] is False
    conn = sqlite3.connect(str(copy))
    assert conn.execute("SELECT paper_equity FROM agent_life").fetchone()[0] == 87.5
    conn.close()


def test_empty_db_restores_checkpoint(isolated_env, monkeypatch) -> None:
    empty = isolated_env / "empty.db"
    source = isolated_env / "source.db"
    conn = sqlite3.connect(str(source))
    conn.executescript(
        """
        CREATE TABLE agent_life (
            id INTEGER PRIMARY KEY,
            desired_running INTEGER NOT NULL DEFAULT 0,
            paper_equity REAL,
            survival_state TEXT,
            terminated_at TEXT
        );
        INSERT INTO agent_life (id, desired_running, paper_equity, survival_state)
        VALUES (1, 0, 64.0, 'DEFENSIVE');
        """
    )
    conn.commit()
    conn.close()
    snapshot = {
        "sql": dump_sqlite(source),
        "live": False,
        "latch": None,
        "updated_at": "2026-09-03T00:00:00Z",
        "paper_equity": 64.0,
    }
    monkeypatch.setenv("PERSIST_RESTORE", "true")
    monkeypatch.setattr("ai_trader.persist.fetch_checkpoint", lambda: snapshot)
    result = restore_if_needed(empty)
    assert result["restored"] is True
    assert result["durable"] is True
    conn = sqlite3.connect(str(empty))
    assert conn.execute("SELECT paper_equity FROM agent_life").fetchone()[0] == 64.0
    conn.close()
    assert json.loads(json.dumps(result))["kind"] == "github-checkpoint"


# --- snapshot.db.gz: bounded-memory checkpoints -----------------------------

LEDGER_SCHEMA = """
CREATE TABLE agent_life (
    id INTEGER PRIMARY KEY,
    desired_running INTEGER NOT NULL DEFAULT 0,
    paper_equity REAL,
    survival_state TEXT,
    terminated_at TEXT,
    last_processed_candle_ts TEXT
);
CREATE TABLE decisions (id INTEGER PRIMARY KEY, body TEXT);
CREATE TABLE paper_fills (id INTEGER PRIMARY KEY, body TEXT);
CREATE TABLE market_series (id INTEGER PRIMARY KEY, body TEXT);
CREATE TABLE market_candles (id INTEGER PRIMARY KEY, body TEXT);
"""


def _ledger(path: Path, *, decisions: int = 5, fills: int = 2, candles: int = 50) -> Path:
    conn = sqlite3.connect(str(path))
    conn.executescript(LEDGER_SCHEMA)
    conn.execute(
        "INSERT INTO agent_life (id, desired_running, paper_equity, survival_state,"
        " last_processed_candle_ts) VALUES (1, 1, 91.25, 'CAUTION', '2026-11-22T20:00:00Z')"
    )
    conn.executemany(
        "INSERT INTO decisions (body) VALUES (?)",
        [(f"decision {i} it\u2019s \U0001f4c8 \"quoted\" back\\slash\nline",) for i in range(decisions)],
    )
    conn.executemany("INSERT INTO paper_fills (body) VALUES (?)", [(f"fill {i}",) for i in range(fills)])
    conn.executemany(
        "INSERT INTO market_candles (body) VALUES (?)", [("c" * 500,) for _ in range(candles)]
    )
    conn.execute("INSERT INTO market_series (body) VALUES ('s')")
    conn.execute("ANALYZE")
    conn.commit()
    conn.close()
    return path


def _rows(path: Path, table: str) -> list[tuple]:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
    finally:
        conn.close()


def _unpack(packed: Path, target: Path) -> Path:
    persist._gunzip_file(packed, target)
    return target


@pytest.fixture
def settled(monkeypatch):
    monkeypatch.setattr(
        persist, "_state", dict(persist._state, settled=True, kind="github-checkpoint")
    )


def test_snapshot_file_describes_the_ledger_and_is_paper_only(isolated_env) -> None:
    db = _ledger(isolated_env / "ai_trader.db")
    meta = persist.build_snapshot_file(db)
    packed = isolated_env / "snapshot.db.gz"
    assert meta["live"] is False
    assert meta["live_trading_allowed"] is False
    assert LIVE_TRADING_ALLOWED is False
    assert meta["ledger_rows"] == {"agent_life": 1, "decisions": 5, "paper_fills": 2}
    assert meta["paper_equity"] == 91.25
    assert meta["desired_running"] is True
    assert meta["last_processed_candle_ts"] == "2026-11-22T20:00:00Z"
    assert meta["size"] == meta["size_bytes"] == packed.stat().st_size
    assert meta["sha256"] == hashlib.sha256(packed.read_bytes()).hexdigest()
    assert json.loads((isolated_env / "snapshot.meta.json").read_text()) == meta
    # No working files are left beside the database.
    assert sorted(p.name for p in isolated_env.iterdir() if p.name.startswith("snapshot")) == [
        "snapshot.db.gz",
        "snapshot.meta.json",
    ]


def test_snapshot_file_excludes_cache_tables_from_the_copy_only(isolated_env) -> None:
    db = _ledger(isolated_env / "ai_trader.db", candles=400)
    persist.build_snapshot_file(db)
    copy = _unpack(isolated_env / "snapshot.db.gz", isolated_env / "copy.db")
    conn = sqlite3.connect(str(copy))
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "market_candles" not in tables
    assert "market_series" not in tables
    assert not any(t.startswith("sqlite_stat") for t in tables)
    assert {"agent_life", "decisions", "paper_fills"} <= tables
    # The live database keeps its caches.
    assert len(_rows(db, "market_candles")) == 400
    assert len(_rows(db, "market_series")) == 1
    assert copy.stat().st_size < db.stat().st_size


def test_snapshot_file_is_stable_for_an_unchanged_ledger(isolated_env) -> None:
    db = _ledger(isolated_env / "ai_trader.db")
    first = persist.build_snapshot_file(db)["sha256"]
    assert persist.build_snapshot_file(db)["sha256"] == first


def test_snapshot_file_of_a_missing_database_is_not_publishable(isolated_env, settled) -> None:
    meta = persist.build_snapshot_file(isolated_env / "nothing.db")
    assert meta["sha256"] is None and meta["size"] == 0
    assert not (isolated_env / "snapshot.db.gz").exists()
    assert "no ledger" in persist.snapshot_problem(meta)


def test_snapshot_under_concurrent_writes_is_never_locked(isolated_env) -> None:
    db = _ledger(isolated_env / "ai_trader.db", decisions=2000)
    stop = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        conn = sqlite3.connect(str(db), timeout=30.0)
        try:
            n = 0
            while not stop.is_set():
                conn.execute("INSERT INTO decisions (body) VALUES (?)", (f"live {n}",))
                conn.commit()
                n += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        for _ in range(5):
            meta = persist.build_snapshot_file(db)
            assert meta["ledger_rows"]["agent_life"] == 1
            assert meta["ledger_rows"]["decisions"] >= 2000
    finally:
        stop.set()
        thread.join()
    assert errors == []
    copy = _unpack(isolated_env / "snapshot.db.gz", isolated_env / "copy.db")
    conn = sqlite3.connect(str(copy))
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()


def _serve(monkeypatch, files: dict[str, bytes], *, fail: frozenset = frozenset()) -> list[str]:
    """Stand in for raw.githubusercontent.com. Returns the names that were asked for."""
    asked: list[str] = []

    def download(url: str, target: Path) -> int:
        name = url.rsplit("/", 1)[1]
        asked.append(name)
        if name in fail:
            return 500
        if name not in files:
            return 404
        Path(target).write_bytes(files[name])
        return 200

    monkeypatch.setattr(persist, "_download", download)
    monkeypatch.setattr(persist, "FETCH_ATTEMPTS", 1)
    monkeypatch.setenv("PERSIST_RESTORE", "true")
    return asked


def _pair(directory: Path) -> dict[str, bytes]:
    return {
        "snapshot.db.gz": (directory / "snapshot.db.gz").read_bytes(),
        "snapshot.meta.json": (directory / "snapshot.meta.json").read_bytes(),
    }


def test_gzip_round_trip_restores_identical_ledger_rows(isolated_env, monkeypatch) -> None:
    source = isolated_env / "source"
    source.mkdir()
    db = _ledger(source / "ai_trader.db", decisions=300, fills=40)
    meta = persist.build_snapshot_file(db)
    asked = _serve(monkeypatch, _pair(source))

    target = isolated_env / "boot" / "ai_trader.db"
    result = restore_if_needed(target)
    assert result["restored"] is True
    assert result["kind"] == "github-checkpoint"
    assert result["updated_at"] == meta["updated_at"]
    for table in ("agent_life", "decisions", "paper_fills"):
        assert _rows(target, table) == _rows(db, table)
    assert "snapshot.json" not in asked
    assert [p.name for p in target.parent.iterdir()] == ["ai_trader.db"]


def test_restore_writes_the_terminal_latch(isolated_env, monkeypatch) -> None:
    source = isolated_env / "source"
    source.mkdir()
    db = _ledger(source / "ai_trader.db")
    (source / "TERMINAL").write_text(json.dumps({"terminated": True, "reason": "ruin"}))
    persist.build_snapshot_file(db)
    _serve(monkeypatch, _pair(source))
    target = isolated_env / "boot" / "ai_trader.db"
    assert restore_if_needed(target)["restored"] is True
    assert json.loads((target.parent / "TERMINAL").read_text())["terminated"] is True


def _legacy_json(db: Path, **extra) -> bytes:
    body = {"engine": "python-worker", "live": False, "updated_at": "2026-11-22T20:35:32Z"}
    body["sql"] = dump_sqlite(db)
    body.update({"latch": None, "paper_equity": 91.25})
    body.update(extra)
    return (json.dumps(body, indent=2) + "\n").encode("utf-8")


def test_legacy_snapshot_json_is_the_fallback_when_the_pair_is_absent(
    isolated_env, monkeypatch
) -> None:
    db = _ledger(isolated_env / "ai_trader.db", decisions=300, fills=40)
    asked = _serve(monkeypatch, {"snapshot.json": _legacy_json(db)})
    # Small chunks, so the SQL string is split mid-escape many times over.
    monkeypatch.setattr(persist, "_CHUNK", 64)
    target = isolated_env / "boot" / "ai_trader.db"
    result = restore_if_needed(target)
    assert result["restored"] is True
    assert asked == ["snapshot.meta.json", "snapshot.json"]
    for table in ("agent_life", "decisions", "paper_fills"):
        assert _rows(target, table) == _rows(db, table)


def test_legacy_snapshot_is_ignored_when_the_pair_exists(isolated_env, monkeypatch) -> None:
    source = isolated_env / "source"
    source.mkdir()
    new = _ledger(source / "ai_trader.db", decisions=9)
    persist.build_snapshot_file(new)
    old = _ledger(isolated_env / "old.db", decisions=3)
    asked = _serve(monkeypatch, {**_pair(source), "snapshot.json": _legacy_json(old)})
    target = isolated_env / "boot" / "ai_trader.db"
    assert restore_if_needed(target)["restored"] is True
    assert len(_rows(target, "decisions")) == 9
    assert "snapshot.json" not in asked


@pytest.mark.parametrize(
    "case",
    ["meta unreadable", "database unreadable", "database missing", "sha256 mismatch"],
)
def test_unreadable_pair_is_a_failed_restore_not_a_fresh_book(
    isolated_env, monkeypatch, case
) -> None:
    source = isolated_env / "source"
    source.mkdir()
    db = _ledger(source / "ai_trader.db")
    persist.build_snapshot_file(db)
    files = {**_pair(source), "snapshot.json": _legacy_json(db)}
    fail: frozenset = frozenset()
    if case == "meta unreadable":
        fail = frozenset({"snapshot.meta.json"})
    elif case == "database unreadable":
        fail = frozenset({"snapshot.db.gz"})
    elif case == "database missing":
        del files["snapshot.db.gz"]
    else:
        files["snapshot.db.gz"] = files["snapshot.db.gz"] + b"tampered"
    asked = _serve(monkeypatch, files, fail=fail)
    target = isolated_env / "boot" / "ai_trader.db"
    result = restore_if_needed(target)
    assert result["kind"] == "restore_failed"
    assert result["restored"] is False
    assert not target.exists()
    # Never falls back to the older ledger when the newer one might exist.
    assert "snapshot.json" not in asked
    # And this process will not publish its temporary book.
    assert "could not be read" in persist.snapshot_problem(persist.build_snapshot_file(db))


def test_database_one_version_away_from_its_meta_is_still_restored(isolated_env, monkeypatch) -> None:
    """Two files behind a cache, or a publish that stopped between them."""
    source = isolated_env / "source"
    source.mkdir()
    db = _ledger(source / "ai_trader.db", decisions=5)
    persist.build_snapshot_file(db)
    stale_meta = (source / "snapshot.meta.json").read_bytes()
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO decisions (body) VALUES ('newer')")
    conn.commit()
    conn.close()
    persist.build_snapshot_file(db)
    files = {**_pair(source), "snapshot.meta.json": stale_meta}
    assert json.loads(stale_meta)["sha256"] != hashlib.sha256(files["snapshot.db.gz"]).hexdigest()
    _serve(monkeypatch, files)
    target = isolated_env / "boot" / "ai_trader.db"
    result = restore_if_needed(target)
    assert result["restored"] is True
    assert len(_rows(target, "decisions")) == 6
    assert [p.name for p in target.parent.iterdir()] == ["ai_trader.db"]


@pytest.mark.parametrize("damage", ["truncated", "not a ledger"])
def test_mismatched_database_that_is_not_a_sound_ledger_is_refused(
    isolated_env, monkeypatch, damage
) -> None:
    source = isolated_env / "source"
    source.mkdir()
    db = _ledger(source / "ai_trader.db", decisions=400)
    persist.build_snapshot_file(db)
    files = _pair(source)
    if damage == "truncated":
        files["snapshot.db.gz"] = files["snapshot.db.gz"][:-200]
    else:
        files["snapshot.db.gz"] = gzip.compress(b"SQLite format 3\x00" + b"\x00" * 4096)
    _serve(monkeypatch, files)
    target = isolated_env / "boot" / "ai_trader.db"
    assert restore_if_needed(target)["kind"] == "restore_failed"
    assert not target.exists()


def test_no_checkpoint_at_all_starts_an_ephemeral_book(isolated_env, monkeypatch) -> None:
    asked = _serve(monkeypatch, {})
    result = restore_if_needed(isolated_env / "boot" / "ai_trader.db")
    assert result["kind"] == "ephemeral"
    assert asked == ["snapshot.meta.json", "snapshot.json"]


def test_fetch_keeps_three_attempts_and_the_45_second_timeout(isolated_env, monkeypatch) -> None:
    assert persist.FETCH_ATTEMPTS == 3
    assert persist.FETCH_TIMEOUT_SECONDS == 45.0
    calls: list[str] = []

    def download(url: str, target: Path) -> int:
        calls.append(url)
        return 502

    monkeypatch.setattr(persist, "_download", download)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    with pytest.raises(persist.CheckpointReadError):
        persist.fetch_checkpoint()
    assert len(calls) == 3


def test_every_refusal_rule_applies_to_the_new_meta(isolated_env, monkeypatch) -> None:
    db = _ledger(isolated_env / "ai_trader.db")
    meta = persist.build_snapshot_file(db)
    state = dict(persist._state)

    monkeypatch.setattr(persist, "_state", dict(state, settled=False))
    assert "not finished" in persist.snapshot_problem(meta)
    monkeypatch.setattr(persist, "_state", dict(state, settled=True, kind="restore_failed"))
    assert "could not be read" in persist.snapshot_problem(meta)
    monkeypatch.setattr(persist, "_state", dict(state, settled=True, kind="github-checkpoint"))
    assert persist.snapshot_problem(meta) is None
    assert "live" in persist.snapshot_problem(dict(meta, live=True))
    assert "no ledger" in persist.snapshot_problem(dict(meta, sha256=None))
    assert "no ledger" in persist.snapshot_problem(dict(meta, size=0))
    assert "row counts" in persist.snapshot_problem(dict(meta, ledger_rows=None))
    assert "agent_life" in persist.snapshot_problem(
        dict(meta, ledger_rows=dict(meta["ledger_rows"], agent_life=0))
    )

    empty = isolated_env / "empty" / "ai_trader.db"
    empty.parent.mkdir()
    conn = sqlite3.connect(str(empty))
    conn.execute("CREATE TABLE decisions (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    assert "agent_life" in persist.snapshot_problem(persist.build_snapshot_file(empty))


def test_checkpoint_publishes_nothing_it_would_refuse(isolated_env, monkeypatch) -> None:
    db = _ledger(isolated_env / "ai_trader.db")
    pushed: list[dict] = []
    monkeypatch.setattr(persist, "_put_github", lambda meta, packed: pushed.append(meta) or True)

    monkeypatch.setattr(persist, "_state", dict(persist._state, settled=False))
    persist.checkpoint(db)
    assert pushed == []

    monkeypatch.setattr(
        persist, "_state", dict(persist._state, settled=True, kind="github-checkpoint")
    )
    meta = persist.checkpoint(db)
    assert [m["sha256"] for m in pushed] == [meta["sha256"]]
    assert "sql" not in meta
    assert not (isolated_env / "checkpoint.json").exists()


def test_checkpoint_pushes_the_database_before_its_meta(isolated_env, monkeypatch, settled) -> None:
    db = _ledger(isolated_env / "ai_trader.db")
    order: list[str] = []
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(
        persist, "_put_file", lambda name, content, headers: order.append(name) or True
    )
    persist.checkpoint(db)
    assert order == ["snapshot.db.gz", "snapshot.meta.json"]


def _workflow_validator(tmp: Path) -> str:
    """The Python the checkpoint workflow runs, pointed at ``tmp`` instead of /tmp."""
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/paper-checkpoint.yml").read_text()
    body = re.search(r"cat > /tmp/validate\.py <<'PY'\n(.*?)\n          PY\n", text, re.S).group(1)
    code = "\n".join(line[10:] for line in body.splitlines())
    return code.replace("/tmp/", f"{tmp}/")


def _run_validator(tmp: Path, branch: Path, meta: dict, packed: bytes, **env) -> subprocess.CompletedProcess:
    (tmp / "snapshot.meta.json").write_text(json.dumps(meta))
    (tmp / "snapshot.db.gz").write_bytes(packed)
    (tmp / "validate.py").write_text(_workflow_validator(tmp))
    return subprocess.run(
        [sys.executable, str(tmp / "validate.py")],
        cwd=str(branch),
        env={"WORKER": "https://worker.example", "PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
    )


def test_workflow_validator_applies_every_refusal_rule(isolated_env) -> None:
    tmp = isolated_env / "tmp"
    branch = isolated_env / "branch"
    source = isolated_env / "source"
    for d in (tmp, branch, source):
        d.mkdir()
    db = _ledger(source / "ai_trader.db", decisions=5, fills=2)
    meta = dict(persist.build_snapshot_file(db), publishable=True)
    packed = (source / "snapshot.db.gz").read_bytes()

    def refused(result, why: str) -> None:
        assert result.returncode != 0 and why in result.stderr, result.stderr
        assert not (branch / "snapshot.db.gz").exists()

    refused(_run_validator(tmp, branch, dict(meta, live=True), packed), "live trading")
    refused(_run_validator(tmp, branch, dict(meta, live_trading_allowed=True), packed), "live trading")
    refused(_run_validator(tmp, branch, dict(meta, publishable=False, reason="booting"), packed), "booting")
    refused(_run_validator(tmp, branch, dict(meta, sha256=None, size=0), packed), "empty ledger")
    refused(_run_validator(tmp, branch, meta, packed + b"x"), "does not match")

    bare = isolated_env / "bare"
    bare.mkdir()
    conn = sqlite3.connect(str(bare / "ai_trader.db"))
    conn.execute("CREATE TABLE decisions (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    bare_meta = dict(persist.build_snapshot_file(bare / "ai_trader.db"), publishable=True)
    refused(
        _run_validator(tmp, branch, bare_meta, (bare / "snapshot.db.gz").read_bytes()),
        "no agent_life row",
    )

    # Before the switch the stored counts live in url.json.
    (branch / "url.json").write_text(json.dumps({"ledger_rows": {"decisions": 6, "paper_fills": 2}}))
    refused(_run_validator(tmp, branch, meta, packed), "decisions would shrink from 6 to 5")
    (branch / "url.json").write_text(json.dumps({"ledger_rows": {"decisions": 5, "paper_fills": 3}}))
    refused(_run_validator(tmp, branch, meta, packed), "paper_fills would shrink from 3 to 2")

    # An intentional reset is allowed only with the manual input.
    ok = _run_validator(tmp, branch, meta, packed, ALLOW_RESET="true")
    assert ok.returncode == 0, ok.stderr
    assert (branch / "snapshot.db.gz").read_bytes() == packed
    stored = json.loads((branch / "snapshot.meta.json").read_text())
    assert stored["ledger_rows"] == {"agent_life": 1, "decisions": 5, "paper_fills": 2}
    assert stored["live"] is False and stored["live_trading_allowed"] is False
    assert "\n " not in (branch / "snapshot.meta.json").read_text()  # not indented
    assert "\n " not in (branch / "url.json").read_text()
    assert not (tmp / "snapshot.db").exists()

    # After the switch the stored meta is what a new snapshot is compared with.
    (branch / "url.json").unlink()
    (branch / "snapshot.meta.json").write_text(json.dumps(dict(stored, ledger_rows={"decisions": 9})))
    assert _run_validator(tmp, branch, meta, packed).returncode != 0
    (branch / "snapshot.meta.json").write_text(json.dumps(stored))
    assert _run_validator(tmp, branch, meta, packed).returncode == 0


def test_workflow_keeps_the_legacy_snapshot_and_commits_the_pair() -> None:
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/paper-checkpoint.yml").read_text()
    assert "git add snapshot.db.gz snapshot.meta.json url.json" in text
    assert "git rm" not in text
    assert "indent" not in text
    assert "/api/snapshot/meta" in text and "/api/snapshot.db.gz" in text


def test_snapshot_of_a_200mb_database_stays_under_64mb(isolated_env) -> None:
    """The memory guard. The old dump held a multiple of the database in memory."""
    import os

    db = isolated_env / "ai_trader.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(LEDGER_SCHEMA)
    conn.execute(
        "INSERT INTO agent_life (id, desired_running, paper_equity, survival_state)"
        " VALUES (1, 1, 100.0, 'HEALTHY')"
    )
    # Incompressible ledger rows, so the gzip stream is not trivially small.
    for _ in range(105):
        conn.executemany(
            "INSERT INTO decisions (body) VALUES (?)",
            [(os.urandom(500).hex(),) for _ in range(2000)],
        )
        conn.commit()
    conn.close()
    assert db.stat().st_size >= 200 * 1024 * 1024

    tracemalloc.start()
    try:
        before, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        meta = persist.build_snapshot_file(db)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert meta["ledger_rows"]["decisions"] == 210_000
    assert peak - before < 64 * 1024 * 1024, f"peak grew by {(peak - before) / 1e6:.1f} MB"


def test_restoring_a_large_legacy_snapshot_stays_under_64mb(isolated_env, monkeypatch) -> None:
    """The legacy fallback is streamed too: json.load on a 60 MB body is what crashed the host."""
    db = isolated_env / "ai_trader.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(LEDGER_SCHEMA)
    conn.execute("INSERT INTO agent_life (id, paper_equity) VALUES (1, 77.0)")
    conn.executemany(
        "INSERT INTO decisions (body) VALUES (?)", [("d" * 1000,) for _ in range(80_000)]
    )
    conn.commit()
    conn.close()
    legacy = isolated_env / "legacy.json"
    legacy.write_bytes(_legacy_json(db))
    assert legacy.stat().st_size > 80_000_000

    def download(url: str, target: Path) -> int:
        if not url.endswith("/snapshot.json"):
            return 404
        import shutil

        shutil.copyfile(legacy, target)
        return 200

    monkeypatch.setattr(persist, "_download", download)
    monkeypatch.setenv("PERSIST_RESTORE", "true")
    target = isolated_env / "boot" / "ai_trader.db"
    tracemalloc.start()
    try:
        before, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        result = restore_if_needed(target)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result["restored"] is True
    assert len(_rows(target, "decisions")) == 80_000
    assert peak - before < 64 * 1024 * 1024, f"peak grew by {(peak - before) / 1e6:.1f} MB"
