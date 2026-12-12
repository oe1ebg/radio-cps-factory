#!/usr/bin/env python3
"""SSH to the bench host (docs/bench.md, "SSH" and "One VM desktop").

Callers pass argv arrays, never shell strings. SSH hands the remote side one string; this module builds it with
shlex.quote for every element. Every call has a timeout. A failed connection is an error, never "nothing there".
The host is an SSH alias from the Archon user's SSH configuration; this module never sees a host name or a user.
"""
from __future__ import annotations

from datetime import timezone
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
from typing import Any, BinaryIO, Callable

SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=yes",
               "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes"]
CONNECTION_FAILED = 255  # the exit code of ssh when it cannot connect
ALIAS = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")  # no leading "-": ssh would read it as an option
NAME = re.compile(r"[A-Za-z0-9._-]+")
RUN_ID = re.compile(r"[A-Za-z0-9._-]{1,100}")
OUTPUT_LIMIT = 64 * 1024  # bytes of stdout and of stderr that run() keeps, the end of the output
FETCH_MAX_MEMBERS = 10000
FETCH_OVERHEAD = 2048  # tar bytes per member beyond its content (header, padding)
LOCK_DIR = ".lock"
LOCK_OWNER = "owner.json"
LOCK_OWNER_MAX = 4096
ORPHAN_MINUTES = 1  # a lock folder without owner.json older than this is left over from a broken take
UNKNOWN_HOLDER = "unknown"
JOB_ID = re.compile(r"[a-z0-9-]+")  # the rule of bench.JOB_ID: a job folder name (tests check that they agree)
STOP_WAIT = 5  # seconds to wait for a stopped ssh and its readers


# ---------------------------------------------------------------- input checks

def check_alias(alias: Any) -> str:
    if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
        raise ValueError("The bench host alias must match [A-Za-z0-9._-]+ and must not start with '-'")
    return alias


def check_argv(argv: Any) -> list[str]:
    if not isinstance(argv, list) or not argv or any(not isinstance(x, str) for x in argv):
        raise ValueError("Remote commands require non-empty argv arrays of strings")
    if not argv[0]:
        raise ValueError("A remote command needs a program name")
    if any(c in x for x in argv for c in ("\0", "\n", "\r")):
        raise ValueError("A remote command element contains a NUL or a line break")
    return argv


def check_path(path: Any) -> str:
    """A remote path: absolute, no '..' component, no NUL or line break."""
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("Remote paths must be absolute")
    if any(c in path for c in ("\0", "\n", "\r")) or ".." in path.split("/"):
        raise ValueError("Remote paths must not contain '..', a NUL or a line break")
    return path


def check_timeout(timeout: Any) -> int:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError("Remote calls need a positive timeout")
    return timeout


def check_names(names: Any) -> list[str]:
    """Relative paths below a remote folder: components of [A-Za-z0-9._-]+, never '.' or '..'."""
    if not isinstance(names, list) or not names:
        raise ValueError("Name at least one remote file or folder")
    for name in names:
        parts = name.split("/") if isinstance(name, str) else [""]
        if any(not NAME.fullmatch(p) or p in (".", "..") for p in parts):
            raise ValueError("Remote names must be relative paths of [A-Za-z0-9._-]+ components")
    return names


# ---------------------------------------------------------------- one ssh call

def ssh_argv(alias: str, argv: list[str]) -> list[str]:
    """The local argv of one ssh call: ssh, the fixed options, the alias, '--', and argv as one quoted string."""
    return ["ssh", *SSH_OPTIONS, check_alias(alias), "--", " ".join(shlex.quote(x) for x in check_argv(argv))]


def stop(process: subprocess.Popen[bytes]) -> None:
    """End the process group of an ssh call: SIGTERM, then SIGKILL."""
    for sent in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sent)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass


class Tail:
    """Keeps the last limit bytes written to it."""

    def __init__(self, limit: int) -> None:
        self.limit, self.data = limit, bytearray()

    def write(self, chunk: bytes) -> None:
        self.data += chunk
        if len(self.data) > self.limit:
            del self.data[:len(self.data) - self.limit]


