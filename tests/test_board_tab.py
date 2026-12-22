"""The board's own tab: one board to a workspace, first among the tabs, under its own name."""

import json
import socket
import threading

import pytest

import board


class Herdr:
    """herdr as the board sees it: the panes and tabs it lists, and what it was asked to do."""

    def __init__(self, panes=(), tab=None):
        self.panes = list(panes)
        self.tab = tab or {}
        self.calls = []
        self.api_calls = []

    def cli(self, *args):
        if args[:2] == ("pane", "list"):
            return {"result": {"panes": self.panes}}
        if args[:2] == ("tab", "get"):
            return {"result": {"tab": self.tab}}
        self.calls.append(list(args))
        return {}

    def api(self, method, params):
        self.api_calls.append((method, params))
        return {}


def fake_herdr(monkeypatch, **kwargs):
    herdr = Herdr(**kwargs)
    monkeypatch.setattr(board, "herdr", herdr.cli)
    monkeypatch.setattr(board, "herdr_api", herdr.api)
    return herdr


def board_pane(pane_id, workspace):
    return {"pane_id": pane_id, "workspace_id": workspace, "label": "Jira Board"}


# ---- the tab is named after the board and put first ----

def test_a_tab_the_board_has_to_itself_is_named_and_put_first(monkeypatch):
    monkeypatch.setenv("HERDR_TAB_ID", "w1:t5")
    herdr = fake_herdr(monkeypatch, tab={"tab_id": "w1:t5", "label": "5", "pane_count": 1})

    assert board.settle_own_tab() is True

    assert herdr.calls == [["tab", "rename", "w1:t5", "Jira Board"]]
    assert herdr.api_calls == [("tab.move", {"tab_id": "w1:t5", "insert_index": 0})]


def test_a_name_that_only_gained_a_status_icon_is_not_given_again(monkeypatch):
    monkeypatch.setenv("HERDR_TAB_ID", "w1:t5")
    herdr = fake_herdr(monkeypatch,
                       tab={"tab_id": "w1:t5", "label": "● Jira Board", "pane_count": 1})

    assert board.settle_own_tab() is True

    assert herdr.calls == []
    assert herdr.api_calls == [("tab.move", {"tab_id": "w1:t5", "insert_index": 0})]


def test_a_tab_shared_with_other_panes_keeps_its_name_and_place(monkeypatch):
    """A board split into an issue's tab must not take that tab's name away."""
    monkeypatch.setenv("HERDR_TAB_ID", "w1:t5")
    herdr = fake_herdr(monkeypatch,
                       tab={"tab_id": "w1:t5", "label": "ABC-1", "pane_count": 2})

    assert board.settle_own_tab() is False

    assert herdr.calls == []
    assert herdr.api_calls == []


def test_nothing_is_settled_outside_herdr(monkeypatch):
    herdr = fake_herdr(monkeypatch, tab={"tab_id": "w1:t5", "label": "5", "pane_count": 1})

    assert board.settle_own_tab() is False
    assert herdr.calls == []


# ---- the key goes to the board that is already up ----

def context(monkeypatch, **values):
    monkeypatch.setenv("HERDR_PLUGIN_CONTEXT_JSON", json.dumps(values))


def test_the_key_goes_to_the_board_already_running(monkeypatch):
    context(monkeypatch, workspace_id="w1")
    herdr = fake_herdr(monkeypatch, panes=[board_pane("w1:p8", "w1")])

    assert board.open_board() == 0

    assert herdr.calls == [["plugin", "pane", "focus", "w1:p8"]]


def test_the_key_opens_a_board_when_none_is_running(monkeypatch):
    context(monkeypatch, workspace_id="w1")
    herdr = fake_herdr(monkeypatch, panes=[{"pane_id": "w1:p2", "workspace_id": "w1"}])

    assert board.open_board() == 0

    assert herdr.calls == [["plugin", "pane", "open", "--plugin", "jira-board",
                            "--entrypoint", "board", "--workspace", "w1"]]


def test_a_board_in_another_workspace_is_not_the_one_to_go_to(monkeypatch):
    context(monkeypatch, workspace_id="w2")
    herdr = fake_herdr(monkeypatch, panes=[board_pane("w1:p8", "w1")])

    board.open_board()

    assert herdr.calls == [["plugin", "pane", "open", "--plugin", "jira-board",
                            "--entrypoint", "board", "--workspace", "w2"]]


def test_the_workspace_is_read_off_the_tab_when_only_a_tab_is_given(monkeypatch):
    context(monkeypatch, tab_id="w1:t3")
    herdr = fake_herdr(monkeypatch, panes=[board_pane("w2:p1", "w2"), board_pane("w1:p8", "w1")])

    board.open_board()

    assert herdr.calls == [["plugin", "pane", "focus", "w1:p8"]]


# ---- requests the CLI has no command for go over the socket ----

@pytest.fixture
def herdr_socket(tmp_path, monkeypatch):
    """A socket that answers one request with `reply` and records what it was sent."""
    path = tmp_path / "herdr.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    seen = {"reply": {"id": "jira-board", "result": {"type": "ok"}}}

    def serve():
        conn, _ = server.accept()
        with conn:
            seen["request"] = json.loads(conn.makefile().readline())
            conn.sendall((json.dumps(seen["reply"]) + "\n").encode())

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(path))
    yield seen
    thread.join(timeout=2)
    server.close()


def test_a_request_is_sent_as_one_line_and_its_answer_returned(herdr_socket):
    answer = board.herdr_api("tab.move", {"tab_id": "w1:t5", "insert_index": 0})

    assert herdr_socket["request"] == {"id": "jira-board", "method": "tab.move",
                                       "params": {"tab_id": "w1:t5", "insert_index": 0}}
    assert answer == {"id": "jira-board", "result": {"type": "ok"}}


def test_an_error_from_herdr_is_raised(herdr_socket):
    herdr_socket["reply"] = {"id": "jira-board",
                             "error": {"code": "tab_not_found", "message": "no such tab"}}

    with pytest.raises(RuntimeError, match="no such tab"):
        board.herdr_api("tab.move", {"tab_id": "w1:t9", "insert_index": 0})


def test_without_a_socket_the_request_is_refused():
    with pytest.raises(RuntimeError):
        board.herdr_api("tab.move", {"tab_id": "w1:t5", "insert_index": 0})
