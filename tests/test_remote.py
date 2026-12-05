"""SSH to the bench host, against the ssh stand-in in sshstub.py: no network."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shlex
import stat
import tarfile
import tempfile
import time
import unittest

from sshstub import ALIAS, SshStub, remote

LIVE = lambda run_id: True  # noqa: E731
DEAD = lambda run_id: False  # noqa: E731


def owner(run_id="run-a", job_id="run-a-1"):
    return {"run_id": run_id, "job_id": job_id, "purpose": "bench", "taken_at": "2026-01-01T00:00:00Z"}


def tar_bytes(add):
    """A tar stream built by add(archive)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        add(archive)
    buffer.seek(0)
    return buffer


def add_file(archive, name, data=b"x", kind=tarfile.REGTYPE, link=""):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, link
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    archive.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)


class ArgvTests(unittest.TestCase):
    def test_options_alias_and_one_quoted_string(self):
        argv = ["printf", "%s", "a b", "$HOME", "`id`", "it's", ""]
        command = remote.ssh_argv(ALIAS, argv)
        self.assertEqual(command[:12], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                        "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no",
                                        "-o", "ClearAllForwardings=yes", ALIAS])
        self.assertEqual(command[12], "--")
        self.assertEqual(len(command), 14)
        self.assertEqual(shlex.split(command[13]), argv)

    def test_bad_alias_refused(self):
        for alias in ("", "-oProxyCommand=x", "a b", "a;b", "host/x", None, "ä"):
            with self.assertRaises(ValueError, msg=alias):
                remote.ssh_argv(alias, ["true"])

    def test_bad_argv_refused(self):
        for argv in ([], "true", ["true", 1], [""], ["echo", "a\nb"], ["echo", "a\0b"], ["echo", "a\rb"]):
            with self.assertRaises(ValueError, msg=repr(argv)):
                remote.ssh_argv(ALIAS, argv)

    def test_remote_paths(self):
        for path in ("/srv/jobs", "/srv/jobs/a.b-c/x", "/"):
            self.assertEqual(remote.check_path(path), path)
        for path in ("srv/jobs", "", "/srv/../etc", "/srv/..", "/srv/a\nb", "/srv/a\0b", None):
            with self.assertRaises(ValueError, msg=repr(path)):
                remote.check_path(path)


class RunTests(unittest.TestCase):
    def test_runs_argv_literally(self):
        with SshStub() as stub:
            result = remote.run(stub.alias, ["printf", "%s|", "a b", "$HOME", "`echo x`", "it's", ""], 30)
            self.assertEqual(result, {"exit_code": 0, "stdout": "a b|$HOME|`echo x`|it's||", "stderr": "",
                                      "timed_out": False})
            self.assertTrue(all(c["ok"] for c in stub.calls()))

    def test_passes_input_and_exit_code(self):
        with SshStub() as stub:
            result = remote.run(stub.alias, ["sh", "-c", "cat; exit 7"], 30, data=b"hello")
            self.assertEqual((result["exit_code"], result["stdout"]), (7, "hello"))

    def test_failed_connection_is_255_not_an_exception(self):
        with SshStub() as stub:
            stub.set_mode("fail")
            result = remote.run(stub.alias, ["true"], 30)
            self.assertEqual(result["exit_code"], remote.CONNECTION_FAILED)
            self.assertFalse(result["timed_out"])

    def test_hang_times_out(self):
        with SshStub() as stub:
            stub.set_mode("hang")
            started = time.monotonic()
            result = remote.run(stub.alias, ["true"], 1)
            self.assertLess(time.monotonic() - started, 15)
            self.assertEqual((result["exit_code"], result["timed_out"]), (None, True))

    def test_output_is_cut_to_its_end(self):
        with SshStub() as stub:
            script = f"head -c {remote.OUTPUT_LIMIT + 1000} /dev/zero | tr '\\0' a; printf END"
            result = remote.run(stub.alias, ["sh", "-c", script], 30)
            self.assertEqual(len(result["stdout"]), remote.OUTPUT_LIMIT)
            self.assertTrue(result["stdout"].endswith("aEND"))

    def test_bad_input_raises(self):
        with SshStub() as stub:
            for timeout in (0, -1, None, True):
                with self.assertRaises(ValueError):
                    remote.run(stub.alias, ["true"], timeout)
            with self.assertRaises(ValueError):
                remote.run(stub.alias, ["cat"], 10, data="text")
            self.assertEqual(stub.calls(), [])


