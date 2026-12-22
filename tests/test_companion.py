import json
import subprocess

import pytest

import board


PANES = {"result": {"panes": [
    {"pane_id": "w1:p8", "tab_id": "w1:t5", "label": "Jira Board"},
    {"pane_id": "w1:pB", "tab_id": "w1:t9", "agent": "claude", "cwd": "/data/repos/x",
     "agent_session": {"value": "sess-b"}},
]}}


class FakeHerdr:
    """Record every herdr call and answer with a plausible payload."""

    def __init__(self, resume_fails=False):
        self.calls = []
        self.resume_fails = resume_fails

    def __call__(self, cmd, capture_output=True, text=True, check=True):
        args = list(cmd[1:])
        self.calls.append(args)
        if args[:2] == ["pane", "split"]:
            payload = {"result": {"pane": {"pane_id": "w1:pZ", "tab_id": "w1:t5"}}}
        elif args[:2] == ["agent", "start"]:
            if self.resume_fails and "--resume" in args:
                raise subprocess.CalledProcessError(1, cmd, output="", stderr="no such session")
            payload = {"result": {"agent": {"pane_id": "w1:pZ",
                                            "agent_session": {"value": "sess-new"}}}}
        else:
            payload = {"result": {"panes": PANES["result"]["panes"]}}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    def agent_starts(self):
        return [c for c in self.calls if c[:2] == ["agent", "start"]]


@pytest.fixture
def in_board_pane(monkeypatch, tmp_path):
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p8")
    monkeypatch.setenv("HERDR_TAB_ID", "w1:t5")
    monkeypatch.setenv("HERDR_PLUGIN_CONTEXT_JSON", json.dumps({"workspace_cwd": str(tmp_path)}))


def test_companion_state_roundtrip():
    assert board.load_companion() == ""
    board.save_companion("sess-1")
    assert board.load_companion() == "sess-1"


def test_companion_pane_found_and_gone(monkeypatch):
    monkeypatch.setattr(board.subprocess, "run", FakeHerdr())
    board.save_companion("sess-b")
    assert board.companion_pane() == {"pane_id": "w1:pB", "tab_id": "w1:t9",
                                      "session_id": "sess-b", "cwd": "/data/repos/x"}
    board.save_companion("sess-closed")
    assert board.companion_pane() is None


def test_companion_cwd_falls_back_when_the_directory_is_gone(monkeypatch, tmp_path):
    monkeypatch.setenv("HERDR_PLUGIN_CONTEXT_JSON", json.dumps({"workspace_cwd": str(tmp_path)}))
    assert board.companion_cwd() == str(tmp_path)
    monkeypatch.setenv("HERDR_PLUGIN_CONTEXT_JSON",
                       json.dumps({"workspace_cwd": str(tmp_path / "removed")}))
    assert board.companion_cwd() == str(board.Path.home())


def test_open_companion_starts_a_fresh_session(monkeypatch, in_board_pane, tmp_path):
    fake = FakeHerdr()
    monkeypatch.setattr(board.subprocess, "run", fake)
    assert board.open_companion() is False
    split = next(c for c in fake.calls if c[:2] == ["pane", "split"])
    assert split[2] == "w1:p8"
    assert "--resume" not in fake.agent_starts()[0]
    assert board.load_companion() == "sess-new"


def test_open_companion_resumes_the_recorded_session(monkeypatch, in_board_pane):
    fake = FakeHerdr()
    monkeypatch.setattr(board.subprocess, "run", fake)
    board.save_companion("sess-old")
    assert board.open_companion() is True
    start = fake.agent_starts()[0]
    assert start[start.index("--"):start.index("--append-system-prompt-file")] == [
        "--", "--resume", "sess-old"]


def test_open_companion_tells_the_session_what_it_is():
    """The companion is never sent a prompt, so its role rides the system prompt."""
    for starter in (lambda f: f.agent_starts()[0],):
        fake = FakeHerdr()
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("HERDR_PANE_ID", "w1:p8")
            mp.setattr(board.subprocess, "run", fake)
            board.open_companion()
        start = starter(fake)
        role = board.Path(start[start.index("--append-system-prompt-file") + 1]).read_text()
        assert "jira-board" in role
        assert str(board.SESSIONS_PATH) in role


def test_open_companion_passes_no_line_break_to_agent_start(monkeypatch, in_board_pane):
    """herdr agent start types its arguments into the shell and refuses line breaks.

    The role spans several lines, so it must reach Claude through a file.
    """
    fake = FakeHerdr()
    monkeypatch.setattr(board.subprocess, "run", fake)
    board.open_companion()
    start = fake.agent_starts()[0]
    assert not any("\n" in arg for arg in start)


def test_the_role_names_the_command_that_reads_a_session():
    """Naming the path alone would leave the session to guess how to read it."""
    role = board.t("companion_role", sessions_path=board.SESSIONS_PATH)
    assert "herdr agent read" in role
    assert "herdr agent list" in role


def test_open_companion_starts_fresh_when_the_resume_fails(monkeypatch, in_board_pane):
    fake = FakeHerdr(resume_fails=True)
    monkeypatch.setattr(board.subprocess, "run", fake)
    board.save_companion("sess-old")
    assert board.open_companion() is False
    starts = fake.agent_starts()
    assert "--resume" in starts[0]
    assert "--resume" not in starts[1]
    assert board.load_companion() == "sess-new"


def test_open_companion_without_pane_env(monkeypatch):
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    with pytest.raises(RuntimeError):
        board.open_companion()


# ---- a companion running in another tab is brought beside the board ----

