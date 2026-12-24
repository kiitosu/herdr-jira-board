"""The review board: what it reads, what it sends, and which session it sends to.

The board makes no judgements of its own — Claude writes the reading and the
user sends the replies — so what is worth testing is the wiring: which branch
belongs to which issue, which threads count as open, which of the two prompts
a merge request gets, and when a recorded session is no longer one.
"""

import os
import subprocess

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
    monkeypatch.setattr(review, "THREAD_SESSIONS_PATH", tmp_path / "thread_sessions.json")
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


def test_only_human_discussions_are_threads_and_the_resolved_come_last():
    gl = gitlab_with(
        [
            {  # resolved: listed, under the ones still open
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
    assert [(th.id, th.resolved) for th in threads] == [("cccccc", False), ("aaaaaa", True)]
    # Someone else wrote last in the resolved one, and it still waits on nobody.
    assert threads[1].waiting_on_me is False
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


def test_your_own_merge_request_asks_for_a_policy_to_decide():
    text = review.prompt_for_team(mr(mine=True), THREADS)
    assert "未解決コメント 2 件について、対応方針を決めるための調査" in text
    assert "指摘に相手がどう答えたか" not in text
    assert "MR への投稿はしない" in text


def test_someone_elses_merge_request_asks_what_became_of_your_point():
    text = review.prompt_for_team(mr(mine=False, author="sato_k"), THREADS)
    assert "sato_k さんの MR" in text
    assert "指摘に相手がどう答えたか" in text
    assert "glab mr diff 412 -R my-group/my-app" in text
    # Someone else's merge request is not yours to fix, so nothing is said
    # about a fix that comes later.
    assert "MR のセッションがまとめて" not in text


def test_the_prompt_carries_each_thread_and_where_to_write():
    text = review.prompt_for_team(mr(), THREADS)
    assert "スレッド 9f3c1a / sato_k (src/tax.ts:48)" in text
    assert "  > rounding is up here" in text
    for thread in THREADS:
        assert f"  書き込み先: {review.review_path(mr(), thread)}" in text
    assert mr().url in text
    # No location, no parentheses.
    assert "スレッド 2b7e04 / tanaka_y\n" in text


def test_a_long_comment_is_cut_so_one_thread_cannot_fill_the_prompt():
    long_thread = review.Thread(id="x", author="a", body="\n".join(f"line {i}" for i in range(40)))
    text = review.prompt_for_team(mr(), [long_thread])
    assert "line 11" in text
    assert "line 12" not in text


def test_the_prompt_names_the_model_the_teammates_run_on():
    """Left unnamed, a teammate runs on the lead's own model."""
    assert "チームメイトのモデルは opus にしてください。" in review.prompt_for_team(mr(), THREADS)


def test_the_prompt_asks_for_a_team_and_not_for_subagents():
    """A session left to choose uses subagents, which nobody can talk to."""
    text = review.prompt_for_team(mr(), THREADS)
    assert "エージェントチームで行ってください" in text
    assert "サブエージェントではなく" in text
    # The lead stays out of the reading, so it is free to answer.
    assert "自分では調査せず" in text


def test_each_thread_names_the_teammate_that_takes_it():
    """The name is how the user finds a thread's teammate in the session."""
    text = review.prompt_for_team(mr(), THREADS)
    assert "  担当: thread-9f3c1a" in text
    assert "  担当: thread-2b7e04" in text


def test_a_team_that_is_already_there_is_joined_rather_than_made_again():
    """The same words either way, so the board need not know which it is."""
    assert "既にチームがあるときは、同じチームにチームメイトを足してください" in (
        review.prompt_for_team(mr(), THREADS))


def test_the_teammates_are_told_to_read_and_not_to_edit():
    """Every teammate reads the same checkout."""
    text = review.prompt_for_team(mr(), THREADS)
    assert "リポジトリのファイルは編集しない" in text
    assert "修正はチームでは行わない" in text


def test_the_teammates_are_told_to_tell_each_other_what_they_find():
    """Two points about the same code must not be decided two ways."""
    assert "そのスレッドのチームメイトにメッセージで知らせる" in (
        review.prompt_for_team(mr(), THREADS))


def test_the_prompt_names_the_heading_the_board_looks_for():
    """The board tells a decided thread by this heading and nothing else."""
    text = review.prompt_for_team(mr(), THREADS)
    assert f"## {review.DECIDED_TITLE}" in text
    assert f"## {review.REPLY_TITLE}" in text


# ---- what is decided ----

@pytest.mark.parametrize(
    "written, expected",
    [
        ("", False),
        ("## 要約\n丸めが切り上げです。\n\n## 選択肢\n- A\n- B\n", False),
        ("## 要約\n…\n\n## 決定した方針\nA にする。\n", True),
        ("### 決定した方針（再検討）\nB にする。\n", True),
        # Talking about the heading is not writing it.
        ("方針が決まったら「決定した方針」を書きます。\n", False),
    ],
)
def test_a_thread_is_decided_once_its_file_carries_the_heading(written, expected):
    assert review.is_decided(written) is expected


@pytest.mark.parametrize(
    "thread, expected",
    [
        (review.Thread(id="a", author="x", body="b"), ""),
        (review.Thread(id="a", author="x", body="b", starting=True), "starting"),
        (review.Thread(id="a", author="x", body="b", pane="w1:p1", status="working"), "working"),
        # herdr sees the tab and not the teammate: an idle tab with nothing
        # written yet is a lead waiting on a teammate still reading.
        (review.Thread(id="a", author="x", body="b", pane="w1:p1", status="idle"), "working"),
        (review.Thread(id="a", author="x", body="b", pane="w1:p1", status="idle",
                       review="## 要約\n…"), "waiting"),
        # A working tab says only that somebody in the team is: this
        # thread's reading is written, so it is the user it waits on.
        (review.Thread(id="a", author="x", body="b", pane="w1:p1", status="working",
                       review="## 要約\n…"), "waiting"),
        # A reading left by a team that has since been closed still wants
        # the user: nothing was decided.
        (review.Thread(id="a", author="x", body="b", review="## 要約\n…"), "waiting"),
        (review.Thread(id="a", author="x", body="b", pane="w1:p1", status="idle",
                       review="## 決定した方針\nA"), "decided"),
        (review.Thread(id="a", author="x", body="b", review="## 決定した方針\nA"), "decided"),
        (review.Thread(id="a", author="x", body="b", pane="w1:p1", status="working",
                       review="## 決定した方針\nA"), "decided"),
    ],
)
def test_a_thread_says_where_its_looking_into_stands(thread, expected):
    assert review.thread_stage(thread) == expected


def test_every_stage_fits_the_session_column():
    from rich.cells import cell_len

    for stage in review.STAGE_STYLES:
        for text in board.MESSAGES[f"thread_{stage}"].values():
            assert cell_len(text) < review.COLUMNS["session"], text


def test_a_threads_row_shows_where_its_looking_into_stands():
    thread = review.Thread(id="a1", author="sato_k", body="b", pane="w1:p1", status="working")
    assert board.MESSAGES["thread_working"]["ja"] in review.ThreadView(mr(), thread).render_head().plain


# ---- handing the decided threads over to be fixed ----

def test_the_fix_prompt_names_each_decided_threads_file():
    text = review.prompt_to_fix(mr(), THREADS)
    assert "2 件を修正してください" in text
    for thread in THREADS:
        assert str(review.review_path(mr(), thread)) in text
    assert f"## {review.FIXED_TITLE}" in text
    assert "投稿はしないでください" in text


# ---- which session ----

def app_with(monkeypatch, *, sessions=None, temps=None, statuses=None, dirs=None,
             of_threads=None) -> review.ReviewApp:
    monkeypatch.setenv("GITLAB_TOKEN", "token")
    monkeypatch.setattr(review, "load_sessions", lambda: sessions or {})
    monkeypatch.setattr(review, "load_mr_sessions", lambda: temps or {})
    monkeypatch.setattr(review, "load_thread_sessions", lambda: of_threads or {})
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


def test_a_thread_knows_the_session_whose_team_has_it(monkeypatch):
    """Recorded per thread: a team has only the threads it was handed."""
    app = app_with(
        monkeypatch,
        sessions={"ABC-123": "w1:p1"},
        of_threads={"my-group-my-app-412-9f3c1a": "w3:p1"},
        statuses={"w1:p1": "idle", "w3:p1": "working"},
    )
    row = review.Row(mr(branch="ABC-123/slug"))
    row.threads = [review.Thread(id="9f3c1a", author="sato_k", body="rounding"),
                   review.Thread(id="2b7e04", author="tanaka_y", body="one rate")]
    app.rows = [row]
    app.annotate()
    assert row.pane == "w1:p1"
    assert (row.threads[0].pane, row.threads[0].status) == ("w3:p1", "working")
    assert row.threads[1].pane == ""


def test_a_threads_recorded_pane_whose_agent_is_gone_is_not_a_team(monkeypatch):
    app = app_with(monkeypatch, of_threads={"my-group-my-app-412-9f3c1a": "w3:p1"}, statuses={})
    row = review.Row(mr())
    row.threads = [review.Thread(id="9f3c1a", author="sato_k", body="rounding")]
    app.rows = [row]
    app.annotate()
    assert row.threads[0].pane == ""


def test_a_review_session_opens_where_its_merge_requests_own_would(monkeypatch):
    app = app_with(monkeypatch, statuses={}, dirs={"my-group/my-app": "~/repos/elsewhere"})
    # A branch that names an issue: the issue's directory, as its session has.
    assert app.session_dir(mr(branch="ABC-123/slug")).endswith("/repos/my-app")
    # One that names none: the checkout of the project.
    assert app.session_dir(mr(branch="rename")).endswith("/repos/elsewhere")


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
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m, **_: [])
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


# ---- putting throwaway sessions away ----

def closing_app(monkeypatch, rows, temps, of_threads=None, statuses=None):
    """A board whose `x` records what it asked herdr to do, instead of doing it."""
    app = app_with(monkeypatch, temps=temps, statuses=statuses or {}, of_threads=of_threads)
    app.rows = rows
    app.unread = set()  # as after a read of the board that reached everything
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


def row_with_thread(thread_id="9f3c1a"):
    row = review.Row(mr(iid=412))
    row.threads = [review.Thread(id=thread_id, author="sato_k", body="rounding")]
    return row


def test_a_thread_no_longer_open_is_forgotten_and_its_teams_tab_is_left(monkeypatch):
    """The team's tab holds the other thread's teammate too, and that one is open."""
    app, calls = closing_app(
        monkeypatch, [row_with_thread("9f3c1a")], {},
        of_threads={"my-group-my-app-412-9f3c1a": "w9:p1",
                    "my-group-my-app-412-2b7e04": "w9:p1"},
    )
    app.action_close_temp()
    assert calls == [("drop", "my-group-my-app-412-2b7e04")]


def test_a_thread_is_remembered_while_it_is_open(monkeypatch):
    """Decided is not answered: the thread is open until GitLab says otherwise."""
    app, calls = closing_app(
        monkeypatch, [row_with_thread()], {},
        of_threads={"my-group-my-app-412-9f3c1a": "w9:p1"},
    )
    app.action_close_temp()
    assert calls == []


def test_a_thread_is_remembered_when_its_merge_request_could_not_be_read(monkeypatch):
    """A thread missing because GitLab failed is not a thread that was resolved."""
    app, calls = closing_app(
        monkeypatch, [], {},
        of_threads={"my-group-my-app-412-9f3c1a": "w9:p1"},
    )
    app.unread = {"my-group-my-app-412-"}
    app.action_close_temp()
    assert calls == []


def test_a_team_goes_with_its_session_once_the_merge_request_is_settled(monkeypatch):
    rows = [review.Row(mr(iid=412, resolved=True))]
    app, calls = closing_app(
        monkeypatch, rows, {"my-group-my-app-412": "w9:p1"},
        of_threads={"my-group-my-app-412-9f3c1a": "w9:p1"},
    )
    app.action_close_temp()
    # One tab closed once, though the session and the thread both name it.
    assert [c for c in calls if c[:2] == ("tab", "close")] == [("tab", "close", "w9:t1")]
    assert ("drop", "my-group-my-app-412") in calls
    assert ("drop", "my-group-my-app-412-9f3c1a") in calls


def test_a_session_handed_a_thread_still_open_outlives_its_settled_row(monkeypatch):
    """Settled as far as you go, with a thread between other people looked into."""
    row = row_with_thread()
    row.mr.mine, row.mr.resolved = False, True
    row.threads[0].joined = False
    app, calls = closing_app(
        monkeypatch, [row], {"my-group-my-app-412": "w9:p1"},
        of_threads={"my-group-my-app-412-9f3c1a": "w9:p1"},
    )
    app.action_close_temp()
    assert calls == []


def test_a_session_is_closed_once_the_thread_it_was_handed_is_resolved(monkeypatch):
    """The thread is still on the board, among the resolved ones."""
    row = row_with_thread()
    row.mr.resolved = row.threads[0].resolved = True
    app, calls = closing_app(
        monkeypatch, [row], {"my-group-my-app-412": "w9:p1"},
        of_threads={"my-group-my-app-412-9f3c1a": "w9:p1"},
    )
    app.action_close_temp()
    assert ("tab", "close", "w9:t1") in calls
    assert ("drop", "my-group-my-app-412-9f3c1a") in calls


def test_a_session_that_is_working_is_not_closed(monkeypatch):
    rows = [review.Row(mr(iid=412, resolved=True, mine=False))]
    app, calls = closing_app(monkeypatch, rows, {"my-group-my-app-412": "w9:p1"},
                             statuses={"w9:p1": "working"})
    app.action_close_temp()
    assert calls == []


def test_no_thread_is_forgotten_before_the_board_has_been_read(monkeypatch):
    """An empty board is every thread missing, and none of them known closed."""
    app = app_with(monkeypatch, statuses={},
                   of_threads={"my-group-my-app-412-9f3c1a": "w9:p1"})
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(review, "herdr", lambda *args: calls.append(args) or {})
    monkeypatch.setattr(app, "annotate", lambda: None)
    monkeypatch.setattr(app, "populate", lambda: None)
    monkeypatch.setattr(app, "notify", lambda *a, **k: None)
    app.action_close_temp()
    assert calls == []


def test_a_merge_request_whose_threads_cannot_be_read_is_remembered(monkeypatch):
    def boom(self, m, **_):
        raise httpx.ConnectError("down")

    app = app_with(monkeypatch, statuses={})
    app.unread = set()
    app.rows = [review.Row(mr(iid=412))]
    monkeypatch.setattr(review.GitLab, "threads", boom)
    app.read_threads()
    assert app.unread == {"my-group-my-app-412-"}


# ---- the badge means what the body shows ----

def test_a_merge_request_whose_only_open_thread_is_a_bots_counts_as_settled(monkeypatch):
    """GitLab calls a bot's report an unresolved discussion; the board does not.

    Without this the row says 未解決, and opening it shows nothing at all.
    """
    app = app_with(monkeypatch, statuses={})
    app.rows = [review.Row(mr(resolved=False))]
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m, **_: [])
    app.read_threads()
    assert app.rows[0].mr.resolved is True
    assert app.rows[0].threads == []


def test_a_merge_request_with_a_human_thread_stays_unresolved(monkeypatch):
    app = app_with(monkeypatch, statuses={})
    app.rows = [review.Row(mr(resolved=False))]
    thread = review.Thread(id="a1", author="sato_k", body="is this right?")
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m, **_: [thread])
    app.read_threads()
    assert app.rows[0].mr.resolved is False
    assert app.rows[0].threads == [thread]


