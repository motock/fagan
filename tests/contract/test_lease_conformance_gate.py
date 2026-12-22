"""The published lease suite runs against the built-in lease stores.

pipeline/testing/lease_conformance.py is what an out-of-tree lease store package
runs in its own CI. Here it runs against InMemoryLeaseStore and FileLeaseStore,
each on a fresh empty store per test. Importing the published module must not
load ``pipeline.server``.
"""

import itertools
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline.leases import FileLeaseStore, InMemoryLeaseStore
from pipeline.testing.lease_conformance import *

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(params=['memory', 'file'])
def lease_store_factory(request, tmp_path):
    counter = itertools.count()

    def factory(clock):
        if request.param == 'memory':
            return InMemoryLeaseStore(clock=clock)
        return FileLeaseStore(tmp_path / str(next(counter)), clock=clock)

    return factory


def test_lease_suite_module_does_not_load_the_server():
    code = (
        'import sys; import pipeline.testing.lease_conformance; '
        'print("pipeline.server" in sys.modules)'
    )
    result = subprocess.run(
        [sys.executable, '-c', code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == 'False'
