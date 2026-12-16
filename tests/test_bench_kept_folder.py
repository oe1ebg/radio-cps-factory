"""A job folder that finish keeps on the bench host because its files were not copied. Fake bench host (SshStub)."""
import shutil
from unittest.mock import patch

from test_bench_gates import FALSE, BenchCase, bench_policy, record

MKDIR = shutil.which("mkdir") or "/bin/mkdir"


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

    def error_of(self, gate):
        with self.assertRaises(ValueError) as caught:
            gate()
        return str(caught.exception)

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
        self.error_of(self.resume)
        kept = list(self.job_dir().rglob("first-attempt.bin"))
        copied = list((self.root / "artifacts").rglob("first-attempt.bin"))
        self.assertTrue(kept or copied, "the only copy is gone")