def test_a_merge_request_whose_threads_cannot_be_read_keeps_gitlabs_answer(monkeypatch):
    def boom(self, m, **_):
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
    text = review.prompt_for_team(mr(), [THREADS[1]])
    assert str(review.review_path(mr(), THREADS[1])) in text
    assert str(review.review_path(mr(), THREADS[0])) not in text


# ---- a team to a merge request, a teammate to a thread ----

def thread_board(monkeypatch, *threads, statuses=None, mine=True, branch="rename"):
    """A board over one merge request, wired to record what it would hand over.

    Returns the app, the row's view and the list of what was done, in order:
    ("launch", label, prompt, env) for a review session started, ("send",
    pane, prompt) for a prompt sent to one already there, and ("focus",
    pane) for a tab brought to the front. What was recorded is on
    `app.recorded`.
    """
    app = app_with(monkeypatch, statuses={} if statuses is None else statuses)
    row = review.Row(mr(iid=412, mine=mine, branch=branch))
    row.threads = list(threads)
    app.rows = [row]
    done: list[tuple] = []
    app.recorded = {}

    def fake_launch(label, cwd, prompt, *, name_base, env=None, **kwargs):
        done.append(("launch", label, prompt, env))
        return "w5:lead", "", False, True

    monkeypatch.setattr(review, "launch_agent_tab", fake_launch)
    monkeypatch.setattr(review.ReviewApp, "focus_session",
                        lambda self, pane: done.append(("focus", pane)))
    # What the team's tab shows. It moves on to the next screen each time
    # something is done to the tab — keys or a prompt — and stays on the last.
    app.screens = []

    def touch(*what):
        done.append(what)
        if len(app.screens) > 1:
            app.screens.pop(0)

    monkeypatch.setattr(review, "send_prompt", lambda pane, prompt: touch("send", pane, prompt))
    monkeypatch.setattr(review, "herdr_text",
                        lambda *args: app.screens[0] if app.screens else "")
    monkeypatch.setattr(review, "herdr", lambda *args: touch("keys", *args[3:]) or {})
    monkeypatch.setattr(review, "TEAM_KEY_PAUSE", 0)
    monkeypatch.setattr(review, "TEAM_CALL_PAUSE", 0)
    monkeypatch.setattr(review, "TEAM_CALL_READS", 3)
    monkeypatch.setattr(review, "update_map",
                        lambda path, values=None, drop_keys=(): app.recorded.update(values or {}))
    monkeypatch.setattr(review.ReviewApp, "threads_of", lambda self, r: r.threads)
    monkeypatch.setattr(review.ReviewApp, "say", lambda self, m, severity="information": None)
    monkeypatch.setattr(app, "call_from_thread", lambda fn, *a: fn(*a))
    view = review.RowView(row)
    monkeypatch.setattr(view, "refresh_row", lambda: None)
    return app, view, done


