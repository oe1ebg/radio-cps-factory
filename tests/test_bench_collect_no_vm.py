"""Files that bench commands write to {job}/out. Fake bench host (SshStub), no hardware."""
from test_bench_gates import FALSE, BenchCase, bench_policy

READER = """import pathlib, sys
out = pathlib.Path(sys.argv[1])
(out / "read-01").mkdir(parents=True)
(out / "read-01" / "image.bin").write_bytes(b"data")
(out / "SUMMARY.json").write_text("{}")
"""


class CollectWithoutVmStep(BenchCase):
    def setUp(self):
        super().setUp()
        reader = self.root / "reader.py"
        reader.write_text(READER, encoding="utf-8")
        self.write_policy(bench_policy(commands=[
            {"id": "read", "argv": ["python3", str(reader), "{job}/out/reads"], "timeout_seconds": 30},
            {"id": "fail", "argv": [FALSE], "timeout_seconds": 30}]))

    def step(self, command):
        return {"kind": "command", "id": command, "params": {}, "phase": "before"}

    def finish_and_check(self):
        self.assertTrue((self.job_dir() / "out/reads/read-01/image.bin").is_file())  # still on the host
        self.gates.bench_finish({})
        self.assertFalse(self.job_dir().exists())
        copy = self.root / "artifacts/job/out/reads"
        self.assertTrue((copy / "read-01/image.bin").is_file(), "the read is lost")
        self.assertTrue((copy / "SUMMARY.json").is_file())

    def test_no_vm_step(self):
        self.dispatched({"steps": [self.step("read")]})
        self.gates.bench_collect({})
        self.finish_and_check()

    def test_a_later_before_step_fails(self):
        with self.assertRaisesRegex(ValueError, "Step 2 .fail. exited with 1"):
            self.dispatched({"steps": [self.step("read"), self.step("fail")]})
        self.finish_and_check()

    def test_control_with_a_vm_step(self):
        vm = {"kind": "vm", "program": "none", "text": "Write a note.", "outputs": ["note.txt"]}
        self.dispatched({"steps": [self.step("read"), vm]})
        (self.job_dir() / "FAILED").write_text("no\n", encoding="utf-8")
        self.gates.bench_vm_check({})
        self.gates.bench_collect({})
        self.finish_and_check()

    def test_collect_counts_files_in_subfolders_and_says_that_nothing_was_verified(self):
        self.dispatched({"steps": [self.step("read")]})
        self.assertEqual(self.gates.bench_collect({}), {
            "status": "DONE", "outputs": 2, "folder": str(self.root / "artifacts/job/out"),
            "reason": "Every step passed; the batch has no VM step, so no output was verified"})

    def finish_with_a_failed_copy(self):
        link = self.job_dir() / "out/link"
        link.symlink_to("reads")  # the copy refuses links
        with self.assertRaisesRegex(ValueError, "Finish could not clean up on the bench host: job: "):
            self.gates.bench_finish({})
        self.assertTrue((self.job_dir() / "out/reads/read-01/image.bin").is_file())
        self.assertFalse((self.jobs / ".lock").exists())
        return link

    def test_finish_keeps_the_job_folder_when_the_copy_fails(self):
        with self.assertRaisesRegex(ValueError, "Step 2 .fail. exited with 1"):
            self.dispatched({"steps": [self.step("read"), self.step("fail")]})
        self.finish_with_a_failed_copy().unlink()
        self.finish_and_check()

    def test_finish_keeps_the_folder_of_a_vm_job_when_the_copy_fails(self):
        vm = {"kind": "vm", "program": "none", "text": "Write a note.", "outputs": ["note.txt"]}
        self.dispatched({"steps": [self.step("read"), vm]})
        self.finish_with_a_failed_copy()
