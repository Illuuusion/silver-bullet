"""Real process/socket lifecycle tests; no application Settings or private sources."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.dev import tunnel, tunnel_owner


def eventually(condition: Callable[[], bool], timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.03)
    assert condition(), "Lifecycle condition timed out"


def available(port: int) -> bool:
    with socket.socket() as connection:
        return connection.connect_ex(("127.0.0.1", port)) != 0


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


LISTENER = """
import os,signal,socket,sys,time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
s = socket.socket()
s.bind(('127.0.0.1', int(sys.argv[1])))
s.listen()
Path(sys.argv[2]).write_text(str(os.getpid()))
time.sleep(60)
"""


def harness(
    tmp_path: Path, ports: list[int], *, fail: bool | str = False, orphan_parent: bool = False
) -> subprocess.Popen[bytes]:
    code = """
import os,sys,time,subprocess
from pathlib import Path
from app.dev import tunnel, tunnel_owner
runtime, listener, ports, fail = sys.argv[1:]
ports = [int(p) for p in ports.split(',')]
sys.argv = ['launcher']
original = tunnel.Launcher.__init__
def init(self, timeout=120):
    original(self, timeout)
    self.ownership = tunnel_owner.Ownership(Path(runtime) / 'runtime')
tunnel.Launcher.__init__ = init
def run(self, *args, **kwargs):
    for i, port in enumerate(ports):
        marker = str(Path(runtime) / str(port))
        # Like npm/Next and uv/uvicorn: listener is a grandchild of the guardian.
        command = [sys.executable, '-c', listener, str(port), marker]
        parent = "import subprocess,sys,time; subprocess.Popen(sys.argv[1:]); time.sleep(60)"
        self.start(['frontend','backend','tunnel'][i],
                   [sys.executable, '-c', parent, *command], Path.cwd(), os.environ)
    if fail in ('True', 'normal'):
        while not all((Path(runtime) / str(p)).exists() for p in ports):
            time.sleep(.02)
        if fail == 'normal':
            return
        raise tunnel.LaunchError('Startup failed after children launched.')
    while True:
        self.check_children()
        time.sleep(.02)
