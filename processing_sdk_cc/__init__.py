from __future__ import annotations

from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[1]
_repo_root_str = str(_REPO_ROOT)

# When this SDK is checked out as a standalone repository, the repository
# directory is not necessarily named ``processing_sdk_cc``. This package shell
# makes submodules such as ``processing_sdk_cc.bench`` resolve from the repo
# root where the actual source folders live.
if _repo_root_str not in __path__:
    __path__.insert(0, _repo_root_str)