def call(alias: str, argv: list[str], timeout: float, data: bytes | None = None,
         sink: Any = None, cap: int | None = None) -> dict[str, Any]:
    """Run argv on the bench host. stdout goes to sink, a binary file-like object (default: keep the last
    OUTPUT_LIMIT bytes). With cap, more stdout than cap bytes stops the call (over_cap). Returns exit_code (None
    when stopped), stdout (the kept bytes; b"" with a sink of the caller), stderr (the end), timed_out, over_cap."""
    command = ssh_argv(alias, argv)
    check_timeout(timeout)
    if data is not None and not isinstance(data, (bytes, bytearray)):
        raise ValueError("Remote input must be bytes")
    out = Tail(OUTPUT_LIMIT) if sink is None else sink
    err = Tail(OUTPUT_LIMIT)
    over = threading.Event()
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)

    def pump(pipe: BinaryIO, target: Any, limit: int | None) -> None:
        total = 0
        while True:
            chunk = pipe.read(65536)
            if not chunk:
                return
            total += len(chunk)
            if limit is not None and total > limit:
                over.set()
                stop(process)
                return
            target.write(chunk)

    def feed() -> None:
        try:
            process.stdin.write(data)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

    threads = [threading.Thread(target=pump, args=(process.stdout, out, cap), daemon=True),
               threading.Thread(target=pump, args=(process.stderr, err, None), daemon=True)]
    if data is not None:
        threads.append(threading.Thread(target=feed, daemon=True))
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        stop(process)
    for thread in threads:
        thread.join(STOP_WAIT)  # a reader still blocked holds a pipe of a detached child; the call ended anyway
    for pipe in (process.stdout, process.stderr):
        try:
            pipe.close()
        except OSError:
            pass
    stopped = timed_out or over.is_set()
    return {"exit_code": None if stopped else process.returncode, "stdout": bytes(out.data) if isinstance(out, Tail) else b"",
            "stderr": bytes(err.data), "timed_out": timed_out, "over_cap": over.is_set()}


def run(alias: str, argv: list[str], timeout: int, data: bytes | None = None) -> dict[str, Any]:
    """Run argv on the bench host. Never raises for a remote failure: exit_code 255 is a failed connection (or a
    command that exits 255), None a timeout. stdout and stderr are the end of the output, at most OUTPUT_LIMIT bytes
    each, as text. Raises ValueError for bad input."""
    result = call(alias, argv, timeout, data)
    return {"exit_code": result["exit_code"], "stdout": result["stdout"].decode("utf-8", "replace"),
            "stderr": result["stderr"].decode("utf-8", "replace"), "timed_out": result["timed_out"]}


def failure(result: dict[str, Any], what: str) -> ValueError:
    """The error for a call that did not succeed. It names the kind of failure, never the remote output."""
    if result["timed_out"]:
        return ValueError(f"{what}: the bench host did not answer in time")
    if result.get("over_cap"):
        return ValueError(f"{what}: the bench host sent more than the limit")
    if result["exit_code"] == CONNECTION_FAILED:
        return ValueError(f"{what}: the SSH connection to the bench host failed")
    return ValueError(f"{what}: the remote command exited with {result['exit_code']}")


# ---------------------------------------------------------------- files

def temporary_name(name: str) -> str:
    """The name write_file uses next to a file called name while it writes it; whatever is there is removed."""
    return "." + name + ".partial"


# Writes to a temporary name next to the file, then renames it: a reader never sees half a file, and a link planted
# at the file's name is replaced, not followed. noclobber refuses a planted temporary file.
WRITE_SCRIPT = ('umask 077; t="$(dirname -- "$1")/' + temporary_name('$(basename -- "$1")') + '"; rm -f -- "$t" || exit 3; '
                'set -C; cat > "$t" || { rm -f -- "$t"; exit 3; }; mv -f -- "$t" "$1" || { rm -f -- "$t"; exit 3; }')


def write_file(alias: str, path: str, data: bytes, timeout: int = 60) -> None:
    """Write data to path on the bench host, readable by the SSH user only (umask 077). ValueError on failure."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("Remote files take bytes")
    result = call(alias, ["sh", "-c", WRITE_SCRIPT, "sh", check_path(path)], timeout, bytes(data))
    if result["exit_code"] != 0:
        raise failure(result, "Writing a file on the bench host failed")


# Prints A for an absent file, or F and the first limit+1 bytes of a regular file. A link or a folder exits 4.
READ_SCRIPT = ('if [ -L "$1" ]; then exit 4; fi; if [ ! -e "$1" ]; then printf A; exit 0; fi; '
               'if [ ! -f "$1" ]; then exit 4; fi; printf F; head -c "$2" -- "$1"')


def read_file(alias: str, path: str, limit: int, timeout: int = 60) -> bytes | None:
    """The content of a regular file on the bench host, None when it does not exist. ValueError on a failed
    connection, a link or other non-file at path, or a file larger than limit bytes."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("Remote reads need a byte limit")
    sink = io.BytesIO()
    result = call(alias, ["sh", "-c", READ_SCRIPT, "sh", check_path(path), str(limit + 1)], timeout, sink=sink,
                  cap=limit + 2)
    if result["exit_code"] == 4:
        raise ValueError("Reading a file on the bench host failed: it is not a regular file")
    if result["exit_code"] != 0:
        raise failure(result, "Reading a file on the bench host failed")
    content = sink.getvalue()
    if content == b"A":
        return None
    if not content.startswith(b"F"):
        raise ValueError("Reading a file on the bench host failed: the answer has an unknown form")
    if len(content) - 1 > limit:
        raise ValueError(f"Reading a file on the bench host failed: it is larger than {limit} bytes")
    return content[1:]


