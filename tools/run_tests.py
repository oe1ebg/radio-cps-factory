#!/usr/bin/env python3
"""Run the unit tests of tests/ in parallel worker processes.

Same tests as `python3 -m unittest discover -s tests`, split by test method over N workers (default: the number of
CPUs). Each worker is its own Python process, so tests share no module state. Exits non-zero when a test fails or
errors, or when no test ran.

    tools/run_tests.py [-j N] [--dir TESTS]
"""
import argparse
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent.parent / "tests"


def split(suite: unittest.TestSuite, ids: list[str], broken: list[unittest.TestCase]) -> None:
    """The ids of every test in a discovered suite, in discovery order, into ids. A module that fails to import is
    a loader stand-in that cannot be loaded again by name; it goes into broken, to run here."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            split(item, ids, broken)
        elif item.id().startswith("unittest.loader."):
            broken.append(item)
        else:
            ids.append(item.id())


def worker(tests: Path) -> int:
    """Run the test ids given on stdin, one per line."""
    sys.path.insert(0, str(tests))
    names = [line.strip() for line in sys.stdin if line.strip()]
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=1).run(suite)
    return 0 if result.wasSuccessful() else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1, help="worker processes")
    parser.add_argument("--dir", type=Path, default=TESTS, help="the test folder (default: tests/)")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    tests = args.dir.resolve()
    if args.worker:
        return worker(tests)

    ids: list[str] = []
    broken: list[unittest.TestCase] = []
    split(unittest.defaultTestLoader.discover(str(tests), top_level_dir=str(tests)), ids, broken)
    if broken:
        unittest.TextTestRunner(stream=sys.stdout, verbosity=1).run(unittest.TestSuite(broken))
        print("FAILED (" + str(len(broken)) + " test modules do not load)")
        return 1
    if not ids:
        print("no tests found")
        return 1
    jobs = max(1, min(args.jobs, len(ids)))
    # Round robin: the tests of one slow class spread over all workers.
    chunks = [ids[k::jobs] for k in range(jobs)]
    start = time.monotonic()
    procs = []
    for chunk in chunks:
        # Output goes to a file, not a pipe: a worker with a long failure report never blocks on a full pipe.
        log = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
        proc = subprocess.Popen([sys.executable, __file__, "--worker", "--dir", str(tests)], cwd=tests,
                                stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        proc.stdin.write("\n".join(chunk) + "\n")
        proc.stdin.close()
        procs.append((proc, log))
    failed = 0
    for k, (proc, log) in enumerate(procs, 1):
        code = proc.wait()
        log.seek(0)
        if code != 0:
            failed += 1
            print("-- worker " + str(k) + " of " + str(jobs) + " failed:")
            print(log.read())
        log.close()
    took = time.monotonic() - start
    print("Ran " + str(len(ids)) + " tests in " + str(jobs) + " workers in " + format(took, ".1f") + "s")
    if failed:
        print("FAILED (" + str(failed) + " of " + str(jobs) + " workers)")
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
