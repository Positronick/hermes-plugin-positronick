"""Run every test under tests/ in a seeded shuffled order, case by case (flatten suites, shuffle cases).

Called by `run_shuffled.sh cases <seed>`; run that, not this. cwd = the plugin root.
usage: run_shuffled_cases.py <seed>
Unlike run_shuffled.py (which shuffles whole modules), this mixes the cases of different test classes and modules,
so it finds a test that only passes because an earlier case left module-level state behind.
"""
import random
import sys
import unittest


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


seed = int(sys.argv[1])
cases = list(flatten(unittest.defaultTestLoader.discover("tests", pattern="test_*.py")))
random.Random(seed).shuffle(cases)
print(f"seed={seed} cases={len(cases)}", flush=True)
result = unittest.TextTestRunner(verbosity=1, stream=sys.stdout).run(unittest.TestSuite(cases))
sys.exit(0 if result.wasSuccessful() else 1)
