"""The review board: what it reads, what it sends, and which session it sends to.

The board makes no judgements of its own — Claude writes the reading and the
user sends the replies — so what is worth testing is the wiring: which branch
belongs to which issue, which threads count as open, which of the two prompts
a merge request gets, and when a recorded session is no longer one.
"""

import os

import httpx
import pytest

import board
import review


CFG_RAW = {
    "site": "https://example.atlassian.net",
    "email": "you@example.com",
    "api_token": "t",
    "gitlab": {"host": "gitlab.example.com", "projects": ["my-group/my-app"], "author_id": 7},
    "project_dirs": {"ABC": "~/repos/my-app"},
}


@pytest.fixture(autouse=True)
def isolated_review_state(tmp_path, monkeypatch):
    """Keep the review board's own files out of the real state directory."""
    monkeypatch.setattr(review, "REVIEWS_DIR", tmp_path / "reviews")
    monkeypatch.setattr(review, "MR_SESSIONS_PATH", tmp_path / "mr_sessions.json")
    monkeypatch.setattr(review, "STATE_DIR", tmp_path)


def mr(**kwargs) -> review.MergeRequest:
    base = dict(
        project="my-group/my-app", iid=412, title="t", branch="ABC-123/slug",
        author="you", url="https://gitlab.example.com/my-group/my-app/-/merge_requests/412",
        notes=5, resolved=False, mine=True,
    )
    return review.MergeRequest(**{**base, **kwargs})


# ---- branch -> issue key ----

@pytest.mark.parametrize(
    "branch,expected",
    [
        ("ABC-123/add-tax", "ABC-123"),
        ("ABC-123-add-tax", "ABC-123"),
        ("ABC-123", "ABC-123"),
        ("ABC1-99/x", "ABC1-99"),
        ("feature/ABC-123-add-tax", ""),  # the key must start the branch
        ("rename-thing-to-other", ""),
        ("abc-123/add-tax", ""),  # Jira keys are upper case
        ("", ""),
    ],
)
def test_issue_key_comes_from_the_front_of_the_branch(branch, expected):
    assert review.issue_key_of(branch) == expected


def test_a_merge_request_without_an_issue_key_still_has_a_storage_key():
    assert mr(branch="rename-thing", iid=9).issue_key == ""
    assert mr(branch="rename-thing", iid=9).key == "my-group-my-app-9"


@pytest.mark.parametrize(
    "author,expected",
    [
        ({"username": "renovate-bot"}, True),
        ({"username": "dependabot"}, True),
        ({"username": "someone", "bot": True}, True),
        ({"username": "sato_k"}, False),
        ({}, False),
    ],
)
def test_a_dependency_bots_merge_request_is_not_a_review_of_yours(author, expected):
    assert review.is_bot(author) is expected


# ---- config ----

def test_review_board_is_off_without_a_gitlab_section():
    assert board.GitLabConfig.parse(None) is None
    assert board.GitLabConfig.parse({}) is None


@pytest.mark.parametrize(
    "raw",
    [
        {"projects": ["g/p"], "author_id": 7},  # no host
        {"host": "h", "author_id": 7},  # no projects
        {"host": "h", "projects": ["g/p"]},  # no author id
        {"host": "h", "projects": ["g/p"], "author_id": "nope"},
        {"host": "h", "projects": [], "author_id": 7},
    ],
)
def test_a_half_filled_gitlab_section_is_not_a_configuration(raw):
    assert board.GitLabConfig.parse(raw) is None


def test_a_complete_gitlab_section_builds_api_urls():
    cfg = board.GitLabConfig.parse(
        {"host": "gitlab.example.com/", "projects": ["g/p"], "author_id": 7, "scheme": "http"}
    )
    assert cfg is not None
    assert cfg.projects == ("g/p",)
    assert cfg.api("/users/7/events") == "http://gitlab.example.com/api/v4/users/7/events"


def test_config_load_carries_the_gitlab_section(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        'site = "https://example.atlassian.net"\n'
        'email = "you@example.com"\n'
        'api_token = "t"\n'
        "[gitlab]\n"
        'host = "gitlab.example.com"\n'
        'projects = ["my-group/my-app"]\n'
        "author_id = 7\n"
    )
    cfg = board.Config.load(path)
    assert cfg.gitlab is not None and cfg.gitlab.author_id == 7


# ---- which threads count ----

class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params))
        return FakeResponse(self.payload)


class ReactingClient(FakeClient):
    """A GitLab whose comments carry reactions, keyed by comment id."""

    def __init__(self, payload, reactions):
        super().__init__(payload)
        self.reactions = reactions

    def get(self, url, params=None):
        self.calls.append((url, params))
        if "award_emoji" in url:
            note_id = int(url.split("/notes/")[1].split("/")[0])
            return FakeResponse(self.reactions.get(note_id, []))
        return FakeResponse(self.payload)


def gitlab_reacting(payload, reactions) -> review.GitLab:
    gl = gitlab_with(payload)
    gl.client = ReactingClient(payload, reactions)
    return gl


def gitlab_with(payload) -> review.GitLab:
    cfg = board.GitLabConfig("gitlab.example.com", ("my-group/my-app",), 7)
    gl = review.GitLab.__new__(review.GitLab)
    gl.cfg = cfg
    gl.client = FakeClient(payload)
    return gl


def test_only_unresolved_human_discussions_are_threads():
    gl = gitlab_with(
        [
            {  # resolved: nothing left to answer
                "id": "aaaaaa11",
                "notes": [{"body": "fix this", "resolvable": True, "resolved": True,
                           "author": {"username": "sato_k", "id": 9}}],
            },
            {  # GitLab talking, not a person
                "id": "bbbbbb22",
                "notes": [{"body": "added 3 commits", "system": True,
                           "author": {"username": "sato_k", "id": 9}}],
            },
            {  # open, with a place in the diff
                "id": "cccccc33",
                "notes": [
                    {"body": "rounding is up here", "resolvable": True, "resolved": False,
                     "author": {"username": "sato_k", "id": 9},
                     "position": {"new_path": "src/tax.ts", "new_line": 48}},
                    {"body": "could you confirm?", "resolvable": True, "resolved": False,
                     "author": {"username": "tanaka_y", "id": 11}},
                ],
            },
        ]
    )
    threads = gl.threads(mr())
    assert [th.id for th in threads] == ["cccccc"]
    only = threads[0]
    # The last voice is who is waiting; the first is where the thread hangs.
    assert only.author == "tanaka_y"
    assert only.body == "could you confirm?"
    assert only.where() == "src/tax.ts:48"
    assert only.mine is False


def test_a_thread_you_opened_is_marked_as_yours():
    gl = gitlab_with(
        [{"id": "dddddd44",
          "notes": [{"body": "why?", "resolvable": True, "resolved": False,
                     "author": {"username": "you", "id": 7}}]}]
    )
    assert gl.threads(mr())[0].mine is True


def test_a_bots_automatic_notice_is_not_a_thread_to_answer():
    """A schema-watcher posting "the schema changed" asks nothing of anyone."""
    gl = gitlab_with(
        [{"id": "ffffff66",
          "notes": [{"body": "[automated] the schema changed",
                     "author": {"username": "schema-bot", "id": 99}}]}]
    )
    assert gl.threads(mr()) == []


