# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=0.80", "httpx>=0.27"]
# ///
"""herdr-jira-board: Jira kanban board TUI.

- Three status-category columns (To Do / In Progress / Done); inside a group,
  cards rank by the config's priority ladder (`board_priority`: parent epic ×
  Jira priority, first matching rule wins) and wear a P1/P2/… marker
- Cards carrying an `exclude_labels` label stay off the board, but not out of
  sight: the column title counts them and `h` reveals them dimmed, in place
- Move cards between columns via drag & drop or arrow keys (runs Jira transitions);
  config-declared label changes (`status_labels`) apply when a transition lands
- A click on a column's title opens a menu that folds it down to a strip (its
  title and card count); a click on the strip opens it out again, and the fold
  is remembered
- Enter launches a Claude session for the focused card in a new herdr tab
- Polls `herdr agent list` to show session status badges on cards, and
  mirrors agent statuses onto the tab labels of the board's workspace
  (like the sidebar spaces)
- Previews the focused card's session — its last Claude reply, read straight
  from the transcript, so looking never costs the session a turn (`p` turns
  the preview off when the board should stay compact)
- The `open-issue` tab action (--open-tab-issue) opens the issue behind any
  session tab in the browser, even after its card left the board
- An issue that left the board while its session tab lives on comes back as a
  dimmed ghost card, so Enter (go to the tab) and `o` keep working; the ghost
  goes when the tab does
- `x` closes the tabs whose issue is done, after naming them: the sessions in
  them end with the tab, so the list goes up before anything closes
- Cards wear the issue's own Jira labels (`MINT_Ph2`, …) as chips, each in its
  own colour from Jira's lozenge palette; `L` takes the lot off and puts them
  back
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import webbrowser
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import httpx
from rich.cells import cell_len
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult, RenderResult
from textual.binding import Binding
from textual.keys import _character_to_key
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Footer, Header, HelpPanel, OptionList, Static
from textual.widgets.option_list import Option

def resolve_config_path() -> Path:
    """Prefer herdr's per-plugin config dir, fall back to the legacy location."""
    plugin_dir = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    if plugin_dir and (p := Path(plugin_dir) / "config.toml").exists():
        return p
    # HERDR_PLUGIN_CONFIG_DIR is only set for commands herdr itself starts, so
    # `--check` / `--dump` from a plain shell need herdr's default path too.
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if (p := xdg / "herdr/plugins/config/jira-board/config.toml").exists():
        return p
    return Path.home() / ".config/herdr-jira-board/config.toml"


CONFIG_PATH = resolve_config_path()
STATE_DIR = Path(os.environ.get("HERDR_PLUGIN_STATE_DIR") or Path.home() / ".local/share/herdr-jira-board")
SESSIONS_PATH = STATE_DIR / "sessions.json"
CLAUDE_SESSIONS_PATH = STATE_DIR / "claude_sessions.json"
COMPANION_PATH = STATE_DIR / "companion.json"
COMPANION_ROLE_PATH = STATE_DIR / "companion_role.md"
COLLAPSED_PATH = STATE_DIR / "collapsed_columns.json"


# ---------------------------------------------------------------- i18n

def detect_language() -> str:
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(var)
        if value:
            return "ja" if value.lower().startswith("ja") else "en"
    return "en"


LANG = detect_language()

MESSAGES: dict[str, dict[str, str]] = {
    "config_missing": {
        "en": ("Config file not found: {path}\n"
               "Copy config.toml.example from the plugin repository to that path\n"
               "and fill in site / email / api_token (see README.md)."),
        "ja": ("設定ファイルがありません: {path}\n"
               "リポジトリの config.toml.example をこのパスにコピーし、\n"
               "site / email / api_token を設定してください (README.md 参照)。"),
    },
    "move_right": {"en": "Move right", "ja": "右の列へ"},
    "move_left": {"en": "Move left", "ja": "左の列へ"},
    "cancel_or_unfocus": {"en": "Cancel move / unfocus", "ja": "移動取消 / 選択解除"},
    "cancel": {"en": "Cancel", "ja": "キャンセル"},
    "refresh": {"en": "Refresh", "ja": "更新"},
    "updating": {"en": "Updating…", "ja": "更新中"},
    "confirm_or_launch": {"en": "Confirm / launch Claude", "ja": "確定 / Claude起動"},
    "open_browser": {"en": "Open in browser", "ja": "ブラウザで開く"},
    "next_card": {"en": "Next card", "ja": "次のカード"},
    "prev_card": {"en": "Previous card", "ja": "前のカード"},
    "quit": {"en": "Quit", "ja": "終了"},
    "pending_hint": {"en": "⏎ confirm / Esc cancel", "ja": "⏎確定 / Esc取消"},
    "close_done_tabs": {"en": "Close done issues' tabs", "ja": "完了した課題のタブを閉じる"},
    "no_done_tabs": {"en": "No tab belongs to a done issue",
                     "ja": "完了した課題のタブはありません"},
    "confirm_close_tabs": {
        "en": "Close these tabs? The sessions running in them end with the tab.",
        "ja": "これらのタブを閉じますか。タブの中で動いているセッションも終わります。"},
    "closed_tabs": {"en": "Closed {ok}/{total} tabs", "ja": "{total} 個中 {ok} 個のタブを閉じました"},
    "created_label": {"en": "created", "ja": "作成"},
    "start_label": {"en": "start", "ja": "開始"},
    "due_label": {"en": "due", "ja": "期限"},
    "pick_transition": {"en": "Select a transition for [b]{key}[/b]:",
                        "ja": "[b]{key}[/b] のトランジションを選択:"},
    "fetch_failed": {"en": "Failed to fetch from Jira: {error}", "ja": "Jira 取得失敗: {error}"},
    "config_reload_failed": {
        "en": "config.toml could not be read, keeping the previous settings: {error}",
        "ja": "config.toml を読めませんでした。前の設定を使い続けます: {error}",
    },
    "language_needs_restart": {
        "en": "`language` changed; restart the board to relabel the key bindings.",
        "ja": "`language` が変更されました。キー表示を切り替えるにはボードを再起動してください。",
    },
    "transitions_failed": {"en": "Failed to fetch transitions: {error}",
                           "ja": "トランジション取得失敗: {error}"},
    "no_transition": {"en": "{key}: no transition leads to this column",
                      "ja": "{key}: この列へ移動できるトランジションがありません"},
    "transition_failed": {
        "en": "{key}: transition failed (if it requires fields, use the browser): {error}",
        "ja": "{key}: トランジション失敗 (必須フィールドがある場合はブラウザで操作してください): {error}",
    },
    "moved": {"en": "Moved {key}", "ja": "{key} を移動しました"},
    "status_labels_applied": {"en": "{key}: labels updated ({changes})",
                              "ja": "{key}: ラベルを更新しました（{changes}）"},
    "status_labels_failed": {"en": "{key}: could not update the labels: {error}",
                             "ja": "{key}: ラベルを更新できません: {error}"},
    "transition_status": {"en": "Change status", "ja": "ステータス変更"},
    "no_transitions": {"en": "{key}: no transitions available",
                       "ja": "{key}: 実行できるトランジションがありません"},
    "transitioned": {"en": "Updated the status of {key}",
                     "ja": "{key} のステータスを更新しました"},
    "phase_label": {"en": "Phase label", "ja": "フェーズラベル"},
    "pick_phase_label": {
        "en": "Phase labels for [b]{key}[/b] — space to tick, enter to apply:",
        "ja": "[b]{key}[/b] のフェーズラベル — Space で選び、Enter で反映:",
    },
    "toggle_phase_label": {"en": "Tick / untick", "ja": "選択の切り替え"},
    "apply_phase_labels": {"en": "Apply", "ja": "反映"},
    "no_phase_labels": {
        "en": "No phase labels configured; add `phase_labels` to config.toml.",
        "ja": "フェーズラベルが未設定です。config.toml に `phase_labels` を追加してください。",
    },
    "phase_label_failed": {"en": "{key}: could not update the labels: {error}",
                           "ja": "{key}: ラベルを更新できませんでした: {error}"},
    "phase_labels_applied": {"en": "{key}: {changes}",
                             "ja": "{key}: {changes}"},
    "phase_labels_unchanged": {"en": "{key}: the labels are unchanged",
                               "ja": "{key}: ラベルは変わっていません"},
    "confirming": {"en": "Confirming the staged moves…", "ja": "仮移動を確定中です…"},
    "launching_already": {"en": "A session for {key} is already starting…",
                          "ja": "{key} のセッションを起動中です…"},
    "launching": {"en": "Starting a session for {key}…", "ja": "{key} のセッションを起動しています…"},
    "review_settled": {"en": "No open comments.",
                       "ja": "未解決のコメントはありません。"},
    "focus_failed": {"en": "{key}: cannot focus the session: {error}",
                     "ja": "{key}: セッションへ移動できません: {error}"},
    "preview_title": {"en": "{key} — last reply", "ja": "{key} の最後の返答"},
    "toggle_preview": {"en": "Preview on / off", "ja": "返答プレビュー 表示/非表示"},
    "toggle_hidden": {"en": "Hidden cards on / off", "ja": "非表示カードの表示/非表示"},
    "toggle_labels": {"en": "Issue labels on / off", "ja": "課題ラベルの表示/非表示"},
    "show_keys": {"en": "All keys", "ja": "キー一覧"},
    "footer_right": {"en": "Footer right", "ja": "フッターを右へ"},
    "footer_left": {"en": "Footer left", "ja": "フッターを左へ"},
    "labels_shown": {"en": "Showing the issue labels", "ja": "課題ラベルを表示します"},
    "labels_hidden": {"en": "Issue labels hidden", "ja": "課題ラベルを隠しました"},
    "hidden_count": {"en": "({n} hidden)", "ja": "(非表示 {n})"},
    "hidden_shown": {"en": "Showing the hidden cards", "ja": "非表示カードを表示します"},
    "hidden_hidden": {"en": "Hidden cards tucked away again", "ja": "非表示カードを隠しました"},
    "hide_column": {"en": "Hide this column", "ja": "この列を非表示"},
    "no_exclude_labels": {
        "en": "No labels are hidden; add `exclude_labels` to config.toml.",
        "ja": "非表示ラベルが未設定です。config.toml に `exclude_labels` を追加してください。",
    },
    "no_issue_for_tab": {
        "en": "No Jira issue found for this tab ({label}).",
        "ja": "このタブに対応する Jira 課題が見つかりません（{label}）。",
    },
    "preview_enabled": {"en": "Session preview on", "ja": "返答プレビューを表示します"},
    "preview_disabled": {"en": "Session preview off", "ja": "返答プレビューを隠しました"},
    "launch_failed": {"en": "Failed to launch session: {error}", "ja": "セッション起動失敗: {error}"},
    "launched": {"en": "Launched a Claude session for {key}",
                 "ja": "{key} の Claude セッションを起動しました"},
    "resumed": {"en": "Resumed the Claude session for {key}",
                "ja": "{key} の Claude セッションを再開しました"},
    "trust_unanswered": {
        "en": ("{key}: Claude Code is still asking whether to trust its folder, so "
               "the prompt was not sent. Answer in the session's tab."),
        "ja": ("{key}: Claude Code がフォルダを信頼してよいか尋ねたままなので、"
               "プロンプトを送っていません。セッションのタブで答えてください。"),
    },
    "no_pane_id": {"en": "Cannot find a pane id in the tab create response: {data}",
                   "ja": "tab create の応答から pane id を特定できません: {data}"},
    "no_tab_id": {"en": "Cannot find tab_id for pane {pane}",
                  "ja": "pane {pane} の tab_id を特定できません"},
    "herdr_failed": {"en": "{command} failed: {detail}", "ja": "{command} が失敗: {detail}"},
    "handoff": {
        "en": ("Claude Code sessions linked to the board; their transcripts are:\n"
               "{transcripts}\n"
               "They may already hold work on this issue. Don't read them whole — grep them "
               "for {key} first and read only what matches, then carry that over."),
        "ja": ("ボードに紐づいている Claude Code セッションの記録があります:\n"
               "{transcripts}\n"
               "この課題に関するやり取りが含まれている可能性があります。全部は読まず、"
               "まず {key} で grep して、該当する部分だけ読んで引き継いでください。"),
    },
    "companion_role": {
        "en": ("You are the companion session of the herdr jira-board.\n\n"
               "The sessions the board launched from its cards are your first source on "
               "what is happening with an issue. Asked how an issue stands, read those "
               "sessions before reading Jira — Jira holds the result, they hold the "
               "reasoning, and what is missing from a Jira description is usually in them.\n\n"
               "- which issue has a session: {sessions_path} (issue key -> pane id)\n"
               "- read one: herdr agent read <pane id> --lines 150\n"
               "- which are still running: herdr agent list\n\n"
               "Before answering that you cannot tell, or that there is not enough to go "
               "on, check whether you read them.\n\n"
               "Having looked something up, end the turn by saying in text whether it has "
               "changed from what you last concluded. Fetching the value is not the end of "
               "the work. If it has changed, carry it through to updating the state there "
               "and then."),
        "ja": ("あなたは herdr jira-board の相棒セッションです。\n\n"
               "ボードがカードから起動した各セッションが、課題の状況についての一次情報です。"
               "課題の状況を問われたら、Jira より先にそれらのセッションを読んでください。"
               "Jira にあるのは結果で、経緯はセッション側にあります。"
               "Jira の説明に書かれていないことは、たいていセッションに残っています。\n\n"
               "- どの課題にセッションがあるか: {sessions_path}（課題キー -> ペインID）\n"
               "- 読む: herdr agent read <ペインID> --lines 150\n"
               "- 動いているもの: herdr agent list\n\n"
               "「判断できない」「材料が足りない」と答える前に、それらを読んだか確認してください。\n\n"
               "状況を調べたら、取得した値を前回の結論と突き合わせ、変わったかどうかを"
               "必ずテキストで述べてからターンを終えてください。値を取得しただけで"
               "終えないでください。変化があれば、その場で状態の更新まで行ってください。"),
    },
    "companion": {"en": "Companion session", "ja": "相棒セッション"},
    "review_board": {"en": "Review board / companion",
                     "ja": "レビューボード / 相棒"},
    "review_swapping": {"en": "Swapping the pane…", "ja": "ペインを入れ替え中…"},
    "review_opened": {"en": "The review board took the companion's place",
                      "ja": "相棒の位置をレビューボードに入れ替えました"},
    "review_closed": {"en": "The companion is back", "ja": "相棒セッションに戻しました"},
    "review_failed": {"en": "Could not swap the pane: {error}",
                      "ja": "ペインを入れ替えられませんでした: {error}"},
    "companion_opening": {"en": "Opening the companion session…",
                          "ja": "相棒セッションを開いています…"},
    "companion_opened": {"en": "The companion session is ready",
                         "ja": "相棒セッションを開きました"},
    "companion_resumed": {"en": "Resumed the companion session",
                          "ja": "相棒セッションを再開しました"},
    "companion_moved": {"en": "Brought the companion session beside the board",
                        "ja": "相棒セッションをボードの隣へ移しました"},
    "gather_failed": {"en": "Could not bring the companion session beside the board: {error}",
                      "ja": "相棒セッションをボードの隣へ移せませんでした: {error}"},
    "companion_failed": {"en": "Failed to open the companion session: {error}",
                         "ja": "相棒セッションを開けません: {error}"},
    "companion_focus_failed": {"en": "Cannot focus the companion session: {error}",
                               "ja": "相棒セッションへ移動できません: {error}"},
    "no_socket_env": {
        "en": "HERDR_SOCKET_PATH is unset; the board has to run as a herdr plugin pane for this.",
        "ja": "HERDR_SOCKET_PATH がありません（この機能は herdr のプラグインペインとしての起動が必要です）。",
    },
    "settle_failed": {"en": "Could not put the board's tab first: {error}",
                      "ja": "ボードのタブを先頭へ移せませんでした: {error}"},
    "no_pane_env": {
        "en": "HERDR_PANE_ID is unset; the board has to run as a herdr plugin pane for this.",
        "ja": "HERDR_PANE_ID がありません（この機能は herdr のプラグインペインとしての起動が必要です）。",
    },
    "initial_prompt": {
        "en": ("Let's work on Jira issue {key}.\n"
               "Summary: {summary}\n"
               "Status: {status} ({issuetype})  Due: {due}\n"
               "URL: {url}"),
        "ja": ("Jira 課題 {key} の作業をします。\n"
               "サマリ: {summary}\n"
               "ステータス: {status}（{issuetype}）  期限: {due}\n"
               "URL: {url}"),
    },
    "prompt_description": {
        "en": "Description:\n{description}",
        "ja": "説明:\n{description}",
    },
    "description_truncated": {"en": "… (truncated)", "ja": "…（以下省略）"},
    # ---- review board ----
    "gitlab_missing": {
        "en": ("No [gitlab] section in the config file.\n"
               "Add host, projects and author_id to open the review board\n"
               "(see config.toml.example)."),
        "ja": ("設定ファイルに [gitlab] がありません。\n"
               "host・projects・author_id を書くとレビューボードが開きます\n"
               "(config.toml.example 参照)。"),
    },
    "gitlab_token_missing": {
        "en": "GITLAB_TOKEN is not set. The review board reads it from the environment.",
        "ja": "GITLAB_TOKEN が設定されていません。レビューボードは環境変数から読みます。",
    },
    "gitlab_failed": {
        "en": "GitLab request failed: {detail}",
        "ja": "GitLab の取得に失敗しました: {detail}",
    },
    "section_mine": {"en": "Your merge requests", "ja": "自分の MR"},
    "section_opened": {"en": "Merge requests you opened", "ja": "開いた MR"},
    "open_mr": {"en": "Open a merge request", "ja": "MR を開く"},
    "open_mr_prompt": {
        "en": "Merge request URL, or its number",
        "ja": "MR の URL か番号",
    },
    "open_mr_unreadable": {
        "en": "Not a merge request URL or number: {text}",
        "ja": "MR の URL か番号として読めません: {text}",
    },
    "section_commented": {"en": "Merge requests you commented on", "ja": "コメントした MR"},
    # Column headings. Each must fit the width its column is padded to
    # (COLUMNS in review.py), or the heading pushes the rest out of line.
    "focus_failed": {"en": "Could not open the session tab: {detail}",
                     "ja": "セッションのタブを開けませんでした: {detail}"},
    # Row states. Each must fit COLUMNS["state"] less the space `pad` keeps.
    "state_settled": {"en": "○ settled", "ja": "○ 解決済"},
    "state_yours": {"en": "● yours", "ja": "● 自分待ち"},
    "state_theirs": {"en": "◐ theirs", "ja": "◐ 相手待ち"},
    "state_none": {"en": "-", "ja": "-"},
    "col_mr": {"en": "MR", "ja": "MR"},
    "col_issue": {"en": "Issue", "ja": "課題"},
    "col_state": {"en": "State", "ja": "状態"},
    "col_notes": {"en": "Note", "ja": "件数"},
    "col_updated": {"en": "Updated", "ja": "更新"},
    "age_minutes": {"en": "{n}m ago", "ja": "{n}分前"},
    "age_hours": {"en": "{n}h ago", "ja": "{n}時間前"},
    "age_days": {"en": "{n}d ago", "ja": "{n}日前"},
    # The column needs no heading: the mark in the cells says what it is.
    "col_thumbs": {"en": "", "ja": ""},
    "col_session": {"en": "Session", "ja": "セッション"},
    "col_title": {"en": "Title", "ja": "タイトル"},
    "expand_collapse": {"en": "Expand / collapse", "ja": "開く / 閉じる"},
    "ask_claude": {"en": "Ask Claude", "ja": "Claude に作らせる"},
    "close_temp_sessions": {"en": "Close finished temp sessions", "ja": "終わった一時セッションを閉じる"},
    "scroll_body": {"en": "Scroll the board", "ja": "盤面をスクロール"},
    "review_absent": {
        "en": "Nothing written yet. Press enter to ask Claude.",
        "ja": "まだ作られていません。enter で Claude に作らせます。",
    },
    "review_pending": {
        "en": "The session is writing it… (asked at {at})",
        "ja": "セッションが作成しています…（{at} に依頼）",
    },
    "no_open_threads": {
        "en": "!{iid} has no unresolved comments.",
        "ja": "!{iid} に未解決のコメントはありません。",
    },
    "session_busy": {
        "en": "That session is working ({key}); nothing was sent.",
        "ja": "セッションが作業中のため送りませんでした（{key}）。",
    },
    "no_session": {
        "en": "!{iid} has no session to go to.",
        "ja": "!{iid} には行き先のセッションがありません。",
    },
    "asked": {"en": "Sent !{iid} to its session.", "ja": "!{iid} をセッションに送りました。"},
    "send_failed": {"en": "Could not send: {detail}", "ja": "送信できませんでした: {detail}"},
    "no_temp_sessions": {
        "en": "No temporary sessions are open.",
        "ja": "一時セッションはありません。",
    },
    "temp_sessions_closed": {
        "en": "Closed {count} temporary session(s).",
        "ja": "一時セッションを {count} 件閉じました。",
    },
    # Where the looking-into of a thread stands. Each must fit
    # COLUMNS["session"] less the space `pad` keeps.
    "thread_starting": {"en": "◇ starting", "ja": "◇ 起動中"},
    "thread_working": {"en": "◆ working", "ja": "◆ 調査中"},
    "thread_waiting": {"en": "● discuss", "ja": "● 相談待ち"},
    "thread_decided": {"en": "✔ decided", "ja": "✔ 方針決定"},
    "fix_decided": {"en": "Fix what was decided", "ja": "決めた方針で修正させる"},
    "threads_started": {
        "en": "Handed {count} thread(s) of !{iid} to its team.",
        "ja": "!{iid} のスレッド {count} 件の調査を、チームに渡しました。",
    },
    "threads_over_cap": {
        "en": ("{left} thread(s) of !{iid} were not handed over: {cap} teammates "
               "work at once. Press enter again when some have finished."),
        "ja": ("!{iid} のスレッド {left} 件は渡していません。同時に調査するのは "
               "{cap} 件までです。調査が終わってから、もう一度 enter を押してください。"),
    },
    "threads_all_covered": {
        "en": "Every open thread of !{iid} already has a reading or a decided policy.",
        "ja": "!{iid} の未解決スレッドは、すべて調査済みか方針が決まっています。",
    },
    "teammate_called": {
        "en": "{name} is out of the team's list, so the lead was asked to call it. "
              "Type nothing until its screen opens.",
        "ja": "{name} は一覧から隠れているので、リーダーに呼び出しを頼みました。"
              "画面が開くまで、入力せずにお待ちください。",
    },
    "teammate_not_back": {
        "en": "{name} did not come back to the team's list. Ask the lead for it by name.",
        "ja": "{name} が一覧に戻りませんでした。リーダーに名前を伝えて呼び出してください。",
    },
    "nothing_decided": {
        "en": "!{iid} has no thread with a decided policy left to fix.",
        "ja": "!{iid} には、方針が決まっていて未対応のスレッドがありません。",
    },
    "fix_not_yours": {
        "en": "!{iid} is not your merge request, so there is nothing to fix.",
        "ja": "!{iid} は自分の MR ではないため、修正は送りません。",
    },
    "fix_sent": {
        "en": "Sent {count} decided thread(s) of !{iid} to its session to fix.",
        "ja": "!{iid} の方針が決まったスレッド {count} 件の修正を、MR のセッションに送りました。",
    },
}