def test_a_pane_is_brought_to_the_right_of_the_board_in_the_boards_tab(monkeypatch, in_board_pane):
    herdr = FakeHerdr()
    monkeypatch.setattr(board.subprocess, "run", herdr)

    assert board.bring_beside_board("w1:pB") is True

    assert herdr.calls == [["pane", "move", "w1:pB", "--tab", "w1:t5", "--split", "right",
                            "--target-pane", "w1:p8", "--no-focus"]]


def test_nothing_is_moved_when_the_board_cannot_say_where_it_sits(monkeypatch):
    herdr = FakeHerdr()
    monkeypatch.setattr(board.subprocess, "run", herdr)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p8")
    monkeypatch.delenv("HERDR_TAB_ID", raising=False)

    assert board.bring_beside_board("w1:pB") is False

    assert herdr.calls == []


# ---- a board opened somewhere new gathers the companion and its review board ----

class GatherHerdr:
    """herdr with the companion running in another tab, with or without a review board."""

    def __init__(self, review_with_companion=False, companion_tab="w1:t9"):
        self.calls = []
        self.panes = [
            {"pane_id": "w1:p8", "tab_id": "w1:t5", "label": "Jira Board"},
            {"pane_id": "w1:pB", "tab_id": companion_tab, "agent": "claude",
             "cwd": "/data/repos/x", "agent_session": {"value": "sess-b"}},
        ]
        if review_with_companion:
            self.panes.append({"pane_id": "w1:pR", "tab_id": companion_tab,
                               "label": "Review Board"})

    def __call__(self, cmd, capture_output=True, text=True, check=True):
        args = list(cmd[1:])
        if args[:2] != ["pane", "list"]:
            self.calls.append(args)
        if args[:2] == ["pane", "close"]:
            self.panes = [p for p in self.panes if p["pane_id"] != args[2]]
        if args[:2] == ["plugin", "pane"]:
            payload = {"result": {"plugin_pane": {"pane": {"pane_id": "w1:pN"}}}}
        else:
            payload = {"result": {"panes": self.panes}}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")


def test_a_companion_in_another_tab_is_brought_to_the_new_board(monkeypatch, in_board_pane):
    herdr = GatherHerdr()
    monkeypatch.setattr(board.subprocess, "run", herdr)
    board.save_companion("sess-b")

    assert board.gather_beside_board() is True

    assert herdr.calls == [["pane", "move", "w1:pB", "--tab", "w1:t5", "--split", "right",
                            "--target-pane", "w1:p8", "--no-focus"]]


def test_the_review_board_that_sat_with_it_is_opened_again_under_the_new_board(
        monkeypatch, in_board_pane):
    """Before the companion arrives, so that it spans the tab."""
    herdr = GatherHerdr(review_with_companion=True)
    monkeypatch.setattr(board.subprocess, "run", herdr)
    board.save_companion("sess-b")

    assert board.gather_beside_board() is True

    assert [call[:3] for call in herdr.calls] == [
        ["pane", "close", "w1:pR"], ["plugin", "pane", "open"], ["pane", "move", "w1:pB"]]


def test_a_companion_already_beside_the_board_is_left_alone(monkeypatch, in_board_pane):
    herdr = GatherHerdr(companion_tab="w1:t5")
    monkeypatch.setattr(board.subprocess, "run", herdr)
    board.save_companion("sess-b")

    assert board.gather_beside_board() is False
    assert herdr.calls == []


def test_nothing_is_gathered_when_no_companion_is_running(monkeypatch, in_board_pane):
    herdr = GatherHerdr()
    monkeypatch.setattr(board.subprocess, "run", herdr)
    board.save_companion("sess-closed")

    assert board.gather_beside_board() is False
    assert herdr.calls == []


# ---- the review board opens around the companion, which keeps running ----

def test_the_companion_is_moved_out_and_back_not_closed(monkeypatch, in_board_pane):
    """A pane moved takes its session with it; one closed has to be resumed."""
    herdr = FakeHerdr()
    monkeypatch.setattr(board.subprocess, "run", herdr)

    board.open_review_across("w1:pB")

    assert [call[:2] for call in herdr.calls] == [
        ["pane", "move"], ["plugin", "pane"], ["pane", "move"]]
    assert herdr.calls[0] == ["pane", "move", "w1:pB", "--new-tab", "--no-focus"]
    # Back beside the board, in the board's own tab.
    assert herdr.calls[2] == ["pane", "move", "w1:pB", "--tab", "w1:t5", "--split", "right",
                              "--target-pane", "w1:p8", "--no-focus"]
    assert herdr.agent_starts() == []
    assert not [call for call in herdr.calls if call[:2] == ["pane", "close"]]


def test_the_review_board_opens_alone_when_no_companion_is_beside(monkeypatch, in_board_pane):
    herdr = FakeHerdr()
    monkeypatch.setattr(board.subprocess, "run", herdr)

    board.open_review_across()

    assert [call[:2] for call in herdr.calls] == [["plugin", "pane"]]


def test_the_companion_comes_back_when_the_review_board_fails_to_open(monkeypatch, in_board_pane):
    """Never left in a tab of its own."""
    calls = []

    def run(cmd, capture_output=True, text=True, check=True):
        args = list(cmd[1:])
        calls.append(args)
        if args[:2] == ["plugin", "pane"]:
            raise subprocess.CalledProcessError(1, cmd, output="", stderr="no such entrypoint")
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr(board.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError):
        board.open_review_across("w1:pB")

    assert [call[:2] for call in calls] == [["pane", "move"], ["plugin", "pane"], ["pane", "move"]]
    assert "--tab" in calls[2]