# Sends a tar stream of the names that exist below $1; nothing for no name. A missing folder exits 3.
FETCH_SCRIPT = ('d=$1; shift; [ -d "$d" ] && [ ! -L "$d" ] || exit 3; n=$#; '
                'for a do if [ -e "$d/$a" ] || [ -L "$d/$a" ]; then set -- "$@" "$a"; fi; done; shift "$n"; '
                '[ $# -eq 0 ] && exit 0; exec tar -C "$d" -cf - -- "$@"')


def fetch(alias: str, remote_dir: str, names: list[str], local_dir: Path, max_bytes: int, timeout: int = 600) -> list[str]:
    """Copy names (files or folders) below remote_dir into local_dir, by tar over ssh. Names that do not exist are
    skipped; a missing remote_dir is an error. The archive may hold only folders and regular files below the names
    asked for: a link, a device, an absolute name or '..' refuses the whole fetch, and so does more than max_bytes
    of content. Nothing is left in local_dir after a refusal. Returns the extracted file names, sorted."""
    check_path(remote_dir)
    check_names(names)
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError("Fetching needs a byte limit")
    local_dir = Path(local_dir)
    local_dir.mkdir(parents=True, exist_ok=True)
    roots = {n.split("/")[0] for n in names}
    cap = max_bytes + FETCH_OVERHEAD * FETCH_MAX_MEMBERS + 10240
    with tempfile.TemporaryFile() as stream:
        result = call(alias, ["sh", "-c", FETCH_SCRIPT, "sh", remote_dir, *names], timeout, sink=stream, cap=cap)
        if result["exit_code"] == 3:
            raise ValueError("Fetching from the bench host failed: the remote folder does not exist")
        if result["exit_code"] != 0:
            raise failure(result, "Fetching from the bench host failed")
        if stream.tell() == 0:
            return []
        stream.seek(0)
        staging = Path(tempfile.mkdtemp(prefix=".fetch-", dir=local_dir))
        try:
            extracted = extract(stream, staging, roots, max_bytes)
            clashes = [p.name for p in staging.iterdir() if os.path.lexists(local_dir / p.name)]
            if clashes:
                raise ValueError("Fetching from the bench host failed: the local folder already holds "
                                 + ", ".join(sorted(clashes)))
            for entry in staging.iterdir():
                entry.rename(local_dir / entry.name)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return sorted(extracted)


def extract(stream: BinaryIO, target: Path, roots: set[str], max_bytes: int) -> list[str]:
    """Extract a tar stream into the empty folder target: folders and regular files only, below roots."""
    data_filter = getattr(tarfile, "data_filter", None)  # Python versions with tarfile filters check once more
    files: list[str] = []
    seen: set[str] = set()
    total = 0
    try:
        archive = tarfile.open(fileobj=stream, mode="r:")
    except tarfile.TarError as error:
        raise ValueError("Fetching from the bench host failed: the archive cannot be read") from error
    with archive:
        count = 0
        while True:
            try:
                member = archive.next()
            except tarfile.TarError as error:
                raise ValueError("Fetching from the bench host failed: the archive cannot be read") from error
            if member is None:
                break
            count += 1
            if count > FETCH_MAX_MEMBERS:
                raise ValueError(f"Fetching from the bench host failed: more than {FETCH_MAX_MEMBERS} entries")
            name = member.name
            while name.endswith("/"):
                name = name[:-1]
            parts = name.split("/")
            if (not name or name.startswith("/") or "\\" in name or "\0" in name
                    or any(p in ("", ".", "..") for p in parts) or parts[0] not in roots):
                raise ValueError("Fetching from the bench host failed: the archive holds an unsafe name")
            if not (member.isdir() or member.isfile()):
                raise ValueError("Fetching from the bench host failed: the archive holds a link or a special file")
            if name in seen:
                raise ValueError("Fetching from the bench host failed: the archive holds a name twice")
            seen.add(name)
            if data_filter is not None:
                try:
                    data_filter(member, str(target))
                except tarfile.TarError as error:
                    raise ValueError("Fetching from the bench host failed: the archive holds an unsafe entry") from error
            path = target.joinpath(*parts)
            for parent in reversed(path.relative_to(target).parents):
                folder = target / parent
                if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                    raise ValueError("Fetching from the bench host failed: the archive holds an unsafe name")
                folder.mkdir(mode=0o700, exist_ok=True)
            if member.isdir():
                if path.is_symlink() or (path.exists() and not path.is_dir()):
                    raise ValueError("Fetching from the bench host failed: the archive holds an unsafe name")
                path.mkdir(mode=0o700, exist_ok=True)
                continue
            total += member.size
            if total > max_bytes:
                raise ValueError(f"Fetching from the bench host failed: more than {max_bytes} bytes")
            source = archive.extractfile(member)
            if source is None:
                raise ValueError("Fetching from the bench host failed: the archive cannot be read")
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(handle, "wb") as out:
                shutil.copyfileobj(source, out)
            files.append(str(PurePosixPath(*parts)))
    return files


