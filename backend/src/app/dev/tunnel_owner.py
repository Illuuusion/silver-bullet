"""Checkout-local development ownership; never reads environments or port owners.

Each guardian remains the session leader until its entire service group exits.
The launcher's stdin pipe is a death notification, including SIGKILL/IDE close.
"""

import ctypes
import fcntl
import json
import os
import re
import select
import signal
import stat
import struct
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, TypedDict, cast

ROOT = Path(__file__).resolve().parents[4]
SCRIPT = Path(__file__).resolve()
GRACE = 3.0
LOCK_WAIT = 8.0


class OwnershipError(Exception):
    """Fixed diagnostics only."""


class Record(TypedDict):
    checkout: str
    pid: int
    birth: str
    token: str
    members: list["Member"]


class Member(TypedDict):
    pid: int
    born: str


def birth_id(pid: int) -> str | None:
    """Kernel creation identity with sub-second precision, unchanged across exec."""
    if sys.platform == "darwin":
        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        query = library.proc_pidinfo
        query.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        query.restype = ctypes.c_int
        # Darwin PROC_PIDTBSDINFO: proc_bsdinfo ends in two uint64 start timeval fields.
        buffer = ctypes.create_string_buffer(136)
        if query(pid, 3, 0, buffer, len(buffer)) != len(buffer):
            return None
        seconds, micros = struct.unpack_from("=QQ", buffer.raw, 120)
        return f"darwin:{seconds}:{micros}"
    if sys.platform.startswith("linux"):
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return f"linux:{boot}:{fields[19]}"
        except (OSError, IndexError):
            return None
    raise OwnershipError("Development process ownership requires macOS or Linux.")


def members(group: int) -> list[Member]:
    result = subprocess.run(
        ["ps", "-axo", "pid=,pgid=,uid=,stat="],
        capture_output=True,
        text=True,
        check=True,
        timeout=2,
    )
    found: list[Member] = []
    for line in result.stdout.splitlines():
        pid, pgid, uid, status = line.split()
        if (
            int(pid) == group
            or int(pgid) != group
            or int(uid) != os.getuid()
            or status.startswith("Z")
        ):
            continue
        born = birth_id(int(pid))
        if born is not None:
            found.append(Member(pid=int(pid), born=born))
    return found