class FileTests(unittest.TestCase):
    def test_write_and_read(self):
        with SshStub() as stub:
            path = stub.path("JOB.json")
            remote.write_file(stub.alias, path, b'{"a": 1}\n')
            self.assertEqual(Path(path).read_bytes(), b'{"a": 1}\n')
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(remote.read_file(stub.alias, path, 100), b'{"a": 1}\n')
            remote.write_file(stub.alias, path, b"")
            self.assertEqual(remote.read_file(stub.alias, path, 100), b"")
            self.assertEqual(sorted(os.listdir(stub.root)), ["JOB.json"])

    def test_write_replaces_a_link_and_does_not_follow_it(self):
        with SshStub() as stub:
            outside = stub.root / "outside"
            outside.write_bytes(b"keep")
            (stub.root / "CANCELLED").symlink_to(outside)
            remote.write_file(stub.alias, stub.path("CANCELLED"), b"stop")
            self.assertEqual(outside.read_bytes(), b"keep")
            self.assertFalse((stub.root / "CANCELLED").is_symlink())
            self.assertEqual((stub.root / "CANCELLED").read_bytes(), b"stop")

    def test_write_failures_raise(self):
        with SshStub() as stub:
            with self.assertRaisesRegex(ValueError, "exited"):
                remote.write_file(stub.alias, stub.path("missing", "x"), b"x")
            for path in ("relative", stub.path("..", "x")):
                with self.assertRaises(ValueError):
                    remote.write_file(stub.alias, path, b"x")
            with self.assertRaises(ValueError):
                remote.write_file(stub.alias, stub.path("x"), "text")
            stub.set_mode("fail")
            with self.assertRaisesRegex(ValueError, "SSH connection"):
                remote.write_file(stub.alias, stub.path("x"), b"x")

    def test_read_absent_is_none(self):
        with SshStub() as stub:
            self.assertIsNone(remote.read_file(stub.alias, stub.path("RESULTS.md"), 100))

    def test_read_failed_connection_is_an_error_not_absent(self):
        with SshStub() as stub:
            stub.set_mode("fail")
            with self.assertRaisesRegex(ValueError, "SSH connection"):
                remote.read_file(stub.alias, stub.path("RESULTS.md"), 100)
            stub.set_mode("hang")
            with self.assertRaisesRegex(ValueError, "in time"):
                remote.read_file(stub.alias, stub.path("RESULTS.md"), 100, timeout=1)

    def test_read_refuses_large_files_links_and_folders(self):
        with SshStub() as stub:
            (stub.root / "big").write_bytes(b"x" * 101)
            (stub.root / "exact").write_bytes(b"x" * 100)
            self.assertEqual(remote.read_file(stub.alias, stub.path("exact"), 100), b"x" * 100)
            with self.assertRaisesRegex(ValueError, "larger"):
                remote.read_file(stub.alias, stub.path("big"), 100)
            (stub.root / "link").symlink_to(stub.root / "exact")
            (stub.root / "dangling").symlink_to(stub.root / "nothing")
            (stub.root / "folder").mkdir()
            for name in ("link", "dangling", "folder"):
                with self.assertRaisesRegex(ValueError, "not a regular file", msg=name):
                    remote.read_file(stub.alias, stub.path(name), 100)
            for limit in (-1, None, True):
                with self.assertRaises(ValueError):
                    remote.read_file(stub.alias, stub.path("exact"), limit)