def t(msg_id: str, **kwargs: object) -> str:
    text = MESSAGES[msg_id].get(LANG) or MESSAGES[msg_id]["en"]
    return text.format(**kwargs) if kwargs else text


def set_language(lang: str | None) -> None:
    """Apply the config override ("en" / "ja"); None keeps auto-detection."""
    global LANG
    if lang in ("en", "ja"):
        LANG = lang


# Which dates a card shows, and in what order. A card is read at a glance, so
# the dates are what the user chose to keep, not everything Jira holds.
CARD_DATES: list[str] = ["created", "due"]
DATE_NAMES = ("created", "start", "due")


def set_card_dates(names: object) -> None:
    """Apply the config override; anything but a list of known names is ignored."""
    global CARD_DATES
    if isinstance(names, list):
        CARD_DATES = [n for n in names if n in DATE_NAMES]


# Key-binding descriptions are fixed at class-definition time, so apply the
# config override before the widget classes below are defined.
try:
    set_language(tomllib.loads(CONFIG_PATH.read_text()).get("language"))
except (OSError, ValueError):
    pass

CATEGORY_COLUMNS = [("new", "To Do"), ("indeterminate", "In Progress"), ("done", "Done")]

STATUS_ICONS = {
    "working": "[yellow]● working[/]",
    "blocked": "[red]■ blocked[/]",
    "waiting": "[red]■ waiting[/]",
    "done": "[green]✔ done[/]",
    "idle": "[dim]○ idle[/]",
}

# Plain-text icons for tab labels. herdr's tab bar shows no agent status of its
# own (the sidebar spaces do), so the board carries the status in the label of
# the tabs it launched. Labels are plain text — an icon, but no color.
TAB_STATUS_ICONS = {
    "working": "●",
    "blocked": "■",
    "waiting": "■",
    "done": "✔",
    "idle": "○",
}

# ---------------------------------------------------------------- config / state

@dataclass(frozen=True)
class PhaseLabel:
    """A Jira label the board can toggle, and the short name shown on cards.

    The Jira label is namespaced (`jb_…`) because labels are shared across every
    project on the site; the card only shows `display` so the namespace does not
    eat the card's width.
    """

    label: str
    display: str

    @classmethod
    def parse(cls, raw: object) -> "PhaseLabel | None":
        """One `phase_labels` entry, or None when it is not usable.

        A bare string is accepted as shorthand for "show the label as it is".
        """
        if isinstance(raw, str):
            return cls(raw, raw) if raw else None
        if isinstance(raw, dict) and raw.get("label"):
            return cls(str(raw["label"]), str(raw.get("display") or raw["label"]))
        return None


@dataclass
class StatusLabelRule:
    """Label changes to make when an issue lands on a status.

    `remove_except` is the "everything but" form: it removes every label the
    config manages (see `managed_labels`) other than the ones listed. A rule
    carries either `remove` or `remove_except`, never both — and never removes
    a label it adds, so the two sets cannot contradict each other.
    """

    status: str
    add: list[str] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)
    remove_except: list[str] | None = None

    @classmethod
    def parse(cls, raw: object) -> "StatusLabelRule | None":
        """One `status_labels` entry, or None when it is not usable.

        Contradictory rules — both removal forms at once, or a label both
        added and removed — are dropped whole rather than half-applied.
        """
        if not isinstance(raw, dict) or not raw.get("status"):
            return None
        add = [str(n) for n in raw.get("add", []) if n]
        remove = [str(n) for n in raw.get("remove", []) if n]
        except_ = raw.get("remove_except")
        if except_ is not None:
            if remove:
                return None
            except_ = [str(n) for n in except_ if n]
        if set(add) & set(remove):
            return None
        return cls(str(raw["status"]), add, remove, except_)


@dataclass
class BoardPriorityRule:
    """One step of the board's priority ladder.

    Rules are evaluated top-down and the first match gives the card its rank
    (`P1` for the first rule, and so on), so "an ST blocker beats a UAT
    blocker beats any other ST issue" is written as three rules in that order
    — orderings no single epic-then-priority comparison could express.
    """

    epic: str = ""  # the parent epic: its key, or a piece of its name; "" = any
    priority: str = ""  # the Jira priority name; "" = any
    display: str = ""  # what the card shows; "" = P<rank>

    @classmethod
    def parse(cls, raw: object) -> "BoardPriorityRule | None":
        """One `board_priority` entry, or None when it is not usable.

        A rule with neither an epic nor a priority would swallow every card,
        which can only be a mistake.
        """
        if not isinstance(raw, dict) or not (raw.get("epic") or raw.get("priority")):
            return None
        return cls(str(raw.get("epic") or ""), str(raw.get("priority") or ""),
                   str(raw.get("display") or ""))

    def matches(self, issue: Issue) -> bool:
        if self.epic:
            wanted = self.epic.casefold()
            if (wanted != issue.epic_key.casefold()
                    and not (issue.epic_name and wanted in issue.epic_name.casefold())):
                return False
        return not self.priority or self.priority.casefold() == issue.priority.casefold()


@dataclass(frozen=True)
class GitLabConfig:
    """Where the review board reads merge requests from.

    Only the host and the projects live here. The token is read from the
    environment (`GITLAB_TOKEN`) so a config file never has to hold one.
    """

    host: str
    projects: tuple[str, ...]
    author_id: int
    scheme: str = "https"
    # GitLab project path -> the checkout on this machine. Only a throwaway
    # session needs it: one opened for an issue takes its directory from
    # `project_dirs` like every other session does.
    dirs: dict[str, str] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: object) -> "GitLabConfig | None":
        """The `[gitlab]` table, or None when it is absent or unusable.

        None is what keeps the review board out of a setup that has not asked
        for it: without a host, a project and a user id there is nothing to
        show, so the entry point says so instead of opening an empty board.
        """
        if not isinstance(raw, dict):
            return None
        host = str(raw.get("host") or "").strip().rstrip("/")
        projects = tuple(str(p).strip() for p in (raw.get("projects") or []) if str(p).strip())
        try:
            author_id = int(raw.get("author_id") or 0)
        except (TypeError, ValueError):
            author_id = 0
        if not host or not projects or author_id <= 0:
            return None
        scheme = str(raw.get("scheme") or "https").strip() or "https"
        dirs = {str(k): str(v) for k, v in (raw.get("dirs") or {}).items() if v}
        return cls(host, projects, author_id, scheme, dirs)

    def api(self, path: str) -> str:
        return f"{self.scheme}://{self.host}/api/v4/{path.lstrip('/')}"

    def dir_of(self, project: str) -> str:
        """The checkout for a project, or the home directory when none is set."""
        return os.path.expanduser(self.dirs.get(project, "~"))


@dataclass
class Config:
    site: str
    email: str
    api_token: str
    jql: str
    exclude_statuses: list[str] = field(default_factory=list)
    exclude_issuetypes: list[str] = field(default_factory=list)
    exclude_labels: list[str] = field(default_factory=list)
    status_order: list[str] = field(default_factory=list)
    phase_labels: list[PhaseLabel] = field(default_factory=list)
    status_labels: list[StatusLabelRule] = field(default_factory=list)
    board_priority: list[BoardPriorityRule] = field(default_factory=list)
    # Issue type name -> the colour its name is drawn in on the card. Types not
    # named here stay dim, which is how "タスク" can be kept quiet.
    issuetype_colors: dict[str, str] = field(default_factory=dict)
    project_dirs: dict[str, str] = field(default_factory=dict)
    # Whether the session preview starts on; `p` toggles it for the session.
    preview: bool = True
    # Which of created / start / due a card shows, in that order.
    card_dates: list[str] = field(default_factory=lambda: ["created", "due"])
    # The id of Jira's start-date field, which differs per site ("" = no start
    # date). A custom field has no fixed id, so it cannot be hard-coded here.
    start_date_field: str = ""
    # Where the review board reads merge requests from; None = not configured,
    # which is how a Jira-only setup keeps the review board out of its way.
    gitlab: "GitLabConfig | None" = None

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or CONFIG_PATH
        if not path.exists():
            raise SystemExit(t("config_missing", path=path))
        raw = tomllib.loads(path.read_text())
        set_language(raw.get("language"))
        set_card_dates(raw.get("card_dates"))
        token = raw.get("api_token", "")
        if not token and raw.get("api_token_cmd"):
            token = subprocess.run(
                ["bash", "-c", raw["api_token_cmd"]], capture_output=True, text=True, check=True
            ).stdout.strip()
        return cls(
            site=raw["site"].rstrip("/"),
            email=raw["email"],
            api_token=token,
            jql=raw.get(
                "jql",
                "assignee = currentUser() AND (statusCategory != Done OR updated >= -7d) ORDER BY updated DESC",
            ),
            exclude_statuses=raw.get("exclude_statuses", []),
            exclude_issuetypes=raw.get("exclude_issuetypes", []),
            exclude_labels=raw.get("exclude_labels", []),
            status_order=raw.get("status_order", []),
            phase_labels=[p for p in map(PhaseLabel.parse, raw.get("phase_labels", []))
                          if p is not None],
            status_labels=[r for r in map(StatusLabelRule.parse, raw.get("status_labels", []))
                           if r is not None],
            board_priority=[r for r in map(BoardPriorityRule.parse,
                                           raw.get("board_priority", []))
                            if r is not None],
            issuetype_colors={str(k): str(v)
                              for k, v in (raw.get("issuetype_colors") or {}).items() if v},
            project_dirs=raw.get("project_dirs", {}),
            preview=bool(raw.get("preview", True)),
            card_dates=list(CARD_DATES),
            start_date_field=str(raw.get("start_date_field") or ""),
            gitlab=GitLabConfig.parse(raw.get("gitlab")),
        )