# ---------------------------------------------------------------- the bench lock

# Takes the lock: mkdir is atomic. The owner is written in the same call. Prints TAKEN, HELD and the owner, or
# ORPHAN / NEW for a lock folder without an owner (older or younger than ORPHAN_MINUTES). Exit 5: the jobs folder
# is missing or not writable.
TAKE_SCRIPT = ('umask 077; if mkdir -- "$1" 2>/dev/null; then '
               'printf "%s\\n" "$2" > "$1/' + LOCK_OWNER + '" || { rm -rf -- "$1"; exit 5; }; printf TAKEN; exit 0; fi; '
               'if [ -L "$1" ] || [ ! -d "$1" ]; then exit 5; fi; '
               'if [ -f "$1/' + LOCK_OWNER + '" ] && [ ! -L "$1/' + LOCK_OWNER + '" ]; then '
               'printf HELD; head -c ' + str(LOCK_OWNER_MAX + 1) + ' -- "$1/' + LOCK_OWNER + '"; exit 0; fi; '
               'if [ -n "$(find "$1" -prune -mmin +' + str(ORPHAN_MINUTES) + ')" ]; then printf ORPHAN; else printf NEW; fi')

# Removes the lock only while its owner file still holds $3 ("" for no owner file): it moves the lock folder to the
# unique name $2 first (rename is atomic), checks the owner there, and moves it back when another run took the lock
# in between (when the lock name is taken again meanwhile, the moved folder stays under $2 and the call exits 6).
# Prints REMOVED, CHANGED or ABSENT.
REMOVE_SCRIPT = ('[ -e "$1" ] || [ -L "$1" ] || { printf ABSENT; exit 0; }; mv -- "$1" "$2" 2>/dev/null || '
                 '{ [ -e "$1" ] && exit 6; printf ABSENT; exit 0; }; '
                 'if [ -f "$2/' + LOCK_OWNER + '" ]; then c=$(cat -- "$2/' + LOCK_OWNER + '"); else c=; fi; '
                 'if [ "$c" = "$3" ]; then rm -rf -- "$2"; printf REMOVED; exit 0; fi; '
                 '[ -e "$1" ] || [ -L "$1" ] || mv -- "$2" "$1" || exit 6; printf CHANGED')


def lock_path(jobs_dir: str) -> str:
    return check_path(jobs_dir).rstrip("/") + "/" + LOCK_DIR


def remove_lock(alias: str, lock: str, expected: str, tag: str) -> str:
    """Remove the lock folder when its owner file still holds expected. Returns REMOVED, CHANGED or ABSENT."""
    spare = f"{lock}.removing-{tag}-{os.getpid()}-{time.time_ns()}"
    sink = io.BytesIO()
    result = call(alias, ["sh", "-c", REMOVE_SCRIPT, "sh", lock, spare, expected], 60, sink=sink, cap=64)
    if result["exit_code"] != 0:
        raise failure(result, "Removing the bench lock failed")
    return sink.getvalue().decode("ascii", "replace")


def check_owner(owner: Any) -> str:
    """The text of a lock owner ({run_id, ...}) as written to owner.json."""
    if not isinstance(owner, dict) or not isinstance(owner.get("run_id"), str) or not RUN_ID.fullmatch(owner["run_id"]):
        raise ValueError("The lock owner needs a run_id of [A-Za-z0-9._-]")
    text = json.dumps(owner, sort_keys=True, ensure_ascii=True)
    if len(text) > LOCK_OWNER_MAX:
        raise ValueError("The lock owner is too large")
    return text


