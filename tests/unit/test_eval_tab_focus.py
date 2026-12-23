"""Tab in the Evaluate input: completion vs. moving focus to the next view.

Tab moves focus (like every other view) when it would be the first
character of the expression or would follow whitespace; anywhere else it
asks the adapter for completions.  Shift+Tab always moves focus back.
"""

from __future__ import annotations

import pytest

from tdb.app import TdbApp
from tdb.persist import TdbConfig
from tdb.session.controller import DebugController
from tdb.widgets.evaluate_console import EvaluateConsole


@pytest.fixture(autouse=True)
def _isolate_debugger_lifecycle(monkeypatch):
    async def no_op(self, *args, **kwargs):
        pass

    monkeypatch.setattr(DebugController, "start", no_op)
    monkeypatch.setattr(DebugController, "stop", no_op)


@pytest.fixture
def completion_requests(monkeypatch):
    """Record CompletionRequested messages instead of calling the adapter."""
    seen: list[tuple[str, int]] = []

    async def record(self, message: EvaluateConsole.CompletionRequested) -> None:
        seen.append((message.text, message.column))

    monkeypatch.setattr(TdbApp, "on_evaluate_console_completion_requested", record)
    return seen


async def _tab_with(text: str, cursor: int | None = None) -> tuple[str, str]:
    """Type `text` into the Evaluate input, put the cursor at `cursor`
    (default: end), press Tab; return (focused id, input value)."""
    app = TdbApp(program="", config=TdbConfig())
    async with app.run_test() as pilot:
        await pilot.press("ctrl+e")
        await pilot.pause()
        eval_input = app.query_one("#eval-input")
        assert app.focused is eval_input
        eval_input.value = text
        eval_input.cursor_position = len(text) if cursor is None else cursor
        await pilot.press("tab")
        await pilot.pause()
        return app.focused.id, eval_input.value


@pytest.mark.parametrize(
    "text, cursor",
    [
        ("", None),  # empty box: Tab would be the first character
        ("foo", 0),  # cursor at the start of existing text
        ("x ", None),  # after a trailing space
        ("foo bar", 4),  # after the space in the middle
        ("foo(\t", None),  # after any whitespace, not just a space
    ],
)
async def test_tab_moves_focus_at_start_or_after_whitespace(
    text, cursor, completion_requests
):
    focused, value = await _tab_with(text, cursor)
    assert focused == "breakpoint-view"
    assert value == text
    assert completion_requests == []


@pytest.mark.parametrize(
    "text, cursor, column",
    [
        ("foo", None, 4),  # end of a partial name
        ("os.pa", None, 6),  # after a dot-qualified partial name
        ("foo bar", 3, 4),  # right after "foo", before the space
        ("x.", None, 3),  # right after a dot
    ],
)
async def test_tab_completes_after_non_whitespace(
    text, cursor, column, completion_requests
):
    focused, value = await _tab_with(text, cursor)
    assert focused == "eval-input"
    assert value == text
    assert completion_requests == [(text, column)]


async def test_shift_tab_moves_focus_back_even_mid_name(completion_requests):
    app = TdbApp(program="", config=TdbConfig())
    async with app.run_test() as pilot:
        await pilot.press("ctrl+e")
        await pilot.pause()
        eval_input = app.query_one("#eval-input")
        eval_input.value = "foo"
        eval_input.cursor_position = 3
        await pilot.press("shift+tab")
        await pilot.pause()
        assert app.focused.id == "stack-view"
        assert completion_requests == []