def load_map(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def update_map(path: Path, set_items: dict[str, str] | None = None,
               drop_keys: tuple[str, ...] = ()) -> dict[str, str]:
    """Apply a small change to a JSON map on disk and return the result.

    Several boards can be open at once, each holding its own copy in memory.
    Writing that copy wholesale would clobber entries the other boards saved
    in the meantime, so the file is re-read under an exclusive lock and only
    this change is applied to it.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / f"{path.name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load_map(path)
        data.update(set_items or {})
        for key in drop_keys:
            data.pop(key, None)
        path.write_text(json.dumps(data, indent=1))
    return data


def load_sessions() -> dict[str, str]:
    """issue key -> herdr pane_id"""
    return load_map(SESSIONS_PATH)


def load_claude_sessions() -> dict[str, str]:
    """issue key -> Claude session id, kept so a relaunch can resume the conversation."""
    return load_map(CLAUDE_SESSIONS_PATH)


def load_companion() -> str:
    """Claude session id of the board's companion session ("" when there is none)."""
    try:
        return str(json.loads(COMPANION_PATH.read_text()).get("session_id") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def save_companion(session_id: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    COMPANION_PATH.write_text(json.dumps({"session_id": session_id}, indent=1))


def load_collapsed() -> set[str]:
    """Categories of the columns folded away, kept so the next board starts the same."""
    return set(load_map(COLLAPSED_PATH))


def save_collapsed(category: str, collapsed: bool) -> None:
    if collapsed:
        update_map(COLLAPSED_PATH, {category: "1"})
    else:
        update_map(COLLAPSED_PATH, drop_keys=(category,))


# ---------------------------------------------------------------- jira client

@dataclass
class Issue:
    key: str
    summary: str
    status: str
    category: str  # new / indeterminate / done
    issuetype: str
    created: str = ""  # YYYY-MM-DD
    start: str | None = None  # YYYY-MM-DD, None when unset or not configured
    duedate: str | None = None  # YYYY-MM-DD, None when the issue has no due date
    labels: list[str] = field(default_factory=list)
    priority: str = ""  # Jira priority name ("" when the field is hidden)
    epic_key: str = ""  # the parent issue, epics in practice ("" when none)
    epic_name: str = ""


class Jira:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.http = httpx.Client(
            base_url=cfg.site, auth=(cfg.email, cfg.api_token), timeout=30,
            headers={"Accept": "application/json",
                     # Ask Jira for status/transition names in the UI language
                     # instead of the Jira account's profile language.
                     "Accept-Language": LANG,
                     "X-Force-Accept-Language": "true"},
        )

    ISSUE_FIELDS = ["summary", "status", "issuetype", "created", "duedate",
                    "labels", "priority", "parent"]

    @property
    def issue_fields(self) -> list[str]:
        """The fields to ask Jira for, with the site's start-date field when set."""
        field_id = self.cfg.start_date_field
        return self.ISSUE_FIELDS + ([field_id] if field_id else [])

    def _parse_issue(self, it: dict) -> Issue:
        f = it["fields"]
        start = f.get(self.cfg.start_date_field) if self.cfg.start_date_field else None
        parent = f.get("parent") or {}
        return Issue(
            key=it["key"],
            summary=f.get("summary") or "",
            status=f["status"]["name"],
            category=f["status"]["statusCategory"]["key"],
            issuetype=(f.get("issuetype") or {}).get("name", ""),
            # created is a timestamp ("2026-08-13T20:53:14.000+0900"), duedate a plain date
            created=(f.get("created") or "")[:10],
            start=(start or None) if isinstance(start, str) else None,
            duedate=f.get("duedate") or None,
            labels=list(f.get("labels") or []),
            priority=(f.get("priority") or {}).get("name", ""),
            epic_key=parent.get("key", ""),
            epic_name=(parent.get("fields") or {}).get("summary", ""),
        )

    def search(self) -> list[Issue]:
        r = self.http.post(
            "/rest/api/3/search/jql",
            json={"jql": self.cfg.jql, "maxResults": 100, "fields": self.issue_fields},
        )
        r.raise_for_status()
        issues = [self._parse_issue(it) for it in r.json().get("issues", [])]
        issues = exclude_by_status(issues, self.cfg.exclude_statuses)
        return exclude_by_issuetype(issues, self.cfg.exclude_issuetypes)

    def issue(self, key: str) -> Issue | None:
        """One issue by key, shaped like a search hit (None when it is gone)."""
        r = self.http.get(f"/rest/api/3/issue/{key}",
                          params={"fields": ",".join(self.issue_fields)})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return self._parse_issue(r.json())

    def description(self, key: str) -> str:
        """The issue's description as plain text ("" when it has none)."""
        r = self.http.get(f"/rest/api/3/issue/{key}", params={"fields": "description"})
        r.raise_for_status()
        adf = (r.json().get("fields") or {}).get("description")
        return adf_to_text(adf).strip()

    def transitions(self, key: str) -> list[dict]:
        r = self.http.get(f"/rest/api/3/issue/{key}/transitions")
        r.raise_for_status()
        return r.json().get("transitions", [])

    def update_labels(self, key: str, add: list[str], remove: list[str]) -> None:
        """Apply every label change at once, leaving the issue's others alone.

        The `update` verb sends the individual changes rather than the whole
        list, so labels other people put on the issue survive; it also takes as
        many of them as we like, so a whole picker's worth of ticks and unticks
        costs one request.
        """
        ops = [{"add": name} for name in add] + [{"remove": name} for name in remove]
        if not ops:
            return
        r = self.http.put(f"/rest/api/3/issue/{key}", json={"update": {"labels": ops}})
        r.raise_for_status()

    def do_transition(self, key: str, transition_id: str) -> None:
        r = self.http.post(f"/rest/api/3/issue/{key}/transitions",
                           json={"transition": {"id": transition_id}})
        r.raise_for_status()


def exclude_by_status(issues: list[Issue], excluded: list[str]) -> list[Issue]:
    """Issues whose status name is not listed in `excluded` (case-insensitive).

    Lets a custom workflow status be hidden from the board without rewriting the
    `jql` option, which the user may have customized (including its ORDER BY).
    """
    if not excluded:
        return issues
    drop = {name.casefold() for name in excluded}
    return [i for i in issues if i.status.casefold() not in drop]


def exclude_by_issuetype(issues: list[Issue], excluded: list[str]) -> list[Issue]:
    """Issues whose type name is not listed in `excluded` (case-insensitive).

    An epic can satisfy the JQL (assigned, open) without being a workable
    card — its children are. This hides a whole type without rewriting `jql`,
    the way `exclude_statuses` does for a status.
    """
    if not excluded:
        return issues
    drop = {name.casefold() for name in excluded}
    return [i for i in issues if i.issuetype.casefold() not in drop]


def session_ghosts(issues: list[Issue], sessions: dict[str, str], jira: Jira) -> list[Issue]:
    """Cards for issues that left the board while their session tab lives on.

    An issue completes and ages off the JQL window, gets reassigned, or lands
    in an excluded status — but its session keeps working in a tab. Without a
    card there is no way back to the issue or its tab, so these come back as
    dimmed "ghost" cards, fetched by key. A ghost lives exactly as long as its
    pane: close the tab and the next refresh drops it. Never raises — a board
    refresh must not fail over its extras.
    """
    try:
        panes = find_key(herdr("pane", "list"), "panes") or []
    except (subprocess.CalledProcessError, OSError):
        return []
    alive = {str(p.get("pane_id")) for p in panes if isinstance(p, dict)}
    on_board = {i.key for i in issues}
    ghosts = []
    for key in sorted(k for k, pane in sessions.items()
                      if k not in on_board and pane in alive):
        try:
            if issue := jira.issue(key):
                ghosts.append(issue)
        except Exception:  # noqa: BLE001 — one bad key must not take the rest down
            continue
    return ghosts


def hidden_by_label(issue: Issue, excluded: list[str]) -> bool:
    """Whether the issue carries a label listed in `exclude_labels`.

    Unlike the status and issue-type exclusions this is not applied in the
    search: the board keeps the hidden issues so it can say how many there are
    (in the column title) and reveal them on demand (`h`) — a card marked
    "won't do" should disappear without becoming impossible to notice.
    """
    drop = {name.casefold() for name in excluded}
    return any(name.casefold() in drop for name in issue.labels)


# Block-level ADF nodes end the line they produced; everything else is inline.
ADF_BLOCK_TYPES = {"paragraph", "heading", "blockquote", "codeBlock", "listItem",
                   "tableRow", "tableHeader", "tableCell", "rule", "panel"}


def adf_to_text(node: object) -> str:
    """Plain text of an Atlassian Document Format tree (best effort).

    Jira v3 returns descriptions as ADF; the launched session only needs the
    words, so formatting is reduced to line breaks and "- " list bullets.
    """
    if isinstance(node, list):
        return "".join(adf_to_text(n) for n in node)
    if not isinstance(node, dict):
        return ""
    typ = node.get("type")
    if typ == "text":
        return node.get("text", "")
    if typ == "hardBreak":
        return "\n"
    if typ in ("mention", "emoji", "status"):
        attrs = node.get("attrs") or {}
        return str(attrs.get("text") or attrs.get("shortName") or "")
    text = adf_to_text(node.get("content", []))
    if typ == "listItem":
        text = f"- {text}"
    if typ in ADF_BLOCK_TYPES and not text.endswith("\n"):
        text += "\n"
    return text


DESCRIPTION_LIMIT = 3000


def clip_description(text: str, limit: int = DESCRIPTION_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + t("description_truncated")


def group_by_status(issues: list[Issue], order: list[str]) -> list[tuple[str, list[Issue]]]:
    """Issues grouped by status name.

    Statuses listed in `order` come first, in that order (compared
    case-insensitively); the rest follow in order of first appearance,
    which is the JQL result order.
    """
    groups: dict[str, list[Issue]] = {}
    for issue in issues:
        groups.setdefault(issue.status, []).append(issue)
    ranks = {name.casefold(): i for i, name in enumerate(order)}
    appearance = list(groups)
    statuses = sorted(groups, key=lambda s: (ranks.get(s.casefold(), len(ranks)),
                                             appearance.index(s)))
    return [(status, groups[status]) for status in statuses]


def phase_rank(issue: Issue, phase_labels: list[PhaseLabel]) -> int:
    """The issue's best (lowest) phase-label position; past the end when none."""
    ranks = {p.label: i for i, p in enumerate(phase_labels)}
    return min((ranks[name] for name in issue.labels if name in ranks),
               default=len(ranks))


def board_priority_rank(cfg: Config, issue: Issue) -> int | None:
    """The position of the first `board_priority` rule the issue matches."""
    return next((i for i, rule in enumerate(cfg.board_priority) if rule.matches(issue)),
                None)


# The ladder's top steps are what the eye should catch: red, then yellow,
# then nothing special — the same escalation the due dates use.
PRIORITY_TAG_STYLES = ("red", "red", "yellow", "yellow")

# Jira's bold lozenge colours, not its subtle ones: the pale backgrounds are
# hard to tell from each other across a column, and telling them apart is the
# whole point of colouring a label. Eight, so a board rarely wraps round.
LABEL_STYLES = (
    "#FFFFFF on #0052CC",  # blue
    "#FFFFFF on #DE350B",  # red
    "#FFFFFF on #00875A",  # green
    "#172B4D on #FFAB00",  # yellow
    "#FFFFFF on #5243AA",  # purple
    "#FFFFFF on #00A3BF",  # teal
    "#172B4D on #FF991F",  # orange
    "#FFFFFF on #42526E",  # grey
)


def label_styles(names: Iterable[str]) -> dict[str, str]:
    """A colour per label, handed out so the labels on one board differ.

    Jira gives a label no colour of its own, so the board picks one. Dealing
    the palette across the labels actually in play beats hashing each name:
    hashed, four labels landed on two colours, and a colour that two labels
    share tells the reader nothing. Sorting keeps the deal the same for the
    same set, so a colour only moves when the set does.
    """
    distinct = sorted(set(names))
    return {name: LABEL_STYLES[i % len(LABEL_STYLES)]
            for i, name in enumerate(distinct)}


def board_priority_label(cfg: Config, issue: Issue) -> str:
    """The issue's priority marker ("P1", or the rule's display name); "" unranked."""
    rank = board_priority_rank(cfg, issue)
    if rank is None:
        return ""
    return cfg.board_priority[rank].display or f"P{rank + 1}"


def board_priority_tag(cfg: Config, issue: Issue) -> str:
    """The card's priority marker with its style ("P1" red …), "" when unranked."""
    label = board_priority_label(cfg, issue)
    if not label:
        return ""
    rank = board_priority_rank(cfg, issue)
    style = PRIORITY_TAG_STYLES[rank] if rank < len(PRIORITY_TAG_STYLES) else "dim"
    return f"[{style}]{label}[/]"


def sort_cards(issues: list[Issue], cfg: Config) -> list[Issue]:
    """The order cards take inside one status group.

    Board priority first — it answers "which of these do I pick up" — then the
    phase labels, then the due date with the nearest on top and the cards
    without one last, and the JQL order settles the rest (the sort is stable).
    Sorting rather than grouping keeps this independent of `status_order`: the
    status groups stay as they are and only the cards inside one reorder.
    """
    def key(issue: Issue) -> tuple[int, int, str]:
        rank = board_priority_rank(cfg, issue)
        # ISO dates sort as text, and "~" is above every digit in ASCII, so an
        # issue with no due date lands after every dated one.
        return (len(cfg.board_priority) if rank is None else rank,
                phase_rank(issue, cfg.phase_labels),
                issue.duedate or "~")

    return sorted(issues, key=key)


def describe_label_changes(add: list[str], remove: list[str],
                           phase_labels: list[PhaseLabel]) -> str:
    """What changed, in the short names the cards use ("+A +B -C")."""
    shown = {p.label: p.display for p in phase_labels}
    return " ".join([f"+{shown.get(name, name)}" for name in add]
                    + [f"-{shown.get(name, name)}" for name in remove])


def phase_labels_of(issue: Issue, phase_labels: list[PhaseLabel]) -> list[PhaseLabel]:
    """The configured phase labels the issue carries, in the configured order."""
    return [p for p in phase_labels if p.label in issue.labels]


def transitions_to_category(transitions: list[dict], target_category: str) -> list[dict]:
    """Transitions whose target status belongs to the given status category."""
    return [tr for tr in transitions
            if tr["to"]["statusCategory"]["key"] == target_category]


def managed_labels(cfg: Config) -> set[str]:
    """Every label the config itself mentions.

    This is the universe `remove_except` removes from: labels other people put
    on an issue are not the board's to take off, so a rule can only ever remove
    what the config somewhere names.
    """
    names = {p.label for p in cfg.phase_labels}
    for rule in cfg.status_labels:
        names.update(rule.add, rule.remove, rule.remove_except or ())
    return names


def issue_labels_of(issue: Issue, cfg: Config) -> list[str]:
    """The issue's own labels, as Jira shows them, in Jira's order.

    What a project uses labels for — `MINT_Ph2`, `RLC_Ph.2` — is worth seeing on
    the card. The labels the config already drives are not: a phase label is
    drawn in its own colour beside them, and an `exclude_labels` one is what
    took the card off the board in the first place.
    """
    drop = managed_labels(cfg) | set(cfg.exclude_labels)
    return [name for name in issue.labels if name not in drop]


def status_label_changes(cfg: Config, current: list[str],
                         to_status: str) -> tuple[list[str], list[str]]:
    """(labels to add, labels to remove) when an issue lands on `to_status`.

    Statuses are compared case-insensitively, like `exclude_statuses`. A label
    any matching rule adds is never removed. Both lists are filtered against
    the labels the issue already has, so an issue in the right state costs no
    request.
    """
    add: set[str] = set()
    remove: set[str] = set()
    target = to_status.casefold()
    for rule in cfg.status_labels:
        if rule.status.casefold() != target:
            continue
        add.update(rule.add)
        remove.update(rule.remove)
        if rule.remove_except is not None:
            remove.update(managed_labels(cfg) - set(rule.remove_except) - set(rule.add))
    remove -= add
    have = set(current)
    return sorted(add - have), sorted(remove & have)


# ---------------------------------------------------------------- herdr helpers

def herdr(*args: str) -> dict:
    bin_ = os.environ.get("HERDR_BIN_PATH", "herdr")
    out = subprocess.run([bin_, *args], capture_output=True, text=True, check=True).stdout
    try:
        return json.loads(out)
    except ValueError:
        return {}


def herdr_text(*args: str) -> str:
    """Run a herdr command whose output is plain text rather than JSON."""
    bin_ = os.environ.get("HERDR_BIN_PATH", "herdr")
    return subprocess.run([bin_, *args], capture_output=True, text=True, check=True).stdout


def find_key(obj, key: str):
    """Return the first value found for key anywhere in nested JSON."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            if (r := find_key(v, key)) is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            if (r := find_key(v, key)) is not None:
                return r
    return None


def agent_statuses() -> dict[str, str] | None:
    """herdr pane_id -> agent status; None when `herdr agent list` itself failed.

    None and {} differ: {} is a real answer ("no agents running"), while None
    means the answer is unknown — a recorded pane must not be treated as gone
    on the strength of a failed call.
    """
    try:
        data = herdr("agent", "list")
    except (subprocess.CalledProcessError, OSError):
        return None
    agents = find_key(data, "agents") or []
    out = {}
    for a in agents:
        if isinstance(a, dict) and a.get("pane_id"):
            out[str(a["pane_id"])] = str(a.get("agent_status") or a.get("status") or "")
    return out


def find_session_pane(key: str) -> str | None:
    """Find a running agent's pane for the issue key by agent name."""
    try:
        data = herdr("agent", "list")
    except (subprocess.CalledProcessError, OSError):
        return None
    prefix = f"{key.lower()}-"
    for a in find_key(data, "agents") or []:
        if isinstance(a, dict) and str(a.get("name") or "").startswith(prefix) and a.get("pane_id"):
            return str(a["pane_id"])
    return None


def strip_status_icon(label: str) -> str:
    """The label without its leading status icon (the part the board manages)."""
    for icon in TAB_STATUS_ICONS.values():
        if label.startswith(f"{icon} "):
            return label[len(icon) + 1:]
    return label


def tab_label_for(base: str, status: str | None) -> str:
    """The tab label for an issue's session: status icon + base, or the bare base."""
    icon = TAB_STATUS_ICONS.get(status or "")
    return f"{icon} {base}" if icon else base


# When a tab holds several agents, the icon shows the most attention-worthy
# one: stuck agents first, then activity, then a finished turn waiting to be
# read, and a quiet prompt last.
STATUS_PRIORITY = ("blocked", "waiting", "working", "done", "idle")


def aggregate_status(statuses: list[str]) -> str | None:
    """The most attention-worthy status among a tab's agents (None when none)."""
    for status in STATUS_PRIORITY:
        if status in statuses:
            return status
    return statuses[0] if statuses else None


def sync_tab_labels(statuses: dict[str, str] | None, sessions: dict[str, str]) -> None:
    """Mirror agent statuses onto the tab labels of the board's workspace.

    Like the sidebar spaces, every tab shows the state of the agents it holds —
    the sessions launched from cards, the companion, and any other agent the
    user runs in a tab; a tab whose agents are gone loses its icon. Only the
    leading icon is the board's: the rest of the label — the issue key set at
    launch, or whatever the user renamed the tab to — is kept as is. Runs on
    the badge tick. With statuses None (herdr unreachable) the labels keep
    their last state, like the badges.
    """
    if statuses is None:
        return
    try:
        panes = find_key(herdr("pane", "list"), "panes") or []
        tabs = find_key(herdr("tab", "list"), "tabs") or []
    except (subprocess.CalledProcessError, OSError):
        return
    pane_tabs = {str(p["pane_id"]): str(p.get("tab_id") or "")
                 for p in panes if isinstance(p, dict) and p.get("pane_id")}
    by_tab: dict[str, list[str]] = {}
    for pane, status in statuses.items():
        if tab_id := pane_tabs.get(pane):
            by_tab.setdefault(tab_id, []).append(status)
    session_tabs = {pane_tabs.get(pane): key for key, pane in sessions.items()}
    # "w1:t2" belongs to workspace "w1"; tab rows also carry workspace_id.
    workspace = (os.environ.get("HERDR_TAB_ID") or "").split(":")[0]
    for tab in tabs:
        if not isinstance(tab, dict) or not tab.get("tab_id"):
            continue
        tab_id = str(tab["tab_id"])
        # Outside herdr the board's workspace is unknown; then only the tabs
        # of the board's own sessions are touched.
        if workspace:
            if str(tab.get("workspace_id") or tab_id.split(":")[0]) != workspace:
                continue
        elif tab_id not in session_tabs:
            continue
        label = str(tab.get("label") or "")
        base = strip_status_icon(label) or session_tabs.get(tab_id, "")
        if not base:
            continue
        desired = tab_label_for(base, aggregate_status(by_tab.get(tab_id, [])))
        if desired == label:
            continue
        try:
            herdr("tab", "rename", tab_id, desired)
        except (subprocess.CalledProcessError, OSError):
            pass


def claude_panes() -> list[dict[str, str]]:
    """Every pane running Claude, as {pane_id, tab_id, session_id, cwd}."""
    try:
        panes = find_key(herdr("pane", "list"), "panes") or []
    except (subprocess.CalledProcessError, OSError):
        return []
    out = []
    for pane in panes:
        if not isinstance(pane, dict) or pane.get("agent") != "claude":
            continue
        if session := (pane.get("agent_session") or {}).get("value"):
            out.append({"pane_id": str(pane.get("pane_id") or ""),
                        "tab_id": str(pane.get("tab_id") or ""),
                        "session_id": str(session), "cwd": str(pane.get("cwd") or "")})
    return out


def neighbor_sessions() -> list[dict[str, str]]:
    """The sessions a launched one inherits from.

    That is the companion session wherever it sits, plus any other Claude pane in
    the board's own tab (herdr exports HERDR_PANE_ID / HERDR_TAB_ID to the plugin
    pane, so the board can tell which panes sit next to it).
    """
    own_pane = os.environ.get("HERDR_PANE_ID")
    tab_id = os.environ.get("HERDR_TAB_ID")
    companion = load_companion()
    return [pane for pane in claude_panes()
            if pane["pane_id"] != own_pane
            and (pane["session_id"] == companion or (tab_id and pane["tab_id"] == tab_id))]


def companion_pane() -> dict[str, str] | None:
    """The companion session's pane, when that session is still running."""
    if not (session_id := load_companion()):
        return None
    return next((p for p in claude_panes() if p["session_id"] == session_id), None)


def companion_cwd() -> str:
    """Where the companion session starts: the workspace's directory, else home."""
    try:
        context = json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    except ValueError:
        context = {}
    cwd = str(context.get("workspace_cwd") or "")
    # a workspace can outlive its directory (a removed worktree, for instance)
    return cwd if cwd and Path(cwd).is_dir() else os.path.expanduser("~")


def start_claude(pane_id: str, name: str, *agent_args: str) -> dict:
    """Start Claude in a fresh pane, retrying while its shell is still coming up."""
    args = ["agent", "start", name, "--kind", "claude", "--pane", pane_id, "--timeout", "60000"]
    if agent_args:
        args += ["--", *agent_args]
    for attempt in range(20):
        try:
            return herdr(*args)
        except subprocess.CalledProcessError as e:
            # Right after the pane is created its shell may not be up yet and agent
            # start fails with agent_pane_busy ("not an available shell"); retry.
            if attempt < 19 and "agent_pane_busy" in ((e.stdout or "") + (e.stderr or "")):
                time.sleep(0.5)
                continue
            raise
    return {}


REVIEW_PANE_LABEL = "Review Board"


def review_pane(tab_id: str = "") -> str:
    """The review board's pane in a tab — the board's own unless one is named.

    "" when it is not open there. Found by its label rather than remembered,
    so the board can be restarted with the review board already up and still
    know which pane that is.
    """
    tab_id = tab_id or os.environ.get("HERDR_TAB_ID") or ""
    try:
        panes = find_key(herdr("pane", "list"), "panes") or []
    except (subprocess.CalledProcessError, OSError):
        return ""
    for pane in panes:
        if not isinstance(pane, dict) or str(pane.get("label") or "") != REVIEW_PANE_LABEL:
            continue
        if tab_id and str(pane.get("tab_id") or "") != tab_id:
            continue
        return str(pane.get("pane_id") or "")
    return ""


def open_review_pane() -> str:
    """Open the review board under the board, across the width of the tab.

    Splitting downwards puts it beside whatever is already in the tab, not
    under the board alone, so this is called while the board is the only pane
    there; the companion is then put beside the board again and the tab reads

        [ board ][ companion ]
        [     review board   ]
    """
    own_pane = os.environ.get("HERDR_PANE_ID")
    if not own_pane:
        raise RuntimeError(t("no_pane_env"))
    opened = herdr("plugin", "pane", "open", "--plugin", "jira-board",
                   "--entrypoint", "review", "--placement", "split",
                   "--target-pane", own_pane, "--direction", "down")
    pane_id = find_key(opened, "pane_id")
    if not pane_id:
        raise RuntimeError(t("no_pane_id", data=opened))
    return str(pane_id)


def open_review_across(beside: str = "") -> str:
    """Open the review board across the tab, around the pane beside the board.

    `beside` is the companion's pane when it sits in the board's tab. It is
    moved out to a tab of its own while the review board is split off, and
    moved back next to the board after: herdr moves a pane with what runs in
    it, so the companion's session goes on where it was. Closing the pane and
    resuming the session did the same to the layout, but restarted Claude
    and cleared the screen on every press. Moved back whether or not the
    review board opened, so a failure never leaves the companion in a tab of
    its own; herdr closes that tab once the pane has left it.
    """
    own_pane = os.environ.get("HERDR_PANE_ID")
    if not own_pane:
        raise RuntimeError(t("no_pane_env"))
    tab_id = os.environ.get("HERDR_TAB_ID")
    if not beside or not tab_id:
        return open_review_pane()
    herdr("pane", "move", beside, "--new-tab", "--no-focus")
    try:
        return open_review_pane()
    finally:
        bring_beside_board(beside)


def bring_beside_board(pane_id: str) -> bool:
    """Move a pane, with what runs in it, to the right of the board in the board's tab.

    False, with nothing moved, when the board cannot say where it sits. A tab
    the pane leaves empty is closed by herdr.
    """
    own_pane = os.environ.get("HERDR_PANE_ID")
    tab_id = os.environ.get("HERDR_TAB_ID")
    if not own_pane or not tab_id:
        return False
    herdr("pane", "move", pane_id, "--tab", tab_id, "--split", "right",
          "--target-pane", own_pane, "--no-focus")
    return True


def herdr_api(method: str, params: dict) -> dict:
    """Send one request straight to herdr's socket, for what its CLI has no command for.

    herdr speaks one JSON object to a line. Raises RuntimeError when the board
    was not started by herdr, so has no socket to talk to, or when herdr
    answers with an error.
    """
    path = os.environ.get("HERDR_SOCKET_PATH")
    if not path:
        raise RuntimeError(t("no_socket_env"))
    request = json.dumps({"id": "jira-board", "method": method, "params": params}) + "\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5)
        conn.connect(path)
        conn.sendall(request.encode())
        reply = b""
        while not reply.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                break
            reply += chunk
    try:
        answer = json.loads(reply or b"{}")
    except ValueError:
        answer = {}
    if error := answer.get("error"):
        raise RuntimeError(str(error.get("message") if isinstance(error, dict) else error))
    return answer


# What the board's pane and tab are called. The pane's label is the title in
# herdr-plugin.toml; the tab is given the same name so that it reads the same
# wherever it is looked for.
BOARD_LABEL = "Jira Board"


def settle_own_tab() -> bool:
    """Name the board's tab after the board and put it first among the tabs.

    So that the board is always in the same place under the same name. Only
    for a tab the board has to itself: a board split into another tab — an
    issue's, say — would otherwise rename and move that tab, and the tab's
    name is what ties it to its issue. True when the tab was settled.
    """
    tab_id = os.environ.get("HERDR_TAB_ID")
    if not tab_id:
        return False
    tab = find_key(herdr("tab", "get", tab_id), "tab") or {}
    if tab.get("pane_count") != 1:
        return False
    if strip_status_icon(str(tab.get("label") or "")) != BOARD_LABEL:
        herdr("tab", "rename", tab_id, BOARD_LABEL)
    herdr_api("tab.move", {"tab_id": tab_id, "insert_index": 0})
    return True


def running_board_pane(workspace_id: str) -> str:
    """The pane of a board already running in a workspace ("" when there is none)."""
    try:
        panes = find_key(herdr("pane", "list"), "panes") or []
    except (subprocess.CalledProcessError, OSError):
        return ""
    for pane in panes:
        if not isinstance(pane, dict) or str(pane.get("label") or "") != BOARD_LABEL:
            continue
        if workspace_id and str(pane.get("workspace_id") or "") != workspace_id:
            continue
        return str(pane.get("pane_id") or "")
    return ""


def open_board() -> int:
    """Go to the workspace's board, or open one when none is running (the `open-board` action).

    Runs outside the TUI, when the key is pressed: whether a board is already
    up is known then, before anything is opened. One board to a workspace —
    a second would only take the companion and the review board away from
    the first, and leave a tab behind on every press.
    """
    try:
        context = json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    except ValueError:
        context = {}
    workspace = (str(context.get("workspace_id") or "")
                 or str(context.get("tab_id") or "").split(":")[0]
                 or os.environ.get("HERDR_WORKSPACE_ID") or "")
    if pane := running_board_pane(workspace):
        herdr("plugin", "pane", "focus", pane)
        return 0
    where = ("--workspace", workspace) if workspace else ()
    herdr("plugin", "pane", "open", "--plugin", "jira-board", "--entrypoint", "board", *where)
    return 0


def gather_beside_board() -> bool:
    """Bring a companion running in another tab, and its review board, to this board.

    For a board opened somewhere new while the companion is still running
    where the last board was. The companion's pane is moved, session and all.
    The review board that sat with it is closed and opened again under this
    board instead: it holds no state, and it has to be split off before the
    companion arrives to span the tab. True when the companion was moved.
    """
    own_tab = os.environ.get("HERDR_TAB_ID") or ""
    companion = companion_pane()
    if not own_tab or not companion or companion["tab_id"] == own_tab:
        return False
    if old_review := review_pane(companion["tab_id"]):
        herdr("pane", "close", old_review)
        if not review_pane():
            open_review_pane()
    return bring_beside_board(companion["pane_id"])


def open_companion() -> bool:
    """Put the companion session in a pane beside the board. True when it resumed.

    The recorded session is resumed so the same conversation comes back after its
    pane, or the board, was closed; a session Claude no longer knows starts fresh.
    """
    own_pane = os.environ.get("HERDR_PANE_ID")
    if not own_pane:
        raise RuntimeError(t("no_pane_env"))
    pane = herdr("pane", "split", own_pane, "--direction", "right",
                 "--cwd", companion_cwd(), "--no-focus")
    pane_id = find_key(pane, "pane_id")
    if not pane_id:
        raise RuntimeError(t("no_pane_id", data=pane))
    name = f"companion-{str(pane_id).split(':')[-1].lower()}"
    # The companion is never sent an opening prompt — it is where the user
    # thinks out loud, so the board must not put words in it. Its role goes in
    # the system prompt instead, where every turn reads it and a compaction
    # cannot drop it. It goes through a file: herdr agent start types the command
    # into the pane's shell and refuses arguments it cannot encode safely there,
    # such as the role's line breaks.
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    COMPANION_ROLE_PATH.write_text(t("companion_role", sessions_path=SESSIONS_PATH))
    role = ("--append-system-prompt-file", str(COMPANION_ROLE_PATH))
    resumed = False
    try:
        if session_id := load_companion():
            try:
                started = start_claude(str(pane_id), name, "--resume", session_id, *role)
                resumed = True
            except subprocess.CalledProcessError:
                started = start_claude(str(pane_id), name, *role)
        else:
            started = start_claude(str(pane_id), name, *role)
    except subprocess.CalledProcessError as e:
        # Don't leave the empty pane behind on failure
        try:
            herdr("pane", "close", str(pane_id))
        except subprocess.CalledProcessError:
            pass
        detail = (e.stderr or e.stdout or "").strip()[:200]
        raise RuntimeError(t("herdr_failed", command=" ".join(e.cmd[1:3]), detail=detail)) from e
    if session := (find_key(started, "agent_session") or {}).get("value"):
        save_companion(str(session))
    return resumed


def transcript_path(session_id: str) -> Path | None:
    """The Claude Code transcript of a session, looked up by its id.

    Its directory is named after the session's cwd with the punctuation rewritten,
    so glob for the (unique) session id rather than rebuilding that name.
    """
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    try:
        return next(root.glob(f"*/{session_id}.jsonl"), None)
    except OSError:
        return None


PREVIEW_LIMIT = 2000
TRANSCRIPT_TAIL_BYTES = 256 * 1024


def last_assistant_text(path: Path) -> str:
    """The last assistant text message in a Claude Code transcript ("" when none).

    Transcripts grow to megabytes, so only the tail is read. Entries whose
    content is tool calls only (no text) are skipped, as are subagent
    ("sidechain") entries.
    """
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - TRANSCRIPT_TAIL_BYTES))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts = [content]
        elif isinstance(content, list):
            texts = [part.get("text", "") for part in content
                     if isinstance(part, dict) and part.get("type") == "text"]
        else:
            continue
        if text := "\n".join(filter(None, texts)).strip():
            return text
    return ""


def handoff_note(issue_key: str) -> str:
    """Point the new session at the transcripts of the sessions next to the board."""
    lines = [f"- {path} (cwd: {pane['cwd'] or '-'})"
             for pane in neighbor_sessions()
             if (path := transcript_path(pane["session_id"]))]
    return t("handoff", key=issue_key, transcripts="\n".join(lines)) if lines else ""


def initial_prompt(issue: Issue, cfg: Config, description: str = "") -> str:
    """The prompt the launched session starts from, with the handoff appended."""
    parts = [t("initial_prompt", key=issue.key, summary=issue.summary,
               status=issue.status, issuetype=issue.issuetype or "-",
               due=issue.duedate or "-", url=f"{cfg.site}/browse/{issue.key}")]
    if description:
        parts.append(t("prompt_description", description=clip_description(description)))
    if note := handoff_note(issue.key):
        parts.append(note)
    return "\n\n".join(parts)


def send_prompt(pane_id: str, prompt: str) -> None:
    """Send a prompt to an agent waiting at its prompt, and let it start working."""
    try:
        herdr("agent", "prompt", pane_id, prompt, "--wait", "--until", "working",
              "--timeout", "30000")
    except subprocess.CalledProcessError:
        # The text usually lands but the submitting Enter can be swallowed.
        # Give the agent a moment, then press Enter instead of resending the
        # text (a resend would duplicate the prompt in the composer).
        try:
            herdr("agent", "wait", pane_id, "--until", "working", "--timeout", "10000")
        except subprocess.CalledProcessError:
            herdr("agent", "send-keys", pane_id, "enter")
            herdr("agent", "wait", pane_id, "--until", "working", "--timeout", "30000")


# Claude Code holds a new session on this question when it does not already
# trust the directory, which the board hits whenever a project has no entry in
# `project_dirs` and the session opens in the home directory.
TRUST_MARKERS = ("I trust this folder", "isn't trusted")
TRUST_WAIT_SECONDS = 120.0


def awaiting_trust(pane_id: str) -> bool:
    """Whether Claude Code is holding the pane on its folder-trust question.

    herdr reports the agent as idle while the question is up, so the status
    cannot tell it apart from a prompt that is ready. Submitting there types
    into the question and the submitting Enter picks its default, "No, exit",
    which kills the session the board has just started. Read the screen instead.
    """
    try:
        screen = herdr_text("pane", "read", pane_id, "--source", "visible")
    except (subprocess.CalledProcessError, OSError):
        return False
    return any(marker in screen for marker in TRUST_MARKERS)


def wait_for_trust(pane_id: str, timeout: float | None = None) -> bool:
    """Wait for the user to answer the folder-trust question.

    True once the question is gone, False when it is still up at the deadline.
    """
    deadline = time.monotonic() + (TRUST_WAIT_SECONDS if timeout is None else timeout)
    while True:
        if not awaiting_trust(pane_id):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1.0)


def launch_agent_tab(label: str, cwd: str, prompt: str, *, name_base: str,
                     env: dict[str, str] | None = None,
                     resume_session: str = "") -> tuple[str, str, bool, bool]:
    """Create a tab, start Claude in it, and send it one prompt.

    The one place that knows how a session is brought up, so the folder-trust
    question is handled the same way for every board that opens one.

    With resume_session the recorded Claude session is resumed, so the same
    conversation comes back after its pane (or herdr itself) was closed; a
    session Claude no longer knows starts fresh. A resumed session already has
    its context on screen, so nothing is sent to it.

    Returns (pane_id, Claude session id, resumed, prompt sent).
    """
    env_args: list[str] = []
    for key, value in (env or {}).items():
        env_args += ["--env", f"{key}={value}"]
    tab = herdr("tab", "create", "--cwd", cwd, "--label", label, *env_args)
    pane_id = find_key(tab, "active_pane_id") or find_key(tab, "pane_id")
    if not pane_id:
        raise RuntimeError(t("no_pane_id", data=tab))
    # Shown the moment it exists, rather than once Claude is up and the prompt
    # has landed: bringing a session up takes the better part of a minute, and
    # watching it start beats a board that looks like the key did nothing. A
    # tab that cannot be raised is still a tab — the session goes on in it.
    if front := find_key(tab, "tab_id"):
        try:
            herdr("tab", "focus", str(front))
        except (subprocess.CalledProcessError, OSError):
            pass
    try:
        agent_name = f"{name_base.lower()}-{str(pane_id).split(':')[-1].lower()}"
        resumed = False
        if resume_session:
            try:
                started = start_claude(str(pane_id), agent_name, "--resume", resume_session)
                resumed = True
            except subprocess.CalledProcessError:
                started = start_claude(str(pane_id), agent_name)
        else:
            started = start_claude(str(pane_id), agent_name)
        # Claude may not accept input immediately after start; wait until it is
        # idle (prompt ready), then send and confirm the working transition.
        herdr("agent", "wait", str(pane_id), "--until", "idle", "--timeout", "60000")
        sent = resumed
        if not resumed:
            if awaiting_trust(str(pane_id)):
                # Only the user can answer. The tab is already in front of
                # them; keep it whichever way they answer, since closing it as
                # an empty tab would take the session with it.
                sent = wait_for_trust(str(pane_id))
            else:
                sent = True
            if sent:
                send_prompt(str(pane_id), prompt)
    except subprocess.CalledProcessError as e:
        # Don't leave the empty tab behind on failure
        tab_id = find_key(tab, "tab_id")
        if tab_id:
            try:
                herdr("tab", "close", str(tab_id))
            except subprocess.CalledProcessError:
                pass
        detail = (e.stderr or e.stdout or "").strip()[:200]
        raise RuntimeError(t("herdr_failed", command=" ".join(e.cmd[1:3]), detail=detail)) from e
    session = str((find_key(started, "agent_session") or {}).get("value") or "")
    return str(pane_id), session, resumed, sent


def issue_dir(cfg: Config, key: str) -> str:
    """The working directory a session for this issue key opens in."""
    return os.path.expanduser(cfg.project_dirs.get(key.split("-")[0], "~"))


def launch_claude(issue: Issue, cfg: Config, description: str = "",
                  resume_session: str = "") -> tuple[str, str, bool, bool]:
    """Create a tab for the issue and launch Claude.

    Returns (pane_id, Claude session id, resumed, prompt sent).
    """
    return launch_agent_tab(
        issue.key,
        issue_dir(cfg, issue.key),
        initial_prompt(issue, cfg, description),
        name_base=issue.key,
        env={"JIRA_ISSUE_KEY": issue.key},
        resume_session=resume_session,
    )


BROWSER_OPENERS = ("wslview", "xdg-open", "open")


def open_url(url: str) -> None:
    # webbrowser.open() spawns the opener with our stdout/stderr attached, so
    # anything it prints lands on top of the board. wslu's wslview does exactly
    # that on WSL. Run the opener ourselves with its output discarded.
    for name in BROWSER_OPENERS:
        path = shutil.which(name)
        if path:
            subprocess.Popen(
                [path, url],
                # The board's own directory can be gone by now — a worktree it
                # was opened in, removed or moved since. A child inherits that
                # deleted directory, and on WSL launching a Windows binary from
                # one fails outright (wslview then opens nothing at all), so
                # the opener is anchored somewhere that cannot go missing. It
                # is given an absolute URL and needs no directory of its own.
                cwd="/",
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
    webbrowser.open(url)


# ---------------------------------------------------------------- the open-issue action

ISSUE_KEY_RE = re.compile(r"[A-Z][A-Z0-9]*-\d+")


def issue_key_from_pane_env(pane_id: str) -> str:
    """JIRA_ISSUE_KEY from a pane's shell environment ("" when unreadable).

    Launching a session puts the key into its tab's environment
    (`tab create --env`), so every shell in the tab carries it. /proc makes it
    readable on Linux; elsewhere this quietly yields nothing and the caller
    falls back.
    """
    try:
        info = herdr("pane", "process-info", "--pane", pane_id)
        pid = int(find_key(info, "shell_pid"))
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except (subprocess.CalledProcessError, OSError, TypeError, ValueError):
        return ""
    for entry in environ.split(b"\0"):
        if entry.startswith(b"JIRA_ISSUE_KEY="):
            return entry.partition(b"=")[2].decode("utf-8", errors="replace")
    return ""


def issue_key_for_tab(tab_id: str, label: str, sessions: dict[str, str],
                      panes: list | None = None) -> str:
    """The issue behind a tab ("" when there is none to find).

    The board's session records come first — they survive a tab rename. The
    JIRA_ISSUE_KEY the launch left in the tab's environment comes second — it
    survives a lost record. An issue key spotted in the label is the last
    resort, and covers tabs the board never launched.

    `panes` is the pane list to read; asking tab by tab would run `pane list`
    once per tab, so a caller walking every tab fetches it once and passes it.
    """
    if panes is None:
        try:
            panes = find_key(herdr("pane", "list"), "panes") or []
        except (subprocess.CalledProcessError, OSError):
            panes = []
    in_tab = [str(p["pane_id"]) for p in panes
              if isinstance(p, dict) and p.get("pane_id")
              and tab_id and str(p.get("tab_id") or "") == tab_id]
    for key, pane in sessions.items():
        if pane in in_tab:
            return key
    for pane_id in in_tab:
        if key := issue_key_from_pane_env(pane_id):
            return key
    if match := ISSUE_KEY_RE.search(strip_status_icon(label)):
        return match.group()
    return ""


def done_issue_tabs(tabs: list, sessions: dict[str, str], panes: list,
                    category_of: Callable[[str], str | None],
                    workspace: str = "", skip_tab: str = "") -> list[tuple[str, str]]:
    """(tab_id, issue key) for the tabs whose issue is done.

    A tab with no issue behind it is left alone, and so is one whose issue
    cannot be read: closing a tab ends the session inside it, so everything
    that is not plainly done stays open.
    """
    rows = []
    for tab in tabs:
        if not isinstance(tab, dict) or not tab.get("tab_id"):
            continue
        tab_id = str(tab["tab_id"])
        if tab_id == skip_tab:
            continue
        if workspace and str(tab.get("workspace_id") or tab_id.split(":")[0]) != workspace:
            continue
        key = issue_key_for_tab(tab_id, str(tab.get("label") or ""), sessions, panes)
        if key and category_of(key) == "done":
            rows.append((tab_id, key))
    return rows


def close_tabs(tab_ids: list[str]) -> int:
    """Close each tab, and say how many went. One failure does not stop the rest."""
    closed = 0
    for tab_id in tab_ids:
        try:
            herdr("tab", "close", tab_id)
            closed += 1
        except (subprocess.CalledProcessError, OSError):
            pass
    return closed


def open_tab_issue() -> int:
    """Open the Jira issue behind the current tab (the `open-issue` action).

    Runs outside the TUI: herdr invokes it from a tab's action menu, or from a
    key bound to `jira-board.open-issue`, with the invocation context in
    HERDR_PLUGIN_CONTEXT_JSON. The point is that it needs no card: it works
    when the board is closed, and when the issue no longer appears on it at
    all — completed and aged off, reassigned, or hidden.
    """
    cfg = Config.load()
    try:
        context = json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    except ValueError:
        context = {}
    tab_id = str(context.get("tab_id") or "")
    label = str(context.get("tab_label") or "")
    key = issue_key_for_tab(tab_id, label, load_sessions())
    if not key:
        print(t("no_issue_for_tab", label=label or tab_id or "-"), file=sys.stderr)
        return 1
    url = f"{cfg.site}/browse/{key}"
    open_url(url)
    print(url)
    return 0


# ---------------------------------------------------------------- dates

DUE_SOON_DAYS = 3


def due_style(duedate: str | None, today: date) -> str:
    """Rich style for a due date: overdue is red, due within DUE_SOON_DAYS yellow."""
    if not duedate:
        return "dim"
    try:
        remaining = (date.fromisoformat(duedate) - today).days
    except ValueError:
        return "dim"
    if remaining < 0:
        return "red"
    return "yellow" if remaining <= DUE_SOON_DAYS else "dim"


def kind_markup(issue: Issue, color: str) -> str:
    """The issue type as the card draws it.

    The status is not here: every column groups its cards under a status
    divider, so repeating it on each card would say the same thing twice. A
    type left out of `issuetype_colors` stays dim and keeps quiet.
    """
    return f"[{color}]{issue.issuetype}[/]" if color else f"[dim]{issue.issuetype}[/]"


def dates_line(issue: Issue, today: date | None = None,
               show: list[str] | None = None) -> str:
    """The dates the config asked for, in its order. Empty when none is set.

    The due date is the one coloured by urgency: it is the date a card is
    chased for. A date the issue does not carry is left out rather than
    shown empty, so a card stays as short as what it knows.
    """
    value = {"created": issue.created, "start": issue.start, "due": issue.duedate}
    parts = []
    for name in (CARD_DATES if show is None else show):
        if not value.get(name):
            continue
        style = due_style(issue.duedate, today or date.today()) if name == "due" else "dim"
        parts.append(f"[{style}]{t(name + '_label')} {value[name]}[/]")
    return "  ".join(parts)


# ---------------------------------------------------------------- widgets

class Card(Static, can_focus=True):
    # VerticalScroll (the column) binds arrow keys to scrolling, so the focused
    # card carries these bindings itself to take precedence.
    BINDINGS = [
        # Off the footer: the arrows are the first thing anyone tries on a
        # kanban card, and the room is better spent on the keys that are not.
        Binding("right", "app.move(1)", t("move_right"), key_display="→", show=False),
        Binding("left", "app.move(-1)", t("move_left"), key_display="←", show=False),
        Binding("escape", "app.cancel_move", t("cancel_or_unfocus"), key_display="Esc"),
    ]

    def __init__(self, issue: Issue, phase_labels: list[PhaseLabel] | None = None,
                 priority_tag: str = "", issuetype_color: str = "",
                 labels: list[tuple[str, str]] | None = None):
        super().__init__()
        self.issue = issue
        self.phase_labels = phase_labels or []
        self.priority_tag = priority_tag
        self.issuetype_color = issuetype_color
        self.labels = labels or []
        self.agent_status: str | None = None
        self.pending_target: str | None = None  # target category (unconfirmed)
        self.render_card()

    def render_card(self) -> None:
        tag = f" {self.priority_tag}" if self.priority_tag else ""
        badge = ""
        if self.agent_status is not None:
            badge = "  " + STATUS_ICONS.get(self.agent_status, f"[dim]{self.agent_status}[/]")
        pending = f"  [yellow]{t('pending_hint')}[/]" if self.pending_target else ""
        phases = "".join(f"  [cyan]{p.display}[/]"
                         for p in phase_labels_of(self.issue, self.phase_labels))
        # A chip like Jira's, but coloured: on a board that mixes projects,
        # the colour is what separates them at a glance.
        # On the key's line, not the summary's: that line is already what the
        # card is rather than what it says, and chips in the middle of a title
        # break the one thing on the card worth reading straight through.
        labels = "".join(f" [{style}] {name} [/]" for name, style in self.labels)
        kind = kind_markup(self.issue, self.issuetype_color)
        dates = dates_line(self.issue)
        self.update(f"[b]{self.issue.key}[/b]{tag} {kind}{badge}{phases}{labels}"
                    f"{pending}\n{self.issue.summary}"
                    + (f"\n{dates}" if dates else ""))

    def on_mouse_down(self, event: events.MouseDown) -> None:
        self.focus()
        self.capture_mouse()
        self.add_class("dragging")

    def on_mouse_up(self, event: events.MouseUp) -> None:
        self.capture_mouse(False)
        self.remove_class("dragging")
        target = self.screen.get_widget_at(*event.screen_offset)[0]
        while target is not None and not isinstance(target, Column):
            target = target.parent
        if isinstance(target, Column) and target.category != self.issue.category:
            self.app.stage_move(self, target.category)


class Column(VerticalScroll):
    """One status category. Folded, it is a strip: its cards stay mounted but
    out of sight, so unfolding it costs no trip to Jira and no staged move."""

    def __init__(self, category: str, title: str, collapsed: bool = False):
        super().__init__(classes="column")
        self.category = category
        self.title = title
        self.heading = title
        self.card_count = 0
        self.set_collapsed(collapsed)

    @property
    def collapsed(self) -> bool:
        return self.has_class("collapsed")

    def set_collapsed(self, collapsed: bool) -> None:
        self.set_class(collapsed, "collapsed")
        self.border_title = "" if collapsed else self.heading
        self.refresh()

    def show_card_count(self, count: int) -> None:
        self.card_count = count
        self.refresh()

    def render(self) -> RenderResult:
        """Folded, the title down the strip and the card count under it.

        The border title has no room on a column this narrow, so the name is
        written one letter to a line instead.
        """
        if not self.collapsed:
            return super().render()
        return Text("\n".join(self.title) + f"\n\n{self.card_count}", justify="center")

    def show_hidden_count(self, count: int) -> None:
        """Keep the hidden cards noticeable: their number stays in the title."""
        self.heading = (f"{self.title} [dim]{t('hidden_count', n=count)}[/]"
                        if count else self.title)
        self.set_collapsed(self.collapsed)

    def on_click(self, event: events.Click) -> None:
        # The left button: herdr keeps a plain right click for its own pane
        # menu, so one never reaches the board.
        if event.button != 1:
            return
        if self.collapsed:
            event.stop()
            self.app.set_column_collapsed(self.category, False)
        elif event.screen_y == self.region.y:
            event.stop()
            # Under the title, so a double click does not pick the first row.
            self.app.open_column_menu(self, (event.screen_x, event.screen_y + 1))


class FooterArrow(Static):
    """A click target at the footer's edge, for the keys that sit past it."""

    def on_click(self) -> None:
        self.app.action_scroll_footer(-1 if self.id == "footer-left" else 1)


class BoardFooter(Footer):
    """The footer, slid along rather than wrapped.

    It is one line and does not wrap, so on a narrow board its last keys sit
    past the right edge. The arrows beside it move it a screenful at a time,
    and the wheel does the same where the pointer already is.
    """

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        event.stop()
        self.scroll_relative(x=4, animate=False)

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        event.stop()
        self.scroll_relative(x=-4, animate=False)


class Preview(VerticalScroll, can_focus=False):
    """The focused card's session at a glance: its last Claude reply.

    The text comes straight from the session's transcript, so reading it never
    costs the session a turn (unlike prompting it for a status).
    """


class StatusDivider(Static):
    """A label separating the status groups inside a column.

    The cards below it no longer carry their status, so this line is where the
    status is read: the name is bold white and only the rules around it are
    dimmed.
    """

    def __init__(self, status: str):
        super().__init__(f"[dim]──[/] [b white]{status}[/] [dim]──[/]",
                         classes="status-divider")
        self.status = status


class TransitionPicker(ModalScreen[str | None]):
    # The app-level AUTO_FOCUS targets cards, which modal screens do not have.
    AUTO_FOCUS = "OptionList"
    BINDINGS = [Binding("escape", "dismiss(None)", t("cancel"))]

    def __init__(self, issue: Issue, transitions: list[dict]):
        super().__init__()
        self.issue = issue
        self.transitions = transitions

    def compose(self) -> ComposeResult:
        # Append the transition name only when two candidates share the same
        # target status and the label alone would be ambiguous.
        targets = [tr["to"]["name"] for tr in self.transitions]

        def label(tr: dict) -> str:
            base = f"{self.issue.status} → {tr['to']['name']}"
            if targets.count(tr["to"]["name"]) > 1:
                base += f"  [dim]({tr['name']})[/]"
            return base

        with Vertical(id="picker"):
            yield Static(t("pick_transition", key=self.issue.key))
            yield OptionList(*[Option(label(tr), id=tr["id"]) for tr in self.transitions])

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        self.dismiss(ev.option.id)


class PhaseLabelPicker(ModalScreen["set[str] | None"]):
    """Tick the phase labels the issue should end up with.

    Space edits the ticks locally and enter dismisses with the whole set, so
    several labels can go on and off in one trip to Jira instead of one each.
    """

    # The app-level AUTO_FOCUS targets cards, which modal screens do not have.
    AUTO_FOCUS = "OptionList"
    # OptionList binds enter (and, depending on the version, space) itself, so
    # these have to be priority bindings or the focused list swallows them.
    BINDINGS = [
        Binding("escape", "dismiss(None)", t("cancel")),
        Binding("space", "toggle", t("toggle_phase_label"), priority=True),
        Binding("enter", "apply", t("apply_phase_labels"), priority=True),
    ]

    def __init__(self, issue: Issue, phase_labels: list[PhaseLabel]):
        super().__init__()
        self.issue = issue
        self.phase_labels = phase_labels
        self.ticked = {p.label for p in phase_labels if p.label in issue.labels}

    def rows(self) -> list[Option]:
        return [Option(f"{'[green]✔[/]' if p.label in self.ticked else '[dim]·[/]'} {p.display}"
                       f"  [dim]{p.label}[/]", id=p.label)
                for p in self.phase_labels]

    def compose(self) -> ComposeResult:
        with Vertical(id="picker"):
            yield Static(t("pick_phase_label", key=self.issue.key))
            yield OptionList(*self.rows())

    def action_toggle(self) -> None:
        options = self.query_one(OptionList)
        if (index := options.highlighted) is None:
            return
        self.ticked ^= {str(options.get_option_at_index(index).id)}
        # The tick is part of the option's text, so the row has to be rebuilt;
        # restore the cursor afterwards or it jumps back to the top.
        options.clear_options()
        options.add_options(self.rows())
        options.highlighted = index

    def action_apply(self) -> None:
        self.dismiss(self.ticked)


class CloseTabsConfirm(ModalScreen["bool | None"]):
    """Name the tabs about to close and wait for Enter.

    Closing a tab ends the session running in it, so the list goes up before
    anything closes — a done issue can still have work in flight beside it.
    """

    BINDINGS = [
        Binding("escape", "dismiss(None)", t("cancel")),
        Binding("enter", "dismiss(True)", t("confirm_close_tabs"), priority=True),
    ]

    def __init__(self, rows: list[tuple[str, str]]):
        super().__init__()
        self.rows = rows

    def compose(self) -> ComposeResult:
        with Vertical(id="picker"):
            yield Static(t("confirm_close_tabs"))
            for _, key in self.rows:
                yield Static(f"  [b]{key}[/b]")
            yield Static(f"[yellow]{t('pending_hint')}[/]")


class ColumnMenu(ModalScreen["str | None"]):
    """The menu a click on a column's title opens, just under it."""

    # The app-level AUTO_FOCUS targets cards, which modal screens do not have.
    AUTO_FOCUS = "OptionList"
    BINDINGS = [Binding("escape", "dismiss(None)", t("cancel"))]

    def __init__(self, at: tuple[int, int]):
        super().__init__()
        self.at = at

    def compose(self) -> ComposeResult:
        yield OptionList(Option(t("hide_column"), id="hide"), id="column-menu")

    def on_mount(self) -> None:
        # Kept on screen: a click near the right or bottom edge would
        # otherwise open a menu that is cut off.
        menu = self.query_one(OptionList)
        x, y = self.at
        width = cell_len(t("hide_column")) + 4
        menu.styles.width = width
        screen = self.app.size
        menu.styles.offset = (max(0, min(x, screen.width - width)),
                              max(0, min(y, screen.height - 3)))

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        self.dismiss(ev.option.id)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # A press anywhere off the menu closes it, as menus do.
        if self.get_widget_at(*event.screen_offset)[0] is self:
            self.dismiss(None)


# ---------------------------------------------------------------- app

# A vowel typed in romaji input becomes its kana on the keystroke itself, so
# `o` is confirmed as `お` where every other letter is confirmed as `ｏ` would
# be. These five are the only letters that reach the board as kana.
VOWEL_KANA = {"あ": "a", "い": "i", "う": "u", "え": "e", "お": "o"}


def plain_character(character: str | None) -> str | None:
    """The ASCII character a confirmed IME one stands for; None for the rest.

    Full-width `！` to `～` sit a fixed 0xFEE0 above their ASCII twins.
    """
    if not character or len(character) != 1:
        return None
    if "！" <= character <= "～":
        return chr(ord(character) - 0xFEE0)
    return VOWEL_KANA.get(character)


class WideKeys:
    """Let a full-width letter work as the key it stands for.

    With a Japanese IME on, the terminal sends `ｒ` where the board expects
    `r`. That matches no binding, so every command read as dead — and the
    board is used beside sessions written in Japanese, which is exactly when
    the IME is on.
    """

    async def on_event(self, event: events.Event) -> None:
        if isinstance(event, events.Key):
            plain = plain_character(event.character)
            if plain:
                event = events.Key(_character_to_key(plain), plain)
        await super().on_event(event)


class BoardApp(WideKeys, App):
    TITLE = "Jira Board"
    # The default auto-focus takes the first focusable widget — a Column, not
    # a card — and can land after populate() focused the first card, stealing
    # it back. Cards are the only thing worth starting on.
    AUTO_FOCUS = "Card"
    # Textual's command palette lists its own commands, none of which are the
    # board's; all it does here is take a slot in the footer.
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Horizontal#columns { height: 1fr; }
    .column { width: 1fr; border: round $primary; margin: 0 1; padding: 0 1; }
    Card { border: round $surface-lighten-2; margin-bottom: 1; padding: 0 1; }
    Card:focus { border: round $accent; }
    Card.dragging { opacity: 0.6; }
    Card.pending { border: round $warning; }
    Card.hidden-card { opacity: 0.5; }
    Card.ghost-card { opacity: 0.5; border: round $surface; }
    .status-divider { margin-bottom: 1; text-align: center; }
    /* A folded column: the strip is all that shows, the cards wait unseen. */
    .column.collapsed { width: 5; padding: 0; overflow-y: hidden; color: $text-muted;
                        content-align: center top; }
    .column.collapsed:hover { border: round $accent; }
    .column.collapsed > Card, .column.collapsed > .status-divider { display: none; }
    ColumnMenu { align: left top; background: transparent; }
    #column-menu { height: auto; border: round $accent; background: $surface; }
    Preview { display: none; height: auto; max-height: 12; border: round $primary;
              margin: 0 1; padding: 0 1; }
    #picker { width: 60; height: auto; max-height: 20; border: thick $accent; background: $surface; padding: 1; }
    TransitionPicker { align: center middle; }
    PhaseLabelPicker { align: center middle; }
    /* The footer docks itself to the bottom; inside the bar it must not, or
       it leaves the arrows behind and covers the whole width again. */
    #footer-bar { dock: bottom; height: 1; }
    #footer-bar BoardFooter { dock: none; width: 1fr; }
    FooterArrow { width: 2; content-align: center middle;
                  background: $footer-background; color: $footer-foreground; }
    FooterArrow:hover { background: $accent; }
    """
    BINDINGS = [
        # First, so the way to the whole list is the one key that never falls
        # off the end of a narrow footer.
        Binding("question_mark", "toggle_keys", t("show_keys")),
        Binding("r", "refresh", t("refresh")),
        Binding("enter", "confirm_or_launch", t("confirm_or_launch")),
        Binding("escape", "cancel_move", t("cancel_or_unfocus"), show=False),
        Binding("o", "open_browser", t("open_browser")),
        Binding("t", "transition", t("transition_status")),
        Binding("l", "phase_label", t("phase_label")),
        Binding("c", "companion", t("companion")),
        Binding("v", "review", t("review_board")),
        Binding("p", "toggle_preview", t("toggle_preview")),
        Binding("h", "toggle_hidden", t("toggle_hidden")),
        Binding("L", "toggle_labels", t("toggle_labels")),
        Binding("x", "close_done_tabs", t("close_done_tabs")),
        # The keys past the right edge of a narrow footer, walked into view.
        # Off the footer itself: showing them would cost the room they buy.
        Binding("shift+right", "scroll_footer(1)", t("footer_right"), show=False),
        Binding("shift+left", "scroll_footer(-1)", t("footer_left"), show=False),
        Binding("down", "focus_next", t("next_card"), show=False),
        Binding("up", "focus_previous", t("prev_card"), show=False),
        Binding("q", "quit", t("quit")),
    ]

    def __init__(self):
        super().__init__()
        self.cfg = Config.load()
        self.jira = Jira(self.cfg)
        self.sessions = load_sessions()
        self.claude_sessions = load_claude_sessions()
        # `p` overrides the config default for the rest of the session, so a
        # config reload must not reach back in and undo it.
        self.preview_enabled = self.cfg.preview
        # The last search result and its off-board session ghosts, kept so `h`
        # can re-lay the board out without asking Jira again. False on start:
        # hidden cards stay hidden.
        self.issues: list[Issue] = []
        self.ghosts: list[Issue] = []
        self.show_hidden = False
        # Labels start on: they say which project a card belongs to, which is
        # what the eye wants first. `L` takes them all off when the board
        # should stay narrow.
        self.show_labels = True
        self._launching: set[str] = set()
        self._moving = False
        self._opening_companion = False
        self._swapping_review = False

    def compose(self) -> ComposeResult:
        yield Header()
        collapsed = load_collapsed()
        with Horizontal(id="columns"):
            for cat, title in CATEGORY_COLUMNS:
                yield Column(cat, title, cat in collapsed)
        with Preview(id="preview"):
            yield Static(id="preview-text")
        # Compact: the footer is one line and does not wrap, so on a narrow
        # board the last keys fall off the end. Dropping the padding fits
        # several more, and the arrows beside it reach the rest.
        with Horizontal(id="footer-bar"):
            yield FooterArrow("‹", id="footer-left")
            yield BoardFooter(compact=True)
            yield FooterArrow("›", id="footer-right")

    def on_mount(self) -> None:
        self.action_refresh()
        self.set_interval(5, self.update_badges)
        self.gather_companion()

    @work(thread=True)
    def gather_companion(self) -> None:
        """Have the companion beside the board from the start, wherever it was running.

        The tab is named and put first before anyone joins it: it is only
        done for a tab the board has to itself.
        """
        try:
            settle_own_tab()
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, t("settle_failed", error=e), severity="warning")
        try:
            moved = gather_beside_board()
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, t("gather_failed", error=e), severity="error")
            return
        if moved:
            self.call_from_thread(self.notify, t("companion_moved"))

    # ---- data loading

    def reload_config(self) -> None:
        """Pick up config.toml edits without restarting the board.

        This runs on every refresh, so a half-written or broken file must not
        take the board down: the previous settings stay in place and the error
        is reported instead.
        """
        language_before = LANG
        try:
            cfg = Config.load()
        except (Exception, SystemExit) as e:  # noqa: BLE001
            # SystemExit covers the file going missing mid-edit; Config.load
            # raises it rather than an ordinary exception.
            self.call_from_thread(self.notify, t("config_reload_failed", error=e),
                                  severity="error")
            return
        # The HTTP client bakes in the credentials, so it only needs rebuilding
        # when those change. Everything else is read from cfg on each use.
        if (cfg.site, cfg.email, cfg.api_token) != (
                self.cfg.site, self.cfg.email, self.cfg.api_token):
            previous, self.jira = self.jira, Jira(cfg)
            previous.http.close()
        else:
            self.jira.cfg = cfg
        self.cfg = cfg
        if LANG != language_before:
            # Key-binding descriptions were fixed at class-definition time and
            # the Accept-Language header at client-construction time.
            self.call_from_thread(self.notify, t("language_needs_restart"),
                                  severity="warning")

    @work(thread=True, exclusive=True)
    def action_refresh(self) -> None:
        self.reload_config()
        try:
            issues = self.jira.search()
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, t("fetch_failed", error=e), severity="error")
            return
        ghosts = session_ghosts(issues, load_sessions(), self.jira)
        self.call_from_thread(self.populate, issues, ghosts)

    def populate(self, issues: list[Issue], ghosts: list[Issue] | None = None) -> None:
        """Lay the board out. With ghosts None the previous ones are kept, so
        the `h` toggle can re-populate without refetching them."""
        self.issues = issues
        if ghosts is not None:
            self.ghosts = ghosts
        # Every card is about to be dropped and rebuilt, taking the focus with
        # it. Remember whose card had it: a confirmed move is followed by a
        # refresh, and the card the user was working on should not hand the
        # focus to whatever happens to sit top left.
        focused = self.focused.issue.key if isinstance(self.focused, Card) else ""
        ghost_keys = {i.key for i in self.ghosts}
        all_issues = list(issues) + self.ghosts
        # Deal the colours over the whole board, not one column: a label means
        # the same thing wherever its card has got to.
        styles = label_styles(name for i in all_issues
                              for name in issue_labels_of(i, self.cfg))
        for col in self.query(Column):
            col.remove_children()
            column_issues = [i for i in all_issues if i.category == col.category]
            hidden = {i.key for i in column_issues
                      if hidden_by_label(i, self.cfg.exclude_labels)}
            col.show_hidden_count(len(hidden))
            if not self.show_hidden:
                column_issues = [i for i in column_issues if i.key not in hidden]
            col.show_card_count(len(column_issues))
            groups = group_by_status(column_issues, self.cfg.status_order)
            for status, group in groups:
                # Every group gets its divider, single-status columns included:
                # the divider is where a card's status is read, so leaving it
                # out would hide the status of every card under it.
                col.mount(StatusDivider(status))
                for issue in sort_cards(group, self.cfg):
                    card = Card(issue, self.cfg.phase_labels,
                                board_priority_tag(self.cfg, issue),
                                self.cfg.issuetype_colors.get(issue.issuetype, ""),
                                [(name, styles[name])
                                 for name in issue_labels_of(issue, self.cfg)]
                                if self.show_labels else [])
                    if issue.key in hidden:
                        card.add_class("hidden-card")
                    if issue.key in ghost_keys:
                        card.add_class("ghost-card")
                    col.mount(card)
        self.focus_card(focused)
        # A focus set while the cards are still mounting is occasionally
        # dropped, so settle it again once the refresh has run — without
        # stealing a focus that did take.
        self.call_after_refresh(self.focus_card, focused, True)
        # Scrolling needs the sizes the layout has not worked out yet, so the
        # card is brought into view after the same refresh.
        self.call_after_refresh(self.show_card, focused)
        self.update_badges()

    def focus_card(self, key: str = "", only_if_unset: bool = False) -> None:
        """Focus `key`'s card, or the first one when it is not on the board.

        An issue can leave on the refresh that follows a move — completed and
        past the JQL window, say — so the first card remains the fallback.

        The settle pass asks for the focus only when it is not already on a
        card of this board. The card it was on has just been removed, and a
        focus left pointing at that one is no focus at all: the ring is on
        nothing the user can see.
        """
        cards = self.visible_cards()
        if only_if_unset and self.focused in cards:
            return
        wanted = next((c for c in cards if c.issue.key == key), None)
        if (card := wanted or next(iter(cards), None)) is not None:
            card.focus()

    def show_card(self, key: str = "") -> None:
        """Scroll `key`'s card into view, in its own column.

        A column keeps the scroll it had before the board was laid out again,
        so a card that moved to the top of a column scrolled halfway down
        holds the focus from off screen. The card is found by key rather than
        read off `self.focused`: between the rebuild and the focus settling,
        the focus sits on a Column.

        `scroll_visible` rather than scrolling the column here: the cards have
        no size yet on the refresh that mounts them, and asking the column to
        scroll to a card of no height does nothing. Textual's own call waits
        for the layout.
        """
        cards = self.visible_cards()
        card = next((c for c in cards if c.issue.key == key), None) \
            or next(iter(cards), None)
        if card is not None:
            card.scroll_visible(top=True, animate=False)

    def visible_cards(self) -> list[Card]:
        """The cards on show: a folded column's are mounted, but out of sight."""
        return [c for c in self.query(Card)
                if not (isinstance(c.parent, Column) and c.parent.collapsed)]

    # ---- folding columns

    def open_column_menu(self, column: Column, at: tuple[int, int]) -> None:
        def chosen(choice: str | None) -> None:
            if choice == "hide":
                self.set_column_collapsed(column.category, True)

        self.push_screen(ColumnMenu(at), chosen)

    def set_column_collapsed(self, category: str, collapsed: bool) -> None:
        """Fold a column down to its strip, or open it out again.

        Remembered on disk: a column folded because it is rarely read should
        not have to be folded again on every start.
        """
        column = next(c for c in self.query(Column) if c.category == category)
        if column.collapsed == collapsed:
            return
        if collapsed:
            # A move staged into this column would be confirmed unseen.
            for card in self.pending_cards():
                if card.pending_target == category:
                    self.cancel_move(card)
        column.set_collapsed(collapsed)
        save_collapsed(category, collapsed)
        if collapsed:
            # After the refresh: the menu that asked for this is still closing,
            # and the board gets its focus back only once it has.
            self.call_after_refresh(self.leave_folded_column)

    def leave_folded_column(self) -> None:
        """Take the focus out of a column that has just been folded.

        It is on one of the column's cards, now out of sight, or on the
        column itself: the click that opened the menu put it there.
        """
        focused = self.focused
        column = focused.parent if isinstance(focused, Card) else focused
        if isinstance(column, Column) and column.collapsed:
            self.focus_card()

    def action_toggle_hidden(self) -> None:
        """Reveal the label-hidden cards (dimmed, in place), and tuck them away.

        The column titles carry their count either way, so the hidden cards
        stay noticeable without being on the board.
        """
        if not self.cfg.exclude_labels:
            self.notify(t("no_exclude_labels"), severity="warning")
            return
        self.show_hidden = not self.show_hidden
        self.populate(self.issues)
        self.notify(t("hidden_shown" if self.show_hidden else "hidden_hidden"))

    def action_scroll_footer(self, direction: int) -> None:
        """Slide the footer along, the way a tab bar slides when tabs overflow.

        The footer is one line and does not wrap, so on a narrow board the
        last keys sit past the right edge. A screenful at a time: the keys are
        short, and stepping one cell would take all day.
        """
        self.query_one(BoardFooter).scroll_relative(x=direction * 10, animate=False)

    def action_toggle_keys(self) -> None:
        """Open the panel listing every key, and close it with the same `?`.

        Textual gives the panel a show action and a hide action but no toggle,
        and Esc is spoken for here: it cancels the staged moves.
        """
        if self.query(HelpPanel):
            self.action_hide_help_panel()
        else:
            self.action_show_help_panel()

    def action_toggle_labels(self) -> None:
        """Put every issue label on the cards, and take them all off again.

        One switch for the lot: the labels are there to tell projects apart,
        and picking which ones show would be another thing to configure.
        """
        self.show_labels = not self.show_labels
        self.populate(self.issues)
        self.notify(t("labels_shown" if self.show_labels else "labels_hidden"))

    def done_tab_rows(self) -> list[tuple[str, str]]:
        """The tabs of done issues, in the board's workspace. Blocks: herdr + Jira."""
        try:
            tabs = find_key(herdr("tab", "list"), "tabs") or []
            panes = find_key(herdr("pane", "list"), "panes") or []
        except (subprocess.CalledProcessError, OSError):
            return []
        # The board already knows the issues it drew, ghosts included; only a
        # tab whose issue left the board entirely costs a request.
        known: dict[str, str | None] = {i.key: i.category
                                        for i in [*self.issues, *self.ghosts]}

        def category_of(key: str) -> str | None:
            if key not in known:
                try:
                    issue = self.jira.issue(key)
                except Exception:  # noqa: BLE001
                    issue = None
                known[key] = issue.category if issue else None
            return known[key]

        board_tab = os.environ.get("HERDR_TAB_ID") or ""
        return done_issue_tabs(tabs, self.sessions, panes, category_of,
                               workspace=board_tab.split(":")[0], skip_tab=board_tab)

    @work(group="close-tabs")
    async def action_close_done_tabs(self) -> None:
        """Close the tabs whose issue is done, once the user has seen the list."""
        rows = await asyncio.to_thread(self.done_tab_rows)
        if not rows:
            self.notify(t("no_done_tabs"))
            return
        if not await self.push_screen_wait(CloseTabsConfirm(rows)):
            return
        closed = await asyncio.to_thread(close_tabs, [tab_id for tab_id, _ in rows])
        self.notify(t("closed_tabs", ok=closed, total=len(rows)))
        # The ghosts of the closed tabs go with them.
        self.action_refresh()

    @work(thread=True, exclusive=True, group="badges")
    def update_badges(self) -> None:
        statuses = agent_statuses()
        # Re-read the state files on every tick, so sessions another board
        # launched (or dropped) since ours started show up here too.
        sessions = load_sessions()
        # herdr calls block, so the tab labels sync here in the worker thread.
        sync_tab_labels(statuses, sessions)
        self.call_from_thread(self.apply_badges, statuses,
                              sessions, load_claude_sessions())

    def apply_badges(self, statuses: dict[str, str] | None,
                     sessions: dict[str, str], claude_sessions: dict[str, str]) -> None:
        self.sessions = sessions
        self.claude_sessions = claude_sessions
        # With statuses None (herdr unreachable) the badges keep their last
        # known state instead of flashing off.
        if statuses is not None:
            for card in self.query(Card):
                agent = self.sessions.get(card.issue.key)
                new = statuses.get(agent) if agent else None
                if new != card.agent_status:
                    card.agent_status = new
                    card.render_card()
        # The badge poll doubles as the preview's refresh tick, so the last
        # reply keeps up while the focused card's session is working.
        self.refresh_preview()

    # ---- session preview

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        self.refresh_preview()

    def action_toggle_preview(self) -> None:
        """Turn the session preview off (and on again).

        Off, the board is nothing but its columns — worth having when the
        cards themselves are what you want on screen.
        """
        self.preview_enabled = not self.preview_enabled
        self.refresh_preview()
        self.notify(t("preview_enabled" if self.preview_enabled else "preview_disabled"))

    def refresh_preview(self) -> None:
        """Show the focused card's last session reply, or hide the pane."""
        card = self.focused_card()
        session = self.claude_sessions.get(card.issue.key, "") if card else ""
        if not self.preview_enabled or not session:
            self.query_one(Preview).display = False
            return
        self.load_preview(card.issue.key, session)

    @work(thread=True, exclusive=True, group="preview")
    def load_preview(self, key: str, session_id: str) -> None:
        path = transcript_path(session_id)
        text = last_assistant_text(path) if path else ""
        self.call_from_thread(self.show_preview, key, text)

    def show_preview(self, key: str, text: str) -> None:
        card = self.focused_card()
        if not card or card.issue.key != key:
            return  # focus moved on; the current card's own load owns the pane
        preview = self.query_one(Preview)
        # The reply is read in a worker, so the preview can have been turned
        # off while this one was still loading.
        if not text or not self.preview_enabled:
            preview.display = False
            return
        preview.border_title = t("preview_title", key=key)
        self.query_one("#preview-text", Static).update(
            Text(clip_description(text, PREVIEW_LIMIT)))
        preview.display = True

    # ---- card movement / transitions

    def focused_card(self) -> Card | None:
        return self.focused if isinstance(self.focused, Card) else None

    def action_move(self, direction: int) -> None:
        card = self.focused_card()
        if not card:
            return
        cats = [c for c, _ in CATEGORY_COLUMNS]
        current = card.pending_target or card.issue.category
        idx = cats.index(current) + direction
        if not 0 <= idx < len(cats):
            return
        if cats[idx] == card.issue.category:
            self.cancel_move(card)
        else:
            self.stage_move(card, cats[idx])

    # ---- pending move (move visually only; Enter confirms, Esc cancels)

    def stage_move(self, card: Card, target_category: str) -> None:
        # Staged moves accumulate: cards are moved one at a time and confirmed together.
        # The card goes above the column's first divider: its status has not
        # changed yet, so it belongs under none of them, and the top is where
        # the user can still see what they just moved.
        self.set_column_collapsed(target_category, False)
        self.mount_card_in(card, target_category, at_top=True)
        card.pending_target = target_category
        card.add_class("pending")
        card.render_card()

    def cancel_move(self, card: Card | None = None) -> None:
        card = card or self.focused_card()
        if not card or not card.pending_target:
            return
        self.mount_card_in(card, card.issue.category)
        card.pending_target = None
        card.remove_class("pending")
        card.render_card()

    def pending_cards(self) -> list[Card]:
        """Cards with a staged move, in board order (left column first)."""
        return [card for card in self.query(Card) if card.pending_target]

    def action_cancel_move(self) -> None:
        if pending := self.pending_cards():
            for card in pending:
                self.cancel_move(card)
        elif self.focused_card():
            self.set_focus(None)
            self.refresh_preview()

    def mount_card_in(self, card: Card, category: str, at_top: bool = False) -> None:
        column = next(c for c in self.query(Column) if c.category == category)
        # Only the card the user is on keeps the focus; re-mounting the others
        # (confirming or cancelling several staged moves) must not steal it.
        had_focus = card.has_focus

        async def _move() -> None:
            await card.remove()
            # `before` needs a child to sit in front of; an empty column has none.
            await column.mount(card, before=0 if at_top and column.children else None)
            if had_focus and column.collapsed:
                # A cancelled move took the card back into a folded column.
                self.focus_card()
            elif had_focus:
                card.focus()

        self.run_worker(_move(), exclusive=False)

    def action_confirm_or_launch(self) -> None:
        if pending := self.pending_cards():
            if self._moving:
                self.notify(t("confirming"))
                return
            # Set here, not in the worker: a second Enter can arrive before the
            # worker's first line runs.
            self._moving = True
            self.run_moves(pending)
        elif self.focused_card():
            self.action_launch()

    @work(group="moves")
    async def run_moves(self, cards: list[Card]) -> None:
        """Confirm the staged moves one card at a time, pickers included."""
        moved = False
        try:
            for card in cards:
                # A card can lose its staged move while an earlier picker is open.
                if card.pending_target and await self.run_move(card, card.pending_target):
                    moved = True
        finally:
            self._moving = False
        if moved:
            self.action_refresh()

    async def run_move(self, card: Card, target_category: str) -> bool:
        """Run one card's transition. Cancels its staged move and returns False on failure."""
        key = card.issue.key
        try:
            # httpx is synchronous; keep it off the event loop so the board stays live.
            transitions = await asyncio.to_thread(self.jira.transitions, key)
        except Exception as e:  # noqa: BLE001
            self.notify(t("transitions_failed", error=e), severity="error")
            self.cancel_move(card)
            return False
        candidates = transitions_to_category(transitions, target_category)
        if not candidates:
            self.notify(t("no_transition", key=key), severity="warning")
            self.cancel_move(card)
            return False
        if len(candidates) == 1:
            transition_id = candidates[0]["id"]
        else:
            transition_id = await self.push_screen_wait(TransitionPicker(card.issue, candidates))
            if not transition_id:
                self.cancel_move(card)
                return False
        try:
            await asyncio.to_thread(self.jira.do_transition, key, transition_id)
        except Exception as e:  # noqa: BLE001
            self.notify(t("transition_failed", key=key, error=e), severity="error")
            self.cancel_move(card)
            return False
        self.notify(t("moved", key=key))
        chosen = next(tr for tr in candidates if tr["id"] == transition_id)
        await self.apply_status_labels(card.issue, chosen["to"]["name"])
        return True

    def action_transition(self) -> None:
        """Change the focused card's status without leaving its column.

        The arrow keys only reach another column's statuses; this covers
        moves inside one category (e.g. In Progress -> In Review).
        """
        if card := self.focused_card():
            self.run_transition(card)

    @work(group="moves", exclusive=True)
    async def run_transition(self, card: Card) -> None:
        key = card.issue.key
        try:
            transitions = await asyncio.to_thread(self.jira.transitions, key)
        except Exception as e:  # noqa: BLE001
            self.notify(t("transitions_failed", error=e), severity="error")
            return
        if not transitions:
            self.notify(t("no_transitions", key=key), severity="warning")
            return
        # Always ask, even with a single candidate: unlike an arrow-key move
        # the user has not said where the card should go yet.
        transition_id = await self.push_screen_wait(TransitionPicker(card.issue, transitions))
        if not transition_id:
            return
        try:
            await asyncio.to_thread(self.jira.do_transition, key, transition_id)
        except Exception as e:  # noqa: BLE001
            self.notify(t("transition_failed", key=key, error=e), severity="error")
            return
        self.notify(t("transitioned", key=key))
        chosen = next(tr for tr in transitions if tr["id"] == transition_id)
        await self.apply_status_labels(card.issue, chosen["to"]["name"])
        self.action_refresh()

    async def apply_status_labels(self, issue: Issue, to_status: str) -> None:
        """Apply the config's `status_labels` rules after a transition.

        The transition itself has already succeeded, so a failure here is
        reported and swallowed rather than undoing anything.
        """
        add, remove = status_label_changes(self.cfg, issue.labels, to_status)
        if not add and not remove:
            return
        try:
            await asyncio.to_thread(self.jira.update_labels, issue.key, add, remove)
        except Exception as e:  # noqa: BLE001
            self.notify(t("status_labels_failed", key=issue.key, error=e), severity="error")
            return
        changes = ", ".join([f"+{n}" for n in add] + [f"-{n}" for n in remove])
        self.notify(t("status_labels_applied", key=issue.key, changes=changes))

    # ---- phase labels

    def action_phase_label(self) -> None:
        """Put a phase label on the focused card, or take it off.

        Phases that are not worth a workflow status of their own (and that would
        have to be added to every project's workflow separately) live here
        instead: a label is site-wide, so one name works across projects.
        """
        if not self.cfg.phase_labels:
            self.notify(t("no_phase_labels"), severity="warning")
            return
        if card := self.focused_card():
            self.run_phase_label(card)

    @work(group="moves", exclusive=True)
    async def run_phase_label(self, card: Card) -> None:
        key = card.issue.key
        ticked = await self.push_screen_wait(
            PhaseLabelPicker(card.issue, self.cfg.phase_labels))
        if ticked is None:  # cancelled; an empty set means "take them all off"
            return
        known = {p.label for p in self.cfg.phase_labels}
        before = {name for name in card.issue.labels if name in known}
        add, remove = sorted(ticked - before), sorted(before - ticked)
        if not add and not remove:
            self.notify(t("phase_labels_unchanged", key=key))
            return
        try:
            await asyncio.to_thread(self.jira.update_labels, key, add, remove)
        except Exception as e:  # noqa: BLE001
            self.notify(t("phase_label_failed", key=key, error=e), severity="error")
            return
        self.notify(t("phase_labels_applied", key=key,
                      changes=describe_label_changes(add, remove, self.cfg.phase_labels)))
        # Refreshing re-sorts the column, which is the point of the label.
        self.action_refresh()

    # ---- companion session

    def action_companion(self) -> None:
        """Open (or go to) the session the launched ones inherit from."""
        if self._opening_companion:
            self.notify(t("companion_opening"))
            return
        self._opening_companion = True
        self.run_companion()

    @work(thread=True)
    def run_companion(self) -> None:
        try:
            if pane := companion_pane():
                # The companion belongs beside the board. One still running
                # in another tab — the board was closed and opened again
                # somewhere else — is brought over, session and all, rather
                # than left where the board would have to be taken to it.
                if not self.in_own_tab(pane) and bring_beside_board(pane["pane_id"]):
                    self.call_from_thread(self.notify, t("companion_moved"))
                self.focus_pane(pane["pane_id"])
                return
            self.call_from_thread(self.notify, t("companion_opening"))
            resumed = open_companion()
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, t("companion_failed", error=e), severity="error")
            return
        finally:
            self._opening_companion = False
        self.call_from_thread(
            self.notify, t("companion_resumed") if resumed else t("companion_opened"))

    # ---- review board

    def action_review(self) -> None:
        """Swap the pane beside the board between companion and review board.

        herdr cannot stack panes, so the two take turns in the one place next
        to the board. Nothing is lost either way: the companion's pane is
        moved, not closed, and the review board holds no state of its own.
        """
        if self._swapping_review:
            self.notify(t("review_swapping"))
            return
        self._swapping_review = True
        self.run_review()

    @work(thread=True)
    def run_review(self) -> None:
        try:
            if pane := review_pane():
                # Closing it leaves the board and the companion side by side,
                # which is where they were before: nothing to rebuild.
                herdr("pane", "close", pane)
                message = t("review_closed")
            else:
                # The review board has to be split off a tab holding only the
                # board, or it lands under the board alone instead of across
                # the tab. So the companion steps out and comes back after.
                companion = companion_pane()
                beside = bool(companion) and self.in_own_tab(companion)
                open_review_across(companion["pane_id"] if beside else "")
                message = t("review_opened")
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, t("review_failed", error=e), severity="error")
            return
        finally:
            self._swapping_review = False
        self.call_from_thread(self.notify, message)

    @staticmethod
    def in_own_tab(pane: dict[str, str]) -> bool:
        """Whether a pane sits in the board's tab, so closing it is the board's to do."""
        tab_id = os.environ.get("HERDR_TAB_ID") or ""
        return bool(tab_id) and pane.get("tab_id") == tab_id

    def focus_pane(self, pane_id: str) -> None:
        try:
            herdr("agent", "focus", pane_id)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(
                self.notify, t("companion_focus_failed", error=e), severity="error")

    # ---- session launch / misc

    def action_launch(self) -> None:
        card = self.focused_card()
        if not card:
            return
        key = card.issue.key
        if key in self._launching:
            self.notify(t("launching_already", key=key))
            return
        pane = self.sessions.get(key)
        statuses = agent_statuses()
        # Drop the mapping only when the answer positively lacks the pane. A
        # None answer (the herdr call failed) proves nothing about the pane.
        if pane and statuses is not None and pane not in statuses:
            self.sessions = update_map(SESSIONS_PATH, drop_keys=(key,))
            pane = None
        if not pane and (pane := find_session_pane(key)):
            # Re-associate if the mapping was lost but the issue's agent is alive
            self.sessions = update_map(SESSIONS_PATH, {key: pane})
        if pane:
            self.focus_session(key, pane)
            return
        self._launching.add(key)
        self.notify(t("launching", key=key))
        self.run_launch(card.issue)

    @work(thread=True)
    def focus_session(self, key: str, pane: str) -> None:
        """Focus an existing session's tab.

        Nothing is sent to the agent — the board's preview pane already shows
        its last reply — so going back to a session never interrupts it and
        never costs it a turn.
        """
        try:
            pane_info = herdr("pane", "get", pane)
            tab_id = find_key(pane_info, "tab_id")
            if not tab_id:
                raise RuntimeError(t("no_tab_id", pane=pane))
            herdr("tab", "focus", str(tab_id))
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(
                self.notify, t("focus_failed", key=key, error=e), severity="error")
            return
        # Keep the recorded Claude session current (and backfill sessions
        # launched before it was recorded), so a relaunch can resume it.
        if session := (find_key(pane_info, "agent_session") or {}).get("value"):
            self.record_claude_session(key, str(session))

    @work(thread=True)
    def run_launch(self, issue: Issue) -> None:
        try:
            # The description is a nice-to-have for the prompt; never let
            # fetching it block the launch.
            description = self.jira.description(issue.key)
        except Exception:  # noqa: BLE001
            description = ""
        try:
            pane, session, resumed, sent = launch_claude(
                issue, self.cfg, description, self.claude_sessions.get(issue.key, ""))
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, t("launch_failed", error=e), severity="error")
            return
        finally:
            self._launching.discard(issue.key)
        self.sessions = update_map(SESSIONS_PATH, {issue.key: pane})
        if session:
            self.record_claude_session(issue.key, session)
        if sent:
            self.call_from_thread(
                self.notify, t("resumed" if resumed else "launched", key=issue.key))
        else:
            self.call_from_thread(
                self.notify, t("trust_unanswered", key=issue.key), severity="warning")
        self.update_badges()

    def record_claude_session(self, key: str, session_id: str) -> None:
        """Remember the issue's Claude session so a later launch can resume it."""
        if self.claude_sessions.get(key) != session_id:
            self.claude_sessions = update_map(CLAUDE_SESSIONS_PATH, {key: session_id})

    def action_open_browser(self) -> None:
        card = self.focused_card()
        if card:
            open_url(f"{self.cfg.site}/browse/{card.issue.key}")