def try_lock(alias: str, jobs_dir: str, owner: dict, is_live: Callable[[str], bool]) -> dict:
    """One attempt to take the bench lock for owner ({run_id, job_id, purpose, taken_at}); it never waits. A lock of
    a run that is_live says has ended is stale: it is removed ("unknown" for a lock left without an owner) and the
    attempt goes on. A lock this run already holds is taken again. Returns taken, stale_removed, stale_jobs (the valid
    job_id of each stale lock's owner file, for clean_stale_jobs), stale_jobs_refused (how many stale owner files
    held a job_id that is not a job folder name) and holder (the run ID of the live holder; None when the lock is
    free or being taken by another run). ValueError for a failure."""
    lock = lock_path(jobs_dir)
    text = check_owner(owner)
    stale: str | None = None
    jobs: list[str] = []
    refused = 0
    while True:
        sink = io.BytesIO()
        result = call(alias, ["sh", "-c", TAKE_SCRIPT, "sh", lock, text], 60, sink=sink, cap=LOCK_OWNER_MAX + 16)
        if result["exit_code"] == 5:
            raise ValueError("Taking the bench lock failed: the jobs folder is missing or not writable")
        if result["exit_code"] != 0:
            raise failure(result, "Taking the bench lock failed")
        answer = sink.getvalue()
        if answer == b"TAKEN":
            return {"taken": True, "stale_removed": stale, "stale_jobs": jobs, "stale_jobs_refused": refused, "holder": None}
        if answer == b"ORPHAN":
            if remove_lock(alias, lock, "", owner["run_id"]) == "REMOVED":
                stale = UNKNOWN_HOLDER
            continue
        if answer.startswith(b"HELD"):
            raw = answer[4:]
            holder = lock_holder(raw)
            if holder == owner["run_id"]:
                write_file(alias, lock + "/" + LOCK_OWNER, text.encode("utf-8") + b"\n")
                return {"taken": True, "stale_removed": stale, "stale_jobs": jobs, "stale_jobs_refused": refused, "holder": None}
            if not is_live(holder):
                if remove_lock(alias, lock, raw.decode("utf-8").rstrip("\n"), owner["run_id"]) == "REMOVED":
                    stale = holder
                    job = stale_job_id(raw)
                    if job is False:
                        refused += 1
                    elif job:
                        jobs.append(job)
                continue
            return {"taken": False, "stale_removed": stale, "stale_jobs": jobs, "stale_jobs_refused": refused, "holder": holder}
        if answer != b"NEW":
            raise ValueError("Taking the bench lock failed: the answer has an unknown form")
        return {"taken": False, "stale_removed": stale, "stale_jobs": jobs, "stale_jobs_refused": refused, "holder": None}


def stale_job_id(raw: bytes) -> str | None | bool:
    """The job_id in a lock's owner file: a job folder name, None when the owner has no job (a radio check, the queue),
    False when the field holds anything else (a path such as ../x): nothing may be touched for it."""
    try:
        job = json.loads(raw.decode("utf-8")).get("job_id")
    except (ValueError, AttributeError, UnicodeDecodeError):
        return None
    if job is None:
        return None
    return job if isinstance(job, str) and len(job) <= 100 and JOB_ID.fullmatch(job) else False


# Removes the job folder $1/$2 (a real folder, not a link); a missing folder is fine.
JOB_REMOVE_SCRIPT = 'p="$1/$2"; if [ -L "$p" ]; then exit 4; fi; [ -e "$p" ] || exit 0; [ -d "$p" ] || exit 4; rm -rf -- "$p"'


# Exit 0: $1 is a job folder (not a link) that has no result yet. JOB_ENDED: it is one, and it ended (FAILED, or a
# RESULTS.md whose last line is DONE), so it needs no CANCELLED. Anything else: no job folder.
JOB_ENDED = 5
JOB_PROBE_SCRIPT = ('[ -d "$1" ] && [ ! -L "$1" ] || exit 1; if [ -e "$1/FAILED" ] || '
                    '[ "$(tail -n 1 -- "$1/RESULTS.md" 2>/dev/null)" = DONE ]; then exit 5; fi')


def clean_stale_jobs(alias: str, jobs_dir: str, found: dict) -> dict:
    """For the answer of try_lock or take_lock: the job of each stale lock's owner is cancelled (CANCELLED written, so
    a VM agent stops) and its folder removed. The caller decided the owner run has ended (a lock is stale only then),
    never on doubt. A folder whose job already ended (FAILED, or RESULTS.md ends with DONE) gets no CANCELLED.
    Returns removed (job ids), failed (job ids) and refused (count of owner files with a job_id that is no job folder
    name; nothing was touched for them). Never raises for a remote failure."""
    root = check_path(jobs_dir).rstrip("/")
    removed: list[str] = []
    failed: list[str] = []
    for job in found.get("stale_jobs") or []:
        if not JOB_ID.fullmatch(job):
            raise ValueError("Invalid job ID")
        folder = root + "/" + job
        try:
            probe = call(alias, ["sh", "-c", JOB_PROBE_SCRIPT, "sh", folder], 60)
            if probe["exit_code"] not in (0, JOB_ENDED):
                continue  # no job folder: nothing to clean
            if probe["exit_code"] == 0:
                write_file(alias, folder + "/CANCELLED", b"The run of this job ended without cleaning up\n")
            if call(alias, ["sh", "-c", JOB_REMOVE_SCRIPT, "sh", root, job], 300)["exit_code"] != 0:
                raise ValueError("remove failed")
            removed.append(job)
        except ValueError:
            failed.append(job)
    return {"removed": removed, "failed": failed, "refused": int(found.get("stale_jobs_refused") or 0)}


