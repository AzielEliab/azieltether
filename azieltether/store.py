"""On-disk node home for AzielTether.

Default: ``~/.azieltether`` (override ``AZIELTETHER_HOME``).

    node.json     local node identity
    queue.jsonl   append-only DAG
    tips.json     lattice tips per surface
    peers.json    peer URLs for sync-when-down
    state.json    last pulse / mode
    copies/       multiplied cold copies (COLD-COPY SURVIVAL)
    shelf/        last sealed cold-shelf (COLD-SHELF-TETHER)
    shelf-urls.json operator non-CF mirror URLs
    plane-b.json  Plane B alternate-shelf URL + hash-verify
    plane-c-attest.json USB tip-pack operator attest (after sha256sum -c)
    isolated.json peers ended by equivocation
    lockset.json  sealed tip lockset

Author: Aziel Eliab.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from azieltether.canon import sha256_hex
from azieltether.chain import Chain, atomic_write_bytes, atomic_write_text, exclusive_file_lock
from azieltether.item import utc_now
from azieltether.survival import MIN_COLD_COPIES, multiply_cold_copies

HOME_ENV = "AZIELTETHER_HOME"
DEFAULT_DIRNAME = ".azieltether"


def default_home() -> Path:
    env = os.environ.get(HOME_ENV, "").strip()
    if env:
        return Path(env)
    return Path.home() / DEFAULT_DIRNAME


class Store:
    def __init__(self, home: str | Path | None = None) -> None:
        self.home = Path(home) if home is not None else default_home()
        self.home.mkdir(parents=True, exist_ok=True)

    @property
    def node_path(self) -> Path:
        return self.home / "node.json"

    @property
    def queue_path(self) -> Path:
        return self.home / "queue.jsonl"

    @property
    def tips_path(self) -> Path:
        return self.home / "tips.json"

    @property
    def peers_path(self) -> Path:
        return self.home / "peers.json"

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    @property
    def copies_dir(self) -> Path:
        return self.home / "copies"

    @property
    def shelf_dir(self) -> Path:
        return self.home / "shelf"

    @property
    def shelf_urls_path(self) -> Path:
        return self.home / "shelf-urls.json"

    @property
    def isolated_path(self) -> Path:
        return self.home / "isolated.json"

    @property
    def lockset_path(self) -> Path:
        return self.home / "lockset.json"

    def _lock(self):
        return exclusive_file_lock(self.home / ".store.lock")

    def _read_json_unlocked(self, path: Path, fallback: Any) -> Any:
        if not path.is_file():
            return fallback
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            self._quarantine_unlocked(path)
            return fallback

    def _write_json_unlocked(self, path: Path, payload: Any) -> None:
        text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        atomic_write_text(path, text)

    def _quarantine_unlocked(self, path: Path) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            return
        dest = path.with_name(path.name + ".quarantine")
        if dest.exists():
            stamp = utc_now().replace("-", "").replace(":", "")
            dest = path.with_name(f"{path.name}.quarantine-{stamp}")
        try:
            atomic_write_bytes(dest, data)
            path.unlink()
        except OSError:
            return

    def _read_json(self, path: Path, fallback: Any) -> Any:
        with self._lock():
            return self._read_json_unlocked(path, fallback)

    def _write_json(self, path: Path, payload: Any) -> None:
        with self._lock():
            self._write_json_unlocked(path, payload)

    def node_id(self) -> str:
        with self._lock():
            rec = self._read_json_unlocked(self.node_path, {})
            if isinstance(rec, dict) and rec.get("node_id"):
                return str(rec["node_id"])
            seed = uuid.uuid4().hex + utc_now()
            node_id = sha256_hex("azieltether-node:" + seed)
            rec = {
                "product": "azieltether",
                "author": "Aziel Eliab",
                "node_id": node_id,
                "created_at": utc_now(),
            }
            self._write_json_unlocked(self.node_path, rec)
            return node_id

    def node_record(self) -> dict[str, Any]:
        self.node_id()
        rec = self._read_json(self.node_path, {})
        return rec if isinstance(rec, dict) else {}

    def chain(self) -> Chain:
        return Chain.load(self.queue_path)

    def peers(self) -> list[str]:
        rec = self._read_json(self.peers_path, {"peers": []})
        if isinstance(rec, dict):
            peers = rec.get("peers") or []
            return [str(p).rstrip("/") for p in peers if str(p).strip()]
        if isinstance(rec, list):
            return [str(p).rstrip("/") for p in rec if str(p).strip()]
        return []

    def set_peers(self, peers: list[str]) -> list[str]:
        clean = [str(p).rstrip("/") for p in peers if str(p).strip()]
        self._write_json(self.peers_path, {"peers": clean, "author": "Aziel Eliab"})
        return clean

    def add_peer(self, url: str) -> list[str]:
        peers = self.peers()
        url = url.rstrip("/")
        if url and url not in peers:
            peers.append(url)
        return self.set_peers(peers)

    def tips(self) -> dict[str, Any]:
        rec = self._read_json(self.tips_path, {"surfaces": {}})
        return rec if isinstance(rec, dict) else {"surfaces": {}}

    def write_tips(self, tips: dict[str, Any]) -> None:
        tips = dict(tips)
        tips.setdefault("author", "Aziel Eliab")
        tips.setdefault("product", "azieltether")
        self._write_json(self.tips_path, tips)

    def state(self) -> dict[str, Any]:
        rec = self._read_json(self.state_path, {})
        return rec if isinstance(rec, dict) else {}

    def write_state(self, state: dict[str, Any]) -> None:
        state = dict(state)
        state.setdefault("author", "Aziel Eliab")
        state["updated_at"] = utc_now()
        self._write_json(self.state_path, state)

    @property
    def payload_cites_path(self) -> Path:
        return self.home / "payload-cites.json"

    def observe_payload_cite(self, cite: str, lockset: str, *, now: float) -> dict[str, Any]:
        """Record the first trusted observation of a cite. Do not move it.

        A stored stamp that is not a finite number is uncertain. It is not
        replaced, so a corrupt file cannot become a fresh dwell clock.
        """
        key = f"{cite}:{lockset}"
        with self._lock():
            rec = self._read_json_unlocked(self.payload_cites_path, {"cites": {}})
            if not isinstance(rec, dict):
                rec = {"cites": {}}
            cites = rec.get("cites")
            if not isinstance(cites, dict):
                cites = {}
                rec["cites"] = cites
            current = cites.get(key)
            if isinstance(current, dict) and "cited_at" in current:
                cited = current.get("cited_at")
                if isinstance(cited, bool) or not isinstance(cited, (int, float)):
                    return {"status": "uncertain", "cited_at": None}
                cited_f = float(cited)
                if cited_f != cited_f or cited_f in (float("inf"), float("-inf")):
                    return {"status": "uncertain", "cited_at": None}
                return {"status": "stored", "cited_at": cited_f}
            if not isinstance(now, (int, float)) or isinstance(now, bool):
                return {"status": "uncertain", "cited_at": None}
            now_f = float(now)
            if now_f != now_f or now_f in (float("inf"), float("-inf")):
                return {"status": "uncertain", "cited_at": None}
            cites[key] = {"cited_at": now_f}
            rec["author"] = "Aziel Eliab"
            rec["cites"] = cites
            self._write_json_unlocked(self.payload_cites_path, rec)
            return {"status": "recorded", "cited_at": now_f}

    def isolated_peers(self) -> list[str]:
        rec = self._read_json(self.isolated_path, {"peers": []})
        if isinstance(rec, dict):
            peers = rec.get("peers") or []
            return [str(p) for p in peers if str(p).strip()]
        return []

    def isolate_peer(self, node_id: str, *, reason: str = "WIRES-EQUIVOCATION") -> list[str]:
        peers = self.isolated_peers()
        if node_id and node_id not in peers:
            peers.append(node_id)
        self._write_json(
            self.isolated_path,
            {
                "peers": peers,
                "reason": reason,
                "author": "Aziel Eliab",
                "updated_at": utc_now(),
            },
        )
        return peers

    def is_isolated(self, node_id: str) -> bool:
        return node_id in self.isolated_peers()

    def lockset(self) -> dict[str, Any]:
        rec = self._read_json(self.lockset_path, {})
        return rec if isinstance(rec, dict) else {}

    def write_lockset(self, lockset: dict[str, Any]) -> None:
        rec = dict(lockset)
        rec.setdefault("author", "Aziel Eliab")
        rec.setdefault("sealed", True)
        self._write_json(self.lockset_path, rec)

    def seal_lockset(self) -> dict[str, Any]:
        from azieltether.wires import mint_lockset

        rec = mint_lockset(self.chain().tip_hashes(), node_id=self.node_id())
        self.write_lockset(rec)
        return rec

    def shelf_urls(self) -> list[str]:
        rec = self._read_json(self.shelf_urls_path, {"urls": []})
        if isinstance(rec, dict):
            urls = rec.get("urls") or rec.get("peers") or []
            return [str(u).rstrip("/") for u in urls if str(u).strip()]
        if isinstance(rec, list):
            return [str(u).rstrip("/") for u in rec if str(u).strip()]
        return []

    def set_shelf_urls(self, urls: list[str]) -> list[str]:
        clean = [str(u).rstrip("/") for u in urls if str(u).strip()]
        self._write_json(
            self.shelf_urls_path,
            {"urls": clean, "author": "Aziel Eliab", "person_id": "https://www.azieleliab.com/#aziel"},
        )
        return clean

    def add_shelf_url(self, url: str) -> list[str]:
        urls = self.shelf_urls()
        url = url.rstrip("/")
        if url and url not in urls:
            urls.append(url)
        return self.set_shelf_urls(urls)

    @property
    def zenodo_path(self) -> Path:
        return self.home / "zenodo.json"

    @property
    def plane_b_path(self) -> Path:
        return self.home / "plane-b.json"

    @property
    def plane_c_attest_path(self) -> Path:
        return self.home / "plane-c-attest.json"

    def zenodo(self) -> dict[str, Any]:
        """Heritage file. Zenodo is IP-banned — never LIVE."""
        rec = self._read_json(self.zenodo_path, {})
        if not isinstance(rec, dict):
            return {}
        rec = dict(rec)
        rec["zenodo_dead"] = True
        rec["doi_live"] = False
        return rec

    def set_zenodo(self, *, doi: str | None = None, url: str | None = None) -> dict[str, Any]:
        """Heritage persist. Caller must refuse invented DOIs. Never marks LIVE."""
        rec = self.zenodo()
        if doi is not None:
            rec["doi"] = str(doi).strip()
        if url is not None:
            rec["url"] = str(url).strip()
        rec["author"] = "Aziel Eliab"
        rec["person_id"] = "https://www.azieleliab.com/#aziel"
        rec["plane"] = "B"
        rec["zenodo_dead"] = True
        rec["doi_live"] = False
        rec["slot_until_doi_live"] = True
        self._write_json(self.zenodo_path, rec)
        return rec

    def plane_b(self) -> dict[str, Any]:
        rec = self._read_json(self.plane_b_path, {})
        if isinstance(rec, dict) and rec:
            return rec
        old = self.zenodo()
        if old.get("url") or old.get("doi"):
            return {
                "url": old.get("url") or "",
                "doi": old.get("doi") or "",
                "verified": False,
                "zenodo_dead": True,
                "author": "Aziel Eliab",
            }
        return rec if isinstance(rec, dict) else {}

    def set_plane_b(
        self,
        *,
        url: str | None = None,
        sha256: str | None = None,
        verified: bool | None = None,
    ) -> dict[str, Any]:
        rec = self.plane_b()
        if url is not None:
            rec["url"] = str(url).strip()
        if sha256 is not None:
            rec["sha256"] = str(sha256).strip().lower()
        if verified is not None:
            rec["verified"] = bool(verified)
        rec["author"] = "Aziel Eliab"
        rec["person_id"] = "https://www.azieleliab.com/#aziel"
        rec["plane"] = "B"
        rec["zenodo_dead"] = True
        rec["doi_live"] = False
        self._write_json(self.plane_b_path, rec)
        return rec

    def plane_c_attest(self) -> dict[str, Any]:
        rec = self._read_json(self.plane_c_attest_path, {})
        return rec if isinstance(rec, dict) else {}

    def set_plane_c_attest(self, payload: dict[str, Any]) -> dict[str, Any]:
        rec = dict(payload)
        rec.setdefault("author", "Aziel Eliab")
        rec.setdefault("person_id", "https://www.azieleliab.com/#aziel")
        rec.setdefault("plane", "C")
        rec["updated_at"] = utc_now()
        self._write_json(self.plane_c_attest_path, rec)
        return rec

    def multiply_copies(self, n: int = MIN_COLD_COPIES) -> dict[str, Any]:
        """Seal every verified item into N local cold-copy slots."""
        chain = self.chain()
        result = chain.verify()
        if not result.ok:
            return {"ok": False, "code": "SURVIVAL-POISON-REFUSED", "copies": 0}
        last: dict[str, Any] = {"ok": True, "copies": [], "count": 0}
        for item in chain.items:
            last = multiply_cold_copies(item, self.copies_dir, n=n)
        return last