def with_team(view, pane="w5:lead"):
    """Give the row a review session, as after an earlier `enter`."""
    view.row.pane, view.row.temporary = pane, True


def test_a_thread_is_handed_to_a_team_in_the_merge_requests_one_tab(monkeypatch):
    first = review.Thread(id="a1", author="sato_k", body="first")
    second = review.Thread(id="b2", author="tanaka_y", body="second")
    app, view, done = thread_board(monkeypatch, first, second)

    app._ask(view, second)

    # One tab named for the merge request, not for the thread.
    assert [(kind, label) for kind, label, *_ in done] == [("launch", "mr-!412")]
    prompt = done[0][2]
    assert "thread-b2" in prompt
    assert "thread-a1" not in prompt
    assert (second.pane, second.status) == ("w5:lead", "working")
    assert first.pane == ""
    assert app.recorded["my-group-my-app-412-b2"] == "w5:lead"
    assert "my-group-my-app-412-a1" not in app.recorded


def test_the_review_session_alone_is_started_with_agent_teams_on(monkeypatch):
    """Given to that tab and nothing else: every other session works as it did."""
    thread = review.Thread(id="a1", author="sato_k", body="first")
    app, view, done = thread_board(monkeypatch, thread)

    app._ask(view, None)

    assert done[0][3] == {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"}


def test_a_thread_the_team_has_is_gone_to_not_handed_over_again(monkeypatch):
    """The user is going back to talk it over; a second prompt would start over."""
    thread = review.Thread(id="a1", author="sato_k", body="first", pane="w3:p1", status="idle")
    app, view, done = thread_board(monkeypatch, thread, statuses={"w3:p1": "idle"})

    app._ask(view, thread)

    assert done == [("focus", "w3:p1")]


def team_screen(*names, cursor="", shown="main"):
    """A session's screen ending in its team's list, as Claude Code draws it.

    With a line of the same shape further up, as a transcript can have.
    """
    lines = ["● 2 background agents launched", "  ◯ thread-zz  quoted in the transcript",
             "❯ ", "  ↑/↓ to select", ""]
    for name in ("main", *names):
        tail = "" if name == "main" or "idle agent" in name else "  looking into it        idle"
        lines.append(f"{'❯' if name == cursor else ' '} {'●' if name == shown else '◯'} "
                     f"{name}{tail}")
    return "\n".join(lines) + "\n\n"


NO_LIST = "● all five are idle\n❯ \n  ⏵⏵ auto mode on · ← 2 agents\n"


def test_a_teams_list_is_read_off_the_foot_of_the_screen():
    rows = review.team_rows(team_screen("thread-a1", "thread-b2", cursor="thread-a1"))
    # Not the look-alike line in the transcript above.
    assert [row.name for row in rows] == ["main", "thread-a1", "thread-b2"]
    assert [row.cursor for row in rows] == [False, True, False]
    assert [row.shown for row in rows] == [True, False, False]


def test_a_screen_with_no_team_has_no_list():
    assert review.team_rows("● reading the diff\n❯ \n  ? for shortcuts\n") == []


def going_to(monkeypatch, *screens, review_text=""):
    """Press enter on thread b2, which the team in `w3:p1` already has."""
    thread = review.Thread(id="b2", author="sato_k", body="second", pane="w3:p1", status="idle",
                           review=review_text)
    app, view, done = thread_board(monkeypatch, thread, statuses={"w3:p1": "idle"})
    app.screens = list(screens)
    app._ask(view, thread)
    return done


def test_enter_on_a_thread_opens_its_teammates_screen(monkeypatch):
    """The list is not in the order the threads were handed over, so it is read."""
    done = going_to(monkeypatch, team_screen("thread-a1", "thread-c3", "thread-b2", cursor="main"))
    assert done == [("focus", "w3:p1"), ("keys", "down", "down", "down", "enter")]


def test_the_arrows_go_up_when_the_teammate_is_above(monkeypatch):
    done = going_to(monkeypatch, team_screen("thread-b2", "thread-a1", "thread-c3",
                                             cursor="thread-c3", shown="thread-c3"))
    assert done == [("focus", "w3:p1"), ("keys", "up", "up", "enter")]


def test_the_first_arrow_only_steps_into_the_list(monkeypatch):
    """So the list is read again before the rest are counted."""
    done = going_to(monkeypatch,
                    team_screen("thread-a1", "thread-b2"),
                    team_screen("thread-a1", "thread-b2", cursor="main"))
    assert done == [("focus", "w3:p1"), ("keys", "down"), ("keys", "down", "down", "enter")]


def test_a_teammate_already_on_show_is_sent_no_key(monkeypatch):
    """Enter there would send whatever the user has half typed to it."""
    done = going_to(monkeypatch, team_screen("thread-a1", "thread-b2",
                                             cursor="thread-b2", shown="thread-b2"))
    assert done == [("focus", "w3:p1")]


def test_a_teammate_with_nothing_written_is_not_called_for(monkeypatch):
    """At work it keeps its row, so one that has none has not been started yet."""
    done = going_to(monkeypatch, team_screen("thread-a1", cursor="main"))
    assert done == [("focus", "w3:p1")]


def test_a_teammate_folded_into_the_idle_row_is_opened_out_first(monkeypatch):
    """Past the third idle teammate they share a row, and enter on it opens them out."""
    done = going_to(
        monkeypatch,
        team_screen("thread-a1", "thread-c3", "thread-d4", "2 idle agents", cursor="main"),
        team_screen("thread-a1", "thread-c3", "thread-d4", "thread-e5", "thread-b2",
                    cursor="thread-e5"),
    )
    assert done == [("focus", "w3:p1"),
                    ("keys", "down", "down", "down", "down", "enter"),
                    ("keys", "down", "enter")]


def test_a_teammate_gone_from_the_list_is_called_back_by_the_lead(monkeypatch):
    """Idle rows leave the screen; a message from the lead brings one back."""
    done = going_to(monkeypatch, NO_LIST,
                    team_screen("thread-b2"),
                    team_screen("thread-b2", cursor="main"),
                    review_text="## Summary\nread")
    kinds = [step[0] for step in done]
    assert kinds == ["focus", "send", "keys", "keys"]
    assert done[1][1] == "w3:p1"
    assert "thread-b2" in done[1][2]
    assert done[2:] == [("keys", "down"), ("keys", "down", "enter")]


def test_the_call_goes_to_the_lead_not_to_the_teammate_on_show(monkeypatch):
    """What is typed while a teammate's screen is open goes to that teammate."""
    done = going_to(monkeypatch,
                    team_screen("thread-a1", cursor="main", shown="thread-a1"),
                    team_screen("thread-a1", cursor="main"),
                    team_screen("thread-a1", "thread-b2", cursor="main"),
                    review_text="## Summary\nread")
    assert done[1] == ("keys", "enter")  # enter on `main`, which the arrows are on
    assert done[2][0] == "send"
    assert done[3] == ("keys", "down", "down", "enter")


def test_a_teammate_that_never_comes_back_leaves_the_user_on_the_tab(monkeypatch):
    done = going_to(monkeypatch, NO_LIST, review_text="## Summary\nread")
    assert [step[0] for step in done] == ["focus", "send"]


def test_enter_on_the_merge_request_lands_on_the_leads_own_screen(monkeypatch):
    """Nothing left to hand over, and a teammate's screen was the last one looked at."""
    thread = review.Thread(id="a1", author="sato_k", body="first", pane="w5:lead", status="idle")
    app, view, done = thread_board(monkeypatch, thread, statuses={"w5:lead": "idle"})
    with_team(view)
    app.screens = [team_screen("thread-a1", cursor="thread-a1", shown="thread-a1"),
                   team_screen("thread-a1", cursor="main")]

    app._ask(view, None)

    assert done == [("focus", "w5:lead"), ("keys", "up", "enter")]


def test_enter_on_the_merge_request_sends_no_key_when_the_lead_is_on_show(monkeypatch):
    thread = review.Thread(id="a1", author="sato_k", body="first", pane="w5:lead", status="idle")
    app, view, done = thread_board(monkeypatch, thread, statuses={"w5:lead": "idle"})
    with_team(view)
    app.screens = [team_screen("thread-a1", cursor="main")]

    app._ask(view, None)

    assert done == [("focus", "w5:lead")]


def test_a_prompt_for_the_lead_first_puts_the_leads_screen_back(monkeypatch):
    """Handing over more threads while a teammate's screen is open."""
    thread = review.Thread(id="a1", author="sato_k", body="first")
    app, view, done = thread_board(monkeypatch, thread, statuses={"w5:lead": "idle"})
    with_team(view)
    app.screens = [team_screen("thread-z9", cursor="thread-z9", shown="thread-z9"),
                   team_screen("thread-z9", cursor="main")]

    app._ask(view, None)

    assert [step[0] for step in done] == ["focus", "keys", "send"]
    assert done[1] == ("keys", "up", "enter")


def test_a_list_the_arrows_never_reach_is_sent_no_enter(monkeypatch):
    """Something else has the keys: enter would answer whatever that is."""
    done = going_to(monkeypatch,
                    team_screen("thread-a1", "thread-b2"),
                    team_screen("thread-a1", "thread-b2"))
    assert done == [("focus", "w3:p1"), ("keys", "down")]


def test_a_screen_that_cannot_be_read_leaves_the_user_on_the_tab(monkeypatch):
    thread = review.Thread(id="b2", author="sato_k", body="second", pane="w3:p1", status="idle")
    app, view, done = thread_board(monkeypatch, thread, statuses={"w3:p1": "idle"})

    def boom(*args):
        raise subprocess.CalledProcessError(1, "herdr")

    monkeypatch.setattr(review, "herdr_text", boom)

    app._ask(view, thread)

    assert done == [("focus", "w3:p1")]


def test_a_thread_whose_teams_tab_was_closed_is_handed_over_again(monkeypatch):
    thread = review.Thread(id="a1", author="sato_k", body="first", pane="w3:p1", status="idle")
    app, view, done = thread_board(monkeypatch, thread, statuses={})  # the tab is gone

    app._ask(view, thread)

    assert [kind for kind, *_ in done] == ["launch"]


def test_enter_on_the_merge_request_hands_every_thread_over_in_one_prompt(monkeypatch):
    """One session to the merge request: four threads are not four tabs."""
    first = review.Thread(id="a1", author="sato_k", body="first")
    second = review.Thread(id="b2", author="tanaka_y", body="second")
    app, view, done = thread_board(monkeypatch, first, second)

    app._ask(view, None)

    assert [kind for kind, *_ in done] == ["launch"]
    assert "thread-a1" in done[0][2] and "thread-b2" in done[0][2]
    assert (first.pane, second.pane) == ("w5:lead", "w5:lead")
    assert view.row.expanded is True


def test_a_thread_that_turns_up_later_joins_the_team_that_is_there(monkeypatch):
    """Sent though the tab reads as working: that is any teammate, not the lead."""
    has_teammate = review.Thread(id="a1", author="sato_k", body="first", pane="w5:lead")
    new = review.Thread(id="b2", author="tanaka_y", body="second")
    app, view, done = thread_board(monkeypatch, has_teammate, new,
                                   statuses={"w5:lead": "working"})
    with_team(view)

    app._ask(view, None)

    assert [step[:2] for step in done] == [("focus", "w5:lead"), ("send", "w5:lead")]
    assert "thread-b2" in done[1][2]
    assert "thread-a1" not in done[1][2]
    assert new.pane == "w5:lead"


def test_the_issues_own_session_does_not_lead_a_team(monkeypatch):
    """It was started without Agent Teams, and it is the one that edits."""
    thread = review.Thread(id="a1", author="sato_k", body="first")
    app, view, done = thread_board(monkeypatch, thread, branch="ABC-123/slug",
                                   statuses={"w1:p1": "idle"})
    view.row.pane = "w1:p1"  # the issue's session, as `annotate` would leave it

    app._ask(view, None)

    assert [(kind, label) for kind, label, *_ in done] == [("launch", "mr-!412")]


def test_with_nothing_left_to_hand_over_enter_goes_to_the_team(monkeypatch):
    thread = review.Thread(id="a1", author="sato_k", body="first", pane="w5:lead")
    app, view, done = thread_board(monkeypatch, thread, statuses={"w5:lead": "idle"})
    with_team(view)

    app._ask(view, None)

    assert done == [("focus", "w5:lead")]


def test_enter_on_someone_elses_merge_request_starts_a_session_on_the_diff(monkeypatch):
    """Opened to be reviewed: its threads are not handed over with it."""
    thread = review.Thread(id="a1", author="sato_k", body="first")
    app, view, done = thread_board(monkeypatch, thread, mine=False, branch="ABC-123/slug")

    app._ask(view, None)

    assert [step[:2] for step in done] == [("launch", "mr-!412")]
    assert done[0][2] == review.prompt_to_read(view.row.mr)
    assert thread.pane == ""


def test_enter_on_someone_elses_merge_request_goes_back_to_its_session(monkeypatch):
    app, view, done = thread_board(monkeypatch, mine=False, statuses={"w5:lead": "idle"})
    with_team(view)

    app._ask(view, None)

    assert done == [("focus", "w5:lead")]


def test_someone_elses_branch_does_not_borrow_the_issues_session(monkeypatch):
    app = app_with(monkeypatch, sessions={"ABC-123": "w1:p1"}, statuses={"w1:p1": "idle"})
    app.rows = [review.Row(mr(branch="ABC-123/slug", mine=False))]
    app.annotate()
    assert app.rows[0].pane == ""


def test_enter_on_your_own_with_nothing_open_starts_a_session_on_the_diff(monkeypatch):
    resolved = review.Thread(id="a1", author="sato_k", body="first", resolved=True)
    app, view, done = thread_board(monkeypatch, resolved)

    app._ask(view, None)

    assert [step[:2] for step in done] == [("launch", "mr-!412")]
    assert done[0][2] == review.prompt_to_read(view.row.mr)


def test_enter_on_your_own_with_nothing_open_goes_to_the_issues_session(monkeypatch):
    app, view, done = thread_board(monkeypatch, branch="ABC-123/slug",
                                   statuses={"w1:p1": "idle"})
    monkeypatch.setattr(review, "load_sessions", lambda: {"ABC-123": "w1:p1"})

    app._ask(view, None)

    assert done == [("focus", "w1:p1")]


def test_nothing_is_started_when_gitlab_cannot_say_what_is_open(monkeypatch):
    thread = review.Thread(id="a1", author="sato_k", body="first")
    app, view, done = thread_board(monkeypatch, thread)
    monkeypatch.setattr(review.ReviewApp, "threads_of", lambda self, r: None)

    app._ask(view, None)

    assert done == []


def test_a_resolved_thread_is_not_handed_over(monkeypatch):
    thread = review.Thread(id="a1", author="sato_k", body="first", resolved=True)
    app, view, done = thread_board(monkeypatch, thread)
    said: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "say",
                        lambda self, m, severity="information": said.append(m))

    app._ask(view, thread)

    assert done == []
    assert said == [board.MESSAGES["thread_resolved"]["ja"]]


