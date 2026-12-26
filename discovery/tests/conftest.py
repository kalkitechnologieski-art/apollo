"""Make `pytest discovery/tests` work from the repo root, not only from discovery/.

Existing discovery tests import top-level modules (``import queries`` etc.)
because they were run with discovery/ as the cwd. Inserting discovery/ and
the repo root here keeps both invocation styles green.
"""

import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_DISCOVERY = _TESTS.parent
_ROOT = _DISCOVERY.parent
for _p in (str(_DISCOVERY), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