def test_a_thread_off_the_diff_counts_as_open_though_it_can_never_be_resolved():
    """GitLab omits `resolved` outside the diff; that absence is not agreement."""
    gl = gitlab_with(
        [{"id": "eeeeee55", "individual_note": False,
          "notes": [{"body": "general note", "author": {"username": "sato_k", "id": 9}}]}]
    )
    threads = gl.threads(mr())
    assert len(threads) == 1
    assert threads[0].where() == ""


def test_a_comment_of_your_own_is_not_a_thread_and_waits_on_nobody():
    """`Comment` leaves an individual note; only `Start thread` asks for a reply."""
    gl = gitlab_with(
        [{"id": "cccccc33", "individual_note": True,
          "notes": [{"body": "レビューお願いします", "resolvable": False,
                     "author": {"username": "you", "id": 7}}]}]
    )
    assert gl.threads(mr()) == []


def test_someone_elses_comment_still_waits_on_you():
    """A question is a question whichever button they pressed."""
    gl = gitlab_with(
        [{"id": "bbbbbb22", "individual_note": True,
          "notes": [{"body": "ここ意図通りですか", "resolvable": False,
                     "author": {"username": "sato_k", "id": 9}}]}]
    )
    assert len(gl.threads(mr())) == 1


# ---- which prompt ----

THREADS = [
    review.Thread(id="9f3c1a", author="sato_k", body="rounding is up here",
                  path="src/tax.ts", line=48),
    review.Thread(id="2b7e04", author="tanaka_y", body="one tax rate only"),
]


def test_your_own_merge_request_asks_for_draft_answers():
    text = review.prompt_for(mr(mine=True), THREADS)
    assert "回答案" in text
    assert "指摘に相手がどう答えたか" not in text
    assert "投稿はしないでください" in text


def test_someone_elses_merge_request_asks_what_became_of_your_points():
    text = review.prompt_for(mr(mine=False, author="sato_k"), THREADS)
    assert "sato_k さんの MR" in text
    assert "指摘に相手がどう答えたか" in text
    assert "glab mr diff 412 -R my-group/my-app" in text


def test_the_prompt_carries_the_threads_and_where_to_write():
    text = review.prompt_for(mr(), THREADS)
    assert "スレッド 9f3c1a / sato_k (src/tax.ts:48)" in text
    assert "  > rounding is up here" in text
    assert "スレッド 2b7e04 / tanaka_y\n" in text  # no location, no parentheses
    assert str(review.review_path(mr(), THREADS[0])) in text
    assert mr().url in text


def test_a_long_comment_is_cut_so_one_thread_cannot_fill_the_prompt():
    long_thread = review.Thread(id="x", author="a", body="\n".join(f"line {i}" for i in range(40)))
    text = review.prompt_for(mr(), [long_thread])
    assert "line 11" in text
    assert "line 12" not in text


# ---- which session ----

def app_with(monkeypatch, *, sessions=None, temps=None, statuses=None, dirs=None) -> review.ReviewApp:
    monkeypatch.setenv("GITLAB_TOKEN", "token")
    monkeypatch.setattr(review, "load_sessions", lambda: sessions or {})
    monkeypatch.setattr(review, "load_mr_sessions", lambda: temps or {})
    monkeypatch.setattr(review, "agent_statuses", lambda: statuses)
    cfg = board.Config(
        site="https://example.atlassian.net", email="you@example.com", api_token="t", jql="jql",
        project_dirs={"ABC": "~/repos/my-app"},
        gitlab=board.GitLabConfig("gitlab.example.com", ("my-group/my-app",), 7, dirs=dirs or {}),
    )
    return review.ReviewApp(cfg)


def test_a_row_uses_the_session_of_the_issue_its_branch_names(monkeypatch):
    app = app_with(monkeypatch, sessions={"ABC-123": "w1:p1"}, statuses={"w1:p1": "idle"})
    app.rows = [review.Row(mr(branch="ABC-123/slug"))]
    app.annotate()
    assert app.rows[0].pane == "w1:p1"
    assert app.rows[0].temporary is False


def test_a_recorded_pane_whose_agent_is_gone_is_not_a_session(monkeypatch):
    app = app_with(monkeypatch, sessions={"ABC-123": "w1:p1"}, statuses={})
    app.rows = [review.Row(mr(branch="ABC-123/slug"))]
    app.annotate()
    assert app.rows[0].pane == ""


def test_a_throwaway_session_wins_over_the_issues_own(monkeypatch):
    """A merge request asked about in a temp session keeps answering there.

    Otherwise the second `enter` would send to the issue's session and the
    reading would be split across two conversations.
    """
    app = app_with(
        monkeypatch,
        sessions={"ABC-123": "w1:p1"},
        temps={"my-group-my-app-412": "w2:p1"},
        statuses={"w1:p1": "idle", "w2:p1": "working"},
    )
    app.rows = [review.Row(mr(branch="ABC-123/slug"))]
    app.annotate()
    assert app.rows[0].pane == "w2:p1"
    assert app.rows[0].temporary is True
    assert app.rows[0].status == "working"


def test_a_branch_without_an_issue_key_has_no_session_until_one_is_made(monkeypatch):
    app = app_with(monkeypatch, sessions={"ABC-123": "w1:p1"}, statuses={"w1:p1": "idle"})
    app.rows = [review.Row(mr(branch="rename-thing"))]
    app.annotate()
    assert app.rows[0].pane == ""


def test_the_review_a_session_wrote_is_picked_up(monkeypatch, tmp_path):
    app = app_with(monkeypatch, statuses={})
    review.REVIEWS_DIR.mkdir(parents=True)
    # One file per thread, so the board can show each reading under its thread.
    (review.REVIEWS_DIR / "my-group-my-app-412-9f3c1a.md").write_text(
        "## 要約\n2 点あります。\n")
    row = review.Row(mr())
    row.threads = [review.Thread(id="9f3c1a", author="sato_k", body="rounding")]
    app.rows = [row]
    app.annotate()
    assert "2 点あります。" in row.threads[0].review


def test_a_throwaway_session_opens_in_the_checkout_named_for_its_project(monkeypatch):
    app = app_with(monkeypatch, statuses={}, dirs={"my-group/my-app": "~/repos/my-app"})
    assert app.temp_dir(mr()).endswith("/repos/my-app")


def test_an_unmapped_project_falls_back_to_the_home_directory(monkeypatch):
    """Nothing else is a safer guess: a wrong checkout would have Claude read
    another repository's code as if it were the one under review."""
    app = app_with(monkeypatch, statuses={})
    assert app.temp_dir(mr(project="other/thing")) == os.path.expanduser("~")


# ---- what the token comes from ----

def test_the_token_is_read_from_the_environment_only(monkeypatch):
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    assert review.gitlab_token() == ""
    monkeypatch.setenv("GITLAB_TOKEN", "  secret  ")
    assert review.gitlab_token() == "secret"


# ---- the cursor ----

