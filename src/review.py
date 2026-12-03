#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=0.80", "httpx>=0.27"]
# ///
"""Review board — the merge requests you wrote, and the ones you commented on.

A second board for the same plugin. Where the Jira board is about issues, this
one is about the merge requests hanging off them: which still have unresolved
threads, and what the session for that issue has made of them.

The board never summarises anything itself. It collects merge requests from
GitLab, shows them, and hands the unresolved threads to a Claude session; the
session writes its reading to a file under the plugin's state directory, and
the board reads that file back. Nothing here calls a model.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx
from rich.cells import cell_len
from rich.markdown import Markdown
from rich.console import RenderableType
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Footer, Header, Static

sys.path.insert(0, str(Path(__file__).resolve().parent))

from board import (  # noqa: E402
    SESSIONS_PATH,
    STATE_DIR,
    Config,
    GitLabConfig,
    agent_statuses,
    find_key,
    find_session_pane,
    herdr,
    issue_dir,
    launch_agent_tab,
    load_map,
    load_sessions,
    open_url,
    send_prompt,
    t,
    update_map,
)

REVIEWS_DIR = STATE_DIR / "reviews"
MR_SESSIONS_PATH = STATE_DIR / "mr_sessions.json"

# A branch names its issue when it starts with one: `ABC-123/slug`,
# `ABC-123-slug`, or the bare key. Anything else has no card to belong to.
ISSUE_KEY_RE = re.compile(r"^([A-Z][A-Z0-9]+-\d+)(?:[/_-]|$)")

# An unresolved thread is one whose notes nobody has resolved. GitLab reports
# that per note, so a discussion counts as open when any of its real notes is.
HTTP_TIMEOUT = 20.0


def issue_key_of(branch: str) -> str:
    """The issue key a branch belongs to, or "" when it names none."""
    match = ISSUE_KEY_RE.match(branch.strip())
    return match.group(1) if match else ""


# GitLab marks a service account's type, but a self-hosted dependency bot is
# often a plain user whose name says what it is.
BOT_NAMES = ("bot", "renovate", "dependabot")


def is_bot(author: dict) -> bool:
    """Whether a merge request's author is automation rather than a colleague."""
    if author.get("bot") or str(author.get("state") or "") == "bot":
        return True
    name = str(author.get("username") or "").casefold()
    return any(part in name for part in BOT_NAMES)


@dataclass(frozen=True)
class Thread:
    """One unresolved discussion on a merge request."""

    id: str
    author: str
    body: str
    path: str = ""
    line: int | None = None
    mine: bool = False
    # Whose turn it is: nobody has answered since someone else wrote. Taken
    # from who wrote last, which is the one rule that holds on your own merge
    # requests and on other people's alike.
    waiting_on_me: bool = False

    def where(self) -> str:
        if not self.path:
            return ""
        return f"{self.path}:{self.line}" if self.line else self.path


@dataclass
class MergeRequest:
    """A merge request as the board shows it."""

    project: str
    iid: int
    title: str
    branch: str
    author: str
    url: str
    notes: int
    resolved: bool
    mine: bool

    @property
    def key(self) -> str:
        """The identity the board stores things under: project and number."""
        return f"{self.project.replace('/', '-')}-{self.iid}"

    @property
    def issue_key(self) -> str:
        return issue_key_of(self.branch)

    @property
    def review_path(self) -> Path:
        return REVIEWS_DIR / f"{self.key}.md"


@dataclass
class Row:
    """A merge request plus what the board knows about it right now."""

    mr: MergeRequest
    pane: str = ""  # the session the board would send to ("" = none yet)
    status: str = ""  # that session's agent status
    temporary: bool = False  # whether that session is a throwaway for this MR
    expanded: bool = False
    asked_at: str = ""  # when the board last sent; "" = never this run
    review: str = field(default="")  # what the session wrote back
    # Read with the list, not when the row is opened: the badge is only
    # honest if it knows which discussions are really waiting on an answer.
    threads: list[Thread] = field(default_factory=list)