def test_a_resolved_thread_the_team_has_is_still_gone_to(monkeypatch):
    thread = review.Thread(id="a1", author="sato_k", body="first", resolved=True, pane="w3:p1")
    app, view, done = thread_board(monkeypatch, thread, statuses={"w3:p1": "idle"})

    app._ask(view, thread)

    assert done == [("focus", "w3:p1")]


def test_a_thread_joins_the_session_that_is_still_coming_up(monkeypatch):
    """`enter` on the merge request, then on a thread of it: one tab, not two."""
    import threading

    thread = review.Thread(id="a1", author="sato_k", body="first")
    statuses: dict[str, str] = {}
    app, view, done = thread_board(monkeypatch, thread, mine=False, statuses=statuses)
    coming_up, let_go = threading.Event(), threading.Event()

    def slow_launch(label, cwd, prompt, *, name_base, env=None, **kwargs):
        done.append(("launch", label))
        coming_up.set()
        assert let_go.wait(5)
        statuses["w5:lead"] = "idle"
        return "w5:lead", "", False, True

    monkeypatch.setattr(review, "launch_agent_tab", slow_launch)
    first = threading.Thread(target=app._ask, args=(view, None))
    first.start()
    assert coming_up.wait(5)
    second = threading.Thread(target=app._ask, args=(view, thread))
    second.start()
    second.join(0.2)
    assert second.is_alive()  # waiting for the tab, not making another
    let_go.set()
    first.join(5)
    second.join(5)

    assert [step[:2] for step in done] == [
        ("launch", "mr-!412"), ("focus", "w5:lead"), ("send", "w5:lead")]