@pytest.fixture
def ui(monkeypatch):
    """A review board over three merge requests, with no herdr and no GitLab."""
    app = app_with(monkeypatch, statuses={})
    rows = [
        review.Row(mr(iid=1, branch="ABC-1/a", title="first")),
        review.Row(mr(iid=2, branch="ABC-2/b", title="second")),
        review.Row(mr(iid=3, branch="rename", title="third", mine=False, author="sato_k")),
    ]
    app.rows = rows
    monkeypatch.setattr(app, "load", app.populate)
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m: [])
    return app


async def settled(app, pilot):
    for _ in range(50):
        if isinstance(app.focused, review.RowView):
            return app.focused
        await pilot.pause(0.05)
    raise AssertionError("no row ever took the cursor")


@pytest.mark.asyncio
async def test_the_cursor_starts_on_the_first_row(ui):
    async with ui.run_test() as pilot:
        view = await settled(ui, pilot)
        assert view.row.mr.iid == 1


@pytest.mark.asyncio
async def test_the_arrows_move_between_merge_requests_not_into_one(ui):
    """A row holds a scrollable body; `down` must step over it, not into it."""
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("down")
        await pilot.pause()
        assert ui.focused.row.mr.iid == 2
        await pilot.press("down")
        await pilot.pause()
        assert ui.focused.row.mr.iid == 3
        # The last row is the end of the line, not a wrap to the top.
        await pilot.press("down")
        await pilot.pause()
        assert ui.focused.row.mr.iid == 3
        await pilot.press("up")
        await pilot.pause()
        assert ui.focused.row.mr.iid == 2


@pytest.mark.asyncio
async def test_refreshing_keeps_the_cursor_on_the_same_merge_request(ui):
    """Every row is rebuilt by a refresh; the keys that belong to a row would
    have nowhere to go if the cursor were left on the destroyed one."""
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("down")
        await pilot.pause()
        assert ui.focused.row.mr.iid == 2
        await pilot.press("r")
        view = await settled(ui, pilot)
        assert view.row.mr.iid == 2


@pytest.mark.asyncio
async def test_space_opens_and_closes_a_row(ui):
    async with ui.run_test() as pilot:
        view = await settled(ui, pilot)
        assert view.row.expanded is False
        await pilot.press("space")
        await pilot.pause()
        assert view.row.expanded is True
        assert view.has_class("open")
        await pilot.press("space")
        await pilot.pause()
        assert view.row.expanded is False
        assert not view.has_class("open")


@pytest.mark.asyncio
async def test_a_settled_merge_request_opens_and_says_it_is_settled(ui):
    """`space` always does something; a row that refuses it looks broken."""
    ui.rows[0].mr.resolved = True
    async with ui.run_test() as pilot:
        view = await settled(ui, pilot)
        await pilot.press("space")
        await pilot.pause()
        assert view.row.expanded is True
        # Nothing to list inside it, so the row says so instead of opening empty.
        assert view.thread_views == []


@pytest.mark.asyncio
async def test_a_settled_merge_request_is_not_sent_to_a_session(ui, monkeypatch):
    """There are no open threads to read, so `enter` has nothing to send."""
    ui.rows[0].mr.resolved = True
    asked: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "ask", lambda self, view: asked.append(view.row.mr.key))
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("enter")
        await pilot.pause()
        assert asked == []


# ---- putting throwaway sessions away ----

def closing_app(monkeypatch, rows, temps):
    """A board whose `x` records what it asked herdr to do, instead of doing it."""
    app = app_with(monkeypatch, temps=temps, statuses={})
    app.rows = rows
    calls: list[tuple[str, ...]] = []

    def fake_herdr(*args):
        calls.append(args)
        return {"result": {"pane": {"tab_id": "w9:t1"}}}

    monkeypatch.setattr(review, "herdr", fake_herdr)
    monkeypatch.setattr(review, "update_map", lambda path, values=None, drop_keys=(): calls.append(("drop", *drop_keys)))
    monkeypatch.setattr(app, "annotate", lambda: None)
    monkeypatch.setattr(app, "populate", lambda: None)
    monkeypatch.setattr(app, "notify", lambda *a, **k: None)
    return app, calls


def test_a_throwaway_session_is_closed_once_its_merge_request_is_settled(monkeypatch):
    rows = [review.Row(mr(iid=412, resolved=True, mine=False))]
    app, calls = closing_app(monkeypatch, rows, {"my-group-my-app-412": "w9:p1"})
    app.action_close_temp()
    assert ("pane", "get", "w9:p1") in calls
    assert ("tab", "close", "w9:t1") in calls
    assert ("drop", "my-group-my-app-412") in calls


def test_a_throwaway_session_stays_while_its_merge_request_has_comments_open(monkeypatch):
    rows = [review.Row(mr(iid=412, resolved=False, mine=False))]
    app, calls = closing_app(monkeypatch, rows, {"my-group-my-app-412": "w9:p1"})
    app.action_close_temp()
    assert calls == []


# ---- the badge means what the body shows ----

def test_a_merge_request_whose_only_open_thread_is_a_bots_counts_as_settled(monkeypatch):
    """GitLab calls a bot's report an unresolved discussion; the board does not.

    Without this the row says 未解決, and opening it shows nothing at all.
    """
    app = app_with(monkeypatch, statuses={})
    app.rows = [review.Row(mr(resolved=False))]
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m: [])
    app.read_threads()
    assert app.rows[0].mr.resolved is True
    assert app.rows[0].threads == []


def test_a_merge_request_with_a_human_thread_stays_unresolved(monkeypatch):
    app = app_with(monkeypatch, statuses={})
    app.rows = [review.Row(mr(resolved=False))]
    thread = review.Thread(id="a1", author="sato_k", body="is this right?")
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m: [thread])
    app.read_threads()
    assert app.rows[0].mr.resolved is False
    assert app.rows[0].threads == [thread]


def test_a_merge_request_whose_threads_cannot_be_read_keeps_gitlabs_answer(monkeypatch):
    def boom(self, m):
        raise httpx.HTTPError("down")

    app = app_with(monkeypatch, statuses={})
    app.rows = [review.Row(mr(resolved=False))]
    monkeypatch.setattr(review.GitLab, "threads", boom)
    app.read_threads()
    assert app.rows[0].mr.resolved is False


# ---- the column headings ----

def test_every_column_heading_fits_the_column_it_names():
    """A heading wider than its column pushes every column after it out of line."""
    from rich.cells import cell_len

    for name, width in review.COLUMNS.items():
        for lang in ("en", "ja"):
            label = board.MESSAGES[f"col_{name}"][lang]
            # `pad` always leaves one space, so a label may fill width - 1.
            assert cell_len(label) < width, f"{lang} col_{name} is too wide"


def test_the_heading_line_lines_up_with_a_row():
    """The heading's title starts in the same screen column as a row's title."""
    from rich.cells import cell_len

    head = review.column_header().plain
    view = review.RowView(review.Row(mr(iid=412, branch="ABC-123/x", title="unique-title")))
    row = view.render_head().plain
    before_head = cell_len(head[: head.index(board.MESSAGES["col_title"]["ja"])])
    before_row = cell_len(row[: row.index("unique-title")])
    assert before_head == before_row


# ---- whose turn it is ----