class GitLab:
    """The slice of the GitLab API the review board needs.

    Read-only. The board never posts, approves or resolves anything: replies
    are the user's to send from the merge request itself.
    """

    def __init__(self, cfg: GitLabConfig, token: str):
        self.cfg = cfg
        self.client = httpx.Client(
            headers={"PRIVATE-TOKEN": token}, timeout=HTTP_TIMEOUT, follow_redirects=True
        )

    def _get(self, path: str, params: dict | None = None) -> list | dict:
        response = self.client.get(self.cfg.api(path), params=params or {})
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _encoded(project: str) -> str:
        return project.replace("/", "%2F")

    def mine(self, project: str) -> list[MergeRequest]:
        raw = self._get(
            f"projects/{self._encoded(project)}/merge_requests",
            {"state": "opened", "author_id": self.cfg.author_id, "per_page": 100},
        )
        return [self._mr(project, m, mine=True) for m in raw if isinstance(m, dict)]

    def commented(self, project: str, mine: set[int]) -> list[MergeRequest]:
        """Open merge requests of this project the user has commented on.

        Taken from the user's own comment events rather than a search, because
        GitLab has no "commented by" filter on merge requests. Events are read
        once and the numbers looked up in a single call, so a long history
        costs two requests, not one per merge request.
        """
        events = self._get(
            f"users/{self.cfg.author_id}/events", {"action": "commented", "per_page": 100}
        )
        iids: list[int] = []
        for event in events if isinstance(events, list) else []:
            if not isinstance(event, dict):
                continue
            note = event.get("note") or {}
            if note.get("noteable_type") != "MergeRequest":
                continue
            iid = note.get("noteable_iid")
            if isinstance(iid, int) and iid not in mine and iid not in iids:
                iids.append(iid)
        if not iids:
            return []
        params = [("state", "opened"), ("per_page", "100")]
        params += [("iids[]", str(i)) for i in iids]
        raw = self.client.get(
            self.cfg.api(f"projects/{self._encoded(project)}/merge_requests"), params=params
        )
        raw.raise_for_status()
        # A dependency bot's merge request is not a review of yours, however
        # many of its comments you have answered.
        return [
            self._mr(project, m, mine=False)
            for m in raw.json()
            if isinstance(m, dict) and not is_bot(m.get("author") or {})
        ]

    def threads(self, mr: MergeRequest) -> list[Thread]:
        """The unresolved discussions on one merge request, oldest first."""
        raw = self._get(
            f"projects/{self._encoded(mr.project)}/merge_requests/{mr.iid}/discussions",
            {"per_page": 100},
        )
        out: list[Thread] = []
        for discussion in raw if isinstance(raw, list) else []:
            if not isinstance(discussion, dict):
                continue
            notes = [n for n in discussion.get("notes") or [] if isinstance(n, dict)]
            # A system note is GitLab talking (a push, a label change) and a
            # bot's note is a report, not a question; a discussion of nothing
            # but those has nobody waiting on an answer.
            real = [
                n for n in notes
                if not n.get("system") and not is_bot(n.get("author") or {})
            ]
            if not real:
                continue
            # Only a diff discussion can be resolved. A plain comment carries no
            # `resolved` at all, and reading its absence as "settled" would drop
            # every question asked outside the diff.
            resolvable = [n for n in real if n.get("resolvable")]
            if resolvable and all(n.get("resolved") for n in resolvable):
                continue
            first = real[0]
            last = real[-1]
            author = str((last.get("author") or {}).get("username") or "")
            position = first.get("position") or {}
            line = position.get("new_line") or position.get("old_line")
            out.append(
                Thread(
                    id=str(discussion.get("id") or "")[:6],
                    author=author,
                    body=str(last.get("body") or "").strip(),
                    path=str(position.get("new_path") or position.get("old_path") or ""),
                    line=int(line) if isinstance(line, int) else None,
                    mine=(first.get("author") or {}).get("id") == self.cfg.author_id,
                    waiting_on_me=(last.get("author") or {}).get("id") != self.cfg.author_id,
                )
            )
        return out

    def _mr(self, project: str, raw: dict, *, mine: bool) -> MergeRequest:
        return MergeRequest(
            project=project,
            iid=int(raw.get("iid") or 0),
            title=str(raw.get("title") or ""),
            branch=str(raw.get("source_branch") or ""),
            author=str((raw.get("author") or {}).get("username") or ""),
            url=str(raw.get("web_url") or ""),
            notes=int(raw.get("user_notes_count") or 0),
            # GitLab answers this per merge request, so the list costs one call
            # whether it holds five merge requests or fifty.
            resolved=bool(raw.get("blocking_discussions_resolved", True)),
            mine=mine,
        )


