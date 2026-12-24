"""A column folds to a strip from its title's menu; a click on the strip opens it."""

import pytest

import board


def issue(key, category, status):
    return board.Issue(key=key, summary="", status=status, category=category,
                       issuetype="Task")


ISSUES = [issue("X-1", "new", "To Do"), issue("X-2", "indeterminate", "In Progress"),
          issue("X-3", "done", "Done"), issue("X-4", "done", "Done")]

# Where a column's title is: on its top border.
TITLE = (4, 0)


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


def column(app, category):
    return next(c for c in app.query(board.Column) if c.category == category)


def card(app, key):
    return next(c for c in app.query(board.Card) if c.issue.key == key)


def loaded(app):
    return len(app.query(board.Card)) == len(ISSUES)


async def hide(pilot, app, category):
    await pilot.click(column(app, category), offset=TITLE)
    await wait_for(pilot, lambda: isinstance(app.screen, board.ColumnMenu))
    await pilot.press("enter")
    await wait_for(pilot, lambda: column(app, category).collapsed)


@pytest.mark.asyncio
async def test_the_menu_folds_the_column_and_the_fold_is_saved(app):
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: loaded(app))
        done = column(app, "done")
        wide = done.size.width

        await hide(pilot, app, "done")
        await pilot.pause()

        assert done.size.width < wide
        assert not card(app, "X-3").display
        assert done.border_title == ""
        assert str(done.render()) == "D\no\nn\ne\n\n2"
        assert board.load_collapsed() == {"done"}


@pytest.mark.asyncio
async def test_escape_closes_the_menu_and_leaves_the_column_alone(app):
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: loaded(app))
        await pilot.click(column(app, "done"), offset=TITLE)
        await wait_for(pilot, lambda: isinstance(app.screen, board.ColumnMenu))

        await pilot.press("escape")
        await wait_for(pilot, lambda: not isinstance(app.screen, board.ColumnMenu))

        assert not column(app, "done").collapsed
        assert board.load_collapsed() == set()


@pytest.mark.asyncio
async def test_a_click_on_the_strip_opens_the_column_again(app):
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: loaded(app))
        await hide(pilot, app, "done")

        await pilot.click(column(app, "done"))
        await wait_for(pilot, lambda: not column(app, "done").collapsed)

        assert card(app, "X-3").display
        assert board.load_collapsed() == set()


@pytest.mark.asyncio
async def test_the_board_starts_with_the_saved_columns_folded(app):
    board.save_collapsed("done", True)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: loaded(app))
        assert column(app, "done").collapsed
        assert not column(app, "new").collapsed
        assert not card(app, "X-3").display


@pytest.mark.asyncio
async def test_a_refresh_keeps_the_column_folded(app):
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: loaded(app))
        await hide(pilot, app, "done")
        before = card(app, "X-3")

        await pilot.press("r")
        await wait_for(pilot, lambda: loaded(app) and card(app, "X-3") is not before)
        await pilot.pause()

        assert column(app, "done").collapsed
        assert not card(app, "X-3").display


@pytest.mark.asyncio
async def test_a_card_moved_into_a_folded_column_opens_it(app):
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: loaded(app))
        await hide(pilot, app, "done")
        card(app, "X-2").focus()
        await pilot.pause()

        await pilot.press("right")
        await wait_for(pilot, lambda: card(app, "X-2").parent is column(app, "done"))

        assert not column(app, "done").collapsed
        assert card(app, "X-2").pending_target == "done"


@pytest.mark.asyncio
async def test_the_focus_leaves_a_column_as_it_folds(app):
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: loaded(app))
        card(app, "X-3").focus()
        await pilot.pause()

        await hide(pilot, app, "done")
        await wait_for(pilot, lambda: isinstance(app.focused, board.Card)
                       and app.focused.issue.key == "X-1")


@pytest.mark.asyncio
async def test_folding_a_column_cancels_the_moves_staged_into_it(app):
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: loaded(app))
        card(app, "X-2").focus()
        await pilot.pause()
        await pilot.press("right")
        await wait_for(pilot, lambda: card(app, "X-2").parent is column(app, "done"))

        await hide(pilot, app, "done")
        await wait_for(pilot, lambda: card(app, "X-2").parent is column(app, "indeterminate"))

        assert card(app, "X-2").pending_target is None


@pytest.mark.asyncio
async def test_a_click_below_the_title_opens_no_menu(app):
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: loaded(app))
        await pilot.click(card(app, "X-3"))
        await pilot.click(column(app, "done"), offset=(4, 25))
        await pilot.pause()
        assert not isinstance(app.screen, board.ColumnMenu)
