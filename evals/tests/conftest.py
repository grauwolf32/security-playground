from pathlib import Path

import pytest

from playground_evals.catalog import Catalog
from playground_evals.paths import RepositoryPaths


@pytest.fixture(scope="session")
def repository_paths() -> RepositoryPaths:
    return RepositoryPaths(Path(__file__).resolve().parents[2])


@pytest.fixture(scope="session")
def catalog(repository_paths: RepositoryPaths) -> Catalog:
    return Catalog(repository_paths)