def gitlab_token() -> str:
    """The token, from the environment only — never from the config file."""
    return os.environ.get("GITLAB_TOKEN", "").strip()


def read_review(mr: MergeRequest) -> str:
    """What the session wrote for this merge request ("" when it wrote nothing)."""
    try:
        return mr.review_path.read_text().strip()
    except OSError:
        return ""


def prompt_for(mr: MergeRequest, threads: list[Thread]) -> str:
    """What the board sends to a session about one merge request.

    Two shapes, because the two lists are read for different reasons. On your
    own merge request the open threads are work waiting on you, so the session
    drafts answers. On someone else's they are your review, so the session
    reports which of your points were taken and which still want a reply.
    """
    quoted = "\n\n".join(
        "\n".join(
            [
                f"スレッド {th.id} / {th.author}" + (f" ({th.where()})" if th.where() else ""),
                *[f"  > {line}" for line in th.body.splitlines()[:12]],
            ]
        )
        for th in threads
    )
    target = mr.review_path
    if mr.mine:
        head = [
            f"MR !{mr.iid} に未解決のコメントが {len(threads)} 件あります。",
            "内容を読み、コードを確認したうえで、要約・ポイント・回答案を",
            f"{target} に書いてください。",
            "MR への投稿はしないでください。",
        ]
    else:
        head = [
            f"{mr.author} さんの MR !{mr.iid} に、未解決のコメントが {len(threads)} 件あります。",
            "自分が出した指摘に相手がどう答えたかを読み、各指摘が片付いたかどうかを判定して、",
            f"要約と残っている論点を {target} に書いてください。",
            "返事待ちのものには、こちらの回答案を付けてください。",
            f"差分が要るときは glab mr diff {mr.iid} -R {mr.project} を使ってください。",
            "MR への投稿はしないでください。",
        ]
    return "\n".join([*head, "", quoted, "", f"MR: {mr.url}"])


def load_mr_sessions() -> dict[str, str]:
    """merge request key -> herdr pane_id of its throwaway session."""
    return load_map(MR_SESSIONS_PATH)


def temp_label(mr: MergeRequest) -> str:
    return f"mr-!{mr.iid}"


def pad(text: str, width: int) -> str:
    """Left-align in `width` terminal columns, counting a wide glyph as two.

    str.ljust counts characters, so `● 未解決` (4 characters, 8 columns) would
    overrun its column and push everything after it out of line. Columns never
    close up entirely: a value too long for its width still gets one space.
    """
    return text + " " * max(1, width - cell_len(text))


# Column widths: the marker, then merge request, issue, state, notes, session.
# The title takes whatever is left, so it has no width of its own.
MARKER_WIDTH = 2
COLUMNS = {"mr": 7, "issue": 15, "state": 11, "notes": 5, "session": 11}


def column_header() -> Text:
    """The heading line that sits under each section title."""
    text = Text(" " * MARKER_WIDTH, style="dim")
    for name, width in COLUMNS.items():
        text.append(pad(t(f"col_{name}"), width))
    text.append(t("col_title"))
    return text


