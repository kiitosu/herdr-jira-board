# herdr-jira-board

A [herdr](https://herdr.dev) plugin that shows your Jira board as a kanban TUI
inside herdr, and launches a [Claude Code](https://claude.com/claude-code)
session for any card — with live session status badges on the board.

日本語版は [README.ja.md](README.ja.md) を参照してください。

![demo](demo/demo.gif)

The board top left, its companion session top right, the review board
across the bottom — one herdr tab. The companion is a Claude session that
reads the board and the sessions it started, so you can ask how an issue is
going without opening each one. The review board lists the merge requests you
wrote and the ones you commented on, opens them into their threads,
has a team of Claude agents look into them, a teammate to each thread, and
hands what you decide there to the session that already has the work.

![the board, the companion session and the review board](demo/screen.png)

## Features

- Issues fetched by JQL, shown in three status-category columns
  (To Do / In Progress / Done) — works across projects with custom workflows.
  By default the board shows your open issues plus issues completed within
  the last 7 days (older Done cards drop off automatically; customizable
  via the `jql` config option)
- Each card names its issue type, so a bug, an improvement and a new feature
  are told apart without opening the ticket. `issuetype_colors` gives a type
  its own colour; a type left out stays dim, which keeps the everyday "Task"
  quiet while bugs stand out
- Move cards with drag & drop or `←` `→` keys, then confirm with `Enter`
  to run the Jira transition (a picker appears when several transitions apply).
  Staged moves pile up, so several cards can be moved one at a time and
  confirmed together. `t` changes a card's status through any transition,
  including those that stay in the same column (e.g. In Progress → In Review)
- `Enter` on a card launches a Claude Code session for that issue in a new
  herdr tab, injecting `JIRA_ISSUE_KEY` and an initial prompt with the issue
  summary, status, due date, description and URL. The board's companion
  session (`c`) hands its transcript
  over, so the new session picks up what you already discussed
  ([details](#the-companion-session))
- Focusing a card previews its session's **last reply** at the bottom of the
  board, read straight from the transcript — nothing is sent to the session,
  and you don't have to keep the state of every parallel issue in your head
  ([details](#the-session-preview)). `Enter` on a card that already has a
  session goes to its tab; `p` turns the preview off when the columns alone
  are what you want (`preview` config option for the starting state)
- Cards are grouped per status under a divider (`── In Review ──`), in every
  column — a column with a single status gets one too, so a card's status is
  always the divider right above it; the order is configurable
  (`status_order`)
- **Phase labels** (`l`) mark a stage that does not deserve a workflow status
  of its own — "verifying the effect after release", say. A Jira label is
  site-wide, so one name works across every project without touching a
  workflow; labelled cards show the label and sort to the top of their status
  group ([details](#phase-labels))
- **Board priority** (`board_priority`) ranks cards by their parent epic and
  Jira priority through an ordered rule list — an ST blocker above a UAT
  blocker above any other ST issue. Ranked cards show `P1`/`P2`/… and sort to
  the top of their status group ([details](#board-priority))
- **Status-linked labels** (`status_labels`) add and shed labels on their own
  when a transition run from the board lands on a status — put "needs
  verifying" on whatever reaches review, shed the board's other labels on
  Done ([details](#status-linked-labels))
- **Hidden-but-noticeable cards** (`exclude_labels`): a card carrying a listed
  label ("won't do", say) leaves the board, but its column title keeps the
  count and `h` reveals the hidden cards dimmed, in place
- **Session ghosts**: an issue that drops out of the JQL while its session tab
  lives on — completed and aged off, reassigned — comes back as a dimmed card,
  so `Enter` (go to the tab) and `o` (open in the browser) keep working; close
  the tab and the ghost goes with it
- Session status badges (working / blocked / idle / done) on each card,
  refreshed every 5 seconds via `herdr agent list`
- Each card shows its created date and due date; overdue is red, due within
  3 days yellow. `card_dates` chooses which of created, start and due appear
- `bin/jira-board --dump` prints the same board as text (or JSON) without the
  TUI, and an optional Claude Code skill lets Claude read it — see
  [Reading the board from Claude](#reading-the-board-from-claude)
- Tab actions: open the Jira issue behind the current tab in the browser —
  the session keeps pointing at its issue even after the card left the board
  (completed and aged off, reassigned, hidden) — and close other tabs / tabs
  to the right
- UI in English or Japanese — follows your system locale, can be overridden

## Requirements

- herdr >= 0.7.5 (macOS / Linux)
- Python 3.11+ **or** [uv](https://docs.astral.sh/uv/)
- A Jira Cloud account and an API token

## Install

```
herdr plugin install kiitosu/herdr-jira-board
```

That's it — the install step prepares the Python environment automatically
(uses uv when available, otherwise creates a private virtualenv).

## Configuration

1. Create an API token at
   https://id.atlassian.com/manage-profile/security/api-tokens
   (choose the classic "Create API token", not "with scopes").
2. Copy [config.toml.example](config.toml.example) to the plugin config
   directory and edit it:

```
cp config.toml.example "$(herdr plugin config-dir jira-board)/config.toml"
```

Minimal config:

```toml
site = "https://your-site.atlassian.net"
email = "you@example.com"
api_token = "<your API token>"
```

See the comments in `config.toml.example` for all options
(`api_token_cmd`, `jql`, `exclude_statuses`, `exclude_issuetypes`,
`exclude_labels`, `status_order`, `phase_labels`, `board_priority`,
`status_labels`, `language`, `preview`, `card_dates`, `start_date_field`,
`[project_dirs]`).

## Usage

Open the board from inside herdr:

```
herdr plugin pane open --plugin jira-board --entrypoint board
```

Recommended: bind it to a key in `~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "prefix+k"
type = "plugin_action"
command = "jira-board.open-board"
description = "Open Jira board"

[[keys.command]]
key = "prefix+x"
type = "plugin_action"
command = "jira-board.close-right-tabs"
description = "Close tabs to the right"

[[keys.command]]
key = "prefix+shift+x"
type = "plugin_action"
command = "jira-board.close-other-tabs"
description = "Close other tabs"

[[keys.command]]
key = "prefix+i"
type = "plugin_action"
command = "jira-board.open-issue"
description = "Open the tab's Jira issue"
```

`jira-board.open-board` keeps to one board a workspace: when a board is already
running there, the key goes to it instead of opening a second. A board that
starts in a tab of its own names that tab `Jira Board` and moves it to the
front, so the board is always the first tab under the same name. (The plain
`herdr plugin pane open` command above opens another board every time.)

`jira-board.open-issue` opens the Jira issue behind the current tab — any
tab, also via `herdr plugin action invoke open-issue --plugin jira-board`
(herdr's context menus list only built-ins, so a key binding or the CLI is
how this action runs). The key is taken from the board's session
records, from the `JIRA_ISSUE_KEY` a launch put into the tab's environment,
or from an issue key in the tab label, in that order — so it still works when
the issue has no card any more (completed and aged off, reassigned, hidden)
and when the board itself is closed.

### Keys

| Key | Action |
| --- | --- |
| `↑` `↓` | Focus previous / next card |
| `←` `→` | Stage a move to the adjacent column |
| `Enter` | Confirm every staged move, or launch a Claude session for the card (go to its tab when it is already running) |
| `Esc` | Cancel every staged move / unfocus |
| `r` | Refresh the board |
| `o` | Open the issue in the browser |
| `t` | Change the card's status (picker with every transition, same-column ones included) |
| `l` | Edit the card's phase labels (space ticks, enter applies) |
| `c` | Open the companion session beside the board, or jump to it — one still running in another tab is moved beside the board first |
| `v` | Swap the pane beside the board between the companion and the [review board](#review-board) |
| `p` | Turn the session preview off / on |
| `h` | Reveal the label-hidden cards (dimmed) / hide them again |
| `L` | Take the issues' own Jira labels off the cards, and put them all back |
| `?` | List every key in a panel — the footer is one line and drops the last ones on a narrow board |
| `Shift`+`←` `→` | Slide the footer along to read the keys past its right edge |

The `‹` `›` at the footer's ends slide it too, and so does the mouse wheel
anywhere over it.
| `x` | Close the tabs whose issue is done (names them first; `Enter` closes, `Esc` cancels) |
| `q` | Quit |

Cards can also be dragged between columns with the mouse; drops are staged the
same way and confirmed with `Enter`.

Click a column's title and pick **Hide this column** to fold it down to a strip
showing its title and card count; the other columns take the room. Click the
strip to open it again. The board remembers which columns are folded, and a
card moved into a folded column opens it.

Staging is per card and cumulative: stage as many cards as you like — each one
to its own column — and `Enter` runs them all, one after another. A card whose
move needs a transition picker asks for it when its turn comes; a card whose
transition fails goes back to its original column and the rest still run.
`←` `→` back to a card's own column takes that single card out of the batch.

### Phase labels

Some stages are not worth a workflow status: "the MR is merged, now watch
whether it actually helped" is one. Adding a status for it means editing every
project's workflow, and that is a Jira admin's job — while a Jira label is
shared across the whole site, so one name covers every project and anyone can
put it on.

Declare the labels you want the board to manage:

```toml
[[phase_labels]]
label = "jb_verifying"     # the label as it exists in Jira
display = "verifying"      # what the card shows

[[phase_labels]]
label = "jb_waiting"
display = "waiting"
```

`l` on a card opens a picker of these labels, ticked to match what the card
already carries. `space` ticks and unticks, `enter` applies every change at
once and `esc` throws them away. Only the labels you edited change — labels
other people put on the issue are left alone, and the whole picker's worth of
changes costs a single request.

Cards carrying a phase label sort to the top of their status group, in the
order the labels are declared, and show `display` next to the status. This is
independent of `status_order`: the status groups stay where they are and the
labels only reorder cards inside one of them.

Namespace the labels (`jb_…` above) — Jira labels are shared with every other
project on the site, so a bare `verifying` would show up in everyone's
autocomplete. Only `display` reaches the card, so the prefix costs no width.
A plain string entry is also accepted (`phase_labels = ["verifying"]`) when you
don't need a separate display name.

### Board priority

Which card to pick up next rarely follows one field: it is "a blocker in the
ST epic first, then a UAT blocker, then anything else in ST" — orderings no
single epic-then-priority comparison can express. `board_priority` is an
ordered rule list; a card gets the rank of the first rule it matches:

```toml
[[board_priority]]
epic = "ST test"
priority = "Blocker"

[[board_priority]]
epic = "UAT test"
priority = "Blocker"

[[board_priority]]
epic = "ST test"            # any remaining ST issue, whatever its priority
```

`epic` names the card's parent epic — by key (exact) or by a piece of its
name, so `"ST test"` matches the epic "ST test (bug filing)"; omit it to match
any epic. `priority` is the Jira priority name; omit it for "regardless of
priority". A rule with neither would swallow every card and is ignored.

Ranked cards show a marker — `P1`/`P2`/… by position, or the rule's `display`
— colored red for the top two rungs and yellow for the next two, like the due
dates. Inside a status group they sort by rank, ahead of the phase labels
(the rank answers "which do I pick up", so it wins); cards matching no rule
keep their usual place after the ranked ones. `--dump` prints the marker and
`--dump --json` carries `priority`, `epic` and `board_priority` per issue.

### Status-linked labels

Some label changes should just happen: whatever reaches review needs the
"verify the effect later" label, and a card leaving the board through Done
should drop the board's bookkeeping labels. `status_labels` declares those
changes, and the board applies them whenever a transition it runs lands on
the named status:

```toml
[[status_labels]]
status = "In Review"
add = ["jb_verifying"]

[[status_labels]]
status = "Done"
remove_except = ["jb_verifying"]
```

`add` puts labels on. `remove` takes the listed ones off. `remove_except` is
the "everything but" form: it takes off every label the config mentions —
the `phase_labels` declarations plus the labels in `status_labels` rules —
other than the listed ones. Labels other people put on the issue are never
touched. Statuses compare case-insensitively, changes for one issue land in
a single request, and the labels involved don't have to be phase labels
(though the card only displays the ones that are).

Two contradictions are rejected whole rather than half-applied: a rule
carrying both `remove` and `remove_except`, and a rule adding and removing
the same label. Across the rules for one status, an added label is never
removed.

The rules fire only for transitions run from the board (`←` `→` + `Enter`,
or `t`). A status changed in the Jira web UI doesn't trigger them — rules
that must hold everywhere are what Jira's own automation is for.

### The companion session

`c` opens a Claude Code session in a pane beside the board — the one you think
out loud in, while the sessions launched from cards do the implementation. Press
`c` again to jump to it.

The board records its Claude session id, so once its pane (or the board itself)
is closed, `c` brings the same conversation back through
`claude --resume <session-id>`. A session Claude no longer knows — one that was
closed before anything was said in it, for instance — is replaced by a fresh one.

A companion still running in another tab — the board was closed and opened
again somewhere else — is moved beside the new board as that board starts, with
its session untouched. The review board that sat with it is closed there and
opened again under the new board. `c` moves a companion in another tab the
same way.

### Handing over to a launched session

When you launch a session with `Enter`, the board appends the transcript paths of
the sessions it is linked to — the companion wherever it sits, plus any other
Claude pane in the board's own herdr tab (found through `HERDR_TAB_ID` and
`herdr pane list`) — to the initial prompt. The new session is told to grep those
transcripts for the issue key and read only what matches, so what you already
worked out carries over instead of being retyped.

Transcripts are located by session id under
`${CLAUDE_CONFIG_DIR:-~/.claude}/projects/*/<session-id>.jsonl`. A session that
has no transcript yet (nothing said in it) is skipped, and with nothing linked
the prompt is unchanged.

### The session preview

Focusing a card that has a session previews that session's **last reply** at
the bottom of the board. The point is to keep the state of parallel issues out
of your head: coming back to a card shows you where it stands.

The reply is read straight from the transcript
(`${CLAUDE_CONFIG_DIR:-~/.claude}/projects/*/<session-id>.jsonl`). **Nothing is
sent to the session**, so checking on it never costs it a turn and never
interrupts work in progress. The preview refreshes on the same 5-second tick as
the status badges, so a working session's latest report keeps up.

Cards without a session, and sessions with no reply yet, show no preview.

`p` turns the preview off, leaving the board to its columns alone, and on
again. Set `preview = false` in the config to have it start off.

## Review board

A second board, in its own tab: the merge requests you wrote and the ones you
commented on, and what a teammate per open thread has made of each of them.

```
herdr plugin pane open --plugin jira-board --entrypoint review
```

It needs a `[gitlab]` section in the config (host, projects and your numeric
user id) and `GITLAB_TOKEN` in the environment; without them it says so and
exits rather than opening empty. The token is never read from the config file.

```toml
[gitlab]
host = "gitlab.example.com"
projects = ["my-group/my-app"]
author_id = 0

[gitlab.dirs]
"my-group/my-app" = "~/repos/my-app"
```

`[gitlab.dirs]` says where each project is checked out. Only the sessions of
a merge request whose branch names no issue use it; a session opened for an
issue takes its directory from `project_dirs`, like every other session.

Each row is one open merge request: its number, the issue key its branch names,
whose turn it is, how long since it moved, how many comments it has, the
thumbs up it carries, and the state of the session it would be discussed in.
A dependency bot's merge requests, and its automatic notices inside a
discussion, are left out — neither is a review.

Whose turn it is comes from who wrote last in each thread: a thread nobody has
answered since someone else wrote is yours (`● yours`), one you answered last
is theirs (`◐ theirs`), and a merge request of yours with no thread left open
is settled (`○ settled`); other people's are below. One thread waiting on you
makes the whole row yours.

A reaction of yours on the last comment answers it too. Any emoji counts:
👍 is the usual one, but 👀 and 🙏 close a point just as plainly, and a row
that kept asking for words you had already given in an emoji would be read
as wrong. Reading them costs a request per thread that would otherwise be
yours, since this GitLab serves reactions per comment and nowhere else.

A comment of your own is not a thread. GitLab keeps what you leave with
`Comment` apart from what you open with `Start thread`, and only the second
asks for a reply, so your own plain comment is counted as nobody's turn.
Someone else's still counts: a question is a question whichever button they
pressed.

Every thread is listed, whoever wrote in it. On someone else's merge request,
an open one you never wrote in is there to be read: its state is `-`, since
whose turn it is in there is not yours to keep track of. A merge request you
commented on is settled once the threads you wrote in are all resolved — your
part of that review is done, whatever is left between other people. One you
asked for by URL reads `-` instead while every open thread on it is between
other people, and settled once nothing on it is open.

Resolved threads come after the open ones, dimmed, with `○ settled` for a
state. `space` and `o` work on them as on any other.

The `Updated` column is how long ago, not a clock time — `45m ago`, `3h ago`,
`9d ago` — because what a board is read for is who has been waiting and for
how long. A merge request is dated by its own last change, a thread by its
last comment. Anything older than 99 days still reads `99d ago`.

The `👍` column is read, never given: a merge request shows its own thumbs up,
a thread the ones its comments carry. GitLab serves award emoji per comment
and nowhere else, so a thread's count costs one request per comment. The board
pays that only for a merge request you open, and the counts appear a moment
after it does — a thread nobody opened is not on screen to show one. Resolved
threads are not counted.

- `space` opens a merge request: its threads, each a row of its own, closed.
  `space` on one of those opens the comment itself and what Claude wrote
  about it
- `Enter` on a merge request brings up its Claude session, in a tab called
  `mr-!<number>`, and starts it when there is none. A session started with
  no thread to hand over is given the merge request's title, branch and URL,
  and reads the diff; on someone else's that is always so.
  It lands on the lead's own screen (`main`) whichever teammate you looked at
  last
- On one of your own, `Enter` also hands the open threads to a team in that
  session, a teammate to each (Claude Code's
  [agent teams](https://code.claude.com/docs/en/agent-teams)). The threads
  are looked into at the same time, each can be talked over on its own, and
  the teammates tell each other what they find. It hands over every open
  thread that nobody is on yet and that has no decided policy, the threads
  waiting on you first. At most four are looked into at once; the rest are
  handed over by the next press. With nothing to hand over and no
  `mr-!<number>` session, the session of the issue its branch names is
  brought up if it is running
- `Enter` on an open thread hands over that thread alone, on anyone's merge
  request: a teammate for it joins the merge request's session, which is
  started if it is not there. The lead is asked to start the teammates on
  Opus. A resolved thread is not handed over
- `Enter` on a thread the team already has takes you to the tab and opens
  that thread's teammate there, so what you type goes to it. The board does
  this by pressing the keys you would: in the tab, `↓` walks the list of
  teammates — each is named `thread-<thread>` — and `Enter` opens one. A
  teammate answers once it has finished reading, not while it reads
- Claude Code takes idle teammates out of that list: past the third they
  share one row, and half a minute after the whole team has gone idle their
  rows are gone. The board opens the shared row out. For a row that is gone
  it asks the lead to send that teammate a message, which is what brings a
  row back, and opens the teammate once it has: that takes a turn of the
  lead's and one of the teammate's, and some seconds. Type nothing in the
  tab until the screen opens. A teammate with nothing written yet is not
  called for, and you are left on the tab
- Agent teams are experimental and off by default in Claude Code. The board
  switches them on for that one tab, by starting it with
  `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`, and for no other session
- A teammate reads and never edits, because the whole team shares one
  checkout — the one the merge request's own session would open in. On your
  own merge request it is asked for a summary, the options, a recommendation
  and what it needs you to decide; on someone else's, also for what became
  of a point *you* raised. Once you have talked it over and settled it, the
  teammate adds a `## 決定した方針` heading with the decision and a
  `## 返信案` heading with a draft reply. It writes one file per thread,
  `<state dir>/reviews/<project>-<number>-<thread>.md`, which the board picks
  up on its own — nothing is posted to GitLab, because the replies are yours
  to send
- Each open thread's row says where it stands: `◆ working` once the team has it
  and nothing is written yet, `● discuss` when its reading is written and it
  is waiting on you, and `✔ decided` once the file carries the decision.
  This is read from the file, because herdr sees the team's tab and not the
  teammates in it
- `f` hands the threads whose policy is decided to one session to fix, in
  order, in one working tree. That session writes what it changed under a
  `## 対応結果` heading in each thread's file, and a thread that has one is
  not sent again. Only your own merge requests are fixed
- Which session fixes depends on the branch. When it names an issue, that
  issue's session is used, and started if it is not running — never the
  team, which only reads. When it names none, the merge request's
  `mr-!<number>` session does the fixing itself
- `x` closes the `mr-!<number>` sessions, and the teams in them, whose merge
  request is settled. One that is working stays, and so does one that was
  handed a thread still open. A thread that is no longer open is
  forgotten, so it is handed over afresh if it comes back; one the board
  could not read is not counted as closed
- `o` opens a browser on what the cursor is on — the thread itself from a
  thread's row, the merge request from its own — and `r` fetches again
- `g` asks for a merge request the queries would never find: someone else's,
  on a branch you have not touched. A box opens at the foot of the board and
  takes a URL pasted from the browser, or a bare number, which is read as the
  first project of `projects`. The merge request lands under a heading of its
  own, since it is neither yours nor one you have answered, and stays there
  through `r` for as long as the board is up. `Escape` puts the box away

The board itself calls no model: it collects, shows, and hands over. Claude
reads and writes; you decide and post.

## Reading the board from Claude

`--dump` prints the board as text instead of opening the TUI, using the same
config, JQL, exclusions and columns:

```
bin/jira-board --dump          # text
bin/jira-board --dump --json   # machine-readable
```

This is what makes the board readable by a Claude Code session — asking Jira
for the whole board over MCP returns every issue description, which quickly
exceeds what fits in a reply.

A Claude Code skill that wraps it ships in `skills/jira-board`. It is **not**
installed by default; opt in by setting an environment variable, which copies
the skill into `~/.claude/skills` (honouring `CLAUDE_CONFIG_DIR`):

```
HERDR_JIRA_BOARD_INSTALL_SKILL=1 herdr plugin install kiitosu/herdr-jira-board
# already installed? just re-run the build step:
HERDR_JIRA_BOARD_INSTALL_SKILL=1 bin/setup
```

Claude then picks it up when you ask about "the board", and runs the dump for
you. Nothing is written outside `~/.claude/skills/jira-board`, and a directory
already at that path is left alone unless this plugin installed it.

The copy finds the plugin itself, so it keeps working across upgrades. If you
keep your plugins somewhere unusual, point it at the plugin explicitly with
`HERDR_JIRA_BOARD_ROOT`.

## Development

```
git clone https://github.com/kiitosu/herdr-jira-board
herdr plugin link herdr-jira-board   # edits take effect immediately
```

Check the config without opening the TUI: `bin/jira-board --check`  
Print the board without opening the TUI: `bin/jira-board --dump`

Run tests:

```
uv run --with "textual>=0.80" --with "httpx>=0.27" --with pytest --with pytest-asyncio -m pytest tests/
```

## License

[MIT](LICENSE)
