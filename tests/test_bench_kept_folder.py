"""A job folder that finish keeps on the bench host because its files were not copied. Fake bench host (SshStub)."""
import shutil
from unittest.mock import patch

from test_bench_gates import FALSE, RUN_ID, BenchCase, bench_gates, bench_policy, record

MKDIR = shutil.which("mkdir") or "/bin/mkdir"
JOB_ID = RUN_ID[:8] + "-1"
WARNING = "Job folder " + JOB_ID + " on the bench host was kept: its files were not copied"


class KeptFolderTests(BenchCase):
    def setUp(self):
        super().setUp()
        self.write_policy(bench_policy(commands=[
            {"id": "make-out", "argv": [MKDIR, "{job}/out"], "timeout_seconds": 30},
            {"id": "fail", "argv": [FALSE], "timeout_seconds": 30}]))

    def failed_dispatch(self):
        """The first attempt: a file in {job}/out, then a step that failed."""
        steps = [{"kind": "command", "id": command, "params": {}, "phase": "before"} for command in ("make-out", "fail")]
        with self.assertRaisesRegex(ValueError, "Step 2 .fail. exited with 1"):
            self.dispatched({"steps": steps})
        (self.job_dir() / "out/first-attempt.bin").write_bytes(b"1")

    def break_copy(self):
        (self.job_dir() / "out/link").symlink_to("first-attempt.bin")  # the copy refuses links

    def repair_copy(self):
        (self.job_dir() / "out/link").unlink()

    def error_of(self, gate):
        """The error of a gate, which names no machine value and no file of the job."""
        with self.assertRaises(ValueError) as caught:
            gate()
        for private in (str(self.jobs), self.stub.alias, "first-attempt", "out/link"):
            self.assertNotIn(private, str(caught.exception))
        return str(caught.exception)

    def result_error(self):
        failed = [{"node_id": "dispatch", "error": "boom"}]
        with patch.object(bench_gates.rcf, "failed_nodes", return_value=failed):
            return self.error_of(lambda: self.gates.bench_result({}))

    def assert_copied(self):
        """The first attempt's files are in the run's artifacts and not in the job folder."""
        self.assertTrue((self.root / "artifacts/job-attempt-1/out/first-attempt.bin").is_file())
        self.assertFalse((self.job_dir() / "out/first-attempt.bin").exists())

    def assert_new_attempt(self):
        """A resume starts attempt 2: its own first step ran again in a new folder, then its step 2 failed."""
        self.assertIn("Step 2 (fail) exited with 1", self.error_of(self.resume))
        self.assertEqual(self.state.value["attempt"], 2)
        self.assertEqual(list((self.job_dir() / "out").iterdir()), [])

    def finish(self):
        return self.gates.bench_finish({})

    def resume(self):
        with patch.object(self.gates, "run_record", return_value=record()):
            return self.gates.bench_dispatch({"decision": {"decision": "approve", "text": ""}})

    def test_a_resumed_dispatch_keeps_files_that_were_not_copied(self):
        self.failed_dispatch()
        self.break_copy()
        self.error_of(self.finish)
        self.assertTrue((self.job_dir() / "out/first-attempt.bin").is_file())
        before = self.state.value
        error = self.error_of(self.resume)
        kept = list(self.job_dir().rglob("first-attempt.bin"))
        copied = list((self.root / "artifacts").rglob("first-attempt.bin"))
        self.assertTrue(kept or copied, "the only copy is gone")
        self.assertIn("This attempt did not start", error)
        self.assertIn("copy the files by hand, remove the folder, then resume", error[:400])  # result cuts there
        self.assertIn(WARNING, error)
        self.assertEqual(self.state.value, before)

    def test_every_resume_and_finish_stops_at_the_copy_until_it_works(self):
        self.failed_dispatch()
        self.break_copy()
        for _ in range(2):
            self.assertIn(WARNING, self.error_of(self.finish))
            self.assertEqual(self.state.value["finished"]["kept_job"], JOB_ID)
            self.assertIn("This attempt did not start", self.error_of(self.resume))
        self.assertTrue((self.job_dir() / "out/first-attempt.bin").is_file())

    def test_a_folder_copied_and_removed_by_hand_lets_the_run_go_on(self):
        self.failed_dispatch()
        self.break_copy()
        self.error_of(self.finish)
        self.error_of(self.resume)
        shutil.rmtree(self.job_dir())
        self.assert_new_attempt()

    def test_a_resume_that_copies_and_then_fails_at_the_lock_loses_nothing(self):
        self.failed_dispatch()
        self.break_copy()
        self.error_of(self.finish)
        self.repair_copy()
        with patch.object(bench_gates.remote, "take_lock", side_effect=ValueError("no lock")):
            self.assertEqual(self.error_of(self.resume), "no lock")
        self.assert_copied()
        self.assertNotIn("finished", self.state.value)  # the folder is gone, so is its warning
        self.assertNotIn("was kept", self.result_error())
        self.assertIn("Step 2 (fail) exited with 1", self.error_of(self.resume))
        self.assert_copied()

    def test_a_resume_after_a_run_without_finish_copies_first(self):
        self.failed_dispatch()
        self.assert_new_attempt()
        self.assert_copied()

    def test_finish_and_result_warn_of_the_kept_folder(self):
        self.failed_dispatch()
        self.break_copy()
        for error in (self.error_of(self.finish), self.result_error()):
            self.assertIn(WARNING, error)
            self.assertIn("The next gate that takes the bench can remove the folder", error)

    def test_no_warning_when_only_the_lock_or_the_removal_fails(self):
        run = bench_gates.remote.run

        def no_removal(alias, argv, *args, **kwargs):
            failed = {"exit_code": 1, "stdout": "", "stderr": "", "timed_out": False}
            return failed if argv[0] == "rm" else run(alias, argv, *args, **kwargs)
        self.failed_dispatch()
        with patch.object(bench_gates.remote, "run", side_effect=no_removal):
            errors = [self.error_of(self.finish), self.result_error(), self.error_of(self.resume)]
        self.assertIn("Removing the job folder failed", errors[0])
        with patch.object(bench_gates.remote, "release_lock", side_effect=ValueError("no release")):
            errors += [self.error_of(self.finish), self.result_error()]
        self.assertIn("lock: no release", errors[3])
        for error in errors:
            self.assertNotIn("was kept", error)