class FetchTests(unittest.TestCase):
    def job(self, stub):
        job = stub.root / "job"
        (job / "out" / "sub").mkdir(parents=True)
        (job / "out" / "a.bin").write_bytes(b"A" * 10)
        (job / "out" / "sub" / "b.txt").write_bytes(b"B" * 5)
        (job / "RESULTS.md").write_text("done\nDONE\n", encoding="utf-8")
        return job

    def test_fetches_files_and_folders_and_skips_missing_names(self):
        with SshStub() as stub, tempfile.TemporaryDirectory() as local:
            self.job(stub)
            names = remote.fetch(stub.alias, stub.path("job"), ["out", "RESULTS.md", "RESULT.json"], Path(local), 1000)
            self.assertEqual(names, ["RESULTS.md", "out/a.bin", "out/sub/b.txt"])
            self.assertEqual((Path(local) / "out" / "sub" / "b.txt").read_bytes(), b"BBBBB")
            self.assertEqual(sorted(os.listdir(local)), ["RESULTS.md", "out"])

    def test_nothing_there_is_an_empty_list(self):
        with SshStub() as stub, tempfile.TemporaryDirectory() as local:
            self.job(stub)
            self.assertEqual(remote.fetch(stub.alias, stub.path("job"), ["FAILED"], Path(local), 1000), [])
            self.assertEqual(os.listdir(local), [])

    def test_size_limit_refuses_and_leaves_nothing(self):
        with SshStub() as stub, tempfile.TemporaryDirectory() as local:
            self.job(stub)
            with self.assertRaisesRegex(ValueError, "more than 14 bytes"):
                remote.fetch(stub.alias, stub.path("job"), ["out"], Path(local), 14)
            self.assertEqual(os.listdir(local), [])
            self.assertEqual(remote.fetch(stub.alias, stub.path("job"), ["out"], Path(local), 15),
                             ["out/a.bin", "out/sub/b.txt"])

    def test_stream_above_the_cap_is_stopped(self):
        with SshStub() as stub, tempfile.TemporaryDirectory() as local:
            job = self.job(stub)
            (job / "out" / "huge").write_bytes(b"\0" * (3 * 1024 * 1024))
            saved = remote.FETCH_MAX_MEMBERS
            remote.FETCH_MAX_MEMBERS = 1
            try:
                with self.assertRaisesRegex(ValueError, "more than the limit"):
                    remote.fetch(stub.alias, stub.path("job"), ["out"], Path(local), 10)
            finally:
                remote.FETCH_MAX_MEMBERS = saved
            self.assertEqual(os.listdir(local), [])

    def test_links_in_the_remote_folder_refuse_the_fetch(self):
        with SshStub() as stub, tempfile.TemporaryDirectory() as local:
            job = self.job(stub)
            (job / "out" / "link").symlink_to("/etc/hosts")
            with self.assertRaisesRegex(ValueError, "link"):
                remote.fetch(stub.alias, stub.path("job"), ["out"], Path(local), 1000)
            self.assertEqual(os.listdir(local), [])

    def test_existing_local_names_are_not_overwritten(self):
        with SshStub() as stub, tempfile.TemporaryDirectory() as local:
            self.job(stub)
            (Path(local) / "RESULTS.md").write_text("mine", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "already holds RESULTS.md"):
                remote.fetch(stub.alias, stub.path("job"), ["RESULTS.md", "out"], Path(local), 1000)
            self.assertEqual(sorted(os.listdir(local)), ["RESULTS.md"])
            self.assertEqual((Path(local) / "RESULTS.md").read_text(encoding="utf-8"), "mine")

    def test_failures_raise(self):
        with SshStub() as stub, tempfile.TemporaryDirectory() as local:
            self.job(stub)
            with self.assertRaisesRegex(ValueError, "does not exist"):
                remote.fetch(stub.alias, stub.path("nojob"), ["out"], Path(local), 1000)
            for names in ([], ["../x"], ["/etc"], ["a/../b"], ["."], ["a b"], [""], "out"):
                with self.assertRaises(ValueError, msg=repr(names)):
                    remote.fetch(stub.alias, stub.path("job"), names, Path(local), 1000)
            stub.set_mode("fail")
            with self.assertRaisesRegex(ValueError, "SSH connection"):
                remote.fetch(stub.alias, stub.path("job"), ["out"], Path(local), 1000)
            self.assertEqual(os.listdir(local), [])


class ExtractTests(unittest.TestCase):
    def refused(self, add, roots=("out",), pattern="unsafe|link|twice"):
        with tempfile.TemporaryDirectory() as target:
            with self.assertRaisesRegex(ValueError, pattern):
                remote.extract(tar_bytes(add), Path(target), set(roots), 1000)

    def test_safe_archive(self):
        with tempfile.TemporaryDirectory() as target:
            files = remote.extract(tar_bytes(lambda a: (add_file(a, "out/", kind=tarfile.DIRTYPE),
                                                        add_file(a, "out/x", b"12"))), Path(target), {"out"}, 1000)
            self.assertEqual(files, ["out/x"])
            self.assertEqual((Path(target) / "out" / "x").read_bytes(), b"12")

    def test_unsafe_members_refused(self):
        self.refused(lambda a: add_file(a, "/out/x"))
        self.refused(lambda a: add_file(a, "out/../x"))
        self.refused(lambda a: add_file(a, "../out"))
        self.refused(lambda a: add_file(a, "other/x"))
        self.refused(lambda a: add_file(a, "out/l", kind=tarfile.SYMTYPE, link="/etc/hosts"))
        self.refused(lambda a: add_file(a, "out/h", kind=tarfile.LNKTYPE, link="out/x"))
        self.refused(lambda a: add_file(a, "out/d", kind=tarfile.CHRTYPE))
        self.refused(lambda a: add_file(a, "out/f", kind=tarfile.FIFOTYPE))
        self.refused(lambda a: (add_file(a, "out/x"), add_file(a, "out/x")))

    def test_garbage_refused(self):
        with tempfile.TemporaryDirectory() as target:
            with self.assertRaisesRegex(ValueError, "cannot be read"):
                remote.extract(io.BytesIO(b"no tar" * 200), Path(target), {"out"}, 1000)