def discussion(*authors):
    """One discussion whose notes were written by these users, in order."""
    return [{"id": "d1", "notes": [{"body": f"note {i}", "resolvable": True, "resolved": False,
                                    "author": {"username": name, "id": uid}}
                                   for i, (name, uid) in enumerate(authors)]}]


def test_a_thread_waits_on_you_when_someone_else_wrote_last():
    gl = gitlab_with(discussion(("you", 7), ("sato_k", 9)))
    assert gl.threads(mr())[0].waiting_on_me is True


def test_a_thread_waits_on_them_when_you_wrote_last():
    gl = gitlab_with(discussion(("sato_k", 9), ("you", 7)))
    assert gl.threads(mr())[0].waiting_on_me is False


@pytest.mark.parametrize(
    "waiting,expected",
    [
        ([True, False], "state_yours"),
        ([False, False], "state_theirs"),
        ([True, True], "state_yours"),
    ],
)
def test_a_row_is_yours_when_any_of_its_threads_waits_on_you(waiting, expected):
    row = review.Row(mr(resolved=False))
    row.threads = [review.Thread(id=str(i), author="a", body="b", waiting_on_me=w)
                   for i, w in enumerate(waiting)]
    head = review.RowView(row).render_head().plain
    assert board.MESSAGES[expected]["ja"] in head


def test_a_settled_row_says_so_however_its_threads_read():
    row = review.Row(mr(resolved=True))
    head = review.RowView(row).render_head().plain
    assert board.MESSAGES["state_settled"]["ja"] in head


# ---- how the reading is shown ----

def test_claudes_reading_is_rendered_as_markdown():
    """Claude writes Markdown; shown as plain text it reads as noise."""
    from rich.markdown import Markdown

    thread = review.Thread(id="a1", author="sato_k", body="b", review="# heading\n\n- a point")
    assert isinstance(review.ThreadView(mr(), thread).reading(), Markdown)


def test_a_thread_with_no_reading_says_why_in_plain_text():
    thread = review.Thread(id="a1", author="sato_k", body="b")
    reading = review.ThreadView(mr(), thread).reading()
    assert board.MESSAGES["review_absent"]["ja"] in reading.plain


# ---- the cursor survives the app losing focus ----

@pytest.mark.asyncio
async def test_the_keys_still_find_a_row_after_the_app_is_blurred(ui):
    """herdr blurs the app when another pane takes the terminal's focus.

    Textual lets go of the focused widget with it, and without this the board
    answers nothing: space, enter and the arrows all look up `self.focused`.
    """
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("down")
        await pilot.pause()
        assert ui.cursor == ui.rows[1].mr.key

        ui.screen.set_focus(None)
        await pilot.pause()
        assert ui.focused is None

        await pilot.press("space")
        await pilot.pause()
        assert ui.rows[1].expanded is True


# ---- threads are rows of their own ----

def ui_with_threads(monkeypatch, *threads):
    app = app_with(monkeypatch, statuses={})
    row = review.Row(mr(iid=412))
    row.threads = list(threads)
    app.rows = [row]
    monkeypatch.setattr(app, "load", app.populate)
    return app


@pytest.mark.asyncio
async def test_a_threads_row_appears_only_while_its_merge_request_is_open(monkeypatch):
    """A thread of a closed merge request is not on screen, so skip it."""
    app = ui_with_threads(monkeypatch,
                          review.Thread(id="a1", author="sato_k", body="first"),
                          review.Thread(id="b2", author="tanaka_y", body="second"))
    async with app.run_test() as pilot:
        await settled(app, pilot)
        assert [line.key for line in app.navigable()] == ["my-group-my-app-412"]
        await pilot.press("space")
        await pilot.pause()
        assert [line.key for line in app.navigable()] == [
            "my-group-my-app-412", "my-group-my-app-412-a1", "my-group-my-app-412-b2"]


@pytest.mark.asyncio
async def test_the_arrows_walk_into_the_threads_and_back_out(monkeypatch):
    app = ui_with_threads(monkeypatch,
                          review.Thread(id="a1", author="sato_k", body="first"),
                          review.Thread(id="b2", author="tanaka_y", body="second"))
    async with app.run_test() as pilot:
        await settled(app, pilot)
        await pilot.press("space")
        await pilot.pause()
        await pilot.press("down")
        await pilot.pause()
        assert app.cursor == "my-group-my-app-412-a1"
        await pilot.press("space")
        await pilot.pause()
        assert app.rows[0].threads[0].expanded is True
        await pilot.press("up")
        await pilot.pause()
        assert app.cursor == "my-group-my-app-412"


@pytest.mark.asyncio
async def test_enter_on_a_thread_sends_that_thread_alone(monkeypatch):
    first = review.Thread(id="a1", author="sato_k", body="first")
    second = review.Thread(id="b2", author="tanaka_y", body="second")
    app = ui_with_threads(monkeypatch, first, second)
    sent: list[list[str]] = []
    monkeypatch.setattr(review.ReviewApp, "ask",
                        lambda self, view, one=None: sent.append(
                            [one.id] if one else [th.id for th in view.row.threads]))
    async with app.run_test() as pilot:
        await settled(app, pilot)
        await pilot.press("space")
        await pilot.pause()
        await pilot.press("down")
        await pilot.press("down")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert sent == [["b2"]]


@pytest.mark.asyncio
async def test_enter_on_the_merge_request_sends_every_thread(monkeypatch):
    app = ui_with_threads(monkeypatch,
                          review.Thread(id="a1", author="sato_k", body="first"),
                          review.Thread(id="b2", author="tanaka_y", body="second"))
    sent: list[list[str]] = []
    monkeypatch.setattr(review.ReviewApp, "ask",
                        lambda self, view, one=None: sent.append(
                            [one.id] if one else [th.id for th in view.row.threads]))
    async with app.run_test() as pilot:
        await settled(app, pilot)
        await pilot.press("enter")
        await pilot.pause()
        assert sent == [["a1", "b2"]]


def test_the_prompt_for_one_thread_names_only_that_threads_file():
    text = review.prompt_for(mr(), [THREADS[1]])
    assert str(review.review_path(mr(), THREADS[1])) in text
    assert str(review.review_path(mr(), THREADS[0])) not in text
    assert "1 件あります" in text


# ---- the thumbs up a merge request and its threads already carry ----

class RoutedClient:
    """A fake GitLab that answers by URL, so award calls can differ per note."""

    def __init__(self, routes, fail=()):
        self.routes = routes
        self.fail = tuple(fail)
        self.calls = []

    def get(self, url, params=None):
        self.calls.append(url)
        if any(url.endswith(tail) for tail in self.fail):
            raise httpx.HTTPError("down")
        for tail, payload in self.routes.items():
            if url.endswith(tail):
                return FakeResponse(payload)
        return FakeResponse([])


def gitlab_routed(routes, fail=()) -> review.GitLab:
    cfg = board.GitLabConfig("gitlab.example.com", ("my-group/my-app",), 7)
    gl = review.GitLab.__new__(review.GitLab)
    gl.cfg = cfg
    gl.client = RoutedClient(routes, fail)
    return gl


