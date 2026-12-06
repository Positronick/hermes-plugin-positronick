"""Run the plugin's test modules in a shuffled (or discover) order. Called by run_shuffled.sh; run that, not this.

usage: run_shuffled.py <seed|discover>   (cwd = the plugin root)
A seed is any integer; the same seed gives the same module order. `discover` is unittest's own order (alphabetical).
"""
import pathlib
import random
import sys
import unittest

root = pathlib.Path(__file__).resolve().parent.parent
tests = root / "tests"
sys.path.insert(0, str(tests))
names = sorted(p.stem for p in tests.glob("test_*.py"))
mode = sys.argv[1] if len(sys.argv) > 1 else "discover"
if mode != "discover":
    random.Random(int(mode)).shuffle(names)
print("module order:", " ".join(n.replace("test_", "") for n in names), flush=True)
suite = unittest.TestSuite()
loader = unittest.TestLoader()
for n in names:
    suite.addTests(loader.loadTestsFromName(n))
result = unittest.TextTestRunner(verbosity=1).run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
