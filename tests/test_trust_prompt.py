"""Claude Code's folder-trust question must not cost the board a session.

herdr reports the agent as idle while the question is up, so a prompt sent
there types into the question and its submitting Enter picks the default,
"No, exit". The board used to do exactly that, then close the tab as empty.
"""

import json
import subprocess

import board


ISSUE = board.Issue(key="KAN-3", summary="third", status="To Do",
                    category="new", issuetype="Task")
CFG = board.Config(site="https://example.atlassian.net", email="you@example.com",
                   api_token="t", jql="jql")

TRUST_SCREEN = (
    " Quick safety check: Is this a project you created or one you trust?\n"
    "\n"
    " ❯ No, exit\n"
    "   Yes, I trust this folder\n"
)
# A pane with no question up: Claude's empty prompt over a plain shell line.
READY_SCREEN = " ❯ \n  user@example:~$\n"


class FakeHerdr:
    """Answer herdr calls, showing the trust question for the first N reads."""

    def __init__(self, trust_reads=0):
        self.calls = []
        self.trust_reads = trust_reads
        self.reads = 0

    def __call__(self, cmd, capture_output=True, text=True, check=True):
        args = list(cmd[1:])
        self.calls.append(args)
        if args[:2] == ["pane", "read"]:
            self.reads += 1
            screen = TRUST_SCREEN if self.reads <= self.trust_reads else READY_SCREEN
            return subprocess.CompletedProcess(cmd, 0, stdout=screen, stderr="")
        if args[:2] == ["tab", "create"]:
            payload = {"result": {"tab": {"tab_id": "w1:t7", "active_pane_id": "w1:p7"}}}
        elif args[:2] == ["agent", "start"]:
            payload = {"result": {"agent": {"pane_id": "w1:p7",
                                            "agent_session": {"value": "sess-new"}}}}
        else:
            payload = {"result": {}}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    def commands(self):
        return [c[:2] for c in self.calls]

    def prompts(self):
        return [c[3] for c in self.calls if c[:2] == ["agent", "prompt"]]


def test_awaiting_trust_reads_the_visible_screen(monkeypatch):
    fake = FakeHerdr(trust_reads=1)
    monkeypatch.setattr(board.subprocess, "run", fake)
    assert board.awaiting_trust("w1:p7") is True
    assert fake.calls[0] == ["pane", "read", "w1:p7", "--source", "visible"]
    # The question is gone on the next read.
    assert board.awaiting_trust("w1:p7") is False


def test_awaiting_trust_is_false_when_the_read_fails(monkeypatch):
    def boom(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, output="", stderr="nope")

    monkeypatch.setattr(board.subprocess, "run", boom)
    assert board.awaiting_trust("w1:p7") is False


def test_launch_sends_the_prompt_once_the_question_is_answered(monkeypatch):
    fake = FakeHerdr(trust_reads=2)
    monkeypatch.setattr(board.subprocess, "run", fake)
    monkeypatch.setattr(board.time, "sleep", lambda _s: None)
    pane, session, resumed, sent = board.launch_claude(ISSUE, CFG, "desc")
    assert (pane, session, resumed, sent) == ("w1:p7", "sess-new", False, True)
    # The user has to answer in the tab, and the tab took focus as it was made.
    created = next(c for c in fake.calls if c[:2] == ["tab", "create"])
    assert "--no-focus" not in created
    assert fake.prompts() == [board.initial_prompt(ISSUE, CFG, "desc")]
    assert ["tab", "close"] not in fake.commands()


def test_launch_keeps_the_session_when_the_question_is_unanswered(monkeypatch):
    fake = FakeHerdr(trust_reads=10_000)
    monkeypatch.setattr(board.subprocess, "run", fake)
    monkeypatch.setattr(board.time, "sleep", lambda _s: None)
    monkeypatch.setattr(board, "TRUST_WAIT_SECONDS", 0.0)
    pane, session, resumed, sent = board.launch_claude(ISSUE, CFG, "desc")
    assert (pane, session, resumed, sent) == ("w1:p7", "sess-new", False, False)
    # Nothing is typed into the question, and the tab stays for the user.
    assert fake.prompts() == []
    assert ["agent", "send-keys"] not in fake.commands()
    assert ["tab", "close"] not in fake.commands()


def test_launch_does_not_wait_when_the_folder_is_already_trusted(monkeypatch):
    fake = FakeHerdr(trust_reads=0)
    monkeypatch.setattr(board.subprocess, "run", fake)
    pane, session, resumed, sent = board.launch_claude(ISSUE, CFG, "desc")
    assert (pane, session, resumed, sent) == ("w1:p7", "sess-new", False, True)
    # The tab is raised as it is made, so the user watches Claude start.
    assert ["tab", "focus"] in fake.commands()
    assert fake.prompts() == [board.initial_prompt(ISSUE, CFG, "desc")]