class RowView(Vertical, can_focus=True):
    """One merge request: a line that stays put, and a reading that scrolls."""

    # A row holds a scrollable body, and Textual's default focus order would
    # walk into it: `down` would go from the row to its own reading instead of
    # to the next merge request. Rows are the only thing worth landing on, so
    # the two keys move between them directly.
    BINDINGS = [
        Binding("down", "app.focus_next_row", "", show=False),
        Binding("up", "app.focus_previous_row", "", show=False),
    ]

    def __init__(self, row: Row):
        super().__init__()
        self.row = row
        self.head = Static(classes="head")
        self.body_text = Static(classes="body-text")
        # Claude writes Markdown, so it is rendered as Markdown. Its own widget
        # because the threads above it are plain lines, not a document.
        self.body_review = Static(classes="body-review")
        # An open reading is shown whole. Capping it put a second scrollbar
        # inside the row, and reading through a 14-row window was worse than
        # a long row: the board itself scrolls, so let it.
        self.body_box = Vertical(self.body_text, self.body_review, classes="body")

    def compose(self) -> ComposeResult:
        yield self.head
        yield self.body_box

    def on_mount(self) -> None:
        self.refresh_row()
        # Whoever mounts first takes the cursor when nothing holds it, so the
        # board is never deaf to keys. `restore_focus` then moves it to the
        # row the user was on; this only decides where it starts.
        if self.app.focused is None:
            self.focus()

    def refresh_row(self) -> None:
        self.head.update(self.render_head())
        self.set_class(self.row.expanded, "open")
        if self.row.expanded:
            self.body_text.update(self.body())
            self.body_review.update(self.reading())

    def render_head(self) -> Text:
        row, mr = self.row, self.row.mr
        text = Text()
        text.append("▾ " if row.expanded else "▸ ")
        text.append(pad(f"!{mr.iid}", COLUMNS["mr"]), style="bold")
        text.append(pad(mr.issue_key or "—", COLUMNS["issue"]),
                    style="cyan" if mr.issue_key else "dim")
        if mr.resolved:
            text.append(pad(t("state_settled"), COLUMNS["state"]), style="dim")
        elif any(th.waiting_on_me for th in row.threads):
            # One thread waiting on you is enough: the merge request is yours
            # to move, whatever the others are waiting for.
            text.append(pad(t("state_yours"), COLUMNS["state"]), style="yellow")
        else:
            text.append(pad(t("state_theirs"), COLUMNS["state"]), style="cyan")
        text.append(pad(f"{mr.notes}", COLUMNS["notes"]), style="dim")
        text.append(pad(self.session_label(), COLUMNS["session"]), style=self.session_style())
        if not mr.mine:
            text.append(f"{mr.author} ", style="dim")
        text.append(mr.title)
        return text

    def session_label(self) -> str:
        if self.row.temporary:
            return "◈ 一時"
        if not self.row.pane:
            return "— なし"
        return {"working": "◆ 作業中", "blocked": "■ 要対応"}.get(self.row.status, "◇ 待機中")

    def session_style(self) -> str:
        if self.row.temporary:
            return "magenta"
        if not self.row.pane:
            return "dim"
        return "green" if self.row.status == "working" else "dim"

    def body(self) -> Text:
        """The open threads, one line of who and where plus one of what."""
        text = Text()
        for th in self.row.threads:
            where = f" ({th.where()})" if th.where() else ""
            text.append(f"{'→' if th.mine else '•'} {th.author}{where}\n",
                        style="cyan" if th.mine else "yellow")
            first = th.body.splitlines()[0] if th.body.splitlines() else ""
            text.append(f"  {first[:100]}\n", style="dim")
        return text

    def reading(self) -> RenderableType:
        """What Claude wrote about this merge request, or why there is nothing."""
        row = self.row
        if row.review:
            return Markdown(row.review)
        if row.asked_at:
            return Text(t("review_pending", at=row.asked_at), style="green")
        if row.mr.resolved:
            # Nothing to ask about, so don't point at `enter`.
            return Text(t("review_settled"), style="dim")
        return Text(t("review_absent"), style="dim")