def test_a_thread_keeps_the_ids_of_its_comments():
    """Award emoji are served per comment, so the ids have to survive."""
    gl = gitlab_with(
        [{"id": "eeeeee55",
          "notes": [
              {"id": 1, "body": "why?", "resolvable": True, "resolved": False,
               "author": {"username": "sato_k", "id": 9}},
              {"id": 2, "body": "because", "resolvable": True, "resolved": False,
               "author": {"username": "you", "id": 7}},
          ]}]
    )
    assert gl.threads(mr())[0].note_ids == (1, 2)


def test_thumbs_counts_only_thumbs_up_over_a_threads_comments():
    gl = gitlab_routed({
        "notes/1/award_emoji": [{"name": "thumbsup"}, {"name": "tada"}],
        "notes/2/award_emoji": [{"name": "thumbsup"}],
    })
    thread = review.Thread(id="e", author="sato_k", body="why?", note_ids=(1, 2))
    assert gl.thumbs(mr(), thread) == 2


def test_one_unreadable_comment_does_not_lose_the_rest_of_the_count():
    gl = gitlab_routed({"notes/2/award_emoji": [{"name": "thumbsup"}]},
                       fail=("notes/1/award_emoji",))
    thread = review.Thread(id="e", author="sato_k", body="why?", note_ids=(1, 2))
    assert gl.thumbs(mr(), thread) == 1


def test_a_thread_with_no_comments_asks_gitlab_nothing():
    gl = gitlab_routed({})
    assert gl.thumbs(mr(), review.Thread(id="e", author="sato_k", body="why?")) == 0
    assert gl.client.calls == []


def test_a_merge_request_shows_the_thumbs_up_it_has():
    head = review.RowView(review.Row(mr(upvotes=2))).render_head().plain
    assert "\N{THUMBS UP SIGN} 2" in head


def test_a_merge_request_nobody_gave_a_thumbs_up_shows_none():
    head = review.RowView(review.Row(mr(upvotes=0))).render_head().plain
    assert "\N{THUMBS UP SIGN}" not in head


def test_a_thread_shows_the_thumbs_up_it_has():
    thread = review.Thread(id="eeeeee", author="sato_k", body="why?", thumbs=1)
    head = review.ThreadView(mr(), thread).render_head().plain
    assert "\N{THUMBS UP SIGN} 1" in head


# ---- on someone else's merge request, only your own threads count ----

def thread_of(*authors, discussion_id="ffffff66"):
    """One open discussion written by these users, in order."""
    return [{"id": discussion_id,
             "notes": [{"body": f"note {i}", "resolvable": True, "resolved": False,
                        "author": {"username": name, "id": uid}}
                       for i, (name, uid) in enumerate(authors)]}]


def test_a_thread_you_never_joined_is_not_yours_to_answer():
    """Two other people arguing on their merge request is not your review."""
    gl = gitlab_with(thread_of(("sato_k", 9), ("tanaka_y", 11)))
    assert gl.threads(mr(mine=False)) == []


def test_a_thread_you_wrote_in_counts_on_someone_elses_merge_request():
    gl = gitlab_with(thread_of(("sato_k", 9), ("you", 7)))
    threads = gl.threads(mr(mine=False))
    assert [th.id for th in threads] == ["ffffff"]
    assert threads[0].waiting_on_me is False


def test_their_answer_to_your_point_waits_on_you():
    gl = gitlab_with(thread_of(("you", 7), ("sato_k", 9)))
    assert gl.threads(mr(mine=False))[0].waiting_on_me is True


def test_every_open_thread_counts_on_your_own_merge_request():
    """On yours, a thread between two reviewers is still yours to land."""
    gl = gitlab_with(thread_of(("sato_k", 9), ("tanaka_y", 11)))
    assert [th.id for th in gl.threads(mr(mine=True))] == ["ffffff"]


def test_someone_elses_merge_request_with_none_of_your_threads_reads_settled():
    row = review.Row(mr(mine=False, resolved=False))
    row.threads = []
    row.mr.resolved = not row.threads
    head = review.RowView(row).render_head().plain
    assert board.MESSAGES["state_settled"]["ja"] in head


# ---- how long since it moved ----

def ago(**kwargs):
    """An ISO time that many units before now, as GitLab writes them."""
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(**kwargs)).isoformat()


@pytest.mark.parametrize(
    "delta,expected",
    [
        ({"seconds": 10}, "0分前"),
        ({"minutes": 45}, "45分前"),
        ({"minutes": 59}, "59分前"),
        ({"hours": 1}, "1時間前"),
        ({"hours": 23}, "23時間前"),
        ({"days": 1}, "1日前"),
        ({"days": 9}, "9日前"),
        ({"days": 400}, "99日前"),  # capped, so the column cannot overrun
    ],
)
def test_age_reads_as_how_long_ago(delta, expected):
    assert review.age(ago(**delta)) == expected


def test_a_time_in_the_future_is_not_negative():
    """Clock skew between GitLab and here must not print `-3分前`."""
    from datetime import datetime, timedelta, timezone
    ahead = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    assert review.age(ahead) == "0分前"


@pytest.mark.parametrize("value", ["", "not a time", "2026-13-45"])
def test_an_unreadable_time_shows_nothing(value):
    """A row says nothing rather than a wrong number."""
    assert review.age(value) == ""


def test_gitlabs_own_format_parses():
    """GitLab writes `2026-12-04T13:31:08.494+09:00`."""
    assert review.age("2020-01-01T00:00:00.000+09:00") == "99日前"


def test_a_merge_request_shows_how_long_since_it_moved():
    head = review.RowView(review.Row(mr(updated_at=ago(days=3)))).render_head().plain
    assert "3日前" in head


def test_a_thread_shows_when_its_last_comment_was_written():
    thread = review.Thread(id="eeeeee", author="sato_k", body="why?",
                           updated_at=ago(hours=2))
    assert "2時間前" in review.ThreadView(mr(), thread).render_head().plain


def test_the_last_comment_is_what_dates_a_thread():
    gl = gitlab_with(
        [{"id": "aaaaaa11",
          "notes": [
              {"id": 1, "body": "why?", "resolvable": True, "resolved": False,
               "created_at": "2026-11-01T10:00:00.000+09:00",
               "author": {"username": "sato_k", "id": 9}},
              {"id": 2, "body": "because", "resolvable": True, "resolved": False,
               "created_at": "2026-12-01T10:00:00.000+09:00",
               "author": {"username": "you", "id": 7}},
          ]}]
    )
    assert gl.threads(mr())[0].updated_at == "2026-12-01T10:00:00.000+09:00"


# ---- what a read of the board costs ----

ONE_OPEN_THREAD = [
    {"id": "ffffff66",
     "notes": [
         {"id": 11, "body": "why?", "resolvable": True, "resolved": False,
          "author": {"username": "sato_k", "id": 9}},
         {"id": 12, "body": "because", "resolvable": True, "resolved": False,
          "author": {"username": "you", "id": 7}},
     ]}
]


