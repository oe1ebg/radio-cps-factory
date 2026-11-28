"""Issue #160 (S3): one gate action reads the run state and fetches each branch once, and its own writes keep what it
read current. Every test counts state reads (MemoryState.reads) or git fetches."""
import fcntl
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_rcf as base  # the module, not its classes: discovery would run every imported test class again

rcf = base.rcf


def own_tests_only(cls):
    """A subclass inherits the tests of its base. Keep only the ones the subclass defines."""
    for name in dir(cls):
        if name.startswith("test") and name not in cls.__dict__:
            setattr(cls, name, None)
    return cls


def in_action(gates, body):
    """Run body(gates) as one gate action, as main() runs an action in its own process."""
    return rcf.gate_action(lambda g, data: body(g))(gates, {})


@own_tests_only
class ActionCacheTests(base.RoundTests):
    def fresh(self):
        """A new Gates object on the same state: a new process."""
        return rcf.Gates(self.repo, self.root / "artifacts", "run1", self.gates.state)

    def reads(self, body):
        before = self.gates.state.reads
        body()
        return self.gates.state.reads - before

    def fetches(self, body):
        seen, execute = [], rcf.execute

        def counting(argv, *args, **kwargs):
            if argv[:2] == ["git", "fetch"]:
                seen.append(argv)
            return execute(argv, *args, **kwargs)

        with patch.object(rcf, "execute", counting):
            body()
        return seen

    def test_context_and_the_approved_digest_are_read_once_per_action(self):
        self.approved()
        gates = self.fresh()
        self.assertEqual(self.reads(lambda: in_action(gates, lambda g: [
            g.context(), g.policy(), g.approved(), g.approved(), g.policy(), g.context()])), 2)
        self.assertEqual(self.reads(lambda: in_action(gates, lambda g: g.approved())), 1)  # a new action reads again
        self.assertEqual(self.reads(lambda: [gates.approved(), gates.approved()]), 2)  # outside an action: every call

    def test_context_is_not_kept_before_init_wrote_it(self):
        def body(g):
            with self.assertRaisesRegex(ValueError, "Run is not initialized"):
                g.context()
            pre = {"ready": True, "policy": rcf.validate_policy(base.policy()), "policy_digest": "d", "pack_digest": "p",
                   "identity_public": g.identity()}
            g.init({"preflight": pre})
            reads = g.state.reads
            self.assertEqual(g.context()["order_id"], "run1")
            self.assertEqual(g.state.reads, reads)  # init's own write, not a new read
        in_action(self.gates, body)

    def test_a_changed_approved_spec_raises_on_every_call_in_an_action(self):
        self.approved()
        path = self.gates.artifacts / "approved-spec.json"
        original = path.read_text()

        def body(g):
            g.approved()
            path.write_text(json.dumps({**json.loads(original), "summary": "Changed after the approval."}))
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "Approved specification changed or was never approved"):
                    g.approved()
            path.write_text(original)
            return g.approved()
        self.assertEqual(in_action(self.fresh(), body)["summary"], "Make the width 8.")

    def test_a_digest_written_in_the_action_replaces_the_kept_one(self):
        """As a path approval does: a new approved-spec.json and its digest. The old file no longer passes."""
        self.approved()

        def body(g):
            old = g.approved()
            new = {**old, "affected_paths": ["docs/new.md", "src/channels.py"]}
            g.save("approved-spec.json", new)
            g.update(approved_spec_digest=rcf.sha(new))
            reads = g.state.reads
            self.assertEqual(g.approved(), new)
            self.assertEqual(g.state.reads, reads)
            g.save("approved-spec.json", old)
            with self.assertRaisesRegex(ValueError, "Approved specification changed or was never approved"):
                g.approved()
        in_action(self.fresh(), body)

    def test_a_failed_state_write_drops_what_the_action_kept(self):
        self.approved()

        def body(g):
            g.approved()
            with patch.object(g.state, "put", side_effect=ValueError("State update failed: conflict")):
                with self.assertRaisesRegex(ValueError, "conflict"):
                    g.update(stage="X")
            reads = g.state.reads
            g.approved()
            g.round_base()
            self.assertEqual(g.state.reads, reads + 2)
        in_action(self.fresh(), body)

    def test_the_round_base_is_read_once_per_action_not_once_per_file(self):
        self.approved()
        self.gates.round_start({})
        names = ["src/f%d.py" % n for n in range(6)]
        for name in names:
            self.write(name, "x = 1\n")
        gates = self.fresh()
        self.assertEqual(self.reads(lambda: in_action(gates, lambda g: [g.base_mode(n) for n in names])), 1)
        self.assertEqual(self.reads(lambda: [gates.base_mode(n) for n in names[:3]]), 3)  # outside an action

    def test_round_start_replaces_the_kept_round_base(self):
        self.approved()

        def body(g):
            self.assertEqual(g.round_base(), {})  # round 0 has none
            g.round_start({})
            reads = g.state.reads
            self.assertEqual(g.round_base()["round"], 1)
            self.assertEqual(g.state.reads, reads)
        in_action(self.fresh(), body)

    def test_a_branch_is_fetched_once_per_action(self):
        self.approved()
        gates = self.fresh()
        seen = self.fetches(lambda: in_action(gates, lambda g: [g.target(), g.target(), g.ahead_of_target()]))
        self.assertEqual(len(seen), 1, seen)
        self.assertEqual(len(self.fetches(lambda: in_action(gates, lambda g: g.target()))), 1)  # a new action fetches
        self.assertEqual(len(self.fetches(lambda: [gates.target(), gates.target()])), 2)  # outside an action

    def test_a_failed_fetch_is_tried_again(self):
        self.approved()

        def body(g):
            for _ in range(2):
                self.assertNotEqual(g.fetch_branch("origin", "missing", "refs/remotes/origin/missing")["exit_code"], 0)
            with self.assertRaisesRegex(ValueError, "git fetch failed: "):
                g.fetch_branch("origin", "missing", "refs/remotes/origin/missing", check=True)
        self.assertEqual(len(self.fetches(lambda: in_action(self.fresh(), body))), 3)

    def test_publish_fetches_the_target_once(self):
        self.approved()
        _, _, verdict = self.round()
        self.assertTrue(verdict["ready"], verdict)
        gates = self.fresh()
        seen = self.fetches(lambda: self.assertEqual(gates.publish({})["status"], "PUSHED"))
        self.assertEqual(len(seen), 1, seen)


class FlockTests(unittest.TestCase):
    def test_wait_for_flock_gives_up_while_another_holder_has_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.lock"
            with open(path, "w") as holder, open(path, "w") as waiter:
                fcntl.flock(holder, fcntl.LOCK_EX)
                self.assertFalse(rcf.wait_for_flock(waiter, 0.05, 0.01))
                fcntl.flock(holder, fcntl.LOCK_UN)
                self.assertTrue(rcf.wait_for_flock(waiter, 0.05, 0.01))


if __name__ == "__main__":
    unittest.main()
