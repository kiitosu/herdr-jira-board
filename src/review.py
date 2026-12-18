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
from concurrent.futures import ThreadPoolExecutor
from rich.cells import cell_len
from rich.markdown import Markdown
from rich.console import RenderableType
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Footer, Header, Input, Static
from textual.worker import Worker, WorkerState

sys.path.insert(0, str(Path(__file__).resolve().parent))

from board import (  # noqa: E402
    SESSIONS_PATH,
    STATE_DIR,
    Config,
    GitLabConfig,
    WideKeys,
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

# How many requests the board has in the air at once. The reads are a
# round trip each and almost no work at either end, so the board waits on
# the network rather than on GitLab: a dozen at once is polite and a lot
# faster than one at a time.
AT_ONCE = 8

# One turn of the circle, a frame per tick. Braille rather than an ASCII
# wheel: it is one cell wide in every terminal, so the line beside it does
# not jitter as the circle turns.
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_TICK = 0.1

REVIEWS_DIR = STATE_DIR / "reviews"
MR_SESSIONS_PATH = STATE_DIR / "mr_sessions.json"

# A branch names its issue when it starts with one: `ABC-123/slug`,
# `ABC-123-slug`, or the bare key. Anything else has no card to belong to.
ISSUE_KEY_RE = re.compile(r"^([A-Z][A-Z0-9]+-\d+)(?:[/_-]|$)")

# An unresolved thread is one whose notes nobody has resolved. GitLab reports
# that per note, so a discussion counts as open when any of its real notes is.
HTTP_TIMEOUT = 20.0


def in_parallel(work, items: list) -> None:
    """Run `work` over `items` at once, and wait for all of them.

    Off the UI thread already — this runs inside a worker — so the pool is
    made and dropped per call rather than kept: a board is read every few
    minutes at most, and an idle pool would outlive every read.
    """
    if not items:
        return
    with ThreadPoolExecutor(max_workers=min(AT_ONCE, len(items))) as pool:
        list(pool.map(work, items))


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


@dataclass
class Thread:
    """One unresolved discussion on a merge request.

    A row of its own on the board, under its merge request: it is read, sent
    and answered on its own, so it keeps its own open state and reading.
    """

    id: str
    author: str
    body: str
    path: str = ""
    line: int | None = None
    mine: bool = False
    # Whose turn it is: nobody has answered since someone else wrote. Taken
    # from who wrote last, which is the one rule that holds on your own merge
    # requests and on other people's alike, except that a reaction of yours
    # counts as the answer.
    waiting_on_me: bool = False
    expanded: bool = False
    asked_at: str = ""  # when the board last sent it; "" = never this run
    review: str = ""  # what the session wrote about this thread
    # The comments this thread is made of. Kept because GitLab serves award
    # emoji per comment and nowhere else, so reading them needs the ids.
    note_ids: tuple[int, ...] = ()
    # None until the thread has been opened and its 👍 counted: counting
    # costs a request per comment, and a closed thread shows no count.
    thumbs: int | None = None
    updated_at: str = ""  # when its last comment was written, as GitLab says it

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
    upvotes: int = 0  # 👍 on the merge request itself
    updated_at: str = ""  # when the merge request last moved

    @property
    def key(self) -> str:
        """The identity the board stores things under: project and number."""
        return f"{self.project.replace('/', '-')}-{self.iid}"

    @property
    def issue_key(self) -> str:
        return issue_key_of(self.branch)



@dataclass
class Row:
    """A merge request plus what the board knows about it right now."""

    mr: MergeRequest
    pane: str = ""  # the session the board would send to ("" = none yet)
    status: str = ""  # that session's agent status
    temporary: bool = False  # whether that session is a throwaway for this MR
    # Asked for by URL rather than found by a query. Kept apart on the board:
    # a merge request you went looking for is neither yours nor one you have
    # answered, and saying so under either heading would be a lie.
    opened: bool = False
    expanded: bool = False
    # Read with the list, not when the row is opened: the badge is only
    # honest if it knows which discussions are really waiting on an answer.
    # Each one is a row under this one, with its own state.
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

    def one(self, project: str, iid: int) -> MergeRequest:
        """One merge request, whoever wrote it.

        For a merge request the queries would never find: someone else's, on
        a branch you have not touched. `mine` is read off the author, so the
        board treats your own the same whichever way it reached the row.
        """
        raw = self._get(f"projects/{self._encoded(project)}/merge_requests/{iid}")
        raw = raw if isinstance(raw, dict) else {}
        author = (raw.get("author") or {}).get("id")
        return self._mr(project, raw, mine=author == self.cfg.author_id)

    def threads(self, mr: MergeRequest) -> list[Thread]:
        """The unresolved discussions on one merge request, oldest first."""
        pending: list[tuple[Thread, int]] = []  # threads waiting on a reaction read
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
            # On someone else's merge request, only the threads you are in are
            # yours to answer. A discussion between other people is not waiting
            # on you whoever wrote last, and counting it would have the row
            # wait on a conversation you never joined. A merge request left
            # with none of your threads open is settled, as far as you go.
            if not mr.mine and not any(
                (n.get("author") or {}).get("id") == self.cfg.author_id for n in real
            ):
                continue
            # A comment of your own is not a thread. GitLab marks one left with
            # `Comment` rather than `Start thread` as an individual note, and
            # your own asks nothing of anyone. Someone else's still counts: a
            # question is a question whichever button they pressed.
            if discussion.get("individual_note") and all(
                (n.get("author") or {}).get("id") == self.cfg.author_id for n in real
            ):
                continue
            # Only a diff discussion can be resolved. A thread opened outside
            # the diff carries no `resolved` at all, and reading its absence as
            # "settled" would drop every question asked off the diff.
            resolvable = [n for n in real if n.get("resolvable")]
            if resolvable and all(n.get("resolved") for n in resolvable):
                continue
            first = real[0]
            last = real[-1]
            waiting_on_me = (last.get("author") or {}).get("id") != self.cfg.author_id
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
                    waiting_on_me=waiting_on_me,
                    note_ids=tuple(
                        n["id"] for n in real if isinstance(n.get("id"), int)
                    ),
                    updated_at=str(last.get("created_at") or ""),
                )
            )
            # Reacting to what someone wrote is an answer without words, so
            # the turn is theirs again. Read after the list rather than in
            # it: this costs a request per thread, and a merge request with
            # twenty of them would be twenty waits one after another, with
            # `enter` sitting on them before it can open the session.
            if waiting_on_me and isinstance(last.get("id"), int):
                pending.append((out[-1], int(last["id"])))

        def settle(item: tuple[Thread, int]) -> None:
            thread, note_id = item
            if self.answered_by_reaction(mr, note_id):
                thread.waiting_on_me = False

        in_parallel(settle, pending)
        return out

    def awards(self, mr: MergeRequest, note_id: int) -> list[dict]:
        """The reactions on one comment; empty when the read fails.

        This GitLab serves award emoji per comment and nowhere else: not on
        the discussions list, and not on GraphQL's Note either, so every
        reaction the board reads costs its own request. A comment that will
        not answer is read as no reactions rather than taking down the rest.
        """
        try:
            raw = self._get(
                f"projects/{self._encoded(mr.project)}/merge_requests/"
                f"{mr.iid}/notes/{note_id}/award_emoji",
                {"per_page": 100},
            )
        except httpx.HTTPError:
            return []
        if not isinstance(raw, list):
            return []
        return [a for a in raw if isinstance(a, dict)]

    def answered_by_reaction(self, mr: MergeRequest, note_id: int) -> bool:
        """Whether you reacted to a comment, which is an answer without words.

        Any emoji counts. 👍 is the usual one, but 👀 and 🙏 close a point
        just as plainly, and reading only one of them would leave the row
        waiting on an answer you have already given.
        """
        return any(
            (award.get("user") or {}).get("id") == self.cfg.author_id
            for award in self.awards(mr, note_id)
        )

    def thumbs(self, mr: MergeRequest, thread: Thread) -> int:
        """How many 👍 a thread carries, counted over its comments.

        One request per comment, so the board only pays it for a merge
        request somebody has opened — a thread nobody opened shows no count,
        so counting it at every refresh bought nothing.
        """
        return sum(
            1
            for note_id in thread.note_ids
            for award in self.awards(mr, note_id)
            if award.get("name") == "thumbsup"
        )

    def _mr(self, project: str, raw: dict, *, mine: bool) -> MergeRequest:
        return MergeRequest(
            project=project,
            iid=int(raw.get("iid") or 0),
            title=str(raw.get("title") or ""),
            branch=str(raw.get("source_branch") or ""),
            author=str((raw.get("author") or {}).get("username") or ""),
            url=str(raw.get("web_url") or ""),
            notes=int(raw.get("user_notes_count") or 0),
            # In the list response already, so the badge costs no request.
            upvotes=int(raw.get("upvotes") or 0),
            updated_at=str(raw.get("updated_at") or ""),
            # GitLab answers this per merge request, so the list costs one call
            # whether it holds five merge requests or fifty.
            resolved=bool(raw.get("blocking_discussions_resolved", True)),
            mine=mine,
        )