def board_over_one_thread(monkeypatch):
    """A board of one merge request carrying one unresolved thread."""
    app = app_with(monkeypatch, statuses={})
    app.gitlab = gitlab_routed({
        "/discussions": ONE_OPEN_THREAD,
        "/notes/11/award_emoji": [{"name": "thumbsup"}],
        "/notes/12/award_emoji": [{"name": "thumbsup"}, {"name": "rocket"}],
    })
    app.rows = [review.Row(mr(iid=412))]
    return app


def awards_asked(app) -> list:
    return [url for url in app.gitlab.client.calls if "award_emoji" in url]


def test_reading_the_board_asks_for_no_award_emoji(monkeypatch):
    """The count is only on screen once a row is opened, so a read skips it."""
    app = board_over_one_thread(monkeypatch)
    app.read_threads()
    assert len(app.rows[0].threads) == 1
    assert app.rows[0].threads[0].thumbs is None
    assert awards_asked(app) == []


def test_an_uncounted_thread_shows_no_number_rather_than_zero():
    """`👍 0` would say nobody gave one; nothing says nobody has looked."""
    thread = review.Thread(id="a1", author="sato_k", body="why?")
    assert review.thumbs_label(thread.thumbs) == ""


def test_the_rows_are_read_at_once_not_one_after_another(monkeypatch):
    """Three rows read in turn would never let all three meet at the barrier."""
    import threading

    barrier = threading.Barrier(3, timeout=5)
    app = app_with(monkeypatch, statuses={})
    app.rows = [review.Row(mr(iid=i)) for i in (1, 2, 3)]
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m: barrier.wait() and [])
    app.read_threads()  # raises BrokenBarrierError if the reads do not overlap


def test_a_row_that_fails_does_not_take_the_others_down(monkeypatch):
    """One merge request GitLab will not answer for is not the whole board."""
    app = app_with(monkeypatch, statuses={})
    app.rows = [review.Row(mr(iid=1)), review.Row(mr(iid=2))]

    def answer_only_the_second(self, m):
        if m.iid == 1:
            raise httpx.HTTPError("down")
        return [review.Thread(id="b2", author="sato_k", body="why?")]

    monkeypatch.setattr(review.GitLab, "threads", answer_only_the_second)
    app.read_threads()
    assert app.rows[0].threads == []
    assert len(app.rows[1].threads) == 1


@pytest.mark.asyncio
async def test_opening_a_merge_request_counts_its_thumbs(monkeypatch):
    """The count the board skipped at the read is paid for here instead."""
    app = board_over_one_thread(monkeypatch)
    app.read_threads()
    monkeypatch.setattr(app, "load", app.populate)
    async with app.run_test() as pilot:
        await settled(app, pilot)
        await pilot.press("space")
        for _ in range(50):
            if app.rows[0].threads[0].thumbs is not None:
                break
            await pilot.pause(0.05)
        else:
            raise AssertionError("the thumbs were never counted")
        assert app.rows[0].threads[0].thumbs == 2  # one per comment, rocket aside
        assert len(awards_asked(app)) == 2


@pytest.mark.asyncio
async def test_closing_and_opening_a_row_again_counts_nothing_twice(monkeypatch):
    """A second open shows what the first one counted, and costs no request."""
    app = board_over_one_thread(monkeypatch)
    app.read_threads()
    monkeypatch.setattr(app, "load", app.populate)
    async with app.run_test() as pilot:
        await settled(app, pilot)
        await pilot.press("space")
        for _ in range(50):
            if app.rows[0].threads[0].thumbs is not None:
                break
            await pilot.pause(0.05)
        asked = len(awards_asked(app))
        await pilot.press("space")  # closed
        await pilot.press("space")  # open again
        await pilot.pause(0.2)
        assert len(awards_asked(app)) == asked
        assert app.rows[0].threads[0].thumbs == 2


# ---- the loading circle ----

def spinner_text(app) -> str:
    """What the line above the board says right now."""
    return str(app.query_one("#spinner", review.Static).render())


@pytest.mark.asyncio
async def test_the_circle_turns_and_names_what_is_taking_the_time(ui):
    """A still circle reads as a frozen board, so each tick must move it."""
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        seen = []
        for _ in range(len(review.SPINNER)):
            ui.turn_spinner()
            await pilot.pause()
            seen.append(spinner_text(ui))
        assert all(text.endswith(" 更新中") for text in seen)
        assert len({text[0] for text in seen}) == len(review.SPINNER)


@pytest.mark.asyncio
async def test_the_circle_comes_back_round_rather_than_running_off_the_end(ui):
    """The frame counter only ever climbs, so the frames have to wrap."""
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        ui.frame = len(review.SPINNER) * 3
        ui.turn_spinner()
        await pilot.pause()
        assert spinner_text(ui)[0] == review.SPINNER[0]


@pytest.mark.asyncio
async def test_the_circle_shows_while_a_read_runs_and_is_gone_when_it_ends(monkeypatch):
    """The whole point: the board says it is working, then stops saying so."""
    import threading

    gate = threading.Event()
    app = app_with(monkeypatch, statuses={})
    monkeypatch.setattr(review.GitLab, "mine", lambda self, p: gate.wait(5) and [])
    monkeypatch.setattr(review.GitLab, "commented", lambda self, p, m: [])
    async with app.run_test() as pilot:
        for _ in range(50):
            if spinner_text(app):
                break
            await pilot.pause(0.05)
        else:
            raise AssertionError("the circle never appeared while the read ran")
        gate.set()
        for _ in range(60):
            if not spinner_text(app):
                return
            await pilot.pause(0.05)
        raise AssertionError("the circle kept turning after the read ended")


# ---- what `o` opens ----

@pytest.fixture
def ui_thread(monkeypatch):
    """A review board over one merge request that has an open thread."""
    app = app_with(monkeypatch, statuses={})
    row = review.Row(mr(iid=9, branch="ABC-9/a", title="only"))
    row.threads = [review.Thread(id="abc123", author="sato_k", body="why?",
                                 note_ids=(77, 78))]
    app.rows = [row]
    monkeypatch.setattr(app, "load", app.populate)
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m: [])
    return app


@pytest.mark.asyncio
async def test_o_on_a_thread_opens_that_thread(ui_thread, monkeypatch):
    """The top of a merge request with fifty threads is not where you were."""
    opened = []
    monkeypatch.setattr(review, "open_url", lambda url: opened.append(url))
    async with ui_thread.run_test() as pilot:
        await settled(ui_thread, pilot)
        await pilot.press("space")
        await pilot.pause()
        await pilot.press("down")
        await pilot.pause()
        assert isinstance(ui_thread.focused, review.ThreadView)
        await pilot.press("o")
        await pilot.pause()
    assert opened == [mr().url + "#note_77"]


@pytest.mark.asyncio
async def test_o_on_a_merge_request_still_opens_the_merge_request(ui_thread, monkeypatch):
    opened = []
    monkeypatch.setattr(review, "open_url", lambda url: opened.append(url))
    async with ui_thread.run_test() as pilot:
        await settled(ui_thread, pilot)
        await pilot.press("o")
        await pilot.pause()
    assert opened == [mr().url]