def test_a_thread_on_its_way_to_the_team_is_held_by_key_until_it_is_there(monkeypatch):
    """`r` rebuilds every thread, so the mark on the thread itself is not enough."""
    thread = review.Thread(id="a1", author="sato_k", body="first")
    app, view, _done = thread_board(monkeypatch, thread)
    held: list[bool] = []

    def launch(label, cwd, prompt, *, name_base, **kwargs):
        held.append("my-group-my-app-412-a1" in app.asking)
        return "w5:p1", "", False, True

    monkeypatch.setattr(review, "launch_agent_tab", launch)

    app._ask(view, None)

    assert held == [True]
    assert "my-group-my-app-412-a1" not in app.asking


def test_a_thread_whose_prompt_did_not_land_is_not_recorded_as_handed_over(monkeypatch):
    """The folder-trust question: nobody is on the thread until it is answered."""
    thread = review.Thread(id="a1", author="sato_k", body="first")
    app, view, _done = thread_board(monkeypatch, thread)
    monkeypatch.setattr(review, "launch_agent_tab",
                        lambda *a, **k: ("w5:p1", "", False, False))

    app._ask(view, None)

    assert thread.pane == ""
    assert "my-group-my-app-412-a1" not in app.recorded


def test_a_thread_the_team_has_or_one_decided_is_not_handed_over_again(monkeypatch):
    has_teammate = review.Thread(id="a1", author="sato_k", body="first",
                                 pane="w3:p1", status="idle")
    decided = review.Thread(id="b2", author="tanaka_y", body="second")
    untouched = review.Thread(id="c3", author="sato_k", body="third")
    app, view, done = thread_board(monkeypatch, has_teammate, decided, untouched,
                                   statuses={"w3:p1": "idle"})
    review.REVIEWS_DIR.mkdir(parents=True)
    review.review_path(view.row.mr, decided).write_text("## 決定した方針\nA にする。\n")

    app._ask(view, None)

    prompt = done[0][2]
    assert "thread-c3" in prompt
    assert "thread-a1" not in prompt and "thread-b2" not in prompt


