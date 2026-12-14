"""Global pytest safeguards: isolate NNOS_APP_ROOT from live production databases."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolate_nnos_app_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Prevent pytest from ever touching live D:\\OS\\data or D:\\OS\\data_damine."""
    isolated_root = tmp_path_factory.mktemp("nnos_pytest_app_root")
    os.environ["NNOS_APP_ROOT"] = str(isolated_root)
    return isolated_root