@pytest.mark.asyncio
async def test_a_thread_without_comment_ids_opens_the_merge_request(ui_thread, monkeypatch):
    """Nothing to anchor on is no reason to open nothing."""
    ui_thread.rows[0].threads[0].note_ids = ()
    opened = []
    monkeypatch.setattr(review, "open_url", lambda url: opened.append(url))
    async with ui_thread.run_test() as pilot:
        await settled(ui_thread, pilot)
        await pilot.press("space")
        await pilot.pause()
        await pilot.press("down")
        await pilot.pause()
        await pilot.press("o")
        await pilot.pause()
    assert opened == [mr().url]


# ---- where `enter` takes you ----

@pytest.mark.asyncio
async def test_a_settled_merge_request_still_takes_you_to_its_session(ui, monkeypatch):
    """`enter` on a settled row used to answer nothing, which reads as broken."""
    ui.rows[0].mr.resolved = True
    ui.rows[0].pane = "w1:p1"
    monkeypatch.setattr(review, "agent_statuses", lambda: {"w1:p1": "idle"})
    asked: list[str] = []
    went: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "ask", lambda self, view: asked.append(view.row.mr.key))
    monkeypatch.setattr(review.ReviewApp, "focus_session", lambda self, pane: went.append(pane))
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("enter")
        for _ in range(50):
            if went:
                break
            await pilot.pause(0.05)
        assert went == ["w1:p1"]
        assert asked == []  # there was nothing to send


@pytest.mark.asyncio
async def test_a_settled_merge_request_with_no_session_says_where_it_cannot_go(
    ui, monkeypatch
):
    """Saying nothing is what made the key look dead in the first place."""
    ui.rows[0].mr.resolved = True
    ui.rows[0].pane = ""
    said: list[str] = []
    went: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "focus_session", lambda self, pane: went.append(pane))
    monkeypatch.setattr(
        review.ReviewApp, "say",
        lambda self, message, severity="information": said.append(message),
    )
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("enter")
        for _ in range(50):
            if said:
                break
            await pilot.pause(0.05)
        assert said == [board.MESSAGES["no_session"]["ja"].format(iid=1)]
        assert went == []


@pytest.mark.asyncio
async def test_an_unsettled_merge_request_is_still_sent_rather_than_just_opened(
    ui, monkeypatch
):
    """Going to the session must not have replaced sending to it."""
    ui.rows[0].mr.resolved = False
    ui.rows[0].pane = "w1:p1"
    asked: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "ask", lambda self, view, one=None: asked.append(view.row.mr.key))
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("enter")
        await pilot.pause()
        assert asked == [ui.rows[0].mr.key]


# ---- a reaction answers ----

def asked_of_you(note_id: int) -> list[dict]:
    """One open thread whose last word is someone else's question."""
    return [{"id": "dddddd44", "individual_note": False,
             "notes": [{"id": note_id, "body": "ここは意図通りですか",
                        "resolvable": True, "resolved": False,
                        "author": {"username": "sato_k", "id": 9}}]}]


def test_your_reaction_hands_the_turn_back():
    """Reacting is an answer without words; the row should stop asking."""
    gl = gitlab_reacting(asked_of_you(11),
                         {11: [{"name": "thumbsup", "user": {"id": 7}}]})
    assert gl.threads(mr())[0].waiting_on_me is False


def test_any_emoji_of_yours_counts_as_the_answer():
    gl = gitlab_reacting(asked_of_you(12), {12: [{"name": "eyes", "user": {"id": 7}}]})
    assert gl.threads(mr())[0].waiting_on_me is False


def test_someone_elses_reaction_is_not_your_answer():
    gl = gitlab_reacting(asked_of_you(13),
                         {13: [{"name": "thumbsup", "user": {"id": 9}}]})
    assert gl.threads(mr())[0].waiting_on_me is True


def test_a_thread_you_wrote_last_costs_no_reaction_read():
    """The turn is already theirs, so there is nothing to pay for."""
    gl = gitlab_reacting(
        [{"id": "eeeeee55", "individual_note": False,
          "notes": [{"id": 14, "body": "直しました", "resolvable": True, "resolved": False,
                     "author": {"username": "sato_k", "id": 9}},
                    {"id": 15, "body": "確認お願いします", "resolvable": True,
                     "resolved": False, "author": {"username": "you", "id": 7}}]}],
        {},
    )
    threads = gl.threads(mr())
    assert threads[0].waiting_on_me is False
    assert not [url for url, _ in gl.client.calls if "award_emoji" in url]


# ---- opening any merge request ----

PROJECTS = ("my-group/my-app", "my-group/other-app")


def test_a_url_carries_its_project_and_number():
    assert review.parse_mr(
        "https://gitlab.example.com/my-group/my-app/-/merge_requests/412", PROJECTS
    ) == ("my-group/my-app", 412)


def test_a_url_is_read_whatever_follows_the_number():
    """What the browser leaves in the bar when you are reading the diff."""
    assert review.parse_mr(
        "https://gitlab.example.com/my-group/sub/app/-/merge_requests/7/diffs", PROJECTS
    ) == ("my-group/sub/app", 7)


def test_a_bare_number_belongs_to_the_first_project():
    assert review.parse_mr("412", PROJECTS) == ("my-group/my-app", 412)
    assert review.parse_mr("!412", PROJECTS) == ("my-group/my-app", 412)


def test_text_that_names_no_merge_request_is_refused():
    for text in ("", "   ", "412 and 413", "https://gitlab.example.com/my-group/my-app"):
        assert review.parse_mr(text, PROJECTS) is None


def test_a_merge_request_read_by_number_knows_whether_it_is_yours():
    gl = gitlab_with({"iid": 412, "title": "t", "source_branch": "ABC-1/x",
                      "author": {"username": "you", "id": 7},
                      "web_url": "https://gitlab.example.com/x/-/merge_requests/412"})
    assert gl.one("my-group/my-app", 412).mine is True

    gl = gitlab_with({"iid": 413, "title": "t", "source_branch": "ABC-2/x",
                      "author": {"username": "sato_k", "id": 9},
                      "web_url": "https://gitlab.example.com/x/-/merge_requests/413"})
    opened = gl.one("my-group/my-app", 413)
    assert opened.mine is False
    assert opened.iid == 413


def test_a_merge_request_you_went_to_find_keeps_its_own_heading():
    """Even your own: you asked for it, so it sits where you can see it."""
    assert review.row_group(review.Row(mr(mine=True), opened=True)) == "opened"
    assert review.row_group(review.Row(mr(mine=True))) == "mine"
    assert review.row_group(review.Row(mr(mine=False))) == "commented"


@pytest.mark.asyncio
async def test_g_asks_which_merge_request_and_escape_takes_it_back(ui_thread):
    """The box is out of the way until it is asked for, so `o` stays `o`."""
    async with ui_thread.run_test() as pilot:
        await settled(ui_thread, pilot)
        box = ui_thread.query_one("#goto", review.Input)
        assert not box.has_class("asking")

        await pilot.press("g")
        await pilot.pause()
        assert box.has_class("asking")
        assert ui_thread.focused is box

        await pilot.press("escape")
        await pilot.pause()
        assert not box.has_class("asking")
        assert isinstance(ui_thread.focused, review.Line)


