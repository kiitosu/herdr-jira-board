"""The focused card is scrolled into view when the board is laid out again."""

import pytest

import board


ISSUES = [
    board.Issue(key=f"KAN-{n}", summary=f"issue {n}", status="To Do",
                category="new", issuetype="Task")
    for n in range(1, 11)
]


@pytest.fixture
def app(monkeypatch):
    cfg = board.Config(site="https://example.atlassian.net", email="you@example.com",
                       api_token="t", jql="jql")
    monkeypatch.setattr(board.Config, "load", classmethod(lambda cls, path=None: cfg))
    monkeypatch.setattr(board.Jira, "search", lambda self: list(ISSUES))
    monkeypatch.setattr(board, "agent_statuses", lambda: {})
    return board.BoardApp()


async def wait_for(pilot, predicate):
    for _ in range(50):
        if predicate():
            return
        await pilot.pause(0.05)
    raise AssertionError("condition never became true")


def column_of(app, category):
    return next(c for c in app.query(board.Column) if c.category == category)


def in_view(app, key):
    """Whether `key`'s card is whole on screen in its column."""
    card = next((c for c in app.query(board.Card) if c.issue.key == key), None)
    column = getattr(card, "parent", None)
    return card is not None and isinstance(column, board.Column) \
        and column.can_view_entire(card)


@pytest.mark.asyncio
async def test_a_refresh_scrolls_the_focused_card_back_into_view(app):
    """The symptom: a card at the top of a column that is scrolled down."""
    async with app.run_test(size=(80, 20)) as pilot:
        await wait_for(pilot, lambda: isinstance(app.focused, board.Card))
        column = column_of(app, "new")
        await wait_for(pilot, lambda: column.max_scroll_y > 0)

        # The focus is on KAN-1 at the top; scroll the column away from it.
        assert app.focused.issue.key == "KAN-1"
        column.scroll_to(y=column.max_scroll_y, animate=False)
        await pilot.pause()
        assert not in_view(app, "KAN-1")

        await pilot.press("r")
        await wait_for(pilot, lambda: in_view(app, "KAN-1"))


@pytest.mark.asyncio
async def test_a_card_already_on_screen_is_left_where_it_is(app):
    """Scrolling costs a layout pass, so it only happens when it is needed."""
    async with app.run_test(size=(80, 20)) as pilot:
        await wait_for(pilot, lambda: isinstance(app.focused, board.Card))
        column = column_of(app, "new")
        await wait_for(pilot, lambda: column.max_scroll_y > 0)

        column.scroll_to(y=column.max_scroll_y, animate=False)
        await pilot.pause()
        assert in_view(app, "KAN-10")

        app.show_card("KAN-10")
        await pilot.pause()
        await pilot.pause()
        assert column.scroll_y == column.max_scroll_y