tunnel.Launcher.run = run
raise SystemExit(tunnel.main())
"""
    command = [
        sys.executable,
        "-c",
        code,
        str(tmp_path),
        LISTENER,
        ",".join(map(str, ports)),
        str(fail),
    ]
    if orphan_parent:
        wrapper = "import subprocess,sys,time; subprocess.Popen(sys.argv[1:]); time.sleep(60)"
        command = [sys.executable, "-c", wrapper, *command]
    return subprocess.Popen(
        command,
        cwd=tunnel.ROOT / "backend",
        env=dict(os.environ, PYTHONPATH="src"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGKILL])
def test_signal_kills_frontend_backend_and_tunnel_descendants(sig: int, tmp_path: Path) -> None:
    ports = [free_port() for _ in range(3)]
    child = harness(tmp_path, ports)
    try:
        eventually(lambda: all((tmp_path / str(p)).exists() for p in ports))
        assert all(not available(p) for p in ports)
        child.send_signal(sig)
        child.wait(timeout=15)
        eventually(lambda: all(available(p) for p in ports))
        # Immediate second launch succeeds with the same ports and runtime metadata.
        second = harness(tmp_path, ports)
        try:
            eventually(lambda: all(not available(p) for p in ports))
            second.send_signal(signal.SIGINT)
            assert second.wait(timeout=15) == 0
        finally:
            if second.poll() is None:
                second.terminate()
                second.wait(timeout=15)
        assert all(available(p) for p in ports)
        assert not list((tmp_path / "runtime").glob("*.json"))
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=15)


def test_failure_after_children_started(tmp_path: Path) -> None:
    ports = [free_port(), free_port()]
    child = harness(tmp_path, ports, fail=True)
    assert child.wait(timeout=15) == 1
    assert all(available(p) for p in ports)
    assert not list((tmp_path / "runtime").glob("*.json"))


def test_normal_python_exit_cleans_services_and_metadata(tmp_path: Path) -> None:
    port = free_port()
    child = harness(tmp_path, [port], fail="normal")
    assert child.wait(timeout=15) == 0
    assert available(port)
    assert not list((tmp_path / "runtime").glob("*.json"))


def test_stale_owned_recovery_with_unresponsive_guardian(tmp_path: Path) -> None:
    port = free_port()
    child = harness(tmp_path, [port])
    owner = tunnel_owner.Ownership(tmp_path / "runtime")
    try:
        eventually(lambda: (tmp_path / str(port)).exists())
        path = next(owner.directory.glob("*.json"))
        record = tunnel_owner.read_record(path)
        assert record is not None and tunnel_owner.matches(record)
        # Freeze the guardian to interrupt its shutdown, then kill only our launcher.
        os.kill(record["pid"], signal.SIGSTOP)
        child.kill()
        child.wait(timeout=5)
        assert not available(port)
        owner.acquire()
        eventually(lambda: available(port))
        assert not list(owner.directory.glob("*.json"))
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=15)
        owner.close()


@pytest.mark.parametrize("mismatch", ["birth", "token", "checkout", "process_type"])
def test_pid_reuse_never_terminates_unrelated_process(tmp_path: Path, mismatch: str) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    owner = tunnel_owner.Ownership(tmp_path / "runtime")
    try:
        owner.acquire()
        current = tunnel_owner.identity(child.pid)
        assert current is not None
        token = uuid.uuid4().hex
        record = tunnel_owner.Record(
            checkout=str(tunnel.ROOT), pid=child.pid, birth=current[2], token=token, members=[]
        )
        if mismatch == "birth":
            record["birth"] = "a previous process birth"
        elif mismatch == "checkout":
            record["checkout"] = str(tmp_path)
        # Even exact birth/group/uid cannot substitute for guardian command + token.
        path = owner.directory / (token + ".json")
        path.write_text(json.dumps(record))
        tunnel_owner.terminate(path)
        assert child.poll() is None
        assert not path.exists()
    finally:
        child.terminate()  # This test created and still owns this Popen PID.
        child.wait(timeout=5)
        owner.close()


@pytest.mark.parametrize("port", [3000, 8000])
def test_unrelated_port_owner_is_never_killed(port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", port))
        except OSError:
            pytest.skip("Port already occupied; leave its unrelated owner untouched")
        listener.listen()
        monkeypatch.setattr(tunnel.shutil, "which", Mock(return_value="/bin/tool"))
        with pytest.raises(tunnel.LaunchError, match=f"Port {port} is occupied"):
            tunnel.preflight()
        assert not available(port)


def test_concurrent_launcher_rejected_and_clean_exit_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tunnel_owner, "LOCK_WAIT", 0.1)
    first = tunnel_owner.Ownership(tmp_path / "runtime")
    second = tunnel_owner.Ownership(tmp_path / "runtime")
    first.acquire()
    try:
        with pytest.raises(tunnel_owner.OwnershipError, match="already running"):
            second.acquire()
    finally:
        first.close()
    second.acquire()
    second.close()


def test_symlink_metadata_is_not_read(tmp_path: Path) -> None:
    path = tmp_path / (uuid.uuid4().hex + ".json")
    path.symlink_to(tmp_path / "missing-private-file")
    with pytest.raises(tunnel_owner.OwnershipError, match="Unreadable"):
        tunnel_owner.read_record(path)


@pytest.mark.parametrize("fence", ["birth", "token", "checkout", "uid", "pgid", "command"])
def test_each_identity_fence_on_a_valid_guardian(
    fence: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = tunnel.Launcher()
    launcher.ownership = tunnel_owner.Ownership(tmp_path / "runtime")
    try:
        launcher.start(
            "backend",
            [sys.executable, "-c", "import time; time.sleep(60)"],
            tunnel.ROOT,
            os.environ,
        )
        path = launcher.ownership.paths[0]
        eventually(path.exists)
        record = tunnel_owner.read_record(path)
        assert record is not None and tunnel_owner.matches(record)
        record["members"] = []  # Isolate the guardian fence from valid descendant recovery.
        current = tunnel_owner.identity(record["pid"])
        assert current is not None
        uid, pgid, birth, command = current
        if fence == "birth":
            record["birth"] = "a reused PID's previous birth"
        elif fence == "token":
            record["token"] = uuid.uuid4().hex
        elif fence == "checkout":
            record["checkout"] = str(tmp_path)
        else:
            if fence == "uid":
                uid += 1
            elif fence == "pgid":
                pgid += 1
            else:
                command = "unrelated server"

            def changed_identity(_pid: int) -> tuple[int, int, str, str]:
                return uid, pgid, birth, command

            monkeypatch.setattr(tunnel_owner, "identity", changed_identity)
        fake = tmp_path / (record["token"] + ".json")
        fake.write_text(json.dumps(record))
        assert not tunnel_owner.matches(record)
        with monkeypatch.context() as patch:
            kill = Mock()
            killpg = Mock()
            patch.setattr(tunnel_owner.os, "kill", kill)
            patch.setattr(tunnel_owner.os, "killpg", killpg)
            tunnel_owner.terminate(fake)
            kill.assert_not_called()
            killpg.assert_not_called()
        assert launcher.children[0][1].poll() is None
        monkeypatch.undo()
    finally:
        launcher.cleanup()


def test_repeated_guardian_signals_do_not_deadlock(tmp_path: Path) -> None:
    port = free_port()
    child = harness(tmp_path, [port])
    try:
        eventually(lambda: (tmp_path / str(port)).exists())
        path = next((tmp_path / "runtime").glob("*.json"))
        record = tunnel_owner.read_record(path)
        assert record is not None
        for _ in range(30):
            try:
                os.kill(record["pid"], signal.SIGTERM)
            except ProcessLookupError:
                break
        eventually(lambda: available(port))
        assert child.wait(timeout=15) == 1  # Guardian exit is a service failure.
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=15)


def test_preflight_accepts_time_wait_but_never_a_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind(("127.0.0.1", 3000))
        except OSError:
            pytest.skip("Port occupied; leave its unrelated owner untouched")
        server.listen()
        with socket.create_connection(("127.0.0.1", 3000)) as client:
            connection, _ = server.accept()
            connection.close()  # Server performs active close: its socket enters TIME_WAIT.
            assert client.recv(1) == b""
    assert available(3000)
    monkeypatch.setattr(tunnel.shutil, "which", Mock(return_value="/bin/tool"))
    postgres, redis = Mock(), Mock()
    postgres.__enter__ = Mock(return_value=postgres)
    postgres.__exit__ = Mock(return_value=False)
    postgres.recv.return_value = b"S"
    redis.__enter__ = Mock(return_value=redis)
    redis.__exit__ = Mock(return_value=False)
    redis.recv.return_value = b"+PONG\r\n"
    monkeypatch.setattr(tunnel.socket, "create_connection", Mock(side_effect=[postgres, redis]))
    tunnel.preflight()


def test_guardian_only_sigkill_recovers_actual_descendants(tmp_path: Path) -> None:
    ports = [free_port(), free_port(), free_port()]
    child = harness(tmp_path, ports)
    owner = tunnel_owner.Ownership(tmp_path / "runtime")
    try:
        eventually(lambda: all((tmp_path / str(port)).exists() for port in ports))
        records = [tunnel_owner.read_record(p) for p in owner.directory.glob("*.json")]
        assert len(records) == 3
        for record in records:
            assert record is not None
            os.kill(record["pid"], signal.SIGKILL)  # Partial IDE tree kill, not whole groups.
        assert child.wait(timeout=25) == 1
        # Launcher cleanup uses surviving descendant anchors even with guardians gone.
        eventually(lambda: all(available(port) for port in ports))
        owner.acquire()
        assert not list(owner.directory.glob("*.json"))
        assert not list(owner.directory.glob("*.tmp.*"))
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=25)
        owner.close()


def test_stale_recovery_with_guardian_and_launcher_both_killed(tmp_path: Path) -> None:
    port = free_port()
    child = harness(tmp_path, [port])
    owner = tunnel_owner.Ownership(tmp_path / "runtime")
    try:
        eventually(lambda: (tmp_path / str(port)).exists())
        record = tunnel_owner.read_record(next(owner.directory.glob("*.json")))
        assert record is not None
        os.kill(record["pid"], signal.SIGKILL)
        child.kill()
        child.wait(timeout=5)
        owner.acquire()
        eventually(lambda: available(port))
        assert not list(owner.directory.glob("*.json"))
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=25)
        owner.close()


def test_descendant_pid_reuse_never_signals_unrelated_process(tmp_path: Path) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tunnel.ROOT,
        start_new_session=True,
    )
    try:
        current = tunnel_owner.identity(child.pid)
        assert current is not None
        token = uuid.uuid4().hex
        record = tunnel_owner.Record(
            checkout=str(tunnel.ROOT),
            pid=child.pid,
            birth=current[2],
            token=token,
            members=[tunnel_owner.Member(pid=child.pid, born="old-kernel-birth")],
        )
        path = tmp_path / (token + ".json")
        path.write_text(json.dumps(record))
        tunnel_owner.terminate(path)
        assert child.poll() is None
        assert not path.exists()
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_original_anchor_must_survive_group_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = uuid.uuid4().hex
    path = tmp_path / (token + ".json")
    record = tunnel_owner.Record(
        checkout=str(tunnel.ROOT), pid=999999, birth="old guardian birth", token=token, members=[]
    )
    path.write_text(json.dumps(record))
    monkeypatch.setattr(tunnel_owner, "matches", Mock(side_effect=[True, False]))
    monkeypatch.setattr(
        tunnel_owner,
        "members",
        Mock(return_value=[tunnel_owner.Member(pid=888888, born="new unrelated group's birth")]),
    )
    kill, killpg = Mock(), Mock()
    monkeypatch.setattr(tunnel_owner.os, "kill", kill)
    monkeypatch.setattr(tunnel_owner.os, "killpg", killpg)
    tunnel_owner.terminate(path)
    kill.assert_not_called()
    killpg.assert_not_called()
    assert json.loads(path.read_text())["members"] == []


def test_guardian_cannot_authorize_itself_as_descendant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = uuid.uuid4().hex
    path = tmp_path / (token + ".json")
    record = tunnel_owner.Record(
        checkout=str(tunnel.ROOT),
        pid=999999,
        birth="guardian birth",
        token=token,
        members=[tunnel_owner.Member(pid=999999, born="kernel birth")],
    )
    path.write_text(json.dumps(record))
    monkeypatch.setattr(tunnel_owner, "matches", Mock(return_value=False))
    kill, killpg = Mock(), Mock()
    monkeypatch.setattr(tunnel_owner.os, "kill", kill)
    monkeypatch.setattr(tunnel_owner.os, "killpg", killpg)
    tunnel_owner.terminate(path)
    kill.assert_not_called()
    killpg.assert_not_called()
    assert not path.exists()


def test_ide_kills_invoking_parent_without_signaling_launcher(tmp_path: Path) -> None:
    port = free_port()
    parent = harness(tmp_path, [port], orphan_parent=True)
    try:
        eventually(lambda: (tmp_path / str(port)).exists())
        assert not available(port)
        parent.kill()  # Simulate IDE killing only uv, without signaling Python.
        parent.wait(timeout=5)
        eventually(lambda: available(port))
        eventually(lambda: not list((tmp_path / "runtime").glob("*.json")))
        owner = tunnel_owner.Ownership(tmp_path / "runtime")
        owner.acquire()
        owner.close()
    finally:
        if parent.poll() is None:
            parent.terminate()
            parent.wait(timeout=5)