def python_command(command: str, arguments: str = "") -> bool:
    interpreters = {str(Path(sys.executable)), str(Path(sys.executable).resolve())}
    if sys.platform == "darwin":
        # Homebrew's Python launcher execs the framework application binary.
        interpreters.add(
            str((Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python").resolve())
        )
    return any(command.startswith(f"{interpreter} {arguments}") for interpreter in interpreters)


def member_matches(member: Member, record: Record) -> bool:
    if member["pid"] == record["pid"]:
        return False  # The guardian cannot bypass its own command/token fences.
    if birth_id(member["pid"]) != member["born"]:
        return False
    current = identity(member["pid"])
    if current is None or current[0] != os.getuid() or current[1] != record["pid"]:
        return False
    executable = Path(current[3].split(None, 1)[0]).name
    if not python_command(current[3]) and executable not in {
        "uv",
        "uvicorn",
        "node",
        "cloudflared",
        "sh",
    } and not executable.startswith(("python", "Python", "npm", "next-server")):
        return False
    # Only descendants recorded while the group had a proven identity are candidates.
    # Cwd ties surviving services to this checkout without reading their environments.
    if sys.platform == "darwin":
        result = subprocess.run(
            ["lsof", "-a", "-p", str(member["pid"]), "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
        paths = [line[1:] for line in result.stdout.splitlines() if line.startswith("n")]
        if len(paths) != 1:
            return False
        cwd = Path(paths[0]).resolve()
    else:
        try:
            cwd = Path(f"/proc/{member['pid']}/cwd").resolve(strict=True)
        except OSError:
            return False
    return (
        record["checkout"] == str(ROOT)
        and cwd.is_relative_to(ROOT)
        and birth_id(member["pid"]) == member["born"]
    )


def publish(path: Path, record: Record) -> None:
    temporary = path.with_suffix(f".tmp.{os.getpid()}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as output:
        json.dump(record, output)
    temporary.replace(path)


def identity(pid: int) -> tuple[int, int, str, str] | None:
    # Explicit columns: no environment, no arbitrary process output is logged.
    try:
        result = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "uid=,pgid=,lstart=,args="],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise OwnershipError("Development process identity check unavailable.") from None
    parts = result.stdout.strip().split(None, 7)
    if len(parts) != 8:
        return None
    try:
        return int(parts[0]), int(parts[1]), " ".join(parts[2:7]), parts[7]
    except ValueError:
        return None


def matches(record: Record) -> bool:
    current = identity(record["pid"])
    if current is None:
        return False
    uid, pgid, birth, command = current
    # Absolute guardian script + random instance token prove checkout and process type.
    return (
        record["checkout"] == str(ROOT)
        and uid == os.getuid()
        and pgid == record["pid"]
        and birth == record["birth"]
        and python_command(command, f"{SCRIPT} {record['token']} ")
    )


def read_record(path: Path) -> Record | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as source:
            info = os.fstat(source.fileno())
            if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
                raise OwnershipError("Unsafe development ownership metadata.")
            raw: object = json.loads(source.read(65536))
        if not isinstance(raw, dict):
            raise OwnershipError("Invalid development ownership metadata.")
        data = cast(dict[str, Any], raw)
        if (
            set(data)
            not in (
                {"checkout", "pid", "birth", "token"},
                {"checkout", "pid", "birth", "token", "members"},
            )
            or not isinstance(data["pid"], int)
            or data["pid"] <= 1
            or not all(isinstance(data[key], str) for key in ("checkout", "birth", "token"))
            or not re.fullmatch(r"[a-f0-9]{32}", data["token"])
            or path.name != data["token"] + ".json"
        ):
            raise OwnershipError("Invalid development ownership metadata.")
        descendants: list[Member] = []
        entries: object = data.get("members", [])
        if not isinstance(entries, list):
            raise OwnershipError("Invalid development ownership metadata.")
        for entry in cast(list[object], entries):
            if not isinstance(entry, dict):
                raise OwnershipError("Invalid development ownership metadata.")
            value = cast(dict[str, Any], entry)
            if (
                set(value) != {"pid", "born"}
                or not isinstance(value["pid"], int)
                or value["pid"] <= 1
                or not isinstance(value["born"], str)
            ):
                raise OwnershipError("Invalid development ownership metadata.")
            descendants.append(Member(pid=value["pid"], born=value["born"]))
        return Record(
            checkout=data["checkout"],
            pid=data["pid"],
            birth=data["birth"],
            token=data["token"],
            members=descendants,
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise OwnershipError("Unreadable development ownership metadata.") from None


def terminate(path: Path) -> None:
    record = read_record(path)
    if record is None:
        return
    guardian = matches(record)
    descendant = any(member_matches(member, record) for member in record["members"])
    if guardian or descendant:
        # Snapshot all members while an identity anchor proves the group. If TERM
        # removes that anchor, stubborn descendants retain their own creation fences.
        observed = members(record["pid"])
        # ps/libproc/lsof can take time. A snapshot is not itself authorization:
        # revalidate an ORIGINAL anchor before trusting newly observed group members.
        guardian = matches(record)
        descendant = any(member_matches(member, record) for member in record["members"])
        if not guardian and not descendant:
            return
        record["members"] = observed
        if not guardian:
            publish(path, record)
        with suppress(ProcessLookupError):
            if guardian:
                os.kill(record["pid"], signal.SIGTERM)
            else:
                os.killpg(record["pid"], signal.SIGTERM)
        deadline = time.monotonic() + GRACE + 2
        while group_alive(record["pid"]) and time.monotonic() < deadline:
            time.sleep(0.05)
        if matches(record) or any(member_matches(member, record) for member in record["members"]):
            # Revalidate before escalation; never signal a group using a bare stale PID.
            with suppress(ProcessLookupError):
                os.killpg(record["pid"], signal.SIGKILL)
        # Observation only after signaling; never use group membership as identity.
        deadline = time.monotonic() + 2
        while group_alive(record["pid"]) and time.monotonic() < deadline:
            time.sleep(0.05)
        if group_alive(record["pid"]):
            raise OwnershipError("Owned development process group did not stop; retry shutdown.")
    # A mismatch never authorizes killing. Normal port checks still report conflicts.
    path.unlink(missing_ok=True)
    for temporary in path.parent.glob(path.stem + ".tmp.*"):
        temporary.unlink(missing_ok=True)


class Ownership:
    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or ROOT / ".cache/dev-tunnel"
        self.lock: int | None = None
        self.paths: list[Path] = []

    def acquire(self) -> None:
        if self.lock is not None:
            return
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OwnershipError("Unsafe development runtime directory.")
        fd = os.open(
            self.directory / "launcher.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise OwnershipError(
                        "A development launcher is already running for this checkout."
                    ) from None
                # make/terminal can exit before the previous launcher's cleanup finishes.
                time.sleep(0.05)
        self.lock = fd
        for path in self.directory.glob("*.json"):
            terminate(path)
        for temporary in self.directory.glob("*.tmp.*"):
            if (
                re.fullmatch(r"[a-f0-9]{32}\.tmp\.[0-9]+", temporary.name)
                and not (self.directory / (temporary.name.split(".")[0] + ".json")).exists()
            ):
                temporary.unlink(missing_ok=True)

    def command(self, command: list[str]) -> list[str]:
        self.acquire()
        token = uuid.uuid4().hex
        path = self.directory / (token + ".json")
        self.paths.append(path)
        return [sys.executable, str(SCRIPT), token, str(path), *command]

    def close(self) -> None:
        try:
            for path in self.paths:
                terminate(path)
        finally:
            if self.lock is not None:
                os.close(self.lock)
                self.lock = None


def group_alive(group: int | None = None) -> bool:
    group = os.getpid() if group is None else group
    with subprocess.Popen(
        ["ps", "-axo", "pid=,pgid=,stat="],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as observer:
        try:
            output, _ = observer.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            observer.kill()  # Our unreaped observation child, never a stale PID.
            observer.communicate()
            raise
        if observer.returncode != 0:
            raise OwnershipError("Development process group check unavailable.")
        observer_pid = observer.pid
    for line in output.splitlines():
        pid, pgid, status = line.split()
        if (
            int(pgid) == group
            and int(pid) not in (os.getpid(), observer_pid)
            and not status.startswith("Z")
        ):
            return True
    return False


def guard() -> int:
    token, filename, *command = sys.argv[1:]
    path = Path(filename)
    stopping = False

    def stop(_sig: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)

    current = identity(os.getpid())
    if current is None:
        return 1
    record = Record(checkout=str(ROOT), pid=os.getpid(), birth=current[2], token=token, members=[])
    # Publish before service spawn. A killed launcher cannot leave an unrecorded listener.
    publish(path, record)
    child: subprocess.Popen[bytes] | None = None
    status = 1
    try:
        readable, _, _ = select.select([0], [], [], 0)
        if readable and not os.read(0, 1):
            stopping = True
        if not stopping:
            child = subprocess.Popen(
                [sys.executable, str(SCRIPT), "--service", *command], stdin=subprocess.PIPE
            )
            # The target cannot exec/spawn descendants until its kernel birth is durable.
            record["members"] = members(os.getpid())
            publish(path, record)
            assert child.stdin is not None
            child.stdin.write(b"1")
            child.stdin.close()
            refresh = time.monotonic()
            while not stopping:
                # No reader thread: no buffered stdin lock during Python finalization.
                # Targets receive /dev/null and cannot inherit the lifetime pipe.
                readable, _, _ = select.select([0], [], [], 0.05)
                if readable and not os.read(0, 1):
                    stopping = True
                    break
                if time.monotonic() >= refresh:
                    observed = members(os.getpid())
                    if observed != record["members"]:
                        record["members"] = observed
                        publish(path, record)
                    refresh = time.monotonic() + 0.25
                result = child.poll()
                if result is not None:
                    status = result
                    break
        if stopping:
            status = 0
    except OSError:
        pass  # Never print spawn errors containing private paths or command arguments.
    finally:
        # Retain this session leader through cleanup, even when npm/uv already exited.
        os.killpg(os.getpid(), signal.SIGTERM)
        deadline = time.monotonic() + GRACE
        while time.monotonic() < deadline:
            if child is not None:
                child.poll()
            try:
                alive = group_alive()
            except (OSError, ValueError, OwnershipError, subprocess.SubprocessError):
                # This guardian itself is the session identity; no stale PID is involved.
                os.killpg(os.getpid(), signal.SIGKILL)
                raise
            if not alive:
                path.unlink(missing_ok=True)
                path.with_suffix(f".tmp.{os.getpid()}").unlink(missing_ok=True)
                break
            time.sleep(0.05)
        else:
            # Includes this guardian: identity cannot be reused before delivery.
            os.killpg(os.getpid(), signal.SIGKILL)
    return status


if __name__ == "__main__":
    if sys.argv[1] == "--service":
        # Guardian death before registration closes this gate without starting a service.
        if os.read(0, 1) != b"1":
            raise SystemExit(0)
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.close(null)
        try:
            os.execvpe(sys.argv[2], sys.argv[2:], os.environ)
        except OSError:
            raise SystemExit(1) from None
    raise SystemExit(guard())
