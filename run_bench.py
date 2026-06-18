from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


THIS_DIR = Path(__file__).resolve().parent
PARENT_DIR = THIS_DIR.parent

for path in (THIS_DIR, PARENT_DIR):
    path_str = str(path)
    if path_str not in sys.path:
        sys.path.insert(0, path_str)


def _install_processing_sdk_alias() -> None:
    init_path = THIS_DIR / "__init__.py"
    if not init_path.is_file():
        return
    current = sys.modules.get("processing_sdk_cc")
    current_file = str(getattr(current, "__file__", "")) if current is not None else ""
    if current_file and Path(current_file).resolve().parent == THIS_DIR:
        return
    spec = importlib.util.spec_from_file_location(
        "processing_sdk_cc",
        init_path,
        submodule_search_locations=[str(THIS_DIR)],
    )
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    sys.modules["processing_sdk_cc"] = module
    spec.loader.exec_module(module)


_install_processing_sdk_alias()

from processing_sdk_cc.bench.run_bench import main


if __name__ == "__main__":
    main()