def stale_job_record(cleaned: dict) -> dict:
    """The fields that record clean_stale_jobs next to bench_lock_stale_removed: bench_job_stale_removed (job ids),
    bench_job_stale_failed (job ids) and bench_job_stale_refused (a count), each only when not empty."""
    fields = {"bench_job_stale_removed": cleaned["removed"], "bench_job_stale_failed": cleaned["failed"],
              "bench_job_stale_refused": cleaned["refused"]}
    return {key: value for key, value in fields.items() if value}


ORPHAN_JOB_MAX = 4096  # bytes of a JOB.json that the orphan scan reads; a larger file is refused


# Prints, for each job folder name after $1 (the jobs folder): "<name> <n>" and then the first n bytes of its JOB.json;
# n is -1 without JOB.json, -2 for a JOB.json that is a link, no file or too large, -3 when the folder is a link or
# no folder. It reads nothing else.
READ_JOBS_SCRIPT = ('r=$1; shift; for n do d="$r/$n"; f="$d/JOB.json"; '
                    'if [ -L "$d" ] || [ ! -d "$d" ]; then printf "%s -3\\n" "$n"; continue; fi; '
                    'if [ -L "$f" ]; then printf "%s -2\\n" "$n"; continue; fi; '
                    'if [ ! -e "$f" ]; then printf "%s -1\\n" "$n"; continue; fi; '
                    'if [ ! -f "$f" ]; then printf "%s -2\\n" "$n"; continue; fi; '
                    'c=$(head -c ' + str(ORPHAN_JOB_MAX + 1) + ' -- "$f" | wc -c | tr -d " "); '
                    'if [ "$c" -gt ' + str(ORPHAN_JOB_MAX) + ' ]; then printf "%s -2\\n" "$n"; continue; fi; '
                    'printf "%s %s\\n" "$n" "$c"; head -c "$c" -- "$f"; done')


def read_job_files(alias: str, jobs_dir: str, names: list[str], timeout: int = 120) -> dict[str, bytes | int]:
    """The JOB.json content of each job folder in names (each a job folder name), in one call: bytes, or the negative
    code of READ_JOBS_SCRIPT. ValueError for a failed call or an answer that does not parse."""
    root = check_path(jobs_dir).rstrip("/")
    for name in names:
        if not JOB_ID.fullmatch(name):
            raise ValueError("Invalid job ID")
    if not names:
        return {}
    sink = io.BytesIO()
    result = call(alias, ["sh", "-c", READ_JOBS_SCRIPT, "sh", root, *names], timeout, sink=sink,
                  cap=len(names) * (ORPHAN_JOB_MAX + 256))
    if result["exit_code"] != 0:
        raise failure(result, "Reading the job files failed")
    data, at, found = sink.getvalue(), 0, {}
    while at < len(data):
        end = data.find(b"\n", at)
        head = data[at:end].split(b" ") if end >= 0 else []
        if len(head) != 2 or not re.fullmatch(rb"-?\d{1,5}", head[1]):
            raise ValueError("Reading the job files failed: the answer has an unknown form")
        name, size, at = head[0].decode("ascii", "replace"), int(head[1]), end + 1
        if size >= 0:
            if at + size > len(data):
                raise ValueError("Reading the job files failed: the answer has an unknown form")
            found[name], at = data[at:at + size], at + size
        else:
            found[name] = size
    if sorted(found) != sorted(names):
        raise ValueError("Reading the job files failed: the answer has an unknown form")
    return found


def orphan_reason(name: str, content: bytes | int, own_run: str, holder_job: str | None, is_live: Callable[[str], bool]) -> str | None:
    """None when the job folder name is an orphan that may be cleaned (its run has ended); else the reason code why
    nothing is touched: name, no_job_file, unreadable, mismatch, bad_run, own (this run's job or the lock holder's
    job), live (the run is live, or liveness is not clear)."""
    if not JOB_ID.fullmatch(name) or len(name) > 100:
        return "name"
    if content == -1:
        return "no_job_file"
    if isinstance(content, int):
        return "unreadable"
    try:
        job = json.loads(content.decode("utf-8"))
        job_id, run_id = job["job_id"], job["run_id"]
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return "unreadable"
    if job_id != name:
        return "mismatch"
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or run_id.startswith("-"):
        return "bad_run"
    if name == holder_job or run_id == own_run:
        return "own"
    return "live" if is_live(run_id) else None


