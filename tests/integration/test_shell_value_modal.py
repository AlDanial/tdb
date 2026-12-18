"""Double-clicking a variable in a live bash/tcsh session opens a modal.

Drives the real app against the real adapters: the rows are whatever the
shells report, and the clicks go through the mouse path.
"""

import asyncio
import shutil
import sys

import pytest

from tdb.app import TdbApp
from tdb.languages import registry
from tdb.persist import TdbConfig
from tdb.widgets.value_modal import ValueModal
from tdb.widgets.variable_view import VariableView

from tests.integration.bash_adapter_harness import bash_ok
from tests.unit.record_helpers import CaptureRecorder

LONG = "/opt/some/dir/bin:" * 20 + "THE_END"

BASH_SCRIPT = f"""\
long={LONG}
echo done
"""

TCSH_SCRIPT = f"""\
set long = {LONG}
alias greet 'echo hello'
echo done
"""


async def _wait_until(pilot, pred, timeout=30.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        assert loop.time() < deadline, "condition not met in time"
        await pilot.pause(0.1)


def _find(view: VariableView, scope_name: str, name: str):
    for scope in view.root.children:
        if str(scope.label) == scope_name:
            for node in scope.children:
                if str(node.label).startswith(f"{name} = "):
                    return node
    return None


async def _open(pilot, app, scope: str, name: str) -> str:
    """Double-click `name`; return the text the modal shows, then close it."""
    view = app.query_one("#variable-view", VariableView)
    await _wait_until(pilot, lambda: _find(view, scope, name) is not None)
    node = _find(view, scope, name)
    view.scroll_to_node(node, animate=False)
    await pilot.pause()
    row = node.line - int(view.scroll_y)
    await pilot.click(view, offset=(8, row + 1), times=2)
    await _wait_until(pilot, lambda: isinstance(app.screen, ValueModal), timeout=5)
    assert name in str(app.screen.query_one("#title").render())
    text = str(app.screen.query_one("#value").render())
    await pilot.press("escape")
    await _wait_until(pilot, lambda: len(app.screen_stack) == 1, timeout=5)
    return text


def _app(language: str, program, line: int) -> TdbApp:
    return TdbApp(
        program=str(program),
        config=TdbConfig(),
        recorder=CaptureRecorder(),
        profile=registry.resolve(language),
        cli_breakpoints=[(str(program), line, False, None)],
    )


@pytest.mark.skipif(not bash_ok(), reason="bash >= 4.4 not available")
async def test_bash_variable_opens_modal(tmp_path, monkeypatch):
    monkeypatch.setenv("TDB_TEST_ENV", LONG)
    script = tmp_path / "s.sh"
    script.write_text(BASH_SCRIPT)
    app = _app("bash", script, 2)
    async with app.run_test(size=(140, 50)) as pilot:
        # bash reports scalars in `declare -p` quoting.
        assert await _open(pilot, app, "Globals", "long") == f'"{LONG}"'
        assert await _open(pilot, app, "Environment", "TDB_TEST_ENV") == f'"{LONG}"'
        await app.action_quit_debugger()


@pytest.mark.skipif(
    sys.platform == "win32" or sys.version_info < (3, 11) or not shutil.which("tcsh"),
    reason="tcsh adapter needs tcsh, Unix, and Python 3.11+",
)
async def test_tcsh_variable_opens_modal(tmp_path, monkeypatch):
    monkeypatch.setenv("TDB_TEST_ENV", "\x1b[1mone\ntwo")
    script = tmp_path / "s.csh"
    script.write_text(TCSH_SCRIPT)
    app = _app("tcsh", script, 3)
    async with app.run_test(size=(140, 50)) as pilot:
        assert await _open(pilot, app, "Shell Variables", "long") == LONG
        assert await _open(pilot, app, "Aliases", "greet") == "echo hello"
        # Every line of a multi-line value; its terminal escape is dropped
        # on the way in (dap.messages), as for any DAP text.
        shown = await _open(pilot, app, "Environment", "TDB_TEST_ENV")
        assert shown == "one\ntwo"
        await app.action_quit_debugger()
