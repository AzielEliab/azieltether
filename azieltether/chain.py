"""DAG store for AzielTether items.

Linear sibling queues (AZ-CLCE) and native dual-chain DAGs both verify
here. Two children of one ``prev_hash`` are a dual-chain. Do not pick a
winner.

Author: Aziel Eliab.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Iterable, Mapping, Sequence

from azieltether.canon import GENESIS_PREV_HASH, canonical_json, digest_mapping, require_hex64
from azieltether.errors import AppendOnlyError, ChainError, ItemError
from azieltether.item import Item
from azieltether.wires import hash_holds

GENESIS_PREV_HASH = GENESIS_PREV_HASH


def _fsync_dir(directory: Path) -> None:
    try:
        dirfd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dirfd)
    except OSError:
        pass
    finally:
        os.close(dirfd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` after fsync. Readers see the old or new file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    closed = False
    try:
        _write_all(fd, data)
        os.fsync(fd)
        os.close(fd)
        closed = True
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except Exception:
        if not closed:
            os.close(fd)
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


@contextmanager
def exclusive_file_lock(lock_path: Path):
    """Cross-process exclusive lock. One file description per acquisition."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _split_committed(raw: bytes) -> tuple[bytes, bytes]:
    """Split a JSONL log into committed lines and an uncommitted tail.

    A trailing record without a newline is committed only when it parses
    as a full item. A partial write is the tail and is not trusted.
    """
    if not raw:
        return b"", b""
    if raw.endswith(b"\n"):
        return raw, b""
    cut = raw.rfind(b"\n")
    head = raw[: cut + 1] if cut >= 0 else b""
    tail = raw[len(head) :]
    try:
        parsed = json.loads(tail.decode("utf-8"))
        Item.from_mapping(parsed)
    except (UnicodeError, json.JSONDecodeError, ItemError, TypeError, ValueError):
        return head, tail
    if not tail.endswith(b"\n"):
        tail += b"\n"
    return head + tail, b""