def scan_orphan_jobs(alias: str, jobs_dir: str, own_run: str, holder_job: str | None, is_live: Callable[[str], bool],
                     limit: int | None = None) -> dict:
    """Called while this run holds the bench lock: the job folders in the jobs folder whose run has ended (is_live
    False, never on doubt) are cancelled and removed (clean_stale_jobs). Dot names (.lock, .queue) are skipped. Every
    other folder is left alone with a reason code (orphan_reason). More than limit names: nothing is touched. Returns
    removed and failed (job ids), refused (reason code to count) and scan_failed (the scan itself did not run: a remote
    failure, or too many names). Never raises for a remote failure. SSH calls: one listing, one read of all JOB.json
    files, and at most three per orphan."""
    out: dict = {"removed": [], "failed": [], "refused": {}, "scan_failed": False}
    try:
        names = [n for n in list_names(alias, jobs_dir, limit or QUEUE_LIST_LIMIT) if not n.startswith(".")]
        files = read_job_files(alias, jobs_dir, [n for n in names if JOB_ID.fullmatch(n) and len(n) <= 100])
    except ValueError as exc:
        out["scan_failed"] = True
        if "more than" in str(exc):
            out["refused"]["limit"] = 1
        return out
    ended = []
    for name in names:
        reason = orphan_reason(name, files.get(name, 0), own_run, holder_job, is_live)
        if reason:
            out["refused"][reason] = out["refused"].get(reason, 0) + 1
        else:
            ended.append(name)
    if ended:
        cleaned = clean_stale_jobs(alias, jobs_dir, {"stale_jobs": ended})
        out["removed"], out["failed"] = cleaned["removed"], cleaned["failed"]
    return out


def orphan_job_record(scan: dict) -> dict:
    """The fields that record scan_orphan_jobs: bench_job_orphan_removed (job ids), bench_job_orphan_failed (job ids),
    bench_job_orphan_refused (reason code to count) and bench_job_orphan_scan_failed (true), each only when not empty."""
    fields = {"bench_job_orphan_removed": scan["removed"], "bench_job_orphan_failed": scan["failed"],
              "bench_job_orphan_refused": scan["refused"], "bench_job_orphan_scan_failed": scan["scan_failed"]}
    return {key: value for key, value in fields.items() if value}


def take_lock(alias: str, jobs_dir: str, owner: dict, is_live: Callable[[str], bool], wait_seconds: int,
              poll_seconds: float = 5) -> dict:
    """Take the bench lock for owner ({run_id, job_id, purpose, taken_at}), see try_lock. A lock of another live run
    is waited for up to wait_seconds, polling every poll_seconds; then ValueError names the holder's run ID."""
    check_owner(owner)
    if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float)) or wait_seconds < 0:
        raise ValueError("The lock wait must be zero or more seconds")
    if isinstance(poll_seconds, bool) or not isinstance(poll_seconds, (int, float)) or poll_seconds <= 0:
        raise ValueError("The lock poll interval must be positive")
    deadline = time.monotonic() + wait_seconds
    stale: str | None = None
    stale_jobs: list[str] = []
    refused = 0
    while True:
        attempt = try_lock(alias, jobs_dir, owner, is_live)
        stale = attempt["stale_removed"] or stale
        stale_jobs += attempt["stale_jobs"]
        refused += attempt["stale_jobs_refused"]
        if attempt["taken"]:
            return {"taken": True, "stale_removed": stale, "stale_jobs": stale_jobs, "stale_jobs_refused": refused}
        if time.monotonic() + poll_seconds > deadline:
            raise ValueError(f"The bench is in use by run {attempt['holder']}" if attempt["holder"]
                             else "The bench lock is being taken by another run")
        time.sleep(poll_seconds)


def lock_holder(raw: bytes) -> str:
    """The run ID in a lock's owner file. An owner file that cannot be read keeps the lock: fail closed."""
    try:
        if len(raw) > LOCK_OWNER_MAX:
            raise ValueError
        owner = json.loads(raw.decode("utf-8"))
        run_id = owner["run_id"]
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            raise ValueError
        return run_id
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        raise ValueError("The bench lock has an owner file that cannot be read; remove the lock by hand once no run "
                         "uses the bench") from None