class ReviewApp(App):
    TITLE = "Review Board"
    # populate() places the cursor itself, after the rows exist. Textual's
    # auto-focus would race it: it fires on mount, and the restore that runs
    # a frame later would take the cursor back off the row the user had just
    # stepped to.
    AUTO_FOCUS = None
    ENABLE_COMMAND_PALETTE = False
    CSS = f"""
    #rows {{ height: 1fr; padding: 0 1; }}
    RowView {{ height: auto; padding: 0 1; }}
    RowView:focus .head {{ background: $accent 20%; }}
    RowView .head {{ height: auto; }}
    /* Folded away entirely, so a closed row is one line tall; open, it is as
       tall as Claude wrote. The board scrolls, the row does not. */
    RowView .body {{ display: none; }}
    RowView.open .body {{
        display: block; height: auto;
        padding: 0 0 1 4; border-left: outer $surface-lighten-2;
    }}
    RowView .body-text {{ height: auto; }}
    RowView .body-review {{ height: auto; margin: 1 0 0 0; }}
    .section {{ color: $accent; margin: 1 0 0 0; }}
    .columns {{ color: $text-muted; }}
    """
    BINDINGS = [
        Binding("space", "toggle", t("expand_collapse")),
        Binding("enter", "ask", t("ask_claude")),
        Binding("j", "scroll_body(1)", t("scroll_body"), show=False),
        Binding("k", "scroll_body(-1)", t("scroll_body"), show=False),
        Binding("o", "open_browser", t("open_browser")),
        Binding("r", "refresh", t("refresh")),
        Binding("x", "close_temp", t("close_temp_sessions")),
        Binding("q", "quit", t("quit")),
    ]

    def __init__(self, cfg: Config):
        super().__init__()
        self.cfg = cfg
        if cfg.gitlab is None:
            raise SystemExit(t("gitlab_missing"))
        token = gitlab_token()
        if not token:
            raise SystemExit(t("gitlab_token_missing"))
        self.gitlab = GitLab(cfg.gitlab, token)
        self.rows: list[Row] = []
        self.asking: set[str] = set()  # merge requests a worker is busy with

    def compose(self) -> ComposeResult:
        yield Header()
        yield VerticalScroll(id="rows")
        yield Footer()

    def on_ready(self) -> None:
        # Not `on_mount`: the screen settles its own focus after that, and with
        # `AUTO_FOCUS = None` that means clearing it. Loading here puts the
        # cursor on a row for good, instead of leaving the board deaf to every
        # key until the user presses tab.
        self.load()
        # The session writes its file on its own time, so the board looks for
        # it rather than waiting to be told. Cheap: a stat per expanded row.
        self.set_interval(2.0, self.poll_reviews)

    # ---- data ----

    @work(thread=True, exclusive=True, group="load")
    def load(self) -> None:
        """Read the board from GitLab, off the UI thread.

        A dozen calls and two or three seconds. The rows already on screen stay
        up and keep answering keys until the new ones are ready to replace them.
        """
        rows: list[Row] = []
        for project in self.cfg.gitlab.projects:
            try:
                mine = self.gitlab.mine(project)
                commented = self.gitlab.commented(project, {m.iid for m in mine})
            except httpx.HTTPError as e:
                self.say(t("gitlab_failed", detail=str(e)[:120]), severity="error")
                continue
            rows += [Row(mr) for mr in mine + commented]
        self.rows = rows
        self.read_threads()
        self.annotate()
        self.call_from_thread(self.populate)

    def read_threads(self) -> None:
        """Settle every row's threads, so the badge and the body agree.

        GitLab's own `blocking_discussions_resolved` counts a bot's report as
        a discussion waiting on an answer, and the board does not: a row could
        say 未解決 and then open with nothing in it. One call per merge request
        (about two seconds for ten) buys a badge that means what it shows.
        """
        for row in self.rows:
            try:
                row.threads = self.gitlab.threads(row.mr)
            except httpx.HTTPError:
                continue  # leave GitLab's own answer standing for this one
            row.mr.resolved = not row.threads

    def annotate(self) -> None:
        """Fill in each row's session and whatever the session already wrote."""
        sessions = load_sessions()
        temps = load_mr_sessions()
        statuses = agent_statuses() or {}
        for row in self.rows:
            pane = temps.get(row.mr.key, "")
            row.temporary = bool(pane)
            if not pane and row.mr.issue_key:
                pane = sessions.get(row.mr.issue_key, "")
            # A recorded pane whose agent is gone is not a session any more:
            # keeping it would make `enter` send into a closed pane.
            row.pane = pane if pane in statuses else ""
            row.status = statuses.get(row.pane, "")
            row.review = read_review(row.mr)

    def populate(self) -> None:
        """Rebuild the rows, and put the cursor back where the user left it.

        Every row is a new widget, so the focused one is destroyed with the
        rest. Without this the board comes back from `r` with nothing focused,
        and every key that belongs to a row — space, enter, the arrows — has
        nowhere to go.
        """
        was_on = self.current.row.mr.key if self.current else ""
        container = self.query_one("#rows", VerticalScroll)
        container.remove_children()
        for mine, title in ((True, t("section_mine")), (False, t("section_commented"))):
            group = [r for r in self.rows if r.mr.mine is mine]
            if not group:
                continue
            container.mount(Static(title, classes="section"))
            container.mount(Static(column_header(), classes="columns"))
            for row in group:
                container.mount(RowView(row))
        self.call_after_refresh(self.restore_focus, was_on)

    def restore_focus(self, key: str) -> None:
        """Focus the merge request named by `key`, or the first row."""
        views = list(self.query(RowView))
        if not views:
            return
        for view in views:
            if view.row.mr.key == key:
                view.focus()
                return
        views[0].focus()

    def poll_reviews(self) -> None:
        for view in self.query(RowView):
            if not view.row.expanded:
                continue
            latest = read_review(view.row.mr)
            if latest != view.row.review:
                view.row.review = latest
                view.refresh_row()

    # ---- actions ----

    @property
    def current(self) -> RowView | None:
        focused = self.focused
        return focused if isinstance(focused, RowView) else None

    def action_toggle(self) -> None:
        view = self.current
        if view is None:
            return
        view.row.expanded = not view.row.expanded
        if view.row.expanded:
            view.row.review = read_review(view.row.mr)
        view.refresh_row()

    def threads_of(self, row: Row) -> list[Thread]:
        try:
            return self.gitlab.threads(row.mr)
        except httpx.HTTPError as e:
            self.say(t("gitlab_failed", detail=str(e)[:120]), severity="error")
            return []

    def action_scroll_body(self, lines: int) -> None:
        """Move the board a line at a time, for reading a long open row."""
        self.query_one("#rows", VerticalScroll).scroll_relative(y=lines, animate=False)

    def action_focus_next_row(self) -> None:
        self.step_row(1)

    def action_focus_previous_row(self) -> None:
        self.step_row(-1)

    def step_row(self, delta: int) -> None:
        """Move the cursor to the next or previous merge request, and stop."""
        views = list(self.query(RowView))
        if not views:
            return
        current = self.current
        index = views.index(current) + delta if current in views else 0
        views[max(0, min(index, len(views) - 1))].focus()

    def say(self, message: str, severity: str = "information") -> None:
        """Notify from a worker thread: reading the board, or asking about one."""
        self.call_from_thread(self.notify, message, severity=severity)

    def action_open_browser(self) -> None:
        if view := self.current:
            open_url(view.row.mr.url)

    def action_refresh(self) -> None:
        self.load()

    def action_ask(self) -> None:
        view = self.current
        if view is None or view.row.mr.resolved:
            return
        if view.row.status == "working":
            self.notify(t("session_busy", key=view.row.pane), severity="warning")
            return
        # Starting a session takes herdr the better part of a minute, and the
        # board would answer nothing in the meantime — long enough for a second
        # enter to start a second session for the same merge request.
        if view.row.mr.key in self.asking:
            return
        self.asking.add(view.row.mr.key)
        self.ask(view)

    @work(thread=True)
    def ask(self, view: RowView) -> None:
        """Send one merge request's threads to its session, off the UI thread.

        Everything here talks to GitLab or herdr, and herdr waits on Claude:
        run on the UI thread it freezes the board for as long as the session
        takes to come up.
        """
        try:
            self._ask(view)
        finally:
            self.asking.discard(view.row.mr.key)

    def _ask(self, view: RowView) -> None:
        row = view.row
        threads = self.threads_of(row)
        if not threads:
            self.say(t("no_open_threads", iid=row.mr.iid))
            return
        row.threads = threads
        REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
        prompt = prompt_for(row.mr, threads)
        # A session that is already there is sent to; one that is not is
        # started with the prompt as its first message, so the two paths
        # differ only in whether a tab has to be made first.
        existing = bool(row.pane)
        try:
            if existing:
                send_prompt(row.pane, prompt)
            elif not self.open_session(row, prompt):
                return
        except RuntimeError as e:
            self.say(str(e), severity="error")
            return
        except subprocess.CalledProcessError as e:
            self.say(t("send_failed", detail=(e.stderr or "").strip()[:120]),
                     severity="error")
            return
        row.asked_at = datetime.now(timezone.utc).astimezone().strftime("%H:%M")
        row.expanded = True
        self.call_from_thread(view.refresh_row)
        self.say(t("asked", iid=row.mr.iid))
        # The reading is written in the session, so that is where the user
        # wants to be. A session that had to be started is already in front of
        # them (its tab takes focus as it is made); only an existing one has
        # to be brought up, and only right away — pulling them back a minute
        # later would yank them out of wherever they had moved on to.
        if existing:
            self.focus_session(row.pane)

    def focus_session(self, pane: str) -> None:
        """Bring the tab holding this pane to the front."""
        try:
            info = herdr("pane", "get", pane)
            if tab_id := find_key(info, "tab_id"):
                herdr("tab", "focus", str(tab_id))
        except (subprocess.CalledProcessError, OSError) as e:
            self.say(t("focus_failed", detail=str(e)[:120]), severity="warning")

    def open_session(self, row: Row, prompt: str) -> str:
        """Start the session this merge request should be discussed in.

        Its own issue's session when the branch names one, so the reading lands
        in the conversation that already has the work; a throwaway session
        otherwise, which is the only sensible home for someone else's branch.

        Returns the pane, or "" when the session came up but the prompt did
        not land — Claude Code's folder-trust question, which only the user
        can answer.
        """
        mr = row.mr
        if mr.issue_key:
            # The issue may already have a session this board has not recorded
            # (the Jira board launched it, or its record was lost).
            if pane := find_session_pane(mr.issue_key):
                send_prompt(pane, prompt)
                row.pane = pane
                update_map(SESSIONS_PATH, {mr.issue_key: pane})
                return pane
            pane, _session, _resumed, sent = launch_agent_tab(
                mr.issue_key,
                issue_dir(self.cfg, mr.issue_key),
                prompt,
                name_base=mr.issue_key,
                env={"JIRA_ISSUE_KEY": mr.issue_key},
            )
            update_map(SESSIONS_PATH, {mr.issue_key: pane})
        else:
            pane, _session, _resumed, sent = launch_agent_tab(
                temp_label(mr),
                self.temp_dir(mr),
                prompt,
                name_base=temp_label(mr).replace("!", ""),
            )
            update_map(MR_SESSIONS_PATH, {mr.key: pane})
            row.temporary = True
        row.pane = pane
        if not sent:
            self.say(t("trust_unanswered", key=f"!{mr.iid}"), severity="warning")
            return ""
        return pane

    def temp_dir(self, mr: MergeRequest) -> str:
        """Where a throwaway session opens: the checkout of its project.

        The checkout itself, not a worktree of the branch — reading the threads
        and the diff needs neither, and a worktree per reviewed merge request
        would be minutes of setup to delete again. Which checkout is config
        (`[gitlab.dirs]`), since a GitLab path and a Jira project key say
        nothing about each other.
        """
        return self.cfg.gitlab.dir_of(mr.project)

    def action_close_temp(self) -> None:
        """Close throwaway sessions whose merge request has nothing left open."""
        temps = load_mr_sessions()
        if not temps:
            self.notify(t("no_temp_sessions"))
            return
        live = {r.mr.key for r in self.rows if not r.mr.resolved}
        drop = [key for key in temps if key not in live]
        closed = 0
        for key in drop:
            pane = temps[key]
            try:
                info = herdr("pane", "get", pane)
                if tab_id := find_key(info, "tab_id"):
                    herdr("tab", "close", str(tab_id))
                    closed += 1
            except (subprocess.CalledProcessError, OSError):
                pass  # already gone; dropping the record is the whole point
        if drop:
            update_map(MR_SESSIONS_PATH, drop_keys=tuple(drop))
        self.annotate()
        self.populate()
        self.notify(t("temp_sessions_closed", count=closed))


def main() -> None:
    ReviewApp(Config.load()).run()


if __name__ == "__main__":
    main()
