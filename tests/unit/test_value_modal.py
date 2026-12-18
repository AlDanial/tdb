"""Double-click / Enter on a leaf row opens its whole value in a modal.

bash scalars and every tcsh variable have no children, so the
Full-Contents tree modal never applied to them, and the Variables View
truncates long values (PATH, aliases, argv) at 80 characters. Languages
opt in with `Presentation.leaf_value_modal`.
"""

from __future__ import annotations

import pytest

from tdb.app import TdbApp
from tdb.dap.types import Scope, Variable
from tdb.languages import registry
from tdb.persist import TdbConfig
from tdb.widgets.full_contents_modal import FullContentsModal
from tdb.widgets.value_modal import ValueModal
from tdb.widgets.variable_view import VariableView

from tests.unit.record_helpers import CaptureRecorder

LONG = "/opt/some/dir/bin:" * 20 + "THE_END"

# Tree rows: 0 Globals, 1 PATH, 2 arr (container)
ROW_PATH = 1
ROW_ARR = 2


def _app(language: str) -> TdbApp:
    app = TdbApp(program="", config=TdbConfig(), recorder=CaptureRecorder())
    app.controller.profile = registry.resolve(language)
    return app


def _populate(view: VariableView, value: str = LONG) -> None:
    view.update_variables(
        [Scope(name="Globals", variables_reference=5)],
        {
            5: [
                Variable(name="PATH", value=value),
                Variable(name="arr", value="array[2]", variables_reference=9),
            ]
        },
    )


async def _double_click(pilot, view: VariableView, row: int) -> None:
    # +1: the view's pane border.
    await pilot.click(view, offset=(8, row + 1), times=2)
    await pilot.pause()


def _shown(modal: ValueModal) -> str:
    return str(modal.query_one("#value").render())


@pytest.mark.parametrize("language", ["bash", "tcsh"])
async def test_double_click_leaf_shows_untruncated_value(language):
    app = _app(language)
    async with app.run_test(size=(140, 50)) as pilot:
        view = app.query_one("#variable-view", VariableView)
        _populate(view)
        await pilot.pause()
        await _double_click(pilot, view, ROW_PATH)
        assert isinstance(app.screen, ValueModal)
        assert _shown(app.screen) == LONG
        assert "PATH" in str(app.screen.query_one("#title").render())


@pytest.mark.parametrize("language", ["bash", "tcsh"])
async def test_enter_on_leaf_opens_modal(language):
    app = _app(language)
    async with app.run_test(size=(140, 50)) as pilot:
        view = app.query_one("#variable-view", VariableView)
        _populate(view)
        view.focus()
        view.cursor_line = ROW_PATH
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ValueModal)


async def test_single_click_on_leaf_opens_nothing():
    app = _app("bash")
    async with app.run_test(size=(140, 50)) as pilot:
        view = app.query_one("#variable-view", VariableView)
        _populate(view)
        await pilot.pause()
        await pilot.click(view, offset=(8, ROW_PATH + 1))
        await pilot.pause()
        assert len(app.screen_stack) == 1


async def test_double_click_container_still_opens_full_contents(monkeypatch):
    app = _app("bash")

    async def variables(ref, start=0, count=0):
        return [Variable(name="0", value='"first"')]

    # The first click also expands the row, which asks the adapter.
    monkeypatch.setattr(app.controller.active_client, "variables", variables)
    async with app.run_test(size=(140, 50)) as pilot:
        view = app.query_one("#variable-view", VariableView)
        _populate(view)
        await pilot.pause()
        await _double_click(pilot, view, ROW_ARR)
        assert isinstance(app.screen, FullContentsModal)


async def test_array_element_row_opens_modal():
    app = _app("bash")
    async with app.run_test(size=(140, 50)) as pilot:
        view = app.query_one("#variable-view", VariableView)
        _populate(view)
        arr = view.root.children[0].children[1]
        view.load_children(arr, [Variable(name="0", value='"first"')])
        arr.expand()
        await pilot.pause()
        await _double_click(pilot, view, ROW_ARR + 1)
        assert isinstance(app.screen, ValueModal)
        assert _shown(app.screen) == '"first"'


async def test_other_languages_keep_leaf_rows_inert():
    app = _app("python")
    async with app.run_test(size=(140, 50)) as pilot:
        view = app.query_one("#variable-view", VariableView)
        _populate(view)
        view.focus()
        await pilot.pause()
        await _double_click(pilot, view, ROW_PATH)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.screen_stack) == 1


@pytest.mark.parametrize("key", ["escape", "q"])
async def test_modal_closes_back_to_the_workspace(key):
    app = _app("bash")
    async with app.run_test(size=(140, 50)) as pilot:
        view = app.query_one("#variable-view", VariableView)
        _populate(view)
        await pilot.pause()
        await _double_click(pilot, view, ROW_PATH)
        assert isinstance(app.screen, ValueModal)
        await pilot.press(key)
        await pilot.pause()
        assert len(app.screen_stack) == 1
        assert app.is_running


async def test_long_value_scrolls_from_the_keyboard():
    app = _app("tcsh")
    async with app.run_test(size=(100, 30)) as pilot:
        app.push_screen(ValueModal("big", "\n".join(map(str, range(500)))))
        await pilot.pause()
        scroll = app.screen.query_one("#value-scroll")
        assert scroll.has_focus
        await pilot.press("end")
        await pilot.pause(0.5)
        assert scroll.scroll_y > 400


async def test_value_and_title_are_not_parsed_as_markup():
    app = _app("tcsh")
    async with app.run_test(size=(100, 30)) as pilot:
        app.push_screen(ValueModal("[x]", "[red]a[/red]\n\\[\\e[0m\\]"))
        await pilot.pause()
        assert _shown(app.screen) == "[red]a[/red]\n\\[\\e[0m\\]"
        assert "[x]" in str(app.screen.query_one("#title").render())


async def test_empty_value_says_so():
    app = _app("tcsh")
    async with app.run_test(size=(100, 30)) as pilot:
        app.push_screen(ValueModal("noglob", ""))
        await pilot.pause()
        assert _shown(app.screen) == "(empty)"