def release_lock(alias: str, jobs_dir: str, run_id: str) -> bool:
    """Remove the bench lock when this run owns it. False when there is no lock or another run owns it."""
    lock = lock_path(jobs_dir)
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("Releasing the bench lock needs a run_id of [A-Za-z0-9._-]")
    raw = read_file(alias, lock + "/" + LOCK_OWNER, LOCK_OWNER_MAX)
    if raw is None:
        return False
    try:
        holder = lock_holder(raw)
    except ValueError:
        return False
    if holder != run_id:
        return False
    return remove_lock(alias, lock, raw.decode("utf-8").rstrip("\n"), run_id) == "REMOVED"



# ---------------------------------------------------------------- the bench queue

QUEUE_DIR = ".queue"
QUEUE_LIST_LIMIT = 1000  # names that list_names reads; more is an error
TICKET = re.compile(r"(\d{8}T\d{12}Z)-([A-Za-z0-9._-]{1,100})\.json")


def queue_path(jobs_dir: str) -> str:
    return check_path(jobs_dir).rstrip("/") + "/" + QUEUE_DIR


def ticket_name(created: Any, run_id: str) -> str:
    """The file name of a run's queue ticket: the creation time (UTC, microseconds) then the run ID. Names sort in
    arrival order."""
    if not hasattr(created, "astimezone") or getattr(created, "tzinfo", None) is None:
        raise ValueError("A ticket time must carry a time zone")
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("A ticket needs a run_id of [A-Za-z0-9._-]")
    stamp = created.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{run_id}.json"


def ticket_run(name: Any) -> str | None:
    """The run ID in a ticket name; None for a name that is not a ticket."""
    match = TICKET.fullmatch(name) if isinstance(name, str) else None
    return match.group(2) if match else None


def make_dir(alias: str, path: str, timeout: int = 60) -> None:
    """Make a folder (and its parents) on the bench host, readable by the SSH user only. ValueError on failure."""
    result = call(alias, ["sh", "-c", 'umask 077; mkdir -p -- "$1"', "sh", check_path(path)], timeout)
    if result["exit_code"] != 0:
        raise failure(result, "Making a folder on the bench host failed")


# Prints the names directly in the folder $1, one per line, at most $2 of them. A missing folder prints nothing.
# A link or another non-folder exits 4.
LIST_SCRIPT = ('if [ -L "$1" ]; then exit 4; fi; if [ ! -e "$1" ]; then exit 0; fi; if [ ! -d "$1" ]; then exit 4; fi; '
               'ls -A -- "$1" | head -n "$2"')


def list_names(alias: str, folder: str, limit: int = QUEUE_LIST_LIMIT, timeout: int = 60) -> list[str]:
    """The names directly in a folder on the bench host, sorted; [] for a missing folder. ValueError for a failed
    connection, a link or non-folder, or more than limit names."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("Listing a remote folder needs a name limit")
    sink = io.BytesIO()
    result = call(alias, ["sh", "-c", LIST_SCRIPT, "sh", check_path(folder), str(limit + 1)], timeout, sink=sink,
                  cap=(limit + 1) * 512)
    if result["exit_code"] == 4:
        raise ValueError("Listing a folder on the bench host failed: it is not a folder")
    if result["exit_code"] != 0:
        raise failure(result, "Listing a folder on the bench host failed")
    names = [n for n in sink.getvalue().decode("utf-8", "replace").split("\n") if n]
    if len(names) > limit:
        raise ValueError(f"Listing a folder on the bench host failed: more than {limit} names")
    return sorted(names)


# Removes the file (or link) $1/$2, never a folder. Prints REMOVED or ABSENT; a folder exits 4.
REMOVE_FILE_SCRIPT = ('p="$1/$2"; if [ -L "$p" ] || [ -f "$p" ]; then rm -f -- "$p" && printf REMOVED; exit $?; fi; '
                      'if [ -e "$p" ]; then exit 4; fi; printf ABSENT')


def remove_file(alias: str, folder: str, name: str, timeout: int = 60) -> bool:
    """Remove one file by its exact name inside folder. True when it was removed, False when it was not there.
    ValueError for a bad name, a folder at that name, or a failed call."""
    check_path(folder)
    if not isinstance(name, str) or not NAME.fullmatch(name) or name in (".", ".."):
        raise ValueError("A remote file name must be [A-Za-z0-9._-]+")
    sink = io.BytesIO()
    result = call(alias, ["sh", "-c", REMOVE_FILE_SCRIPT, "sh", folder, name], timeout, sink=sink, cap=64)
    if result["exit_code"] == 4:
        raise ValueError("Removing a file on the bench host failed: it is a folder")
    if result["exit_code"] != 0:
        raise failure(result, "Removing a file on the bench host failed")
    return sink.getvalue() == b"REMOVED"