def gitlab_token() -> str:
    """The token, from the environment only — never from the config file."""
    return os.environ.get("GITLAB_TOKEN", "").strip()


def review_path(mr: MergeRequest, thread: Thread) -> Path:
    """Where the session writes its reading of one thread.

    One file per thread rather than per merge request: the threads are read,
    sent and answered one at a time, and a single file would be rewritten
    whole every time one of them moved.
    """
    return REVIEWS_DIR / f"{mr.key}-{thread.id}.md"


def read_review(mr: MergeRequest, thread: Thread) -> str:
    """What the session wrote about one thread ("" when it wrote nothing)."""
    try:
        return review_path(mr, thread).read_text().strip()
    except OSError:
        return ""


def prompt_to_read(mr: MergeRequest) -> str:
    """What the board sends about a merge request with nothing open on it.

    A merge request you went and found is one you have been asked to read, so
    the session starts from the diff rather than from a thread. Nothing is
    written to a file: with no thread to hang it under the board has nowhere
    to show it, and the reading belongs in the session's own tab.
    """
    return "\n".join([
        f"{mr.author} さんの MR !{mr.iid} をレビューしてください。",
        "未解決のコメントはないので、差分から読んでください。",
        f"差分は glab mr diff {mr.iid} -R {mr.project} で取れます。",
        "気づいた点はこのセッションに書いてください。MR への投稿はしないでください。",
        "",
        f"MR: {mr.url}",
    ])


