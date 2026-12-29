"""Self-check: chain verifies clean; direct row tamper breaks it."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from proofofwork import __version__
from proofofwork.core import budget
from proofofwork.interfaces.cli import main
from proofofwork.log import build_envelope, record, store, verify_chain, verify_log
from proofofwork.log.envelope import canonical
from proofofwork.types import Finding, Severity, Verdict
from proofofwork.types import TestResult as _TestResult  # alias: avoid pytest collecting it


def _verdict(passed: bool) -> Verdict:
    return Verdict(
        passed=passed,
        findings=[Finding(rule="deleted-test", severity=Severity.BLOCK, message="x")],
        tests=_TestResult(ran=True, passed=passed, coverage=91.5, framework="pytest"),
    )


def test_signed_envelope_includes_mixed_js_coverage():
    verdict = _verdict(True)
    verdict.tests.js_coverage = 83.0
    assert build_envelope("a" * 64, verdict)["predicate"]["js_coverage"] == 83.0


def test_invalid_coverage_is_normalized_in_signed_envelope(tmp_path):
    verdict = _verdict(False)
    verdict.tests.coverage = float("inf")
    verdict.tests.js_coverage = float("nan")
    envelope = build_envelope("a" * 64, verdict)
    decoded = json.loads(canonical(envelope), parse_constant=lambda value: 1 / 0)
    assert decoded["predicate"]["js_coverage"] is None
    assert decoded["predicate"]["coverage"] is None
    db = str(tmp_path / "log.db")
    record(envelope, db)
    assert verify_chain(db)


def test_legacy_nonfinite_signed_entry_still_verifies(tmp_path):
    db = str(tmp_path / "log.db")
    legacy = build_envelope("a" * 64, _verdict(True))
    legacy["predicate"]["coverage"] = float("nan")
    record(legacy, db)
    assert verify_chain(db)


def test_chain_verifies_then_tamper_breaks(tmp_path):
    db = str(tmp_path / "log.db")

    h1 = record(build_envelope("a" * 64, _verdict(True)), db)
    h2 = record(build_envelope("b" * 64, _verdict(False)), db)
    assert h1 != h2
    assert verify_chain(db) is True

    # Tamper: rewrite one row's envelope directly, bypassing record().
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE entries SET envelope_json=? WHERE id=1",
        ('{"_type":"tampered"}',),
    )
    conn.commit()
    conn.close()

    assert verify_chain(db) is False


def test_empty_db_true(tmp_path):
    db = str(tmp_path / "log.db")
    # Create the db + key without inserting rows.
    record(build_envelope("c" * 64, _verdict(True)), db)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM entries")
    conn.commit()
    conn.close()
    assert verify_chain(db) is True


def test_erased_log_is_not_intact(tmp_path):
    db = str(tmp_path / "log.db")
    record(build_envelope("c" * 64, _verdict(True)), db)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM entries")
    conn.commit()
    conn.close()
    assert verify_log(db) is False
    assert main(["verify-log", "--db", db]) == 1
    with pytest.raises(ValueError, match="new log"):
        record({}, db)


def test_legacy_policyless_envelope_and_new_policy_both_verify(tmp_path):
    db = str(tmp_path / "log.db")
    legacy = build_envelope("a" * 64, _verdict(True))
    del legacy["predicate"]["integrity_policy"]
    record(legacy, db)
    strict = _verdict(True)
    strict.integrity_policy = "strict"
    record(build_envelope("b" * 64, strict), db)
    assert verify_chain(db)


def test_tampering_signed_integrity_policy_breaks_verification(tmp_path):
    db = str(tmp_path / "log.db")
    strict = _verdict(True)
    strict.integrity_policy = "strict"
    envelope = build_envelope("a" * 64, strict)
    record(envelope, db)
    assert verify_chain(db)
    envelope["predicate"]["integrity_policy"] = "advisory"
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE entries SET envelope_json=?", (canonical(envelope).decode(),))
    assert not verify_chain(db)


def execute(db, sql, params=()):
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(sql, params).fetchall()


def test_legacy_hash_and_key_survive_upgrade(tmp_path):
    db = str(tmp_path / "log.db")
    key = Ed25519PrivateKey.generate()
    (tmp_path / "log.key").write_bytes(key.private_bytes_raw())
    (tmp_path / "log.pub").write_bytes(key.public_key().public_bytes_raw())
    execute(db, "CREATE TABLE entries(id INTEGER PRIMARY KEY, ts TEXT, prev_hash TEXT, "
                "entry_hash TEXT, envelope_json TEXT, head_sig TEXT)")
    execute(db, "PRAGMA journal_mode=WAL")
    prev, data = "0" * 64, canonical({"coverage": float("nan")})
    head = sha256(prev.encode() + data).hexdigest()
    execute(db, "INSERT INTO entries VALUES (1, 'legacy', ?, ?, ?, ?)",
            (prev, head, data.decode(), key.sign(head.encode()).hex()))
    assert verify_chain(db)
    record({}, db)
    assert verify_chain(db)
    assert execute(db, "SELECT prev_hash FROM entries WHERE id=2") == [(head,)]
    execute(db, "UPDATE entries SET ts='changed' WHERE id=2")
    assert not verify_chain(db)


@pytest.mark.parametrize("field,value", [
    ("ts", "changed"), ("head_sig", "00" * 64), ("entry_hash", None), ("envelope_json", "{}"),
])
def test_damaged_head_blocks_verification_and_append(tmp_path, field, value):
    db = str(tmp_path / "log.db")
    record({"value": 1}, db)
    execute(db, f"UPDATE entries SET {field}=?", (value,))
    assert main(["verify-log", "--db", db]) == 1
    with pytest.raises(ValueError, match="head"):
        record({}, db)
    assert execute(db, "SELECT count(*) FROM entries") == [(1,)]


def test_bad_signature_alone_breaks_verification(tmp_path):
    db = str(tmp_path / "log.db")
    record({}, db)
    execute(db, "UPDATE entries SET head_sig=?", ("00" * 64,))
    assert verify_chain(db) is False


def test_head_must_link_to_predecessor(tmp_path):
    db = str(tmp_path / "log.db")
    for _ in range(3):
        record({}, db)
    execute(db, "DELETE FROM entries WHERE id=2")
    with pytest.raises(ValueError, match="head"):
        record({}, db)


@pytest.mark.parametrize("name", ["log.key", "log.pub"])
@pytest.mark.parametrize("damage", ["missing", "different", "invalid"])
def test_existing_log_never_rekeys(tmp_path, name, damage):
    db = str(tmp_path / "log.db")
    record({}, db)
    key = tmp_path / name
    if damage == "missing":
        key.unlink()
    else:
        key.write_bytes(b"x" * 32 if damage == "different" else b"?")
    with pytest.raises(ValueError, match="new log"):
        record({}, db)
    assert key.exists() == (damage != "missing")
    assert execute(db, "SELECT count(*) FROM entries") == [(1,)]


@pytest.mark.parametrize("damage", ["db", "json", "public", "missing-public"])
def test_unreadable_log_is_a_tool_error(tmp_path, damage, capsys):
    db = tmp_path / "log.db"
    record({}, str(db))
    if damage == "db":
        db.write_bytes(b"broken")
    elif damage == "json":
        execute(db, "UPDATE entries SET envelope_json='{'")
    elif damage == "public":
        (tmp_path / "log.pub").write_bytes(b"bad")
    else:
        (tmp_path / "log.pub").unlink()
    assert main(["verify-log", "--db", str(db)]) == 3
    assert "cannot read" in capsys.readouterr().err.lower()


def test_verify_is_public_only_read_only_and_checks_external_head(tmp_path, monkeypatch):
    db = str(tmp_path / "hash #1.db")
    args = ["verify-log", "--db", db]
    assert main(args) == 1
    assert not list(tmp_path.iterdir())
    first, second = record({}, db), record({"next": True}, db)
    (tmp_path / "log.key").unlink()
    execute(db, "DELETE FROM entries WHERE id=2")
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    connect = sqlite3.connect

    def read_only(path, **kwargs):
        assert kwargs.get("uri") and "mode=ro" in path and "immutable=1" in path
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", read_only)
    assert main(args) == main([*args, "--expect-head", first]) == 0
    assert main([*args, "--expect-head", second]) == 1
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir()}


def test_verification_never_accepts_a_stale_wal_snapshot(tmp_path):
    db = str(tmp_path / "log.db")
    record({}, db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("DELETE FROM entries")
        conn.commit()
        assert main(["verify-log", "--db", db]) != 0


def test_concurrent_first_writers_share_one_chain(tmp_path):
    db = str(tmp_path / "log.db")
    with ThreadPoolExecutor(max_workers=6) as pool:
        heads = list(pool.map(lambda n: record({"n": n}, db), range(12)))
    assert len(set(heads)) == 12
    assert verify_chain(db)


def test_signed_replay_and_suite_evidence_is_bounded_and_excludes_output():
    v = _verdict(False)
    v.candidate_commit, v.comparison_commit = "candidate", "comparison"
    names = [str(i) for i in range(101)]
    v.replay = {"status": "regressed", "commit": "comparison", "runs": 3,
                    "changed_inputs": names, "regressions": names}
    v.tests.framework = "configured"
    v.tests.suite_base = "reviewed"
    v.tests.required_suites = v.tests.executed_suites = names
    v.tests.suites = [{"id": n, "outcome": "failed", "exit_code": 1, "raw": "private"} for n in names]
    p = build_envelope("subject", v)["predicate"]
    assert p["replay"] == {**v.replay, "changed_inputs": names[:100], "regressions": names[:100]}
    assert p["suites"] == [{"id": n, "outcome": "failed", "exit_code": 1} for n in names[:100]]
    assert p["required_suites"] == p["executed_suites"] == names[:100]
    assert p["suite_base"] == "reviewed" and p["framework"] == "configured"
    assert p["tool_version"] == __version__
    v.tests.suites[-1]["outcome"] = "passed"
    assert build_envelope("subject", v)["predicate"]["suites_sha256"] != p["suites_sha256"]
    for name in ("candidate_commit", "comparison_commit", "coverage_policy", "integrity_policy"):
        assert p[name] == v.as_dict()[name]


def test_both_keys_lost_or_replaced_cannot_restart_chain(tmp_path):
    db = str(tmp_path / "log.db")
    record({}, db)
    private, public = tmp_path / "log.key", tmp_path / "log.pub"
    private.unlink()
    public.unlink()
    with pytest.raises(ValueError, match="new log"):
        record({}, db)
    assert not private.exists() and not public.exists()
    other = Ed25519PrivateKey.generate()
    private.write_bytes(other.private_bytes_raw())
    public.write_bytes(other.public_key().public_bytes_raw())
    with pytest.raises(ValueError, match="new log"):
        record({}, db)


def test_append_checks_one_envelope_and_reports_a_malformed_head(tmp_path, monkeypatch):
    from proofofwork.log import store

    db = str(tmp_path / "log.db")
    for n in range(4):
        record({"n": n}, db)
    parsed = []
    loads = json.loads

    def track(payload):
        parsed.append(loads(payload))
        return parsed[-1]

    monkeypatch.setattr(store.json, "loads", track)
    record({}, db)
    assert parsed == [{"n": 3}]
    execute(db, "UPDATE entries SET envelope_json='{' WHERE id=5")
    with pytest.raises(ValueError, match="head"):
        record({}, db)


@pytest.mark.parametrize("keep_keys", [True, False])
def test_zero_length_log_is_erased(tmp_path, keep_keys):
    db = tmp_path / "log.db"
    record({}, str(db))
    db.write_bytes(b"")
    if not keep_keys:
        (tmp_path / "log.key").unlink()
        (tmp_path / "log.pub").unlink()
    assert main(["verify-log", "--db", str(db)]) == 1
    with pytest.raises(ValueError, match="new log"):
        record({}, str(db))


def test_first_run_that_stops_does_not_block_the_next_one(tmp_path, monkeypatch):
    db = str(tmp_path / "log.db")

    def stop():
        raise RuntimeError("out of time")

    with monkeypatch.context() as patch:
        patch.setattr(budget, "checkpoint", stop)
        with pytest.raises(RuntimeError):
            record({"a": 1}, db)
    assert not verify_log(db)  # nothing was recorded
    record({"a": 1}, db)
    assert verify_chain(db)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM entries")
    conn.close()
    with pytest.raises(ValueError, match="Empty evidence log"):
        record({"a": 1}, db)


@pytest.mark.parametrize("payload", ['{"a":2,"a":1}', '{"a": 1}'])
def test_entry_must_be_stored_as_it_was_signed(tmp_path, payload):
    db = str(tmp_path / "log.db")
    record({"a": 1}, db)
    execute(db, "UPDATE entries SET envelope_json=?", (payload,))
    assert verify_chain(db) is False


def test_pending_journal_is_seen_through_a_link(tmp_path):
    db, link = tmp_path / "real" / "log.db", tmp_path / "link" / "log.db"
    record({}, str(db))
    link.parent.mkdir()
    link.symlink_to(db)
    link.with_name("log.pub").symlink_to(db.with_name("log.pub"))
    assert verify_chain(str(link)) is True
    Path(str(db) + "-wal").write_bytes(b"pending")
    assert verify_chain(str(link)) is None and verify_chain(str(db)) is None


def test_parallel_first_writers_of_separate_logs_share_one_key(tmp_path):
    for attempt in range(10):
        folder = tmp_path / str(attempt)
        logs = [str(folder / f"{n}.db") for n in range(8)]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda db: record({}, db), logs))
        assert all(verify_chain(db) for db in logs)
        assert not list(folder.glob("log.*.*"))  # no temporary key files stay behind


@pytest.mark.parametrize("name", ["log.key", "log.pub"])
def test_first_run_that_stops_between_the_keys_can_be_repeated(tmp_path, monkeypatch, name):
    db = str(tmp_path / "log.db")
    publish = store._publish

    def stop(path, *args):
        if path.name == name:
            raise KeyboardInterrupt
        publish(path, *args)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_publish", stop)
        with pytest.raises(KeyboardInterrupt):
            record({}, db)
    record({}, db)
    assert verify_chain(db)
