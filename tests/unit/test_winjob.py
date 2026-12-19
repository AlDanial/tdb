"""A debuggee must not outlive an adapter that was killed outright."""

import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")

# Stands in for an adapter: starts a child, ties it to itself, reports, waits.
OWNER = """
import subprocess, sys, time
from tdb._winjob import kill_with_parent
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(kill_with_parent(child.pid), flush=True)
time.sleep(60)
"""


def test_child_dies_with_a_killed_owner():
    owner = subprocess.Popen([sys.executable, "-c", OWNER], stdout=subprocess.PIPE)
    try:
        assert owner.stdout.readline().strip() == b"True"
        owner.kill()
        # The child inherited this pipe, so EOF means the child is gone too.
        # It sleeps for 60 s; without the job this times out.
        owner.communicate(timeout=15)
    finally:
        owner.kill()


def test_unassignable_process_is_reported_not_raised():
    from tdb._winjob import kill_with_parent

    assert kill_with_parent(0) is False