def prompt_for(mr: MergeRequest, threads: list[Thread]) -> str:
    """What the board sends to a session about one merge request's threads.

    Two shapes, because the two lists are read for different reasons. On your
    own merge request the open threads are work waiting on you, so the session
    drafts answers. On someone else's they are your review, so the session
    reports which of your points were taken and which still want a reply.

    One file per thread, named in the quote of that thread: the board shows
    each reading under the thread it belongs to, and a thread answered later
    must not rewrite what was already written about the others.
    """
    quoted = "\n\n".join(
        "\n".join(
            [
                f"スレッド {th.id} / {th.author}" + (f" ({th.where()})" if th.where() else ""),
                *[f"  > {line}" for line in th.body.splitlines()[:12]],
                f"  書き込み先: {review_path(mr, th)}",
            ]
        )
        for th in threads
    )
    many = "スレッドごとに、" if len(threads) > 1 else ""
    if mr.mine:
        head = [
            f"MR !{mr.iid} に未解決のコメントが {len(threads)} 件あります。",
            f"{many}内容を読み、コードを確認したうえで、要約・ポイント・回答案を",
            "そのスレッドの「書き込み先」に書いてください。",
            "MR への投稿はしないでください。",
        ]
    else:
        head = [
            f"{mr.author} さんの MR !{mr.iid} に、未解決のコメントが {len(threads)} 件あります。",
            f"{many}自分が出した指摘に相手がどう答えたかを読み、片付いたかどうかを判定して、",
            "要約と残っている論点をそのスレッドの「書き込み先」に書いてください。",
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


MR_URL = re.compile(r"(?P<project>[^?#]+?)/-/merge_requests/(?P<iid>\d+)")


def parse_mr(text: str, projects: tuple[str, ...]) -> tuple[str, int] | None:
    """The project and number that a typed merge request stands for.

    A URL carries both, so one can be pasted straight from the browser. A
    bare number carries only the number, and is read as the first project of
    the config: nothing in `4367` says which project it belongs to, and the
    first is the one the user put first. None when the text is neither.
    """
    text = text.strip()
    # The host first, or it would be read as the head of the project path.
    path = re.sub(r"^[a-z]+://[^/]+", "", text)
    if (found := MR_URL.search(path)) is not None:
        return found.group("project").strip("/"), int(found.group("iid"))
    if (found := re.fullmatch(r"!?(\d+)", text)) is not None and projects:
        return projects[0], int(found.group(1))
    return None


def row_group(row: Row) -> str:
    """Which heading a row belongs under."""
    if row.opened:
        return "opened"
    return "mine" if row.mr.mine else "commented"


def age(iso: str) -> str:
    """How long ago a time was, in words: `3日前`.

    A board is read to see who is waiting and for how long, so the age is
    worth more than the clock time it is taken from. Empty when GitLab gave
    no time, or gave one that will not parse — a row says nothing rather
    than a wrong number.
    """
    if not iso:
        return ""
    try:
        when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    seconds = (datetime.now(timezone.utc) - when).total_seconds()
    minutes = int(max(seconds, 0) // 60)
    if minutes < 60:
        return t("age_minutes", n=minutes)
    if minutes < 60 * 24:
        return t("age_hours", n=minutes // 60)
    # Older than three months is still "99日前": the column is for telling
    # last week from last month, and a wider one would crowd the title.
    return t("age_days", n=min(minutes // (60 * 24), 99))


def pad(text: str, width: int) -> str:
    """Left-align in `width` terminal columns, counting a wide glyph as two.

    str.ljust counts characters, so `● 未解決` (4 characters, 8 columns) would
    overrun its column and push everything after it out of line. Columns never
    close up entirely: a value too long for its width still gets one space.
    """
    return text + " " * max(1, width - cell_len(text))


# Column widths: the marker, then merge request, issue, state, how long since
# it moved, notes, thumbs up, session. The title takes whatever is left, so it
# has no width of its own.
MARKER_WIDTH = 2
COLUMNS = {"mr": 7, "issue": 15, "state": 11, "updated": 9,
           "notes": 5, "thumbs": 5, "session": 11}


def thumbs_label(count: int | None) -> str:
    """`👍 2`, or nothing at all when nobody has given one or none is known."""
    return f"👍 {count}" if count else ""


def column_header() -> Text:
    """The heading line that sits under each section title."""
    text = Text(" " * MARKER_WIDTH, style="dim")
    for name, width in COLUMNS.items():
        text.append(pad(t(f"col_{name}"), width))
    text.append(t("col_title"))
    return text


class Line(Vertical, can_focus=True):
    """A row that opens: one line that stays put, and a body under it.

    Both the merge requests and their threads are these, so `down` and `up`
    walk a single list of them. Textual's own focus order would step into a
    row's body instead; these two keys hand the move back to the board.
    """

    BINDINGS = [
        Binding("down", "app.focus_next_row", "", show=False),
        Binding("up", "app.focus_previous_row", "", show=False),
    ]

    def __init__(self, *, classes: str = ""):
        super().__init__(classes=classes)
        self.head = Static(classes="head")
        self.body_box = Vertical(classes="body")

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

    @property
    def key(self) -> str:
        raise NotImplementedError

    @property
    def is_open(self) -> bool:
        raise NotImplementedError

    def toggle(self) -> None:
        raise NotImplementedError

    def refresh_row(self) -> None:
        raise NotImplementedError


class ThreadView(Line):
    """One unresolved discussion, under the merge request it belongs to."""

    def __init__(self, mr: MergeRequest, thread: Thread):
        super().__init__(classes="thread")
        self.mr = mr
        self.thread = thread
        # Claude writes Markdown, so it is rendered as Markdown. Its own widget
        # because the quoted comment above it is plain lines, not a document.
        self.body_text = Static(classes="body-text")
        self.body_review = Static(classes="body-review")

    def compose(self) -> ComposeResult:
        yield self.head
        self.body_box = Vertical(self.body_text, self.body_review, classes="body")
        yield self.body_box

    @property
    def key(self) -> str:
        return f"{self.mr.key}-{self.thread.id}"

    @property
    def is_open(self) -> bool:
        return self.thread.expanded

    def toggle(self) -> None:
        self.thread.expanded = not self.thread.expanded
        if self.thread.expanded:
            self.thread.review = read_review(self.mr, self.thread)
        self.refresh_row()

    def refresh_row(self) -> None:
        self.head.update(self.render_head())
        self.set_class(self.thread.expanded, "open")
        if self.thread.expanded:
            self.body_text.update(self.quoted())
            self.body_review.update(self.reading())

    def render_head(self) -> Text:
        th = self.thread
        text = Text()
        text.append("▾ " if th.expanded else "▸ ")
        text.append(pad(th.id, 8), style="bold")
        text.append(pad(t("state_yours") if th.waiting_on_me else t("state_theirs"),
                        COLUMNS["state"]),
                    style="yellow" if th.waiting_on_me else "cyan")
        text.append(pad(age(th.updated_at), COLUMNS["updated"]), style="dim")
        text.append(pad(th.author, 16), style="cyan" if th.mine else "yellow")
        text.append(pad(thumbs_label(th.thumbs), COLUMNS["thumbs"]), style="green")
        if where := th.where():
            text.append(f"{where}  ", style="dim")
        first = th.body.splitlines()[0] if th.body.splitlines() else ""
        text.append(first[:120])
        return text

    def quoted(self) -> Text:
        """The comment itself, as it was written."""
        return Text(self.thread.body, style="dim")

    def reading(self) -> RenderableType:
        """What Claude wrote about this thread, or why there is nothing."""
        th = self.thread
        if th.review:
            return Markdown(th.review)
        if th.asked_at:
            return Text(t("review_pending", at=th.asked_at), style="green")
        return Text(t("review_absent"), style="dim")


class RowView(Line):
    """One merge request: its line, and its open threads as rows under it."""

    def __init__(self, row: Row):
        super().__init__()
        self.row = row
        self.thread_views = [ThreadView(row.mr, th) for th in row.threads]

    def compose(self) -> ComposeResult:
        yield self.head
        # A merge request with nothing open still opens, and says why: a row
        # that answers a key with an empty box looks broken.
        inside = self.thread_views or [Static(Text(t("review_settled"), style="dim"))]
        self.body_box = Vertical(*inside, classes="body")
        yield self.body_box

    @property
    def key(self) -> str:
        return self.row.mr.key

    @property
    def is_open(self) -> bool:
        return self.row.expanded

    def toggle(self) -> None:
        self.row.expanded = not self.row.expanded
        self.refresh_row()

    def refresh_row(self) -> None:
        self.head.update(self.render_head())
        self.set_class(self.row.expanded, "open")
        for view in self.thread_views:
            # A merge request closed takes its threads with it; reopening it
            # shows the list again, not whatever was left open inside.
            if not self.row.expanded:
                view.thread.expanded = False
            view.refresh_row()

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
        text.append(pad(age(mr.updated_at), COLUMNS["updated"]), style="dim")
        text.append(pad(f"{mr.notes}", COLUMNS["notes"]), style="dim")
        text.append(pad(thumbs_label(mr.upvotes), COLUMNS["thumbs"]), style="green")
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



class ReviewApp(WideKeys, App):
    TITLE = "Review Board"
    # populate() places the cursor itself, after the rows exist. Textual's
    # auto-focus would race it: it fires on mount, and the restore that runs
    # a frame later would take the cursor back off the row the user had just
    # stepped to.
    AUTO_FOCUS = None
    ENABLE_COMMAND_PALETTE = False
    CSS = f"""
    #rows {{ height: 1fr; padding: 0 1; }}
    Line {{ height: auto; padding: 0 1; }}
    /* `>` throughout: a thread's own head and body are inside its merge
       request's body, so a descendant selector would open every thread the
       moment the merge request opened, and light up every thread's line when
       the merge request took the cursor. */
    Line:focus > .head {{ background: $accent 20%; }}
    Line > .head {{ height: auto; }}
    /* Folded away entirely, so a closed row is one line tall; open, it is as
       tall as what it holds. The board scrolls, the row does not. */
    Line > .body {{ display: none; }}
    Line.open > .body {{
        display: block; height: auto;
        padding: 0 0 1 4; border-left: outer $surface-lighten-2;
    }}
    Line .body-text {{ height: auto; }}
    Line .body-review {{ height: auto; margin: 1 0 0 0; }}
    ThreadView {{ padding: 0; }}
    /* A line of its own above the board, so the rows do not move when the
       circle appears and the board keeps its full height either way. */
    #spinner {{ height: 1; padding: 0 1; color: $accent; }}
    /* Out of the way until `g` asks for it, so the one-letter keys keep
       working: an Input takes every character key while it has the focus. */
    #goto {{ display: none; }}
    #goto.asking {{ display: block; }}
    .section {{ color: $accent; margin: 1 0 0 0; }}
    .columns {{ color: $text-muted; }}
    """
    BINDINGS = [
        Binding("space", "toggle", t("expand_collapse")),
        Binding("enter", "ask", t("ask_claude")),
        Binding("j", "scroll_body(1)", t("scroll_body"), show=False),
        Binding("k", "scroll_body(-1)", t("scroll_body"), show=False),
        Binding("o", "open_browser", t("open_browser")),
        Binding("g", "open_mr", t("open_mr")),
        Binding("escape", "cancel_mr", "", show=False),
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
        self.cursor = ""  # the merge request the keys act on
        # The merge requests asked for by URL, kept for as long as the board
        # is up: `r` reads them again with the rest rather than dropping the
        # one the user just went to find.
        self.opened: list[tuple[str, int]] = []
        self.frame = 0  # which turn of the spinner is on screen

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="spinner")
        yield VerticalScroll(id="rows")
        yield Input(placeholder=t("open_mr_prompt"), id="goto")
        yield Footer()

    def on_ready(self) -> None:
        # Paused until a read starts, so an idle board costs no ticks.
        self.spinner = self.set_interval(SPINNER_TICK, self.turn_spinner, pause=True)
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
        for project, iid in self.opened:
            # Already found by a query: it keeps the heading it earned there.
            if any(r.mr.project == project and r.mr.iid == iid for r in rows):
                continue
            try:
                rows.append(Row(self.gitlab.one(project, iid), opened=True))
            except httpx.HTTPError as e:
                self.say(t("gitlab_failed", detail=str(e)[:120]), severity="error")
        self.rows = rows
        self.read_threads()
        self.annotate()
        self.call_from_thread(self.populate)

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        """Turn the circle while the board is being read.

        Tied to the worker rather than to `load()` itself: a read that raises
        partway, or one `r` cancels, would otherwise leave the circle turning
        for good. Every end of the worker stops it, however it ended.
        """
        if event.worker.group != "load":
            return
        if event.state is WorkerState.RUNNING:
            self.frame = 0
            self.turn_spinner()
            self.spinner.resume()
        else:
            self.spinner.pause()
            self.query_one("#spinner", Static).update("")

    def turn_spinner(self) -> None:
        """Show the next frame, beside the word for what is taking the time."""
        frame = SPINNER[self.frame % len(SPINNER)]
        self.frame += 1
        self.query_one("#spinner", Static).update(f"{frame} {t('updating')}")

    def read_threads(self) -> None:
        """Settle every row's threads, so the badge and the body agree.

        GitLab's own `blocking_discussions_resolved` counts a bot's report as
        a discussion waiting on an answer, and the board does not: a row could
        say 未解決 and then open with nothing in it. One call per merge request
        buys a badge that means what it shows, and the calls go out together
        so ten of them cost about what one does.
        """
        in_parallel(self.read_one_rows_threads, self.rows)

    def read_one_rows_threads(self, row: Row) -> None:
        """Settle one row's threads. Runs beside the other rows'."""
        try:
            row.threads = self.gitlab.threads(row.mr)
        except httpx.HTTPError:
            return  # leave GitLab's own answer standing for this one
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
            for thread in row.threads:
                thread.review = read_review(row.mr, thread)

    def populate(self) -> None:
        """Rebuild the rows, and put the cursor back where the user left it.

        Every row is a new widget, so the focused one is destroyed with the
        rest. Without this the board comes back from `r` with nothing focused,
        and every key that belongs to a row — space, enter, the arrows — has
        nowhere to go.
        """
        was_on = self.cursor
        container = self.query_one("#rows", VerticalScroll)
        container.remove_children()
        for name, title in (("opened", t("section_opened")),
                            ("mine", t("section_mine")),
                            ("commented", t("section_commented"))):
            group = [r for r in self.rows if row_group(r) == name]
            if not group:
                continue
            container.mount(Static(title, classes="section"))
            container.mount(Static(column_header(), classes="columns"))
            for row in group:
                container.mount(RowView(row))
        self.call_after_refresh(self.restore_focus, was_on)

    def restore_focus(self, key: str) -> None:
        """Focus the row named by `key`, or the first one."""
        lines = self.navigable()
        if not lines:
            return
        next((line for line in lines if line.key == key), lines[0]).focus()

    def navigable(self) -> list[Line]:
        """The rows the cursor can land on, in the order they are on screen.

        A merge request, then its threads when it is open. A thread of a closed
        merge request is not on screen, so the arrows must step over it.
        """
        lines: list[Line] = []
        for view in self.query(RowView):
            lines.append(view)
            if view.row.expanded:
                lines += view.thread_views
        return lines

    def poll_reviews(self) -> None:
        """Pick up what the sessions wrote, for the threads that are on screen."""
        for view in self.query(RowView):
            if not view.row.expanded:
                continue
            for thread_view in view.thread_views:
                thread = thread_view.thread
                latest = read_review(view.row.mr, thread)
                if latest != thread.review:
                    thread.review = latest
                    thread_view.refresh_row()

    # ---- actions ----

    @property
    def current(self) -> Line | None:
        """The row the keys act on — a merge request, or one of its threads.

        Not simply `self.focused`. When another pane takes the terminal's
        focus, Textual blurs the app and lets go of the focused widget, and it
        does not always come back — the board would then answer no key at all.
        The cursor is the board's own state, so it is remembered and put back.
        """
        focused = self.focused
        if isinstance(focused, Line):
            return focused
        lines = self.navigable()
        if not lines:
            return None
        line = next((x for x in lines if x.key == self.cursor), lines[0])
        line.focus()
        return line

    @property
    def current_row(self) -> RowView | None:
        """The merge request the cursor is in, whether on it or on a thread."""
        line = self.current
        if isinstance(line, RowView):
            return line
        if isinstance(line, ThreadView):
            return next((v for v in self.query(RowView) if v.row.mr.key == line.mr.key), None)
        return None

    def action_toggle(self) -> None:
        if line := self.current:
            line.toggle()
            # The 👍 of a thread are only on screen once its merge request
            # is open, so they are counted here rather than at every
            # refresh: that is a request per comment the board was paying
            # for rows nobody had opened.
            if isinstance(line, RowView) and line.row.expanded:
                self.count_thumbs(line.row)

    @work(thread=True)
    def count_thumbs(self, row: Row) -> None:
        """Count a row's 👍, once, off the UI thread.

        Counted once per read of the board: closing a row and opening it
        again shows what was counted the first time, rather than paying for
        it twice. A refresh builds new threads, so it counts afresh.
        """
        todo = [t for t in row.threads if t.thumbs is None]
        in_parallel(lambda thread: self.count_one_thread(row, thread), todo)
        if todo:
            self.call_from_thread(self.show_thumbs, row)

    def count_one_thread(self, row: Row, thread: Thread) -> None:
        thread.thumbs = self.gitlab.thumbs(row.mr, thread)

    def show_thumbs(self, row: Row) -> None:
        """Put the counts on screen, if the row is still there to show them."""
        for view in self.query(RowView):
            if view.row is row:
                view.refresh_row()
                return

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
        """Move the cursor to the next or previous row on screen, and stop."""
        lines = self.navigable()
        if not lines:
            return
        current = self.current
        index = lines.index(current) + delta if current in lines else 0
        lines[max(0, min(index, len(lines) - 1))].focus()

    def say(self, message: str, severity: str = "information") -> None:
        """Notify from a worker thread: reading the board, or asking about one."""
        self.call_from_thread(self.notify, message, severity=severity)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        """Remember where the cursor is, however it got there."""
        if isinstance(event.widget, Line):
            self.cursor = event.widget.key

    def action_open_mr(self) -> None:
        """Ask which merge request to open, in the box at the foot."""
        box = self.query_one("#goto", Input)
        box.value = ""
        box.add_class("asking")
        box.focus()

    def action_cancel_mr(self) -> None:
        """Put the box away, leaving the board as it was."""
        if self.query_one("#goto", Input).has_class("asking"):
            self.close_mr_box()

    def close_mr_box(self) -> None:
        """Hide the box and hand the keys back to the rows.

        The focus has to be moved on: a hidden widget keeps it otherwise, and
        the board would answer no key at all.
        """
        box = self.query_one("#goto", Input)
        box.remove_class("asking")
        box.value = ""
        self.restore_focus(self.cursor)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Read the merge request that was typed, and put it on the board."""
        text = event.value
        self.close_mr_box()
        if not text.strip():
            return  # changed their mind: the box closes, nothing is said
        found = parse_mr(text, self.cfg.gitlab.projects)
        if found is None:
            self.notify(t("open_mr_unreadable", text=text.strip()[:60]),
                        severity="error")
            return
        project, iid = found
        if found not in self.opened:
            self.opened.append(found)
        # Where the cursor lands once the board comes back, so the merge
        # request asked for is the one the keys act on.
        self.cursor = f"{project.replace('/', '-')}-{iid}"
        self.load()

    def action_open_browser(self) -> None:
        """Open what the cursor is on: the thread itself, or the merge request."""
        line = self.current
        if isinstance(line, ThreadView) and line.thread.note_ids:
            # GitLab hangs a discussion off its first comment, so this lands on
            # the thread you are reading rather than the top of a merge request
            # with fifty of them. A thread whose comment ids never arrived
            # falls through to the merge request, which is where it was before.
            open_url(f"{line.mr.url}#note_{line.thread.note_ids[0]}")
            return
        if view := self.current_row:
            open_url(view.row.mr.url)

    def action_refresh(self) -> None:
        self.load()

    def action_ask(self) -> None:
        """Go to the session, and send it the threads when there are any.

        A settled merge request has nothing to send, but the session is
        still where the user was heading: `enter` used to answer a settled
        row with nothing at all, which reads as a dead key.
        """
        line = self.current
        view = self.current_row
        if view is None:
            return
        # A merge request you went and found is one you mean to read, so the
        # key starts a session on it even with nothing open. Everywhere else
        # a settled row has nothing to send, and only brings its session up.
        if view.row.mr.resolved and not view.row.opened:
            self.go_to_session(view.row)
            return
        # Sending into a session mid-answer would stack a second question on
        # the first, so nothing is sent — but the user still meant to go to
        # it, and leaving them on the board was the key doing nothing again.
        if self.status_now(view.row) == "working":
            self.notify(t("session_busy", key=view.row.pane), severity="warning")
            self.go_to_session(view.row)
            return
        # Starting a session takes herdr the better part of a minute, and the
        # board would answer nothing in the meantime — long enough for a second
        # enter to start a second session for the same merge request.
        if view.row.mr.key in self.asking:
            return
        self.asking.add(view.row.mr.key)
        one = line.thread if isinstance(line, ThreadView) else None
        self.ask(view, one)

    @work(thread=True)
    def ask(self, view: RowView, one: Thread | None = None) -> None:
        """Send a merge request's threads to its session, off the UI thread.

        Everything here talks to GitLab or herdr, and herdr waits on Claude:
        run on the UI thread it freezes the board for as long as the session
        takes to come up.
        """
        try:
            self._ask(view, one)
        finally:
            self.asking.discard(view.row.mr.key)

    def _ask(self, view: RowView, one: Thread | None) -> None:
        row = view.row
        # One thread is sent as it is read on screen; the whole merge request
        # is fetched again first, so a row left open for an hour does not send
        # a reading of comments that have since been answered.
        if one is not None:
            threads = [one]
        else:
            threads = self.threads_of(row)
            if threads:
                row.threads = threads
        if not threads and not row.opened:
            self.say(t("no_open_threads", iid=row.mr.iid))
            return
        REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
        prompt = prompt_for(row.mr, threads) if threads else prompt_to_read(row.mr)
        # A session that is already there is sent to; one that is not is
        # started with the prompt as its first message, so the two paths
        # differ only in whether a tab has to be made first.

        existing = bool(self.live_pane(row))
        try:
            if existing:
                # The tab comes up before the prompt is sent, not after:
                # `send_prompt` waits for the agent to take it, and that wait
                # is seconds of a board that looks like it did nothing. The
                # user was heading for the session either way, so they watch
                # the prompt arrive instead. A session being started needs no
                # such care — its tab takes focus the moment it is made.
                self.focus_session(row.pane)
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
        at = datetime.now(timezone.utc).astimezone().strftime("%H:%M")
        for thread in threads:
            thread.asked_at = at
            thread.expanded = True
        row.expanded = True
        self.call_from_thread(view.refresh_row)
        self.say(t("asked", iid=row.mr.iid))

    def status_now(self, row: Row) -> str:
        """The row's session status as herdr has it this moment.

        The row carries the status from the last read of the board, which can
        be minutes old: a session that has long since finished would turn the
        key away, and one that started working since would be sent into.
        """
        statuses = agent_statuses()
        if statuses is None or not row.pane:
            return row.status
        row.status = statuses.get(row.pane, "")
        return row.status

    def live_pane(self, row: Row) -> str:
        """The row's session, or "" when the user has closed its tab.

        A row keeps the pane it was given until the next read of the board, so
        a session closed since then still looks live: the key sends into a
        pane that is gone and answers "could not send" rather than starting
        the session again. `None` is not an empty list of agents — herdr
        itself failed — and a recorded pane is not thrown away on that.
        """
        statuses = agent_statuses()
        if row.pane and statuses is not None and row.pane not in statuses:
            row.pane = ""
        return row.pane

    @work(thread=True)
    def go_to_session(self, row: Row) -> None:
        """Bring up a row's session with nothing to send it.

        Off the UI thread because it shells out to herdr twice, and a
        board that stops answering keys mid-jump is worse than a slow one.
        """
        if not self.live_pane(row):
            self.say(t("no_session", iid=row.mr.iid))
            return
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
