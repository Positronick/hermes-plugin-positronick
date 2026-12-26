"""Where a test finds stock Hermes: the tree of this run, ``$HERMES_AGENT_DIR``, which ``scripts/run_stock.sh`` sets.

There is no default: with a fallback to the live checkout, a run on one Hermes version would test the installed one and not say so.
"""

import os
import pathlib
import sys


def use_stock_tree(test, needs):
    """Put the run's stock tree first on ``sys.path`` until ``test`` ends. Skips ``test``, with the reason, when no tree is named or the tree has no file ``needs``."""
    named = os.environ.get("HERMES_AGENT_DIR", "").strip()
    if not named:
        test.skipTest("HERMES_AGENT_DIR is not set; use scripts/run_stock.sh <stock tree> ...")
    tree = pathlib.Path(named)
    if not (tree / needs).is_file():
        test.skipTest(f"the stock tree in HERMES_AGENT_DIR has no {needs}: {tree}")
    sys.path.insert(0, str(tree))
    test.addCleanup(sys.path.remove, str(tree))
