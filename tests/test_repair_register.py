"""Acceptance tests for repair-register items SEC-015 and SEC-030..034.

Author: Aziel Eliab.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from azieltether.chain import Chain
from azieltether.item import Item
from azieltether.protocol import serve_payload
from azieltether.store import Store
from azieltether.wires import GATE_DWELL_S, cite_ok, pull_request

ROOT = Path(__file__).resolve().parents[1]
TARBALL = ROOT / "workers" / "download-tracker" / "public" / "azieltether-0.1.0.tar.gz"
INSTALLER = ROOT / "install.sh"
WORKER_INDEX = ROOT / "workers" / "download-tracker" / "src" / "index.js"
NODE = "n" * 64


def _run_installer(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    merged.pop("AZIELTETHER_SHA256", None)
    merged.update(env)
    return subprocess.run(
        ["bash", str(INSTALLER)],
        cwd=ROOT,
        env=merged,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_sec_015_checksum_before_execution(tmp_path: Path) -> None:
    """Tampered download is rejected; the exact artifact digest is identifiable."""
    digest = hashlib.sha256(TARBALL.read_bytes()).hexdigest()
    assert digest in INSTALLER.read_text(encoding="utf-8")
    assert digest in WORKER_INDEX.read_text(encoding="utf-8")

    tampered = tmp_path / "azieltether-0.1.0.tar.gz"
    tampered.write_bytes(b"not-the-release-tarball")
    rejected = _run_installer(
        {
            "AZIELTETHER_VERIFY_ONLY": "1",
            "AZIELTETHER_VERIFY_FILE": str(tampered),
            "AZIELTETHER_HOME": str(tmp_path / "home"),
            "AZIELTETHER_HOME_HOST": "http://127.0.0.1:9",
        }
    )
    assert rejected.returncode != 0
    combined = rejected.stdout + rejected.stderr
    assert "checksum mismatch" in combined.lower()
    assert "Installed" not in combined
    assert not list((tmp_path / "home").glob("azieltether-*"))

    exact = tmp_path / "exact.tar.gz"
    exact.write_bytes(TARBALL.read_bytes())
    accepted = _run_installer(
        {
            "AZIELTETHER_VERIFY_ONLY": "1",
            "AZIELTETHER_VERIFY_FILE": str(exact),
            "AZIELTETHER_HOME": str(tmp_path / "exact-home"),
            "AZIELTETHER_HOME_HOST": "http://127.0.0.1:9",
        }
    )
    assert accepted.returncode == 0, accepted.stderr
    assert digest in accepted.stdout
    assert "Installed" not in accepted.stdout


def test_sec_030_foreign_lockset_refuses_without_disclosure(tmp_path: Path) -> None:
    st = Store(tmp_path / "home")
    item = st.chain().append("desk-secret", node_id=st.node_id(), created_at="2026-09-04T00:00:00Z")
    lock = st.seal_lockset()
    foreign = "ab" * 32
    assert foreign != lock["hash"]
    pull = pull_request(cite=item.hash, lockset=foreign, want=[item.hash])
    served = serve_payload(st, pull)
    assert served["ok"] is False
    assert served["code"] == "WIRES-LOCKSET-MISMATCH"
    assert served["items"] == []
    blob = json.dumps(served)
    assert item.hash not in blob
    assert "desk-secret" not in blob
    assert lock["hash"] not in blob


def test_sec_031_payload_uses_measured_dwell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr("azieltether.protocol.time.time", lambda: clock["now"])
    st = Store(tmp_path / "home")
    item = st.chain().append("measured", node_id=st.node_id(), created_at="2026-09-04T00:00:00Z")
    lock = st.seal_lockset()
    pull = pull_request(cite=item.hash, lockset=str(lock["hash"]), want=[item.hash])
    # Caller-supplied elapsed values must not count as dwell.
    pull["cited_at"] = 0
    pull["now"] = clock["now"] + 10_000
    pull["dwell_s"] = 0

    early = serve_payload(st, pull)
    assert early["ok"] is False
    assert early["items"] == []
    assert early["dwell"]["class"] == "early"

    clock["now"] -= 5
    reversed_clock = serve_payload(st, pull)
    assert reversed_clock["ok"] is False
    assert reversed_clock["items"] == []
    assert reversed_clock["dwell"]["class"] == "clock-reversed"

    cite_path = st.home / "payload-cites.json"
    cite_path.write_text('{"cites": {"bad": {"cited_at": "nope"}}}\n', encoding="utf-8")
    # Uncertainty is a corrupt stamp for this authorized cite, not a caller clock.
    key = f"{item.hash}:{lock['hash']}"
    doc = {"cites": {key: {"cited_at": "nope"}}, "author": "Aziel Eliab"}
    cite_path.write_text(json.dumps(doc), encoding="utf-8")
    uncertain = serve_payload(st, pull)
    assert uncertain["ok"] is False
    assert uncertain["items"] == []
    assert uncertain["dwell"]["class"] == "uncertain"

    clock["now"] = 1_700_000_000.0 + GATE_DWELL_S
    doc = {"cites": {key: {"cited_at": 1_700_000_000.0}}, "author": "Aziel Eliab"}
    cite_path.write_text(json.dumps(doc), encoding="utf-8")
    ready = serve_payload(st, pull)
    assert ready["ok"] is True
    assert ready["dwell"]["class"] == "valid"
    assert ready["items"][0]["hash"] == item.hash


def test_sec_032_invalid_graph_is_not_appended(tmp_path: Path) -> None:
    path = tmp_path / "q.jsonl"
    chain = Chain.genesis(
        path,
        payload="parent",
        node_id=NODE,
        created_at="2026-09-04T00:00:00Z",
    )
    before = path.read_bytes()
    orphan = Item.create(
        payload="orphan",
        prev_hash="f" * 64,
        node_id=NODE,
        created_at="2026-09-04T00:01:00Z",
    )
    refused = chain.merge([orphan.as_dict()])
    assert refused["added"] == 0
    assert refused["ok"] is False
    assert refused["code"] == "CHAIN-QUARANTINE"
    assert path.read_bytes() == before
    assert len(chain) == 1
    assert orphan.hash not in path.read_text(encoding="utf-8")

    good = Item.create(
        payload="child",
        prev_hash=chain[0].hash,
        node_id=NODE,
        created_at="2026-09-04T00:02:00Z",
    )
    tampered = dict(good.as_dict())
    tampered["payload"] = "tampered-batch"
    malformed = chain.merge([good.as_dict(), tampered])
    assert malformed["added"] == 0
    assert malformed["ok"] is False
    assert malformed["code"] == "CHAIN-QUARANTINE"
    assert path.read_bytes() == before
    assert len(chain) == 1
    assert chain.verify().ok


def _append_worker(root: str, path: str, payload: str) -> None:
    import sys

    sys.path.insert(0, root)
    from azieltether.chain import Chain

    Chain.load(path).append(payload, node_id=NODE, created_at="2026-09-04T00:05:00Z")


def _state_worker(root: str, home: str, marker: str) -> None:
    import sys

    sys.path.insert(0, root)
    from azieltether.store import Store

    Store(home).write_state({"marker": marker, "pad": "z" * 400})


def test_sec_033_lock_atomic_metadata_and_fsync(tmp_path: Path) -> None:
    import multiprocessing

    path = tmp_path / "q.jsonl"
    chain = Chain.genesis(
        path,
        payload="parent",
        node_id=NODE,
        created_at="2026-09-04T00:00:00Z",
    )
    good = path.read_bytes()
    path.write_bytes(good + b'{"hash": "partial')
    loaded = Chain.load(path)
    assert len(loaded) == 1
    assert loaded.verify().ok
    loaded.append("next", node_id=NODE, created_at="2026-09-04T00:01:00Z")
    text = path.read_text(encoding="utf-8")
    assert "partial" not in text
    assert text.endswith("\n")
    assert loaded.verify().ok
    assert len(Chain.load(path)) == 2

    ctx = multiprocessing.get_context("spawn")
    procs = [
        ctx.Process(target=_append_worker, args=(str(ROOT), str(path), f"parallel-{i}"))
        for i in range(4)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(30)
        assert proc.exitcode == 0
    recovered = Chain.load(path)
    assert recovered.verify().ok
    assert len(recovered) == 6

    home = tmp_path / "home"
    st = Store(home)
    st.write_state({"marker": "kept"})
    st.state_path.write_text('{"marker": "tru', encoding="utf-8")
    again = Store(home)
    assert again.state().get("marker") != "tru"
    quarantined = sorted(home.glob("state.json.quarantine*"))
    assert quarantined
    assert quarantined[0].read_text(encoding="utf-8").startswith('{"marker": "tru')
    writers = [
        ctx.Process(target=_state_worker, args=(str(ROOT), str(home), f"m{i}"))
        for i in range(4)
    ]
    for proc in writers:
        proc.start()
    for proc in writers:
        proc.join(30)
        assert proc.exitcode == 0
    raw = again.state_path.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    assert parsed["marker"] in {f"m{i}" for i in range(4)}
    assert len(parsed["pad"]) == 400


def test_sec_034_citation_requires_authority(tmp_path: Path) -> None:
    assert cite_ok("a" * 64, "b" * 64) is False
    assert (
        cite_ok(
            "a" * 64,
            "b" * 64,
            trusted_lockset="b" * 64,
            known_cites=["a" * 64],
        )
        is True
    )
    assert (
        cite_ok(
            "a" * 64,
            "c" * 64,
            trusted_lockset="b" * 64,
            known_cites=["a" * 64],
        )
        is False
    )
    assert (
        cite_ok(
            "d" * 64,
            "b" * 64,
            trusted_lockset="b" * 64,
            known_cites=["a" * 64],
        )
        is False
    )

    st = Store(tmp_path / "home")
    item = st.chain().append("kept", node_id=st.node_id(), created_at="2026-09-04T00:00:00Z")
    lock = st.seal_lockset()
    pull = pull_request(cite="c" * 64, lockset=str(lock["hash"]), want=[item.hash])
    served = serve_payload(st, pull)
    assert served["ok"] is False
    assert served["code"] == "WIRES-CITE-UNAUTHORIZED"
    assert served["items"] == []
    blob = json.dumps(served)
    assert item.hash not in blob
    assert "kept" not in blob

    from azieltether.protocol import reheal

    child = Item.create(
        payload="trusted",
        prev_hash=item.hash,
        node_id=st.node_id(),
        created_at="2026-09-04T00:01:00Z",
    )
    unauthorized = reheal(
        st,
        cite=item.hash,
        lockset="d" * 64,
        incoming=[child.as_dict()],
    )
    assert unauthorized["reheal"]["code"] != "REHEAL-TRUSTED-PULL"
    assert unauthorized["merge"]["added"] == 0
    assert len(st.chain()) == 1