class LockTests(unittest.TestCase):
    def lock(self, stub):
        return stub.root / "jobs" / ".lock"

    def jobs(self, stub):
        (stub.root / "jobs").mkdir()
        return stub.path("jobs")

    def plant(self, stub, run_id):
        lock = self.lock(stub)
        lock.mkdir()
        (lock / "owner.json").write_text(json.dumps(owner(run_id)) + "\n", encoding="utf-8")

    def test_take_and_release(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.assertEqual(remote.take_lock(stub.alias, jobs, owner(), LIVE, 0),
                             {"taken": True, "stale_removed": None, "stale_jobs": [], "stale_jobs_refused": 0})
            self.assertEqual(json.loads((self.lock(stub) / "owner.json").read_text(encoding="utf-8")), owner())
            self.assertTrue(remote.release_lock(stub.alias, jobs, "run-a"))
            self.assertFalse(self.lock(stub).exists())
            self.assertFalse(remote.release_lock(stub.alias, jobs, "run-a"))
            self.assertEqual(os.listdir(stub.root / "jobs"), [])

    def test_live_holder_waits_then_fails_naming_it(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.plant(stub, "run-b")
            asked = []
            started = time.monotonic()
            with self.assertRaisesRegex(ValueError, "in use by run run-b"):
                remote.take_lock(stub.alias, jobs, owner(), lambda r: asked.append(r) or True, 1, poll_seconds=0.3)
            self.assertGreaterEqual(time.monotonic() - started, 0.5)
            self.assertGreater(len(asked), 1)
            self.assertEqual(set(asked), {"run-b"})
            self.assertEqual(json.loads((self.lock(stub) / "owner.json").read_text(encoding="utf-8"))["run_id"], "run-b")

    def test_lock_freed_while_waiting_is_taken(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.plant(stub, "run-b")

            def release_then_live(run_id):
                remote.release_lock(stub.alias, jobs, "run-b")
                return True
            result = remote.take_lock(stub.alias, jobs, owner(), release_then_live, 30, poll_seconds=0.1)
            self.assertEqual(result, {"taken": True, "stale_removed": None, "stale_jobs": [], "stale_jobs_refused": 0})
            self.assertEqual(json.loads((self.lock(stub) / "owner.json").read_text(encoding="utf-8"))["run_id"], "run-a")

    def test_stale_lock_is_removed_and_reported(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.plant(stub, "run-b")
            self.assertEqual(remote.take_lock(stub.alias, jobs, owner(), DEAD, 0),
                             {"taken": True, "stale_removed": "run-b", "stale_jobs": ["run-a-1"], "stale_jobs_refused": 0})
            self.assertEqual(json.loads((self.lock(stub) / "owner.json").read_text(encoding="utf-8"))["run_id"], "run-a")
            self.assertEqual(os.listdir(stub.root / "jobs"), [".lock"])

    def test_stale_job_id(self):
        raw = lambda job: json.dumps({"run_id": "run-b", "job_id": job}).encode()  # noqa: E731
        self.assertEqual(remote.stale_job_id(raw("abcdef01-2")), "abcdef01-2")
        self.assertIsNone(remote.stale_job_id(raw(None)))
        self.assertIsNone(remote.stale_job_id(b'{"run_id": "run-b"}'))
        self.assertIsNone(remote.stale_job_id(b"not json"))
        for bad in ("../x", "a/b", ".", "..", "", "A-1", "a b", "x" * 101, 5, ["a"], {"a": 1}):
            self.assertIs(remote.stale_job_id(raw(bad)), False, bad)

    def test_a_stale_lock_with_a_bad_job_id_is_counted_and_not_cleaned(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            (stub.root / "x").mkdir()
            self.lock(stub).mkdir()
            (self.lock(stub) / "owner.json").write_text(json.dumps({"run_id": "run-b", "job_id": "../x"}), encoding="utf-8")
            got = remote.try_lock(stub.alias, jobs, owner(), DEAD)
            self.assertEqual((got["taken"], got["stale_jobs"], got["stale_jobs_refused"]), (True, [], 1))
            cleaned = remote.clean_stale_jobs(stub.alias, jobs, got)
            self.assertEqual(cleaned, {"removed": [], "failed": [], "refused": 1})
            self.assertTrue((stub.root / "x").is_dir())
            self.assertFalse((stub.root / "x" / "CANCELLED").exists())

    def test_clean_stale_jobs_writes_cancelled_and_removes_the_folder(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            folder = stub.root / "jobs" / "run-b-1"
            (folder / "src").mkdir(parents=True)
            (folder / "src" / "f").write_text("x", encoding="utf-8")
            cleaned = remote.clean_stale_jobs(stub.alias, jobs, {"stale_jobs": ["run-b-1", "run-b-2"], "stale_jobs_refused": 0})
            self.assertEqual(cleaned, {"removed": ["run-b-1"], "failed": [], "refused": 0})  # run-b-2 has no folder
            self.assertFalse(folder.exists())
            self.assertEqual(remote.stale_job_record(cleaned), {"bench_job_stale_removed": ["run-b-1"]})
            with self.assertRaises(ValueError):
                remote.clean_stale_jobs(stub.alias, jobs, {"stale_jobs": ["../x"]})

    def test_a_link_as_the_job_folder_is_not_followed(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            target = stub.root / "target"
            target.mkdir()
            (stub.root / "jobs" / "run-b-1").symlink_to(target)
            cleaned = remote.clean_stale_jobs(stub.alias, jobs, {"stale_jobs": ["run-b-1"]})
            self.assertEqual(cleaned, {"removed": [], "failed": [], "refused": 0})
            self.assertTrue(target.is_dir())
            self.assertFalse((target / "CANCELLED").exists())

    def test_own_lock_is_taken_again(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.plant(stub, "run-a")
            again = owner(job_id="run-a-2")
            self.assertEqual(remote.take_lock(stub.alias, jobs, again, LIVE, 0), {"taken": True, "stale_removed": None, "stale_jobs": [], "stale_jobs_refused": 0})
            self.assertEqual(json.loads((self.lock(stub) / "owner.json").read_text(encoding="utf-8")), again)

    def test_lock_without_owner(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.lock(stub).mkdir()
            with self.assertRaisesRegex(ValueError, "being taken"):
                remote.take_lock(stub.alias, jobs, owner(), LIVE, 0)
            old = time.time() - 600
            os.utime(self.lock(stub), (old, old))
            self.assertEqual(remote.take_lock(stub.alias, jobs, owner(), LIVE, 0),
                             {"taken": True, "stale_removed": remote.UNKNOWN_HOLDER, "stale_jobs": [], "stale_jobs_refused": 0})

    def test_unreadable_owner_fails_closed(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.lock(stub).mkdir()
            (self.lock(stub) / "owner.json").write_text("not json", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "cannot be read"):
                remote.take_lock(stub.alias, jobs, owner(), DEAD, 0)
            self.assertFalse(remote.release_lock(stub.alias, jobs, "run-a"))
            self.assertTrue((self.lock(stub) / "owner.json").exists())

    def test_release_keeps_a_lock_of_another_run(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.plant(stub, "run-b")
            self.assertFalse(remote.release_lock(stub.alias, jobs, "run-a"))
            self.assertTrue((self.lock(stub) / "owner.json").exists())

    def test_failures_raise(self):
        with SshStub() as stub:
            with self.assertRaisesRegex(ValueError, "missing or not writable"):
                remote.take_lock(stub.alias, stub.path("nojobs"), owner(), LIVE, 0)
            jobs = self.jobs(stub)
            for bad in ({}, {"run_id": "a b"}, {"run_id": 5}, "run-a"):
                with self.assertRaises(ValueError):
                    remote.take_lock(stub.alias, jobs, bad, LIVE, 0)
            with self.assertRaises(ValueError):
                remote.take_lock(stub.alias, "jobs", owner(), LIVE, 0)
            with self.assertRaises(ValueError):
                remote.take_lock(stub.alias, jobs, owner(), LIVE, -1)
            with self.assertRaises(ValueError):
                remote.release_lock(stub.alias, jobs, "a/b")
            stub.set_mode("fail")
            with self.assertRaisesRegex(ValueError, "SSH connection"):
                remote.take_lock(stub.alias, jobs, owner(), LIVE, 0)
            with self.assertRaisesRegex(ValueError, "SSH connection"):
                remote.release_lock(stub.alias, jobs, "run-a")
            self.assertFalse(self.lock(stub).exists())


    def test_try_lock_never_waits_and_names_a_live_holder(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.plant(stub, "run-b")
            started = time.monotonic()
            result = remote.try_lock(stub.alias, jobs, owner(), LIVE)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual(result, {"taken": False, "stale_removed": None, "stale_jobs": [], "stale_jobs_refused": 0, "holder": "run-b"})
            self.assertEqual(json.loads((self.lock(stub) / "owner.json").read_text(encoding="utf-8"))["run_id"], "run-b")

    def test_try_lock_takes_a_free_lock_removes_a_stale_one_and_retakes_its_own(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.assertEqual(remote.try_lock(stub.alias, jobs, owner(), LIVE),
                             {"taken": True, "stale_removed": None, "stale_jobs": [], "stale_jobs_refused": 0, "holder": None})
            self.assertTrue(remote.release_lock(stub.alias, jobs, "run-a"))
            self.plant(stub, "run-b")
            self.assertEqual(remote.try_lock(stub.alias, jobs, owner(), DEAD),
                             {"taken": True, "stale_removed": "run-b", "stale_jobs": ["run-a-1"], "stale_jobs_refused": 0, "holder": None})
            again = owner(job_id="run-a-2")
            self.assertEqual(remote.try_lock(stub.alias, jobs, again, LIVE)["taken"], True)
            self.assertEqual(json.loads((self.lock(stub) / "owner.json").read_text(encoding="utf-8")), again)

    def test_try_lock_keeps_a_lock_it_cannot_judge(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            self.lock(stub).mkdir()
            self.assertEqual(remote.try_lock(stub.alias, jobs, owner(), LIVE),
                             {"taken": False, "stale_removed": None, "stale_jobs": [], "stale_jobs_refused": 0, "holder": None})  # a lock being taken
            (self.lock(stub) / "owner.json").write_text("not json", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "cannot be read"):
                remote.try_lock(stub.alias, jobs, owner(), DEAD)
            self.assertTrue((self.lock(stub) / "owner.json").exists())


class OrphanJobTests(unittest.TestCase):
    """scan_orphan_jobs: the job folders of ended runs that no gate cleaned."""
    def setUp(self):
        self.stub = SshStub()
        self.stub.__enter__()
        self.addCleanup(self.stub.__exit__, None, None, None)
        self.root = self.stub.root / "jobs"
        self.root.mkdir()
        self.jobs = self.stub.path("jobs")
        self.live: dict[str, bool] = {}

    def is_live(self, run_id):
        return self.live.get(run_id, True)

    def job(self, name, run="run-b", content=None, **files):
        folder = self.root / name
        folder.mkdir()
        (folder / "JOB.json").write_text(json.dumps({"job_id": name, "run_id": run}) if content is None else content,
                                         encoding="utf-8")
        for file, text in files.items():
            (folder / file.replace("_md", ".md")).write_text(text, encoding="utf-8")
        return folder

    def scan(self, holder=None, limit=None):
        return remote.scan_orphan_jobs(self.stub.alias, self.jobs, "run-a", holder, self.is_live, limit)

    def test_an_ended_run_is_cancelled_and_removed(self):
        folder = self.job("run-b-1")
        (folder / "src").mkdir()
        self.live["run-b"] = False
        written = []
        real = remote.write_file
        remote.write_file = lambda alias, path, data, *a, **k: (written.append((path, folder.exists())), real(alias, path, data, *a, **k))[1]
        try:
            got = self.scan()
        finally:
            remote.write_file = real
        self.assertEqual(got, {"removed": ["run-b-1"], "failed": [], "refused": {}, "scan_failed": False})
        self.assertEqual(written, [(str(folder) + "/CANCELLED", True)])
        self.assertFalse(folder.exists())
        self.assertEqual(remote.orphan_job_record(got), {"bench_job_orphan_removed": ["run-b-1"]})

    def test_a_job_with_a_result_gets_no_cancelled(self):
        self.job("run-b-1", RESULTS_md="x\nDONE\n")
        self.job("run-b-2", FAILED="no")
        self.live["run-b"] = False
        written = []
        real = remote.write_file
        remote.write_file = lambda alias, path, data, *a, **k: (written.append(path), real(alias, path, data, *a, **k))[1]
        try:
            got = self.scan()
        finally:
            remote.write_file = real
        self.assertEqual(got["removed"], ["run-b-1", "run-b-2"])
        self.assertEqual(written, [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_a_live_run_and_an_unclear_answer_leave_the_folder(self):
        live = self.job("run-b-1")
        self.job("run-c-1", run="run-c")
        self.live["run-c"] = True
        got = remote.scan_orphan_jobs(self.stub.alias, self.jobs, "run-a", None, lambda run: True)
        self.assertEqual((got["removed"], got["refused"]), ([], {"live": 2}))
        self.assertTrue(live.is_dir())
        self.assertFalse((live / "CANCELLED").exists())

    def test_a_folder_that_does_not_check_out_is_refused_and_untouched(self):
        self.live["run-b"] = False
        (self.root / "no-json").mkdir()
        self.job("bad-json", content="not json")
        self.job("not-object", content="[1]")
        self.job("other-id", content=json.dumps({"job_id": "x", "run_id": "run-b"}))
        self.job("bad-run", content=json.dumps({"job_id": "bad-run", "run_id": "a b"}))
        self.job("dash-run", content=json.dumps({"job_id": "dash-run", "run_id": "-x"}))
        self.job("big", content=json.dumps({"job_id": "big", "run_id": "run-b", "pad": "x" * 5000}))
        self.job("UPPER", content=json.dumps({"job_id": "UPPER", "run_id": "run-b"}))
        (self.root / "link-job").symlink_to(self.stub.root)
        (self.root / "a-file").write_text("x", encoding="utf-8")
        (self.root / "linked-json").mkdir()
        (self.root / "linked-json" / "JOB.json").symlink_to(self.stub.root / "jobs" / "bad-json" / "JOB.json")
        (self.root / ".lock").mkdir()
        (self.root / ".queue").mkdir()
        before = sorted(p.name for p in self.root.iterdir())
        got = self.scan()
        self.assertEqual(got["removed"], [])
        self.assertEqual(got["refused"], {"no_job_file": 1, "unreadable": 6, "mismatch": 1, "bad_run": 2, "name": 1})
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)
        self.assertEqual(list(self.stub.root.glob("CANCELLED")), [])
        for folder in self.root.iterdir():
            self.assertFalse((folder / "CANCELLED").exists(), folder.name)

    def test_the_lock_holders_job_and_this_runs_jobs_are_untouched(self):
        self.live.update({"run-a": False, "run-b": False})
        held = self.job("run-b-1")
        mine = self.job("run-a-1", run="run-a")
        got = self.scan(holder="run-b-1")
        self.assertEqual((got["removed"], got["refused"]), ([], {"own": 2}))
        self.assertTrue(held.is_dir() and mine.is_dir())

    def test_more_names_than_the_limit_touch_nothing(self):
        self.live["run-b"] = False
        for n in range(3):
            self.job(f"run-b-{n}")
        got = self.scan(limit=2)
        self.assertEqual(got, {"removed": [], "failed": [], "refused": {"limit": 1}, "scan_failed": True})
        self.assertEqual(len(list(self.root.iterdir())), 3)
        self.assertEqual(self.scan(limit=3)["removed"], ["run-b-0", "run-b-1", "run-b-2"])  # dot names do not count

    def test_a_remote_failure_is_returned_not_raised(self):
        self.job("run-b-1")
        self.live["run-b"] = False
        self.stub.set_mode("fail")
        got = self.scan()
        self.assertEqual(got, {"removed": [], "failed": [], "refused": {}, "scan_failed": True})
        self.assertEqual(remote.orphan_job_record(got), {"bench_job_orphan_scan_failed": True})

    def test_a_scan_makes_two_calls_and_three_per_orphan(self):
        self.job("run-b-1")
        self.job("run-c-1", run="run-c")
        self.scan()  # nothing ended
        self.assertEqual(len(self.stub.calls()), 2)
        self.live["run-b"] = False
        before = len(self.stub.calls())
        self.scan()
        self.assertEqual(len(self.stub.calls()) - before, 2 + 3)

    def test_the_read_script_frames_each_file_by_its_length(self):
        self.job("one", content="{}\n")
        self.job("two", content="a b\nc d\n")
        (self.root / "none").mkdir()
        self.assertEqual(remote.read_job_files(self.stub.alias, self.jobs, ["none", "one", "two"]),
                         {"none": -1, "one": b"{}\n", "two": b"a b\nc d\n"})
        with self.assertRaises(ValueError):
            remote.read_job_files(self.stub.alias, self.jobs, ["../x"])


class QueueTests(unittest.TestCase):
    def jobs(self, stub):
        (stub.root / "jobs").mkdir()
        return stub.path("jobs")

    def test_ticket_names_sort_in_arrival_order_and_parse_back(self):
        from datetime import datetime, timedelta, timezone
        first = datetime(2026, 1, 2, 3, 4, 5, 999999, tzinfo=timezone.utc)
        later = [first + timedelta(microseconds=1), first + timedelta(seconds=1), first + timedelta(days=400)]
        names = [remote.ticket_name(t, "run-a") for t in [first, *later]]
        self.assertEqual(names[0], "20260102T030405999999Z-run-a.json")
        self.assertEqual(names, sorted(names))
        self.assertEqual(sorted(reversed(names)), names)
        self.assertEqual([remote.ticket_run(n) for n in names], ["run-a"] * 4)
        self.assertEqual(remote.ticket_name(datetime(2026, 1, 2, 5, 4, 5, tzinfo=timezone(timedelta(hours=2))), "r"),
                         "20260102T030405000000Z-r.json")
        for bad in (datetime(2026, 1, 2), "2026", None):
            with self.assertRaises(ValueError):
                remote.ticket_name(bad, "run-a")
        for bad in ("", "a b", "a/b", "x" * 101, None, 5):
            with self.assertRaises(ValueError):
                remote.ticket_name(first, bad)

    def test_only_ticket_names_parse(self):
        good = "20260102T030405123456Z-abc.def_1-2.json"
        self.assertEqual(remote.ticket_run(good), "abc.def_1-2")
        for bad in ("", "README", ".20260102T030405123456Z-a.json.partial", "20260102T030405Z-a.json",
                    "20260102T030405123456Z-a.txt", "20260102T030405123456Z-.json", "20260102T030405123456Z-a b.json",
                    "x20260102T030405123456Z-a.json", "../20260102T030405123456Z-a.json", None, 5):
            self.assertIsNone(remote.ticket_run(bad), repr(bad))

    def test_make_dir_write_list_and_remove(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            folder = remote.queue_path(jobs)
            self.assertEqual(remote.list_names(stub.alias, folder), [])  # a missing folder has no names
            remote.make_dir(stub.alias, folder)
            remote.make_dir(stub.alias, folder)  # again: fine
            self.assertEqual(stat.S_IMODE((stub.root / "jobs" / ".queue").stat().st_mode), 0o700)
            for name in ("b.json", "a.json", ".hidden"):
                remote.write_file(stub.alias, folder + "/" + name, b"{}")
            self.assertEqual(remote.list_names(stub.alias, folder), [".hidden", "a.json", "b.json"])
            self.assertTrue(remote.remove_file(stub.alias, folder, "a.json"))
            self.assertFalse(remote.remove_file(stub.alias, folder, "a.json"))
            self.assertEqual(remote.list_names(stub.alias, folder), [".hidden", "b.json"])

    def test_remove_file_takes_one_exact_name_and_never_a_folder(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            folder = remote.queue_path(jobs)
            remote.make_dir(stub.alias, folder + "/sub")
            remote.write_file(stub.alias, folder + "/keep.json", b"{}")
            (stub.root / "outside").write_text("x", encoding="utf-8")
            os.symlink(stub.root / "outside", stub.root / "jobs" / ".queue" / "link.json")
            for bad in ("", ".", "..", "a/b", "../outside", "a b", "*", "a;b", None, 5):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    remote.remove_file(stub.alias, folder, bad)
            with self.assertRaisesRegex(ValueError, "is a folder"):
                remote.remove_file(stub.alias, folder, "sub")
            self.assertTrue((stub.root / "jobs" / ".queue" / "sub").is_dir())
            self.assertTrue(remote.remove_file(stub.alias, folder, "link.json"))  # the link goes, not its target
            self.assertTrue((stub.root / "outside").exists())
            self.assertEqual(remote.list_names(stub.alias, folder), ["keep.json", "sub"])
            for bad_folder in ("queue", "/a/../b", ""):
                with self.assertRaises(ValueError):
                    remote.remove_file(stub.alias, bad_folder, "keep.json")

    def test_listing_is_bounded_and_refuses_a_link_or_a_file(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            folder = remote.queue_path(jobs)
            remote.make_dir(stub.alias, folder)
            for n in range(5):
                (stub.root / "jobs" / ".queue" / f"n{n}.json").write_text("{}", encoding="utf-8")
            self.assertEqual(len(remote.list_names(stub.alias, folder, limit=5)), 5)
            with self.assertRaisesRegex(ValueError, "more than 4 names"):
                remote.list_names(stub.alias, folder, limit=4)
            for bad in (0, -1, True, "5", None):
                with self.assertRaises(ValueError):
                    remote.list_names(stub.alias, folder, limit=bad)
            (stub.root / "file").write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "not a folder"):
                remote.list_names(stub.alias, stub.path("file"))
            os.symlink(stub.root / "jobs", stub.root / "link")
            with self.assertRaisesRegex(ValueError, "not a folder"):
                remote.list_names(stub.alias, stub.path("link"))

    def test_bad_paths_are_refused_before_any_call(self):
        with SshStub() as stub:
            for bad in ("relative", "/a/../b", "/a\nb", "", None):
                for call in (lambda: remote.list_names(stub.alias, bad), lambda: remote.make_dir(stub.alias, bad),
                             lambda: remote.queue_path(bad)):
                    with self.assertRaises(ValueError, msg=repr(bad)):
                        call()
            self.assertEqual(stub.calls(), [])

    def test_a_failed_connection_is_an_error_not_an_empty_queue(self):
        with SshStub() as stub:
            jobs = self.jobs(stub)
            folder = remote.queue_path(jobs)
            stub.set_mode("fail")
            for call in (lambda: remote.list_names(stub.alias, folder), lambda: remote.make_dir(stub.alias, folder),
                         lambda: remote.remove_file(stub.alias, folder, "a.json")):
                with self.assertRaisesRegex(ValueError, "SSH connection"):
                    call()


if __name__ == "__main__":
    unittest.main()