# ---------------------------------------------------------------- dump (no TUI)

def badge_of(issue: Issue, statuses: dict[str, str], sessions: dict[str, str]) -> str:
    """Agent status for the issue's session, or "" when it has none."""
    pane = sessions.get(issue.key)
    return statuses.get(pane, "") if pane else ""


def dump_text(cfg: Config, issues: list[Issue], statuses: dict[str, str],
              sessions: dict[str, str]) -> str:
    """The board as plain text, for reading outside the TUI (`--dump`)."""
    lines = [f"JQL: {cfg.jql}", f"exclude_statuses: {cfg.exclude_statuses}",
             f"exclude_issuetypes: {cfg.exclude_issuetypes}",
             f"exclude_labels: {cfg.exclude_labels}"]
    for cat, title in CATEGORY_COLUMNS:
        column = [i for i in issues if i.category == cat]
        # Like the TUI: label-hidden issues are left out but stay countable
        # (their keys are in the JSON dump).
        hidden = [i for i in column if hidden_by_label(i, cfg.exclude_labels)]
        column = [i for i in column if i not in hidden]
        suffix = f", hidden {len(hidden)}" if hidden else ""
        lines.append(f"\n== {title} ({len(column)}{suffix}) ==")
        for issue in column:
            prio = f" {label}" if (label := board_priority_label(cfg, issue)) else ""
            badge = f" <{status}>" if (status := badge_of(issue, statuses, sessions)) else ""
            badge += "".join(f" <{p.display}>"
                             for p in phase_labels_of(issue, cfg.phase_labels))
            lines.append(
                f"  {issue.key}{prio} [{issue.status}]{badge} ({issue.issuetype}, "
                f"{t('created_label')} {issue.created or '-'}, "
                f"{t('due_label')} {issue.duedate or '-'}) {issue.summary}")
            lines.append(f"    {cfg.site}/browse/{issue.key}")
    return "\n".join(lines)


