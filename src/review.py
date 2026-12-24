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
GitLab, shows them, and gives each merge request one Claude session, which
leads a team with a teammate to each thread it is handed — every open one on
your own merge request, one at a time on someone else's; a teammate
writes its reading to a file under the plugin's state directory, and the
board reads that file back. What is decided there is then handed to the
session that edits the merge request, to fix. Nothing here calls a model.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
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
    herdr_text,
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
THREAD_SESSIONS_PATH = STATE_DIR / "thread_sessions.json"

# How many teammates `enter` leaves looking into threads at once. Each is a
# Claude context reading code, so a merge request with twenty threads must
# not start twenty of them; the rest wait for the next press.
TEAMMATES_AT_ONCE = 4

# What switches Agent Teams on in Claude Code. Given to the review session's
# tab and to nothing else: set for every session it would change how each of
# them works, and the board only wants a team where it asks for one.
TEAM_ENV = {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"}

# The headings a session writes into a thread's file, and the board looks for.
# The board calls no model, so a heading is the only way it can tell a thread
# whose policy is decided from one still being talked over.
DECIDED_TITLE = "決定した方針"
REPLY_TITLE = "返信案"
FIXED_TITLE = "対応結果"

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
    """One discussion on a merge request.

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
    # Whether the thread is yours to follow: it is on your merge request, or
    # you wrote in it. One that is neither is listed to be read, and whose
    # turn it is in there is not a state of yours.
    joined: bool = True
    # Resolved on GitLab. Listed so it can be read again, and left out of
    # everything that hands work over.
    resolved: bool = False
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
    # The session whose team looks into this thread ("" = none), and that
    # session's agent status. The merge request's review session: every
    # thread handed to it has a teammate of its own in that one tab.
    pane: str = ""
    status: str = ""
    starting: bool = False  # it is being handed to the team right now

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

    @property
    def open_threads(self) -> list[Thread]:
        """The threads nobody has resolved yet: the ones there is work in."""
        return [thread for thread in self.threads if not thread.resolved]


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
        """The discussions on one merge request: the open ones, then the resolved.

        Oldest first within each, and whoever wrote in them: `joined` says
        which are yours to follow.
        """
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
            joined = any(
                (n.get("author") or {}).get("id") == self.cfg.author_id for n in real
            )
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
            resolved = bool(resolvable) and all(n.get("resolved") for n in resolvable)
            first = real[0]
            last = real[-1]
            # A thread you never wrote in, on someone else's merge request, is
            # listed to be read and not to be answered: whoever wrote last, it
            # is the people in it who are waiting on each other. A resolved one
            # waits on nobody.
            waiting_on_me = not resolved and (mr.mine or joined) and (
                (last.get("author") or {}).get("id") != self.cfg.author_id
            )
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
                    joined=mr.mine or joined,
                    resolved=resolved,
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
        return sorted(out, key=lambda thread: thread.resolved)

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
    """What the board sends to a session started for the merge request itself.

    Someone else's is opened to be reviewed, your own to be talked over, so
    the session starts from the diff rather than from a thread. Nothing is
    written to a file: with no thread to hang it under the board has nowhere
    to show it, and the reading belongs in the session's own tab.
    """
    if mr.mine:
        ask = [f"自分の MR !{mr.iid} について相談します。差分を読んで、内容を把握してください。",
               "ファイルの編集はしないでください。MR への投稿もしないでください。"]
    else:
        ask = [f"{mr.author} さんの MR !{mr.iid} をレビューしてください。差分から読んでください。",
               "気づいた点はこのセッションに書いてください。MR への投稿はしないでください。"]
    return "\n".join([
        *ask,
        f"差分は glab mr diff {mr.iid} -R {mr.project}、",
        f"コメントは glab mr view {mr.iid} -R {mr.project} --comments で読めます。",
        "",
        f"タイトル: {mr.title}",
        f"ブランチ: {mr.branch}",
        f"MR: {mr.url}",
    ])


def named(thread: Thread) -> str:
    """How a prompt names a thread: its id, who wrote last, and where."""
    where = f" ({thread.where()})" if thread.where() else ""
    return f"スレッド {thread.id} / {thread.author}{where}"


def teammate_name(thread: Thread) -> str:
    """What the teammate that looks into a thread is called.

    Named by the board rather than left to the lead: the name is how the user
    finds a thread's teammate in the session, and a teammate brought up a
    second time for the same thread is recognisable as that and not as new.
    """
    return f"thread-{thread.id}"


# The list Claude Code draws at the foot of a session that leads a team:
# `main`, then a row per teammate. `❯` is the row the arrows are on, `●` the
# one whose screen is showing.
TEAM_ROW = re.compile(r"^(?P<cursor>[❯ ]) (?P<shown>[●◯]) (?P<name>.+?)(?:\s{2,}.*)?$")

# The model the lead is asked to start each teammate on. Named in the prompt,
# because a teammate left unnamed runs on the lead's own model.
TEAMMATE_MODEL = "opus"

# The lead's own row.
TEAM_LEAD = "main"

# Idle teammates past the third share one row — `2 idle agents` — and enter
# on it opens them out into rows of their own.
TEAM_FOLDED = re.compile(r"^\d+ idle agents?$")

# How long the list is given to redraw after a key before it is read again.
TEAM_KEY_PAUSE = 0.3

# How many times the list is read for a teammate the lead was asked to call,
# and how long between two readings.
TEAM_CALL_READS = 60
TEAM_CALL_PAUSE = 1.0


@dataclass
class TeamRow:
    """One row of a team's list, as the screen shows it."""

    name: str
    cursor: bool  # the arrows are on this row
    shown: bool  # this row's screen is the one on show


def team_rows(screen: str) -> list[TeamRow]:
    """The list of a team at the foot of a screen, top to bottom.

    Only the run of rows at the very foot. The transcript above can carry
    lines of the same shape, and counting those would walk the arrows the
    wrong number of rows.
    """
    rows: list[TeamRow] = []
    for line in reversed(screen.rstrip().splitlines()):
        found = TEAM_ROW.match(line.rstrip())
        if found is None:
            break
        rows.append(TeamRow(found.group("name"), found.group("cursor") == "❯",
                            found.group("shown") == "●"))
    return rows[::-1]


def prompt_to_call(name: str) -> str:
    """What the lead is asked when a teammate has dropped out of the team's list.

    Claude Code takes the rows of idle teammates off the screen half a minute
    after the whole team has gone idle, and puts a row back when its teammate
    next takes a turn. A message from the lead is such a turn, and the only
    way in that Claude Code offers. The teammate is told to do nothing with
    it: the turn is all that is wanted.
    """
    return (
        f"{name} に「ユーザーがこのあと直接話しかけます。調査も返信もせず、そのまま待っていてください」"
        "とメッセージを送ってください。ほかのチームメイトには送らないでください。"
        "送ったあとは、何もせずに待ってください。"
    )


def prompt_for_team(mr: MergeRequest, threads: list[Thread]) -> str:
    """What the board sends to the session that leads a merge request's team.

    One session to a merge request and, inside it, one teammate to a thread:
    the threads are looked into side by side, each can be talked over with
    the user on its own, and the teammates can tell each other what they
    find. Asked for as an agent team by name, because a session left to
    choose would use subagents, which nobody can talk to and which report
    back only a summary. The lead is kept out of the reading so that it
    stays free to answer.

    The teammates only read: they share one checkout, and two of them
    editing it would be writing over each other. What is decided is written
    down, and one session fixes it afterwards.

    Two shapes, because the two lists are read for different reasons. On your
    own merge request an open thread is work waiting on you, so a teammate
    looks for how to answer it. On someone else's it is a review, so a
    teammate also reports what became of a point of yours.

    The same words whether the session has a team yet or not, so the board
    need not know: threads that turn up later join the team that is there.
    """
    count = len(threads)
    if mr.mine:
        ask = f"MR !{mr.iid} の未解決コメント {count} 件について、対応方針を決めるための調査を、"
    else:
        ask = (f"{mr.author} さんの MR !{mr.iid} の未解決コメント {count} 件について、"
               "返答の方針を決めるための調査を、")
    head = [
        f"{ask}エージェントチームで行ってください。",
        "サブエージェントではなく、エージェントチーム（Agent Teams）を使ってください。",
        "スレッド 1 件につきチームメイトを 1 人立て、同時に調べさせます。"
        "チームメイトの名前は、各スレッドの「担当」のとおりにしてください。",
        f"チームメイトのモデルは {TEAMMATE_MODEL} にしてください。",
        "このセッションに既にチームがあるときは、同じチームにチームメイトを足してください。",
        "このセッション（リーダー）は自分では調査せず、ユーザーの問いかけに答えられる状態を保ってください。",
    ]
    rules = [
        "各チームメイトへの指示:",
        "- 担当するのは自分のスレッド 1 件だけ。",
        "- リポジトリのファイルは編集しない。同じチェックアウトを全員が読んでいる。"
        "書いてよいのは自分の「書き込み先」だけ。",
        "- コメントとコードを読み、「書き込み先」に、要約・選択肢・推奨・"
        "ユーザーに決めてほしいことを書く。書き込み先に既にファイルがあれば、読んで続きから進める。",
    ]
    if not mr.mine:
        rules.append("- ユーザーが書き込んだスレッドでは、ユーザーの指摘に相手がどう答えたかを読み、"
                     "片付いたかどうかを判定する。")
    rules += [
        "- 他のスレッドと関連する点に気づいたら、そのスレッドのチームメイトにメッセージで知らせる。",
        "- 書き終えたらリーダーに知らせ、そのあとはユーザーからの直接の相談を待つ。",
        f"- 相談して方針が決まったら、同じファイルに「## {DECIDED_TITLE}」の見出しで決めた内容を、"
        f"「## {REPLY_TITLE}」の見出しで返信の下書きを書き足す。"
        f"「## {DECIDED_TITLE}」の見出しは、方針が決まるまで書かない。",
    ]
    if mr.mine:
        rules.append("- 修正はチームでは行わない。方針が決まったあと、MR のセッションがまとめて行う。")
    rules.append("- MR への投稿はしない。")
    how = [
        f"MR のブランチは {mr.branch} です。差分は glab mr diff {mr.iid} -R {mr.project}、",
        f"スレッドの全文は glab mr view {mr.iid} -R {mr.project} --comments で読めます。",
    ]
    quoted: list[str] = []
    for thread in threads:
        quoted += [
            "",
            named(thread),
            *[f"  > {line}" for line in thread.body.splitlines()[:12]],
            f"  担当: {teammate_name(thread)}",
            f"  書き込み先: {review_path(mr, thread)}",
        ]
    return "\n".join([*head, "", *rules, "", *how, *quoted, "", f"MR: {mr.url}"])


def prompt_to_fix(mr: MergeRequest, threads: list[Thread]) -> str:
    """What the board sends to a merge request's session once policies are decided.

    The looking-into is spread over a teammate per thread; the fixing is not.
    One session, one working tree and the threads in order, so two fixes
    never write the same file at once. The session is told to write what it
    changed back under each thread, which is what the reply will say.
    """
    return "\n".join([
        f"MR !{mr.iid} の未解決コメントのうち、対応方針が決まった {len(threads)} 件を修正してください。",
        f"スレッドごとの調査と決めた方針は、次のファイルの「## {DECIDED_TITLE}」にあります。",
        "上から順に読み、方針どおりにコードを直してください。方針に無い変更はしないでください。",
        "方針どうしが食い違うときは、直す前にこのセッションで確認してください。",
        f"直し終えたスレッドは、そのファイルの末尾に「## {FIXED_TITLE}」の見出しで、"
        "何をどう変えたかを書き足してください。",
        "MR への投稿はしないでください。",
        "",
        *[f"{named(thread)}: {review_path(mr, thread)}" for thread in threads],
        "",
        f"MR: {mr.url}",
    ])


def has_heading(review: str, title: str) -> bool:
    """Whether a thread's file carries a heading that starts with `title`.

    Any level of heading, and anything after the title: a session that writes
    `### 決定した方針（再検討）` has still decided.
    """
    for line in review.splitlines():
        line = line.strip()
        if line.startswith("#") and line.lstrip("#").strip().startswith(title):
            return True
    return False


def is_decided(review: str) -> bool:
    """Whether the session and the user have settled what to do about a thread."""
    return has_heading(review, DECIDED_TITLE)


def thread_stage(thread: Thread) -> str:
    """Where the looking-into of a thread stands: one of the `thread_*` messages.

    "" when nothing has been asked about it. Read from the thread's file,
    not from its session: herdr sees the tab a team lives in and not the
    teammates inside it, so a session that is working says only that
    somebody in the team is. A policy written down is decided; a reading
    with no decision in it is waiting on the user to come and talk it over;
    and a thread the team has been given, with nothing written yet, is still
    being looked into.
    """
    if thread.starting:
        return "starting"
    if is_decided(thread.review):
        return "decided"
    if thread.review:
        return "waiting"
    if thread.pane:
        return "working"
    return ""


STAGE_STYLES = {"starting": "dim", "working": "green", "waiting": "yellow", "decided": "cyan"}


def load_mr_sessions() -> dict[str, str]:
    """merge request key -> herdr pane_id of its throwaway session."""
    return load_map(MR_SESSIONS_PATH)


def load_thread_sessions() -> dict[str, str]:
    """thread key -> herdr pane_id of the session whose team looks into that thread."""
    return load_map(THREAD_SESSIONS_PATH)


def thread_key(mr: MergeRequest, thread: Thread) -> str:
    """The identity a thread is recorded under once a team has been given it."""
    return f"{mr.key}-{thread.id}"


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
    """One discussion, under the merge request it belongs to."""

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
        if th.resolved:
            text.append(pad(t("state_settled"), COLUMNS["state"]))
        elif not th.joined:
            # Nobody in it is waiting on you, and you are waiting on nobody.
            text.append(pad(t("state_none"), COLUMNS["state"]), style="dim")
        else:
            text.append(pad(t("state_yours") if th.waiting_on_me else t("state_theirs"),
                            COLUMNS["state"]),
                        style="yellow" if th.waiting_on_me else "cyan")
        text.append(pad(age(th.updated_at), COLUMNS["updated"]), style="dim")
        text.append(pad(th.author, 16), style="cyan" if th.mine else "yellow")
        text.append(pad(thumbs_label(th.thumbs), COLUMNS["thumbs"]), style="green")
        # Under the merge request's session column: this thread's own session.
        # A resolved one has none to show: nothing in it is waiting any more.
        stage = "" if th.resolved else thread_stage(th)
        text.append(pad(t(f"thread_{stage}") if stage else "", COLUMNS["session"]),
                    style=STAGE_STYLES.get(stage, "dim"))
        if where := th.where():
            text.append(f"{where}  ", style="dim")
        first = th.body.splitlines()[0] if th.body.splitlines() else ""
        text.append(first[:120])
        # The whole line, so the open threads above it stand out.
        return Text(text.plain, style="dim") if th.resolved else text

    def quoted(self) -> Text:
        """The comment itself, as it was written."""
        return Text(self.thread.body, style="dim")

    def reading(self) -> RenderableType:
        """What Claude wrote about this thread, or why there is nothing."""
        th = self.thread
        if th.review:
            return Markdown(th.review)
        if th.resolved:
            return Text(t("thread_resolved"), style="dim")
        if th.asked_at:
            return Text(t("review_pending", at=th.asked_at), style="green")
        return Text(t("review_absent"), style="dim")


class RowView(Line):
    """One merge request: its line, and its threads as rows under it."""

    def __init__(self, row: Row):
        super().__init__()
        self.row = row
        self.thread_views = [ThreadView(row.mr, th) for th in row.threads]

    def compose(self) -> ComposeResult:
        yield self.head
        # A merge request with no thread at all still opens, and says so: a
        # row that answers a key with an empty box looks broken.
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
        elif row.open_threads and not any(th.joined for th in row.open_threads):
            # Every thread left open is between other people.
            text.append(pad(t("state_none"), COLUMNS["state"]), style="dim")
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
        Binding("f", "fix", t("fix_decided")),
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
        # The rows a worker is busy with: a merge request's key while its
        # threads are handed over or its fixes are sent, a thread's own key
        # while that thread is on its way to the team.
        self.asking: set[str] = set()
        # One lock to a merge request, held while its review session is
        # started: see `launching`.
        self.launch_locks: dict[str, threading.Lock] = {}
        # Key prefixes of the threads the last read could not account for: a
        # project GitLab would not list, a merge request whose discussions
        # would not load. A thread missing from the board for that reason is
        # not a thread that was resolved, and `x` must not forget its team.
        # Every key starts with "", so until the first read has finished no
        # thread is known to be closed at all.
        self.unread: set[str] = {""}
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
        # A team's tab can be closed without the board being told, and a
        # thread it was looking into then has nobody on it. Slower than the
        # files: this one asks herdr.
        self.set_interval(5.0, self.poll_sessions)

    # ---- data ----

    @work(thread=True, exclusive=True, group="load")
    def load(self) -> None:
        """Read the board from GitLab, off the UI thread.

        A dozen calls and two or three seconds. The rows already on screen stay
        up and keep answering keys until the new ones are ready to replace them.
        """
        rows: list[Row] = []
        unread: set[str] = set()
        for project in self.cfg.gitlab.projects:
            try:
                mine = self.gitlab.mine(project)
                commented = self.gitlab.commented(project, {m.iid for m in mine})
            except httpx.HTTPError as e:
                self.say(t("gitlab_failed", detail=str(e)[:120]), severity="error")
                unread.add(f"{project.replace('/', '-')}-")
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
                unread.add(f"{project.replace('/', '-')}-{iid}-")
        self.rows = rows
        self.unread = unread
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
        say 未解決 and then open with nothing open in it. One call per merge request
        buys a badge that means what it shows, and the calls go out together
        so ten of them cost about what one does.
        """
        in_parallel(self.read_one_rows_threads, self.rows)

    def read_one_rows_threads(self, row: Row) -> None:
        """Settle one row's threads. Runs beside the other rows'."""
        try:
            row.threads = self.gitlab.threads(row.mr)
        except httpx.HTTPError:
            self.unread.add(f"{row.mr.key}-")
            return  # leave GitLab's own answer standing for this one
        # A merge request you commented on is settled once every thread you
        # are in is: what other people have left between them is listed, but
        # your part of the review is done. One you asked for by URL was opened
        # to see what is open on it, so there every open thread counts.
        row.mr.resolved = not any(
            thread.joined or row.opened for thread in row.open_threads
        )

    def annotate(self) -> None:
        """Fill in each row's session and whatever the session already wrote."""
        sessions = load_sessions()
        temps = load_mr_sessions()
        of_threads = load_thread_sessions()
        statuses = agent_statuses() or {}
        for row in self.rows:
            pane = temps.get(row.mr.key, "")
            row.temporary = bool(pane)
            # Only your own: the issue's session is where you do the work, and
            # a review of someone else's branch does not belong in it.
            if not pane and row.mr.mine and row.mr.issue_key:
                pane = sessions.get(row.mr.issue_key, "")
            # A recorded pane whose agent is gone is not a session any more:
            # keeping it would make `enter` send into a closed pane.
            row.pane = pane if pane in statuses else ""
            row.status = statuses.get(row.pane, "")
            for thread in row.threads:
                thread.review = read_review(row.mr, thread)
                # The same rule for a thread's own session as for the row's.
                pane = of_threads.get(thread_key(row.mr, thread), "")
                thread.pane = pane if pane in statuses else ""
                thread.status = statuses.get(thread.pane, "")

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

    def poll_sessions(self) -> None:
        """Ask herdr whether the teams of the threads on screen are still there.

        Only when there is one to ask about: a board with no thread handed
        to a team costs no call, which is every board until `enter` is pressed.
        """
        if any(thread.pane
               for view in self.query(RowView) if view.row.expanded
               for thread in view.row.threads):
            self.read_statuses()

    @work(thread=True, exclusive=True, group="statuses")
    def read_statuses(self) -> None:
        """Read the agent statuses off the UI thread: it shells out to herdr."""
        statuses = agent_statuses()
        # None is herdr failing, not every session being gone.
        if statuses is not None:
            self.call_from_thread(self.show_statuses, statuses)

    def show_statuses(self, statuses: dict[str, str]) -> None:
        """Put each thread's team session on its row, where it changed."""
        for view in self.query(RowView):
            for thread_view in view.thread_views:
                thread = thread_view.thread
                if not thread.pane:
                    continue
                # A team whose tab was closed is no team: the row falls back
                # to what the file says, and `enter` hands the thread over again.
                pane = thread.pane if thread.pane in statuses else ""
                status = statuses.get(pane, "")
                if (pane, status) != (thread.pane, thread.status):
                    thread.pane, thread.status = pane, status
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
        it twice. A refresh builds new threads, so it counts afresh. The
        resolved ones are not counted: a long review has dozens, at a request
        per comment.
        """
        todo = [t for t in row.open_threads if t.thumbs is None]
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

    def threads_of(self, row: Row) -> list[Thread] | None:
        """The merge request's threads as they are now; None when GitLab failed."""
        try:
            return self.gitlab.threads(row.mr)
        except httpx.HTTPError as e:
            self.say(t("gitlab_failed", detail=str(e)[:120]), severity="error")
            return None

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
        """Bring up the session for what the cursor is on, starting it if need be.

        From a thread's row, the teammate that has the thread. From the merge
        request's line, the merge request's own session; on one of yours,
        every open thread nobody is on yet is handed to its team as well.
        """
        line = self.current
        view = self.current_row
        if view is None:
            return
        if isinstance(line, ThreadView):
            # Starting a session takes herdr the better part of a minute, and
            # the board would answer nothing in the meantime — long enough
            # for a second enter to hand the same thread over twice. Held
            # per thread, not per merge request: the next thread's `enter`
            # is taken while this one is on its way.
            if line.thread.starting or line.key in self.asking:
                return
            self.asking.add(line.key)
            self.ask(view, line.thread)
            return
        if view.row.mr.key in self.asking:
            return
        self.asking.add(view.row.mr.key)
        self.ask(view)

    @work(thread=True)
    def ask(self, view: RowView, one: Thread | None = None) -> None:
        """Do what `enter` asked for, off the UI thread.

        Everything here talks to GitLab or herdr, and herdr waits on Claude:
        run on the UI thread it freezes the board for as long as the session
        takes to come up.
        """
        try:
            self._ask(view, one)
        finally:
            self.asking.discard(thread_key(view.row.mr, one) if one else view.row.mr.key)

    def _ask(self, view: RowView, one: Thread | None) -> None:
        row = view.row
        if one is not None:
            # A thread the team already has is one the user is going back to
            # talk over, so the key only takes them there: handing it over
            # again would start the looking-into over.
            if self.live_thread_pane(one):
                self.go_to_teammate(one.pane, one)
                self.call_from_thread(view.refresh_row)
                return
            if one.resolved:
                self.say(t("thread_resolved"))
                return
            # One thread is handed over as it is read on screen.
            self.investigate(view, [one])
            return
        # Someone else's merge request is opened to be reviewed as a whole;
        # its threads are looked into one at a time, from their own rows.
        if not row.mr.mine:
            self.go_or_start(view)
            return
        # The whole merge request is fetched again first, so a row left open
        # for an hour does not start teammates for comments since answered.
        latest = self.threads_of(row)
        if latest is None:
            return
        still_open = {thread.id for thread in latest if not thread.resolved}
        statuses = agent_statuses()
        for thread in row.open_threads:
            self.settle_thread_pane(thread, statuses)
        # Not the threads the team already has, and not the ones already
        # decided: those need the user, not another teammate.
        todo = [
            thread for thread in row.open_threads
            if thread.id in still_open and not thread.pane and not thread.starting
            and thread_key(row.mr, thread) not in self.asking
            and not is_decided(read_review(row.mr, thread))
        ]
        if not todo:
            # Nothing left to hand over, and the session is where the user
            # was heading: the talking-over happens there.
            self.go_or_start(view)
            return
        # The ones waiting on you first: when the limit cuts the list short,
        # a thread whose turn is the other side's is the one that can wait.
        todo.sort(key=lambda thread: not thread.waiting_on_me)
        room = max(0, TEAMMATES_AT_ONCE - self.threads_at_work())
        if room:
            self.investigate(view, todo[:room])
        if left := len(todo) - room:
            self.say(t("threads_over_cap", iid=row.mr.iid, left=left,
                       cap=TEAMMATES_AT_ONCE), severity="warning")

    def go_or_start(self, view: RowView) -> None:
        """Bring up the merge request's session, or start one that reads the diff.

        On your own merge request the issue's session will do when there is
        no review session: that is where its work is.
        """
        row = view.row
        sent = ""
        with self.launching(row):
            lead = self.team_pane(row)
            pane = lead
            if not pane and row.mr.mine and row.mr.issue_key:
                pane = self.issue_row(row).pane
            if pane:
                self.focus_session(pane)
                if lead:
                    # The merge request's line is the lead's: whichever
                    # teammate was looked at last, this key lands on the
                    # lead's own screen.
                    self.show_lead(lead)
                return
            try:
                sent = self.open_review_session(row, prompt_to_read(row.mr))
            except RuntimeError as e:
                self.say(str(e), severity="error")
            except subprocess.CalledProcessError as e:
                self.say(t("send_failed", detail=(e.stderr or "").strip()[:120]),
                         severity="error")
        self.call_from_thread(view.refresh_row)
        if sent:
            self.say(t("asked", iid=row.mr.iid))

    def launching(self, row: Row) -> threading.Lock:
        """What to hold while a merge request's review session may be started.

        A session takes the better part of a minute to come up, and `enter`
        on another line of the same merge request is taken meanwhile. The
        second one waits here and finds the session there, rather than
        starting a tab of its own.
        """
        return self.launch_locks.setdefault(row.mr.key, threading.Lock())

    def threads_at_work(self) -> int:
        """How many threads a teammate is looking into right now."""
        return sum(
            1 for row in self.rows for thread in row.open_threads
            if thread_stage(thread) in ("starting", "working")
        )

    def investigate(self, view: RowView, threads: list[Thread]) -> None:
        """Hand these threads to the merge request's team, a teammate to each.

        One prompt for all of them: the lead brings the teammates up side by
        side, so four threads take as long to start as one. Each thread is
        marked before the prompt has landed, so the row says it is coming
        for as long as that takes.
        """
        row = view.row
        REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
        keys = [thread_key(row.mr, thread) for thread in threads]
        for thread in threads:
            thread.starting = True
        # By key as well as on the thread: `r` rebuilds every thread, and
        # the new one would not know it is already on its way to the team.
        self.asking.update(keys)
        row.expanded = True
        self.call_from_thread(view.refresh_row)
        pane = ""
        try:
            pane = self.hand_to_team(row, prompt_for_team(row.mr, threads))
        except RuntimeError as e:
            self.say(str(e), severity="error")
        except subprocess.CalledProcessError as e:
            self.say(t("send_failed", detail=(e.stderr or "").strip()[:120]),
                     severity="error")
        finally:
            for thread in threads:
                thread.starting = False
            self.asking.difference_update(keys)
        if pane:
            update_map(THREAD_SESSIONS_PATH, dict.fromkeys(keys, pane))
            at = datetime.now(timezone.utc).astimezone().strftime("%H:%M")
            for thread in threads:
                thread.pane, thread.status, thread.asked_at = pane, "working", at
            self.say(t("threads_started", iid=row.mr.iid, count=len(threads)))
        self.call_from_thread(view.refresh_row)

    def hand_to_team(self, row: Row, prompt: str) -> str:
        """Send a prompt to the merge request's review session, starting it if need be.

        Sent whatever the session's status. herdr reports a lead as working
        for as long as any of its teammates is, so "working" does not mean
        the lead is in the middle of an answer; and what arrives while it is
        waits its turn in Claude Code rather than being lost.

        Returns the pane, or "" when the session came up but the prompt did
        not land — Claude Code's folder-trust question, which only the user
        can answer.
        """
        with self.launching(row):
            if lead := self.team_pane(row):
                # The tab first, as `deliver` does: the user watches the prompt
                # arrive instead of a board that looks like it did nothing.
                self.focus_session(lead)
                self.show_lead(lead)
                send_prompt(lead, prompt)
                return lead
            return self.open_review_session(row, prompt)

    def go_to_teammate(self, pane: str, thread: Thread) -> None:
        """Bring up the team's tab and, in it, the screen of this thread's teammate.

        herdr knows the tab and nothing inside it, so the teammate is picked
        the way a hand would pick it: the arrows walk Claude Code's own list
        to the row with its name, and enter opens it. The list is read off
        the screen rather than counted from memory, because it is not in the
        order the threads were handed over.

        A teammate is not always in the list. Past the third idle one they
        share a row, which is opened out first. And once the whole team has
        been idle for half a minute their rows are gone: then the lead is
        asked to call the teammate, and the list is watched until it is back.

        Anything unexpected — a row that never comes, a screen that will not
        read — leaves the user on the tab, which is where they would have
        been without this.
        """
        self.focus_session(pane)
        name = teammate_name(thread)

        def mine(row: TeamRow) -> bool:
            return row.name == name

        def folded(row: TeamRow) -> bool:
            return TEAM_FOLDED.match(row.name) is not None

        try:
            rows = self.team_list(pane)
            # Already on show: enter there would send whatever the user has
            # half typed to that teammate.
            if any(mine(row) and row.shown for row in rows):
                return
            if not any(mine(row) for row in rows) and any(folded(row) for row in rows):
                self.open_team_row(pane, folded)
                time.sleep(TEAM_KEY_PAUSE)
                rows = self.team_list(pane)
            if not any(mine(row) for row in rows):
                # Only a teammate that has written its reading can have gone
                # idle and dropped out. One with nothing written is at work,
                # which keeps its row, or has not been started yet: there is
                # nobody for the lead to call.
                if not thread.review or not self.call_teammate(pane, name):
                    return
            self.open_team_row(pane, mine)
        except (subprocess.CalledProcessError, OSError):
            pass  # the tab is up; picking the teammate is left to the user

    def open_team_row(self, pane: str, want) -> bool:
        """Walk the arrows to the first row `want` picks out, and press enter on it.

        False, with no enter sent, when there is no such row or the arrows
        never reach the list: enter anywhere else would answer whatever has
        the keys instead.
        """
        rows = self.team_list(pane)
        to = next((i for i, row in enumerate(rows) if want(row)), None)
        if to is None:
            return False
        if not any(row.cursor for row in rows):
            # The arrows are still in the prompt, and the first one only
            # steps into the list. Read again to see where it landed.
            herdr("agent", "send-keys", pane, "down")
            time.sleep(TEAM_KEY_PAUSE)
            rows = self.team_list(pane)
            to = next((i for i, row in enumerate(rows) if want(row)), None)
        at = next((i for i, row in enumerate(rows) if row.cursor), None)
        if at is None or to is None:
            return False
        arrows = ["down" if to > at else "up"] * abs(to - at)
        herdr("agent", "send-keys", pane, *arrows, "enter")
        return True

    def show_lead(self, pane: str) -> None:
        """Put the lead's own screen back on show, when a teammate's is.

        What is typed while a teammate's screen is open goes to that
        teammate, so a prompt meant for the lead would be read by whichever
        teammate the user looked at last. No list means no teammate is on
        show: the one being looked at keeps its row.
        """
        try:
            rows = self.team_list(pane)
            if any(row.shown and row.name != TEAM_LEAD for row in rows):
                self.open_team_row(pane, lambda row: row.name == TEAM_LEAD)
                time.sleep(TEAM_KEY_PAUSE)
        except (subprocess.CalledProcessError, OSError):
            pass  # the prompt goes to whoever is on show, as it did before

    def call_teammate(self, pane: str, name: str) -> bool:
        """Have the lead call a teammate back into the list. True once its row is there."""
        self.show_lead(pane)
        send_prompt(pane, prompt_to_call(name))
        self.say(t("teammate_called", name=name))
        for _ in range(TEAM_CALL_READS):
            time.sleep(TEAM_CALL_PAUSE)
            if any(row.name == name for row in self.team_list(pane)):
                return True
        self.say(t("teammate_not_back", name=name), severity="warning")
        return False

    def team_list(self, pane: str) -> list[TeamRow]:
        """The team's list as the pane shows it this moment."""
        return team_rows(herdr_text("pane", "read", pane, "--source", "visible"))

    def team_pane(self, row: Row) -> str:
        """The merge request's review session, or "" when it has none.

        Only the session this board started for the merge request can lead a
        team: Agent Teams is switched on by an environment variable given to
        that tab alone, and the issue's own session was started without it.
        """
        return self.live_pane(row) if row.temporary else ""

    def open_review_session(self, row: Row, prompt: str) -> str:
        """Start the merge request's review session, in a tab of its own.

        Never the issue's session, even when the branch names one: that is
        the session that edits, and a team reading in it would queue behind
        the work going on there. It opens where the issue's would, so the
        team reads the same checkout the fix will be made in.

        Returns the pane, or "" when the session came up but the prompt did
        not land.
        """
        mr = row.mr
        label = temp_label(mr)
        pane, _session, _resumed, sent = launch_agent_tab(
            label,
            self.session_dir(mr),
            prompt,
            name_base=label.replace("!", ""),
            env=TEAM_ENV,
        )
        update_map(MR_SESSIONS_PATH, {mr.key: pane})
        row.temporary = True
        row.pane = pane
        if not sent:
            self.say(t("trust_unanswered", key=f"!{mr.iid}"), severity="warning")
            return ""
        return pane

    def session_dir(self, mr: MergeRequest) -> str:
        """Where a review session opens: where its merge request's own would.

        One checkout for the whole team. The teammates only read it, so they
        can share it; a worktree each would be minutes of setup for a reader
        that changes nothing.
        """
        if mr.issue_key:
            return issue_dir(self.cfg, mr.issue_key)
        return self.temp_dir(mr)

    def settle_thread_pane(self, thread: Thread, statuses: dict[str, str] | None) -> None:
        """Bring a thread's team session up to date with what herdr says now.

        The thread carries what the last read of the board saw. `None` is
        herdr itself failing, and a recorded pane is not thrown away on that.
        """
        if statuses is None or not thread.pane:
            return
        if thread.pane in statuses:
            thread.status = statuses[thread.pane]
        else:
            thread.pane = thread.status = ""

    def live_thread_pane(self, thread: Thread) -> str:
        """The session whose team has the thread, or "" when its tab was closed."""
        self.settle_thread_pane(thread, agent_statuses())
        return thread.pane

    def deliver(self, row: Row, prompt: str) -> bool:
        """Send a prompt to the merge request's own session; False when it did not go.

        A session that is already there is sent to; one that is not is
        started with the prompt as its first message, so the two paths
        differ only in whether a tab has to be made first.
        """
        existing = bool(self.live_pane(row))
        # Sending into a session mid-answer would stack a second question on
        # the first, so nothing is sent — but the user still meant to go to
        # it, and leaving them on the board was the key doing nothing again.
        if existing and self.status_now(row) == "working":
            self.say(t("session_busy", key=row.pane), severity="warning")
            self.focus_session(row.pane)
            return False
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
                return False
        except RuntimeError as e:
            self.say(str(e), severity="error")
            return False
        except subprocess.CalledProcessError as e:
            self.say(t("send_failed", detail=(e.stderr or "").strip()[:120]),
                     severity="error")
            return False
        return True

    def action_fix(self) -> None:
        """Hand the threads whose policy is decided to the session that edits.

        The other half of `enter`: the threads are looked into side by side
        by a team, and what was decided is fixed by one session in one
        working tree.
        """
        view = self.current_row
        if view is None:
            return
        row = view.row
        # Someone else's merge request is theirs to change; what you decide
        # about a thread there ends in a reply, which is already in its file.
        if not row.mr.mine:
            self.notify(t("fix_not_yours", iid=row.mr.iid))
            return
        # Read now rather than taken from the row: the files are only polled
        # for a merge request that is open on screen.
        decided = []
        for thread in row.open_threads:
            review = read_review(row.mr, thread)
            # A thread the session has already reported on is done; sending
            # it again would have the session fix what it has fixed.
            if is_decided(review) and not has_heading(review, FIXED_TITLE):
                decided.append(thread)
        if not decided:
            self.notify(t("nothing_decided", iid=row.mr.iid))
            return
        if row.mr.key in self.asking:
            return
        self.asking.add(row.mr.key)
        self.fix(view, decided)

    @work(thread=True)
    def fix(self, view: RowView, threads: list[Thread]) -> None:
        """Send the decided threads to the merge request's session, off the UI thread."""
        try:
            self._fix(view, threads)
        finally:
            self.asking.discard(view.row.mr.key)

    def _fix(self, view: RowView, threads: list[Thread]) -> None:
        row = view.row
        target = self.issue_row(row) if row.mr.issue_key else row
        if self.deliver(target, prompt_to_fix(row.mr, threads)):
            self.call_from_thread(view.refresh_row)
            self.say(t("fix_sent", iid=row.mr.iid, count=len(threads)))

    def issue_row(self, row: Row) -> Row:
        """The merge request as its issue's session has it, to send a fix to.

        A row points at its review session once it has one, and that session
        leads a team that only reads. The fix belongs to the issue's
        session: it has the work so far, and its working tree is the one the
        branch is checked out in. A row of its own rather than a second pane
        on this one, so the send goes the way every other send does.
        """
        statuses = agent_statuses() or {}
        pane = load_sessions().get(row.mr.issue_key, "")
        pane = pane if pane in statuses else ""
        return Row(row.mr, pane=pane, status=statuses.get(pane, ""))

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

    def focus_session(self, pane: str) -> None:
        """Bring the tab holding this pane to the front."""
        try:
            info = herdr("pane", "get", pane)
            if tab_id := find_key(info, "tab_id"):
                herdr("tab", "focus", str(tab_id))
        except (subprocess.CalledProcessError, OSError) as e:
            self.say(t("focus_failed", detail=str(e)[:120]), severity="warning")

    def open_session(self, row: Row, prompt: str) -> str:
        """Start the session a fix to this merge request is sent to.

        Its own issue's session when the branch names one, so the fix lands in
        the conversation that already has the work; the merge request's review
        session otherwise.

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
            return self.open_review_session(row, prompt)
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
        """Close throwaway sessions whose merge request is settled.

        A team goes with its session: the teammates live in that one tab, so
        it stays for as long as any thread it was handed is open, however far
        the talk has got — decided is not answered. On a merge request you
        commented on that can be a thread between other people, which leaves
        the row itself settled. A session in the middle of an answer stays
        too, whatever it was started for. A thread
        that is no longer open is only forgotten, so that the same thread
        coming back is handed over afresh.
        """
        temps = load_mr_sessions()
        of_threads = load_thread_sessions()
        if not temps and not of_threads:
            self.notify(t("no_temp_sessions"))
            return
        live = {r.mr.key for r in self.rows if not r.mr.resolved}
        open_threads = {thread_key(r.mr, th) for r in self.rows for th in r.open_threads}
        statuses = agent_statuses() or {}
        in_use = {of_threads[key] for key in open_threads if key in of_threads}
        in_use |= {pane for pane, status in statuses.items() if status == "working"}
        drop = [key for key, pane in temps.items() if key not in live and pane not in in_use]
        # A thread the last read could not account for is not known to be
        # closed, and forgetting it would have `enter` hand it over twice.
        unread = tuple(self.unread)
        drop_threads = [
            key for key in of_threads
            if key not in open_threads and not key.startswith(unread)
        ]
        closed = 0
        for pane in [temps[key] for key in drop]:
            try:
                info = herdr("pane", "get", pane)
                if tab_id := find_key(info, "tab_id"):
                    herdr("tab", "close", str(tab_id))
                    closed += 1
            except (subprocess.CalledProcessError, OSError):
                pass  # already gone; dropping the record is the whole point
        if drop:
            update_map(MR_SESSIONS_PATH, drop_keys=tuple(drop))
        if drop_threads:
            update_map(THREAD_SESSIONS_PATH, drop_keys=tuple(drop_threads))
        self.annotate()
        self.populate()
        self.notify(t("temp_sessions_closed", count=closed))


def main() -> None:
    ReviewApp(Config.load()).run()


if __name__ == "__main__":
    main()