def test_only_so_many_teammates_work_at_once(monkeypatch):
    """A merge request with twenty threads must not start twenty teammates."""
    threads = [review.Thread(id=f"t{i}", author="sato_k", body="x") for i in range(6)]
    app, view, done = thread_board(monkeypatch, *threads)
    said: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "say",
                        lambda self, m, severity="information": said.append(m))

    app._ask(view, None)

    assert done[0][2].count("担当: thread-") == review.TEAMMATES_AT_ONCE
    left = len(threads) - review.TEAMMATES_AT_ONCE
    assert board.MESSAGES["threads_over_cap"]["ja"].format(
        iid=412, left=left, cap=review.TEAMMATES_AT_ONCE) in said


def test_the_threads_waiting_on_you_are_handed_over_before_the_others(monkeypatch):
    monkeypatch.setattr(review, "TEAMMATES_AT_ONCE", 1)
    theirs = review.Thread(id="a1", author="you", body="first", waiting_on_me=False)
    yours = review.Thread(id="b2", author="sato_k", body="second", waiting_on_me=True)
    app, view, done = thread_board(monkeypatch, theirs, yours)

    app._ask(view, None)

    assert "thread-b2" in done[0][2]
    assert "thread-a1" not in done[0][2]


def test_a_thread_still_being_looked_into_counts_against_the_limit(monkeypatch):
    monkeypatch.setattr(review, "TEAMMATES_AT_ONCE", 1)
    busy = review.Thread(id="a1", author="sato_k", body="first", pane="w3:p1", status="working")
    waiting = review.Thread(id="b2", author="sato_k", body="second")
    app, view, done = thread_board(monkeypatch, busy, waiting,
                                   statuses={"w3:p1": "working"})

    app._ask(view, None)

    assert done == []


def test_a_thread_whose_reading_is_written_makes_room_for_the_next(monkeypatch):
    """Its teammate is waiting on the user, not reading code."""
    monkeypatch.setattr(review, "TEAMMATES_AT_ONCE", 1)
    read = review.Thread(id="a1", author="sato_k", body="first", pane="w3:p1",
                         status="working", review="## 要約\n…")
    waiting = review.Thread(id="b2", author="sato_k", body="second")
    app, view, done = thread_board(monkeypatch, read, waiting,
                                   statuses={"w3:p1": "working"})

    app._ask(view, None)

    assert "thread-b2" in done[0][2]


def test_a_thread_resolved_since_the_board_was_read_is_not_handed_over(monkeypatch):
    stale = review.Thread(id="a1", author="sato_k", body="first")
    still = review.Thread(id="b2", author="sato_k", body="second")
    app, view, done = thread_board(monkeypatch, stale, still)
    monkeypatch.setattr(review.ReviewApp, "threads_of", lambda self, r: [still])

    app._ask(view, None)

    assert "thread-b2" in done[0][2]
    assert "thread-a1" not in done[0][2]


@pytest.mark.asyncio
async def test_a_second_thread_can_be_started_while_the_first_is_coming_up(monkeypatch):
    """Held per thread: one thread starting must not hold the next one back."""
    first = review.Thread(id="a1", author="sato_k", body="first")
    second = review.Thread(id="b2", author="tanaka_y", body="second")
    app = ui_with_threads(monkeypatch, first, second)
    asked: list[str] = []
    # Never finishes: the first thread's session is still coming up.
    monkeypatch.setattr(review.ReviewApp, "ask",
                        lambda self, view, one=None: asked.append(one.id))
    async with app.run_test() as pilot:
        await settled(app, pilot)
        await pilot.press("space")
        await pilot.pause()
        await pilot.press("down")
        await pilot.press("enter")
        await pilot.press("enter")  # the same thread again: nothing more
        await pilot.press("down")
        await pilot.press("enter")
        await pilot.pause()
        assert asked == ["a1", "b2"]