def dump_json(cfg: Config, issues: list[Issue], statuses: dict[str, str],
              sessions: dict[str, str]) -> str:
    """The same board as machine-readable JSON (`--dump --json`)."""
    columns = [
        {"category": cat, "title": title,
         "issues": [{"key": i.key, "summary": i.summary, "status": i.status,
                     "issuetype": i.issuetype, "created": i.created, "duedate": i.duedate,
                     "agent_status": badge_of(i, statuses, sessions) or None,
                     "phase_labels": [p.display for p in phase_labels_of(i, cfg.phase_labels)],
                     "priority": i.priority or None,
                     "epic": {"key": i.epic_key, "name": i.epic_name} if i.epic_key else None,
                     "board_priority": board_priority_label(cfg, i) or None,
                     "hidden": hidden_by_label(i, cfg.exclude_labels),
                     "url": f"{cfg.site}/browse/{i.key}"}
                    for i in issues if i.category == cat]}
        for cat, title in CATEGORY_COLUMNS
    ]
    return json.dumps({"jql": cfg.jql, "exclude_statuses": cfg.exclude_statuses,
                       "exclude_issuetypes": cfg.exclude_issuetypes,
                       "exclude_labels": cfg.exclude_labels,
                       "columns": columns}, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    if "--check" in sys.argv:
        Config.load()
        print("config OK")
        sys.exit(0)
    if "--open-tab-issue" in sys.argv:
        sys.exit(open_tab_issue())
    if "--open-board" in sys.argv:
        sys.exit(open_board())
    if "--dump" in sys.argv:
        cfg = Config.load()
        issues = Jira(cfg).search()
        # agent_statuses() returns None when herdr is unreachable (e.g. run from
        # a plain shell), which just leaves the badges off.
        render = dump_json if "--json" in sys.argv else dump_text
        print(render(cfg, issues, agent_statuses() or {}, load_sessions()))
        sys.exit(0)
    BoardApp().run()
