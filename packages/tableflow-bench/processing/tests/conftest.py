"""Test metadata stays with the Processing suite."""

import sys
import types
from pathlib import Path

# The CITBench sources live at <package>/src/processing while the tests import
# them under the tableflow_bench.processing namespace. Register the namespace
# mapping here so the suite runs without a packaging step.
_SRC = Path(__file__).resolve().parent.parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

if "tableflow_bench" not in sys.modules:
    _namespace = types.ModuleType("tableflow_bench")
    _namespace.__path__ = [str(_SRC)]
    sys.modules["tableflow_bench"] = _namespace


def pytest_configure(config):
    config.addinivalue_line('markers', 'integration: requires desktop Excel or an installed external agent CLI')
    config.addinivalue_line('markers', 'dataset: requires an explicitly configured external dataset')