@pytest.mark.asyncio
async def test_a_threads_row_follows_its_teams_tab_without_a_refresh(monkeypatch):
    """A team whose tab was closed has nobody on the thread any more."""
    kept = review.Thread(id="a1", author="sato_k", body="first", pane="w3:p1", status="working")
    closed = review.Thread(id="b2", author="tanaka_y", body="second", pane="w3:p2", status="idle")
    app = ui_with_threads(monkeypatch, kept, closed)
    async with app.run_test() as pilot:
        await settled(app, pilot)
        await pilot.press("space")
        await pilot.pause()
        app.show_statuses({"w3:p1": "idle"})  # the second team's tab is gone
        await pilot.pause()
        assert (kept.pane, kept.status) == ("w3:p1", "idle")
        assert review.thread_stage(kept) == "working"
        assert (closed.pane, closed.status) == ("", "")
        assert review.thread_stage(closed) == ""


# ---- fixing what was decided ----

def ui_with_decisions(monkeypatch, *, mine=True):
    """A board whose one merge request has a decided thread and an undecided one.

    With what `f` would do recorded instead of done: the threads it hands
    over to be fixed, and what it says when it hands over nothing.
    """
    decided = review.Thread(id="a1", author="sato_k", body="first")
    open_still = review.Thread(id="b2", author="tanaka_y", body="second")
    app = ui_with_threads(monkeypatch, decided, open_still)
    app.rows[0].mr.mine = mine
    review.REVIEWS_DIR.mkdir(parents=True)
    review.review_path(app.rows[0].mr, decided).write_text("## 決定した方針\nA にする。\n")
    review.review_path(app.rows[0].mr, open_still).write_text("## 要約\nまだ相談中。\n")
    fixed: list[list[str]] = []
    said: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "fix",
                        lambda self, view, threads: fixed.append([th.id for th in threads]))
    monkeypatch.setattr(app, "notify", lambda message, **k: said.append(message))
    return app, fixed, said


async def press_f(app, pilot, done):
    await settled(app, pilot)
    await pilot.press("f")
    for _ in range(50):
        if done():
            return
        await pilot.pause(0.05)


@pytest.mark.asyncio
async def test_f_sends_only_the_decided_threads_to_be_fixed(monkeypatch):
    app, fixed, said = ui_with_decisions(monkeypatch)
    async with app.run_test() as pilot:
        await press_f(app, pilot, lambda: fixed)
        assert fixed == [["a1"]]
        assert said == []


@pytest.mark.asyncio
async def test_f_says_so_when_nothing_is_decided(monkeypatch):
    app, fixed, said = ui_with_decisions(monkeypatch)
    review.review_path(app.rows[0].mr, app.rows[0].threads[0]).write_text("## 要約\n相談中。\n")
    async with app.run_test() as pilot:
        await press_f(app, pilot, lambda: said)
        assert said == [board.MESSAGES["nothing_decided"]["ja"].format(iid=412)]
        assert fixed == []


@pytest.mark.asyncio
async def test_a_thread_already_fixed_is_not_sent_again(monkeypatch):
    app, fixed, said = ui_with_decisions(monkeypatch)
    review.review_path(app.rows[0].mr, app.rows[0].threads[0]).write_text(
        "## 決定した方針\nA にする。\n\n## 対応結果\n丸めを直した。\n")
    async with app.run_test() as pilot:
        await press_f(app, pilot, lambda: said)
        assert said == [board.MESSAGES["nothing_decided"]["ja"].format(iid=412)]
        assert fixed == []


@pytest.mark.asyncio
async def test_someone_elses_merge_request_is_not_sent_to_be_fixed(monkeypatch):
    app, fixed, said = ui_with_decisions(monkeypatch, mine=False)
    async with app.run_test() as pilot:
        await press_f(app, pilot, lambda: said)
        assert said == [board.MESSAGES["fix_not_yours"]["ja"].format(iid=412)]
        assert fixed == []


def test_the_fix_goes_to_the_merge_requests_one_session(monkeypatch):
    """Looked into side by side, fixed in one place."""
    first = review.Thread(id="a1", author="sato_k", body="first")
    second = review.Thread(id="b2", author="tanaka_y", body="second")
    app, view, done = thread_board(monkeypatch, first, second)
    sent: list[str] = []
    monkeypatch.setattr(review.ReviewApp, "deliver",
                        lambda self, row, prompt: sent.append(prompt) or True)

    app._fix(view, [first])

    assert len(sent) == 1
    assert str(review.review_path(view.row.mr, first)) in sent[0]
    assert str(review.review_path(view.row.mr, second)) not in sent[0]
    assert done == []  # no team is asked to fix anything


def test_the_fix_goes_to_the_issues_session_and_not_to_the_team(monkeypatch):
    """The team only reads; the session that has the work is the one that edits."""
    thread = review.Thread(id="a1", author="sato_k", body="first", pane="w5:lead")
    app = app_with(monkeypatch, sessions={"ABC-123": "w1:p1"},
                   statuses={"w1:p1": "idle", "w5:lead": "working"})
    # The row points at its review session, as it does once it has one.
    row = review.Row(mr(iid=412, branch="ABC-123/slug"),
                     pane="w5:lead", status="working", temporary=True)
    row.threads = [thread]
    app.rows = [row]
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(review.ReviewApp, "deliver",
                        lambda self, row, prompt: sent.append((row.pane, row.status)) or True)
    monkeypatch.setattr(review.ReviewApp, "say", lambda self, m, severity="information": None)
    monkeypatch.setattr(app, "call_from_thread", lambda fn, *a: fn(*a))
    view = review.RowView(row)
    monkeypatch.setattr(view, "refresh_row", lambda: None)

    app._fix(view, [thread])

    assert sent == [("w1:p1", "idle")]
    assert row.pane == "w5:lead"  # the board's own row still shows the team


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


# ---- on someone else's merge request, your own threads give the state ----

def thread_of(*authors, discussion_id="ffffff66"):
    """One open discussion written by these users, in order."""
    return [{"id": discussion_id,
             "notes": [{"body": f"note {i}", "resolvable": True, "resolved": False,
                        "author": {"username": name, "id": uid}}
                       for i, (name, uid) in enumerate(authors)]}]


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


def test_a_thread_you_never_joined_does_not_wait_on_you():
    """Listed to be read, not answered: the people in it wait on each other."""
    gl = gitlab_with(thread_of(("sato_k", 9), ("tanaka_y", 11)))
    thread = gl.threads(mr(mine=False))[0]
    assert thread.waiting_on_me is False
    assert thread.joined is False


