"""ARCH-001 / AUD-104: AzielTether default port 8874 collides with TrajectoryLock."""

from __future__ import annotations

import socket

import pytest

from azieltether import cli as cli
from azieltether import ui as ui


def _free_base() -> int:
    for _ in range(50):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        base = s.getsockname()[1]
        s.close()
        if base > 65000:
            continue
        held, ok = [], True
        try:
            for p in range(base, base + 3):
                t = socket.socket()
                t.bind(("127.0.0.1", p))
                held.append(t)
        except OSError:
            ok = False
        finally:
            for t in held:
                t.close()
        if ok:
            return base
    pytest.skip("no free port block")


def _occupy(port: int) -> socket.socket:
    s = socket.socket()
    s.bind(("127.0.0.1", port))
    s.listen(1)
    return s


def _patch_serve_forever(monkeypatch, seen):
    def fake_forever(self, *a, **k):
        seen["port"] = self.server_address[1]
        raise KeyboardInterrupt

    monkeypatch.setattr(ui.ThreadingHTTPServer, "serve_forever", fake_forever)


def _run_default(monkeypatch, base):
    """Run the UI command with no --port, with the documented default pointed at `base`."""
    seen = {}
    _patch_serve_forever(monkeypatch, seen)
    real_choice = ui.cli_port_choice

    def choice(port, default_port, argv=None, env_names=()):
        chosen, fallback = real_choice(port, default_port, argv=argv, env_names=env_names)
        return (base if fallback else chosen), fallback

    monkeypatch.setattr(ui, "cli_port_choice", choice)
    rc = cli.main(["ui"])
    return seen.get("port"), rc


def _run_explicit(monkeypatch, port_arg):
    seen = {}
    _patch_serve_forever(monkeypatch, seen)
    rc = cli.main(["ui", "--port", str(port_arg)])
    return seen.get("port"), rc


def test_default_port_used_when_free(monkeypatch, capsys):
    base = _free_base()
    port, rc = _run_default(monkeypatch, base)
    assert rc in (0, None)
    assert port == base
    assert f"http://127.0.0.1:{base}/" in capsys.readouterr().out


def test_default_falls_back_when_busy(monkeypatch, capsys):
    base = _free_base()
    blocker = _occupy(base)
    try:
        port, rc = _run_default(monkeypatch, base)
    finally:
        blocker.close()
    assert rc in (0, None)
    assert port == base + 1
    out = capsys.readouterr().out
    assert f"http://127.0.0.1:{base + 1}/" in out
    assert f"Port {base} is already in use" in out


def test_explicit_busy_port_fails_closed(monkeypatch, capsys):
    base = _free_base()
    blocker = _occupy(base)
    try:
        try:
            port, rc = _run_explicit(monkeypatch, base)
        except OSError as exc:
            port, rc = None, exc.errno
    finally:
        blocker.close()
    assert rc not in (0, None)
    assert port is None
    cap = capsys.readouterr()
    assert "in use" in (cap.out + cap.err).lower()


def test_explicit_free_port_is_used(monkeypatch):
    base = _free_base()
    port, rc = _run_explicit(monkeypatch, base)
    assert rc in (0, None)
    assert port == base