def _items_from_committed(raw: bytes) -> list[Item]:
    items: list[Item] = []
    if not raw:
        return items
    for line in raw.decode("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        items.append(Item.from_mapping(json.loads(line)))
    return items


@dataclass(frozen=True)
class DualFork:
    """Same prev_hash, two or more distinct child hashes. No winner."""

    prev_hash: str
    child_hashes: tuple[str, ...]


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    items: int
    errors: tuple[str, ...]
    tip_hashes: tuple[str, ...]
    first_hash: str | None
    last_hash: str | None
    dual_chain: tuple[DualFork, ...]


def detect_dual_chain(items: Sequence[Mapping[str, Any] | Item]) -> list[DualFork]:
    """Return forks: more than one distinct hash sharing one prev_hash."""
    by_prev: dict[str, list[str]] = {}
    for raw in items:
        data = raw.as_dict() if isinstance(raw, Item) else dict(raw)
        prev = str(data.get("prev_hash") or "")
        digest = str(data.get("hash") or "")
        if not prev or not digest:
            continue
        by_prev.setdefault(prev, [])
        if digest not in by_prev[prev]:
            by_prev[prev].append(digest)
    forks: list[DualFork] = []
    for prev, children in by_prev.items():
        if len(children) > 1:
            forks.append(DualFork(prev_hash=prev, child_hashes=tuple(children)))
    return forks


def _as_dict(item: Mapping[str, Any] | Item) -> dict[str, Any]:
    return item.as_dict() if isinstance(item, Item) else dict(item)


def verify_items(
    items: Sequence[Mapping[str, Any] | Item],
    *,
    votes_for: int = 0,
) -> VerifyResult:
    """Verify hashes and prev links as a DAG. Forks are allowed.

    Hash is absolute: ``votes_for`` cannot flip a broken digest to ok.
    """
    errors: list[str] = []
    known: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for idx, raw in enumerate(items):
        data = _as_dict(raw)
        digest = data.get("hash")
        if not digest:
            errors.append(f"item {idx}: missing hash")
            continue
        try:
            require_hex64("hash", digest)
        except ValueError as exc:
            errors.append(f"item {idx}: {exc}")
            continue
        digest_ok = digest_mapping(data) == digest
        if not hash_holds(digest_ok=digest_ok, votes_for=votes_for):
            errors.append(f"item {idx}: hash mismatch")
        prev = str(data.get("prev_hash") or "")
        if prev != GENESIS_PREV_HASH and prev not in known:
            # prev may appear later in a harvested merge; note only if never seen
            data["_pending_prev"] = prev
        known[str(digest)] = data
        order.append(str(digest))
    for digest, data in known.items():
        prev = str(data.get("prev_hash") or "")
        if prev != GENESIS_PREV_HASH and prev not in known:
            errors.append(f"{digest[:12]}: prev_hash not in store")
    forks = detect_dual_chain(list(known.values()))
    used_as_prev = {str(v.get("prev_hash") or "") for v in known.values()}
    heads = [h for h in known if h not in used_as_prev]
    tip_hashes = tuple(heads) if heads else ((order[-1],) if order else ())
    first = order[0] if order else None
    last = order[-1] if order else None
    return VerifyResult(
        ok=not errors,
        items=len(known),
        errors=tuple(errors),
        tip_hashes=tip_hashes,
        first_hash=first,
        last_hash=last,
        dual_chain=tuple(forks),
    )


class Chain:
    """Append-only JSONL DAG. Edits raise AppendOnlyError."""

    def __init__(self, path: str | Path, items: list[Item] | None = None) -> None:
        self.path = Path(path)
        self._items: list[Item] = list(items or [])

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[Item]:
        return iter(self._items)

    def __getitem__(self, idx: int) -> Item:
        return self._items[idx]

    @property
    def items(self) -> list[Item]:
        return list(self._items)

    def hashes(self) -> set[str]:
        return {item.hash for item in self._items}

    def tip_hashes(self) -> list[str]:
        return list(verify_items(self._items).tip_hashes)

    def last_hash(self) -> str:
        if not self._items:
            return GENESIS_PREV_HASH
        return self._items[-1].hash

    def last_good_tip(self) -> str | None:
        """Own last verified prefix tip. Poison stops the walk (fail-closed)."""
        from azieltether.reheal import last_good_tip as _last_good

        return _last_good([item.as_dict() for item in self._items])

    def _lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    def _reload_from_disk(self) -> None:
        raw = self.path.read_bytes() if self.path.is_file() else b""
        committed, _tail = _split_committed(raw)
        self._items = _items_from_committed(committed)

    def _commit_new_items_unlocked(self, items: list[Item]) -> None:
        """Commit new lines only after the caller has verified the candidate.

        Committed lines are copied intact. A partial tail is not a record:
        it is set aside and left out of the trusted log.
        """
        raw = self.path.read_bytes() if self.path.is_file() else b""
        committed, tail = _split_committed(raw)
        if tail:
            atomic_write_bytes(self.path.with_name(self.path.name + ".tail-quarantine"), tail)
        extra = b"".join((canonical_json(item.as_dict()) + "\n").encode("utf-8") for item in items)
        atomic_write_bytes(self.path, committed + extra)
        self._items = _items_from_committed(committed + extra)

    def append_item(self, item: Item) -> Item:
        with exclusive_file_lock(self._lock_path()):
            self._reload_from_disk()
            if item.hash in self.hashes():
                return item
            self._commit_new_items_unlocked([item])
            return item

    def append(
        self,
        payload: str,
        *,
        node_id: str,
        kind: str = "work",
        scope: str = "azieltether",
        prev_hash: str | None = None,
        created_at: str | None = None,
        extras: Mapping[str, Any] | None = None,
    ) -> Item:
        with exclusive_file_lock(self._lock_path()):
            self._reload_from_disk()
            prev = prev_hash if prev_hash is not None else self.last_hash()
            item = Item.create(
                payload=payload,
                prev_hash=prev,
                node_id=node_id,
                kind=kind,
                scope=scope,
                created_at=created_at,
                extras=extras,
            )
            if item.hash in self.hashes():
                return item
            self._commit_new_items_unlocked([item])
            return item

    def children_of(self, prev_hash: str) -> list[str]:
        return [item.hash for item in self._items if item.prev_hash == prev_hash]

    def merge(
        self,
        incoming: Iterable[Mapping[str, Any] | Item],
        *,
        operator: bool = True,
        cite: str | None = None,
        lockset: str | None = None,
    ) -> dict[str, Any]:
        """Union by hash. Dual-chain on same-prev conflict. Never rewrite.

        The candidate graph is verified before any line is committed. An
        invalid parent or a malformed batch is quarantined and leaves the
        trusted chain unchanged. Operator / reconcile may introduce a fork.
        A peer merge without cite+lockset refuses auto-splice.
        """
        from azieltether.wires import cite_ok, partition_rejoin

        parsed: list[Item] = []
        for raw in incoming:
            try:
                parsed.append(raw if isinstance(raw, Item) else Item.from_mapping(raw))
            except ItemError:
                return self._quarantine_report()

        with exclusive_file_lock(self._lock_path()):
            self._reload_from_disk()
            added = 0
            skipped = 0
            isolated = False
            staged: list[Item] = []
            seen = set(self.hashes())
            for item in parsed:
                if item.hash in seen:
                    skipped += 1
                    continue
                would_fork = any(existing.prev_hash == item.prev_hash for existing in self._items) or any(
                    staged_item.prev_hash == item.prev_hash for staged_item in staged
                )
                if would_fork and not operator:
                    splice = partition_rejoin(cite=cite, lockset=lockset, operator=False)
                    if not splice.get("ok") or not cite_ok(cite, lockset):
                        isolated = True
                        skipped += 1
                        continue
                staged.append(item)
                seen.add(item.hash)
            if staged:
                candidate = verify_items(list(self._items) + staged)
                if not candidate.ok:
                    current = verify_items(self._items)
                    return self._report(
                        current,
                        added=0,
                        skipped=skipped + len(staged),
                        isolated=isolated,
                        code="CHAIN-QUARANTINE",
                        quarantine=True,
                    )
                self._commit_new_items_unlocked(staged)
                added = len(staged)
            result = self.verify()
            code = "WIRES-NO-AUTO-SPLICE" if isolated else "CHAIN-MERGE"
            return self._report(result, added=added, skipped=skipped, isolated=isolated, code=code)

    def _report(
        self,
        result: VerifyResult,
        *,
        added: int,
        skipped: int,
        isolated: bool,
        code: str,
        quarantine: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "added": added,
            "skipped": skipped,
            "items": result.items,
            "ok": result.ok and not isolated and not quarantine,
            "isolate": isolated,
            "code": code,
            "dual_chain": [
                {"prev_hash": fork.prev_hash, "child_hashes": list(fork.child_hashes)}
                for fork in result.dual_chain
            ],
            "tip_hashes": list(result.tip_hashes),
        }
        if quarantine:
            body["quarantine"] = True
        return body

    def _quarantine_report(self) -> dict[str, Any]:
        return self._report(
            self.verify(),
            added=0,
            skipped=0,
            isolated=False,
            code="CHAIN-QUARANTINE",
            quarantine=True,
        )

    def refuse_erase(self) -> None:
        raise AppendOnlyError("tip expensive to erase; cold copies stay")

    def verify(self) -> VerifyResult:
        return verify_items(self._items)

    def forks(self) -> list[DualFork]:
        return detect_dual_chain(self._items)

    @classmethod
    def load(cls, path: str | Path) -> Chain:
        pth = Path(path)
        raw = pth.read_bytes() if pth.is_file() else b""
        committed, _tail = _split_committed(raw)
        return cls(pth, _items_from_committed(committed))

    @classmethod
    def genesis(
        cls,
        path: str | Path,
        *,
        payload: str,
        node_id: str,
        kind: str = "work",
        scope: str = "azieltether",
        created_at: str | None = None,
    ) -> Chain:
        pth = Path(path)
        if pth.exists():
            raise ChainError("genesis refused: chain already exists (append only)")
        chain = cls(pth, [])
        chain.append(
            payload,
            node_id=node_id,
            kind=kind,
            scope=scope,
            prev_hash=GENESIS_PREV_HASH,
            created_at=created_at,
        )
        return chain