@pytest.mark.asyncio
async def test_a_url_typed_into_the_box_is_kept_and_takes_the_cursor(ui_thread,
                                                                    monkeypatch):
    def load():
        ui_thread.rows = [review.Row(mr(iid=412), opened=True)]
        ui_thread.populate()

    monkeypatch.setattr(ui_thread, "load", load)
    async with ui_thread.run_test() as pilot:
        await settled(ui_thread, pilot)
        await pilot.press("g")
        await pilot.pause()
        ui_thread.query_one("#goto", review.Input).value = (
            "https://gitlab.example.com/my-group/my-app/-/merge_requests/412"
        )
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
        assert ui_thread.opened == [("my-group/my-app", 412)]
        # The row it asked for is the one the keys now act on.
        assert ui_thread.cursor == "my-group-my-app-412"


@pytest.mark.asyncio
async def test_an_empty_box_closes_without_asking_gitlab_for_anything(ui_thread):
    async with ui_thread.run_test() as pilot:
        await settled(ui_thread, pilot)
        await pilot.press("g")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert not ui_thread.query_one("#goto", review.Input).has_class("asking")
    assert ui_thread.opened == []


@pytest.mark.asyncio
async def test_a_settled_merge_request_you_went_to_find_is_still_sent(ui, monkeypatch):
    """You opened it to have it read, so `enter` reads it rather than hunting
    for a session that was never started."""
    ui.rows[0].mr.resolved = True
    ui.rows[0].opened = True
    ui.rows[0].pane = ""
    asked: list[str] = []
    went: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "ask",
                        lambda self, view, one=None: asked.append(view.row.mr.key))
    monkeypatch.setattr(review.ReviewApp, "focus_session",
                        lambda self, pane: went.append(pane))
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("enter")
        for _ in range(50):
            if asked:
                break
            await pilot.pause(0.05)
        assert asked == [ui.rows[0].mr.key]
        assert went == []


def test_a_merge_request_with_nothing_open_is_sent_as_a_diff_to_read():
    prompt = review.prompt_to_read(mr(iid=4179, author="sato_k"))
    assert "!4179" in prompt
    assert "glab mr diff 4179 -R my-group/my-app" in prompt
    assert mr().url in prompt


def test_an_existing_session_is_brought_up_before_the_prompt_is_sent(monkeypatch):
    """Sending waits on the agent, and that wait was a board doing nothing."""
    app = app_with(monkeypatch, statuses={"w1:p1": "idle"})
    row = review.Row(mr(iid=412), pane="w1:p1")
    row.threads = [review.Thread(id="abc123", author="sato_k", body="why?")]
    app.rows = [row]
    order: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "focus_session",
                        lambda self, pane: order.append(f"focus {pane}"))
    monkeypatch.setattr(review, "send_prompt",
                        lambda pane, prompt: order.append(f"send {pane}"))
    monkeypatch.setattr(review.ReviewApp, "threads_of", lambda self, r: r.threads)
    monkeypatch.setattr(review.ReviewApp, "say", lambda self, m, severity="information": None)

    view = review.RowView(row)
    monkeypatch.setattr(view, "refresh_row", lambda: None)
    monkeypatch.setattr(app, "call_from_thread", lambda fn, *a: fn(*a))
    app._ask(view, None)

    assert order == ["focus w1:p1", "send w1:p1"]


def test_a_session_whose_tab_was_closed_is_started_again(monkeypatch):
    """Sending into a pane that is gone answered "could not send"."""
    app = app_with(monkeypatch, statuses={})  # the tab was closed
    row = review.Row(mr(iid=412), pane="w1:p1")
    row.threads = [review.Thread(id="abc123", author="sato_k", body="why?")]
    app.rows = [row]
    started: list[str] = []
    monkeypatch.setattr(review, "send_prompt",
                        lambda pane, prompt: started.append(f"send {pane}"))
    monkeypatch.setattr(review.ReviewApp, "open_session",
                        lambda self, r, prompt: started.append("start") or "w1:p9")
    monkeypatch.setattr(review.ReviewApp, "threads_of", lambda self, r: r.threads)
    monkeypatch.setattr(review.ReviewApp, "say", lambda self, m, severity="information": None)

    view = review.RowView(row)
    monkeypatch.setattr(view, "refresh_row", lambda: None)
    monkeypatch.setattr(app, "call_from_thread", lambda fn, *a: fn(*a))
    app._ask(view, None)

    assert started == ["start"]
    assert row.pane == ""


def test_a_session_is_kept_when_herdr_itself_cannot_be_asked(monkeypatch):
    """None is not "no agents": the record stands rather than being dropped."""
    app = app_with(monkeypatch, statuses=None)
    row = review.Row(mr(iid=412), pane="w1:p1")
    assert app.live_pane(row) == "w1:p1"


def test_the_new_tab_is_brought_up_before_claude_is_started(monkeypatch):
    """The wait is Claude starting; the tab should be in front for it."""
    calls: list[tuple[str, ...]] = []

    def fake_herdr(*args):
        calls.append(args)
        if args[:2] == ("tab", "create"):
            return {"tab_id": "w1:t9", "active_pane_id": "w1:p9"}
        return {}

    monkeypatch.setattr(board, "herdr", fake_herdr)
    monkeypatch.setattr(board, "start_claude", lambda *a: calls.append(("start_claude",)) or {})
    monkeypatch.setattr(board, "awaiting_trust", lambda pane: False)
    monkeypatch.setattr(board, "send_prompt", lambda pane, prompt: calls.append(("send",)))

    board.launch_agent_tab("mr-!412", "/tmp", "read this", name_base="mr-412")

    order = [c[:2] for c in calls]
    assert order.index(("tab", "focus")) < order.index(("start_claude",))


@pytest.mark.asyncio
async def test_a_busy_session_still_takes_you_to_it(ui, monkeypatch):
    """Nothing can be sent mid-answer, but the tab is where you were going."""
    ui.rows[0].pane = "w1:p1"
    ui.rows[0].status = "working"
    monkeypatch.setattr(review, "agent_statuses", lambda: {"w1:p1": "working"})
    asked: list[str] = []
    went: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "ask",
                        lambda self, view, one=None: asked.append(view.row.mr.key))
    monkeypatch.setattr(review.ReviewApp, "focus_session",
                        lambda self, pane: went.append(pane))
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("enter")
        for _ in range(50):
            if went:
                break
            await pilot.pause(0.05)
        assert went == ["w1:p1"]
        assert asked == []  # a second question would stack on the first


@pytest.mark.asyncio
async def test_a_session_that_has_since_finished_is_sent_to(ui, monkeypatch):
    """The row's status is from the last read, which may be minutes old."""
    ui.rows[0].pane = "w1:p1"
    ui.rows[0].status = "working"  # what the board last saw
    monkeypatch.setattr(review, "agent_statuses", lambda: {"w1:p1": "idle"})
    asked: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "ask",
                        lambda self, view, one=None: asked.append(view.row.mr.key))
    async with ui.run_test() as pilot:
        await settled(ui, pilot)
        await pilot.press("enter")
        for _ in range(50):
            if asked:
                break
            await pilot.pause(0.05)
        assert asked == [ui.rows[0].mr.key]