def state_of(head) -> str:
    """The state column of a row's head line."""
    for key in ("state_settled", "state_yours", "state_theirs"):
        for words in board.MESSAGES[key].values():
            if words in head.plain:
                return key
    return "state_none"


def test_a_thread_you_never_joined_has_no_state_of_yours(monkeypatch):
    """Neither waiting on you nor on them: it is not your conversation."""
    gl = gitlab_with(thread_of(("sato_k", 9), ("tanaka_y", 11)))
    thread = gl.threads(mr(mine=False))[0]
    assert state_of(review.ThreadView(mr(mine=False), thread).render_head()) == "state_none"
    row = review.Row(mr(mine=False, resolved=False), opened=True)
    row.threads = [thread]
    assert state_of(review.RowView(row).render_head()) == "state_none"


def test_one_thread_you_joined_gives_the_merge_request_a_state_again():
    gl = gitlab_with(thread_of(("sato_k", 9), ("tanaka_y", 11))
                     + thread_of(("sato_k", 9), ("you", 7), discussion_id="eeeeee55"))
    threads = gl.threads(mr(mine=False))
    assert [th.joined for th in threads] == [False, True]
    assert state_of(review.ThreadView(mr(mine=False), threads[1]).render_head()) == "state_theirs"
    row = review.Row(mr(mine=False, resolved=False), opened=True)
    row.threads = threads
    assert state_of(review.RowView(row).render_head()) == "state_theirs"


def test_a_thread_on_your_own_merge_request_is_always_yours_to_follow():
    gl = gitlab_with(thread_of(("sato_k", 9), ("tanaka_y", 11)))
    thread = gl.threads(mr(mine=True))[0]
    assert (thread.joined, thread.waiting_on_me) == (True, True)


@pytest.mark.parametrize(
    "opened, yours_resolved, theirs_resolved, expected",
    [
        # Commented on: your part is done, whatever is left between others.
        (False, True, False, "state_settled"),
        (False, False, True, "state_theirs"),
        # Asked for by URL: opened to see what is open on it, whoever is in it.
        (True, True, False, "state_none"),
        (True, True, True, "state_settled"),
    ],
)
def test_what_settles_someone_elses_merge_request(
    monkeypatch, opened, yours_resolved, theirs_resolved, expected
):
    threads = [
        review.Thread(id="a1", author="you", body="b", resolved=yours_resolved),
        review.Thread(id="b2", author="sato_k", body="b", joined=False,
                      resolved=theirs_resolved),
    ]
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m: threads)
    app = app_with(monkeypatch)
    row = review.Row(mr(mine=False), opened=opened)
    app.read_one_rows_threads(row)
    assert state_of(review.RowView(row).render_head()) == expected


def test_a_resolved_thread_reads_settled_and_dim():
    """Its reading may say it waits on you; resolved, it waits on nobody."""
    thread = review.Thread(id="a1", author="sato_k", body="b", resolved=True,
                           review="## 要約\n…")
    head = review.ThreadView(mr(), thread).render_head()
    assert state_of(head) == "state_settled"
    assert board.MESSAGES["thread_waiting"]["ja"] not in head.plain
    assert (str(head.style), head.spans) == ("dim", [])


def test_a_resolved_thread_with_no_reading_does_not_offer_to_ask():
    thread = review.Thread(id="a1", author="sato_k", body="b", resolved=True)
    reading = review.ThreadView(mr(), thread).reading()
    assert reading.plain == board.MESSAGES["thread_resolved"]["ja"]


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
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m: [barrier.wait()][:0])
    app.read_threads()  # raises BrokenBarrierError if the reads do not overlap


def test_a_row_that_fails_does_not_take_the_others_down(monkeypatch):
    """One merge request GitLab will not answer for is not the whole board."""
    app = app_with(monkeypatch, statuses={})
    app.rows = [review.Row(mr(iid=1)), review.Row(mr(iid=2))]

    def answer_only_the_second(self, m, **_):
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
    monkeypatch.setattr(review.GitLab, "threads", lambda self, m, **_: [])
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
@pytest.mark.parametrize("resolved", [True, False])
async def test_enter_answers_on_a_merge_request_settled_or_not(ui, monkeypatch, resolved):
    ui.rows[0].mr.resolved = resolved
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


def test_the_prompt_for_a_merge_request_carries_what_it_is():
    prompt = review.prompt_to_read(mr(iid=4179, author="sato_k", mine=False, title="Add tax"))
    assert "sato_k さんの MR !4179 をレビューしてください" in prompt
    assert "glab mr diff 4179 -R my-group/my-app" in prompt
    for detail in ("Add tax", mr().branch, mr().url):
        assert detail in prompt


def test_your_own_merge_request_is_not_asked_to_be_reviewed():
    prompt = review.prompt_to_read(mr())
    assert "レビューしてください" not in prompt
    assert "ファイルの編集はしないでください" in prompt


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
    monkeypatch.setattr(review.ReviewApp, "say", lambda self, m, severity="information": None)

    assert app.deliver(row, "fix these") is True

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
    monkeypatch.setattr(review.ReviewApp, "say", lambda self, m, severity="information": None)

    assert app.deliver(row, "fix these") is True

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


def delivering(monkeypatch, *, seen: str, now: str):
    """A row whose session the board last saw as `seen` and herdr now reports as `now`."""
    app = app_with(monkeypatch, statuses={"w1:p1": now})
    row = review.Row(mr(iid=412), pane="w1:p1", status=seen)
    app.rows = [row]
    sent: list[str] = []
    went: list[str] = []
    monkeypatch.setattr(review, "send_prompt", lambda pane, prompt: sent.append(pane))
    monkeypatch.setattr(review.ReviewApp, "focus_session", lambda self, pane: went.append(pane))
    monkeypatch.setattr(review.ReviewApp, "say", lambda self, m, severity="information": None)
    return app, row, sent, went


def test_a_busy_session_still_takes_you_to_it(monkeypatch):
    """Nothing can be sent mid-answer, but the tab is where you were going."""
    app, row, sent, went = delivering(monkeypatch, seen="working", now="working")
    assert app.deliver(row, "fix these") is False
    assert went == ["w1:p1"]
    assert sent == []  # a second question would stack on the first


def test_a_session_that_has_since_finished_is_sent_to(monkeypatch):
    """The row's status is from the last read, which may be minutes old."""
    app, row, sent, went = delivering(monkeypatch, seen="working", now="idle")
    assert app.deliver(row, "fix these") is True
    assert sent == ["w1:p1"]


@pytest.mark.asyncio
async def test_enter_on_a_merge_request_does_not_wait_for_its_own_session(ui, monkeypatch):
    """The threads go to sessions of their own, so a busy one holds nothing back."""
    ui.rows[0].pane = "w1:p1"
    ui.rows[0].status = "working"
    monkeypatch.setattr(review, "agent_statuses", lambda: {"w1:p1": "working"})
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
