"""Modal that shows the whole value of a variable that has no children.

The Variables View cuts values at 80 characters and shows only their
first line. For shell languages that is most of what there is to see
(PATH, aliases, argv), and none of it is a container the Full-Contents
tree modal could open. The value is already in hand, so unlike that
modal nothing is fetched here.
"""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static


class ValueModal(ModalScreen[None]):
    """Scrollable, word-wrapped text of a single value."""

    DEFAULT_CSS = """
    ValueModal {
        align: center middle;
    }
    ValueModal #dialog {
        width: 90%;
        height: 80%;
        border: solid $primary;
        background: $surface;
        padding: 1 2;
    }
    ValueModal #title {
        height: auto;
        padding-bottom: 1;
    }
    ValueModal #value-scroll {
        height: 1fr;
    }
    """

    BINDINGS = [
        Binding("escape", "dismiss_modal", "Close", show=False),
        Binding("q", "dismiss_modal", "Close", show=False),
    ]

    def __init__(self, title: str, value: str) -> None:
        super().__init__()
        self._title_text = title
        self._value = value

    def compose(self) -> ComposeResult:
        # Text, not str: a value like `[red]` is not markup.
        body = Text(self._value) if self._value else Text("(empty)", style="dim")
        with Vertical(id="dialog"):
            yield Static(Text(self._title_text, style="bold"), id="title")
            with VerticalScroll(id="value-scroll"):
                yield Static(body, id="value")

    def action_dismiss_modal(self) -> None:
        self.dismiss(None)
