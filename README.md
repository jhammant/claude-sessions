# claude-sessions

You have fourteen Claude Code windows open. Different repos, different
conversations, each one carrying an hour of context you'd rather not rebuild.
Then you need to reboot.

The conversations survive — Claude Code writes every one of them to disk. What
doesn't survive is knowing **which window was on which conversation**, and where
it sat on your screen. Fourteen `claude --resume` pickers won't tell you that.

`claude-sessions` records it and replays it.

```bash
claude-sessions save        # before you reboot
claude-sessions restore     # after
```

Ships as a **Claude Code skill** and a standalone CLI.

## What it does

```mermaid
flowchart LR
  P["ps + lsof<br/>open claude windows"] --> M{"match each window<br/>to a conversation"}
  W["iTerm2 / Terminal<br/>window bounds, by tty"] --> S

  M -->|"--resume id on argv"| S[("snapshot<br/>session-restore.json")]
  M -->|"transcript born just<br/>after the process"| S
  M -->|"nothing typed yet"| S

  S --> R["restore<br/>skips what's already open"]
  S --> F["find<br/>jump to the window"]
  S --> A["arrange<br/>tile / cascade"]
  T[("~/.claude/projects<br/>every transcript")] --> L["page<br/>local HTML library"]
  S -.->|"open / archived state"| L
```

## Use

```bash
claude-sessions save              # snapshot exactly the windows open now (--merge keeps older ones)
claude-sessions list              # show it, with a title per session
claude-sessions restore           # reopen what was open and is missing, where it used to sit
                                  # (windows you'd already closed stay closed; --include-closed for those)
claude-sessions restore --latest  # use the newest snapshot, even just after a crash
claude-sessions restore --dry-run # print the commands, open nothing
claude-sessions doctor            # show exactly what it can and cannot see

claude-sessions install-auto      # snapshot every 10 min via launchd
```

`list` reads like something human, because each entry carries a title taken from
the conversation's first message:

```text
3 window(s), snapshot taken 2026-03-04 18:22:
  ~/dev/api-gateway   [open now]
     3f2a9c14  rate limiter is dropping requests under load
  ~/dev/mobile-app
     7d4e1b90  migrate the onboarding flow off the old SDK
  ~/dev/infra   [remembered]
     b81c5f37  terraform plan wants to replace the whole cluster
```

`restore` reconciles rather than replays — it reopens only what isn't already
open, so running it twice doesn't give you duplicates:

```text
$ claude-sessions restore
using the latest snapshot from 2026-03-04 18:22, with 17 window(s) open
reopening 5 window(s) via iTerm2 (12 already open, skipped) ...
reopened 5 of 5 window(s)
```

*(output above is illustrative)*

An old, long conversation can come back stopped at Claude Code's "Resume from
summary?" question. `restore` watches the windows it opened for up to a minute
and lists any still waiting for an answer. It never answers for you. It also names
any window that opened but where claude never started (a broken `PATH` after an
upgrade, say); run the same restore again to retry just those.

### After a crash or a logout

`restore` brings back the windows that were open just before it, even if the
automatic save has run since and seen them all gone:

```text
$ claude-sessions restore
using the snapshot from 2026-03-04 06:17, with 18 window(s) open: the last one before the last crash, logout or restart (--latest uses the newest instead)
reopening 18 window(s) via iTerm2 ...
```

Each snapshot notes when you logged in and when the terminal app started, so the
next save can tell windows lost to a crash, a logout or iTerm2 quitting from
windows you closed. Only the windows the crash took come back. Each is offered until
a save or a restore has seen claude running in it, for up to 7 days; after that it is
an ordinary window again, and if you close it, it stays closed. `restore` records the
windows it opened straight away, so another crash before the next save doesn't lose
them. If there were two crashes and no restore in between, `restore` uses the later
set and prints the command for the earlier one.

### Launch flags come back too

A window started with `--dangerously-skip-permissions` or `--permission-mode <mode>`
is reopened with the same flag — `save` reads it off the process command line.
Windows with no recorded flag (older snapshots, or windows reopened by an earlier
version) get `CLAUDE_SESSIONS_CLAUDE_ARGS` instead, if you set it:

```bash
export CLAUDE_SESSIONS_CLAUDE_ARGS="--dangerously-skip-permissions"   # e.g. in ~/.zshenv
```

The same flags go into the commands `find` prints and the page's resume button.
Nothing is added unless the window had it or you set the variable.

## "Where's my gateway session — is it even open?"

```bash
claude-sessions find gateway
claude-sessions find gateway --go     # bring that window forward, or reopen it
```

```text
$ claude-sessions find gateway
2 match(es) for 'gateway':
  OPEN ~/dev/api-gateway  [ttys021, at 1518,757]
        rate limiter is dropping requests under load
        left off: can we shed load per-tenant instead of globally?
       ~/dev/gateway-docs
        write up the retry semantics for the SDK teams
        cd ~/dev/gateway-docs && claude --resume 8f84baff-...
```

It searches the directory, branch, opening prompt, last prompt and the whole
thread of every conversation — open or not. `--go` brings the top match's window
to the front if it's running, and reopens it if it isn't.

## Windows named after what they're doing now

Claude Code names a window after its folder (`dev-2f`) or titles it from the
first prompt. Long sessions drift: the window that began as "what's running on
this machine?" is backfilling market data a day later, and fourteen windows
called `dev-*` are fourteen guesses.

`namer.py` keeps each window's name on its current job, as `<Project> · <task>`:

```text
$ claude-sessions name list
1669805d   Shop · App Store go-live                     idle
371e265a   Ledger · nightly backup fix                  busy
2c693198   web-app · passkeys                           shell
78eb67d4   brochure-fb                                  idle     pending: Acme · conference print
```

Install it as a `UserPromptSubmit` hook in `~/.claude/settings.json`:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command", "timeout": 5,
                    "command": "python3 ~/.claude/skills/claude-sessions/scripts/namer.py hook" }] }
    ]
  }
}
```

On the first prompt, and again every five prompts once fifteen minutes have
passed, the hook asks a small model (a model already loaded in LM Studio,
otherwise Haiku via `claude -p`) to name what the latest prompts are about. The
name lands at the next prompt through the hook's `sessionTitle` output, which
renames the window everywhere: the prompt box, the terminal title, the `/resume`
picker and its peer name. The hook itself returns in under 0.1 s and never
blocks a prompt.

A name you give a window yourself, with `/rename` or `--name`, is never
overwritten: the hook notices a title it didn't set and locks that window.

```bash
claude-sessions name apply          # suggest a name for every open window (dry run)
claude-sessions name apply --yes    # ...and rename them now
claude-sessions name set 2c69 web-app · passkeys     # name one window now
claude-sessions name lock 2c69      # leave this one alone; `unlock` hands it back
```

`apply` and `set` rename open windows straight away by typing `/rename` into
them, in iTerm2, and only when the input box is visibly empty and no dialog is
open. A half-typed prompt or an open permission prompt is left alone, and the
name waits for the hook. `/rename` runs even while a window is busy, without
interrupting it.

`list`, `find`, `page` and the snapshot show these names rather than the
opening prompt. To see the name in Claude Code's status line too, read
`session_name` from the JSON your `statusLine` command receives:

```bash
name=$(jq -r '.session_name // empty' | tr -d '\\')   # empty until the window has a name
```

## Remembering what you closed

A window you closed on purpose should be remembered, not reopened:

```bash
claude-sessions archive --gone      # everything not open right now
claude-sessions archive glossfm     # or by directory / session id
claude-sessions page --open         # browse the lot
```

`page` writes a self-contained HTML file (`~/.claude/sessions.html`) listing
every conversation you've had: what you opened it with, **where you left off**,
directory and branch, whether it's open / closed / archived, and a click-to-copy
`claude --resume` command.

Click a conversation to drill in — every prompt you typed, with times. Search
runs over those threads too, auto-opens the conversations that match and
highlights the hits, so you can find a session by something you said halfway
through it. `/` focuses search, `Escape` collapses, `--fast` skips reading the
full transcripts.

Nothing is uploaded. It's a local file.

## Arranging windows

```bash
claude-sessions arrange                      # smart: the windows you used last get the most room, every screen filled
claude-sessions arrange grid                 # tile everything that's open
claude-sessions arrange grid --cols 4
claude-sessions arrange cascade
claude-sessions arrange saved                # back to the snapshot's positions
claude-sessions arrange grid --busy-first    # sessions working right now get the first cells
claude-sessions arrange grid --rect 0,0,2560,1440   # confine to one display
claude-sessions arrange focus --busy-first   # the busiest window big on the left, the rest stacked beside it
claude-sessions arrange columns              # side by side
claude-sessions arrange grid --display 2     # one display only: main, its number, or part of its name
claude-sessions displays                     # the displays --display can name

claude-sessions install-arrange grid --busy-first   # do it automatically
```

In the menu bar: [Roost](https://github.com/jhammant/roost) shows all of this as an *Organise Claude windows* section: ⌃⌥⌘G tiles a grid and ⌃⌥⌘F the focus layout from anywhere, and every layout is one click away (per display, auto-tile on or off, reopen a closed window, snapshots). The plugin is in [`roost-plugin/`](roost-plugin/):

```bash
Roost --install-plugin roost-plugin
```

`restore` also takes `--layout grid|cascade|saved|none`. The automatic mode
re-tiles **only when a window opens or closes**, so a window you drag somewhere
on purpose stays where you put it.

## Install

```bash
git clone https://github.com/jhammant/claude-sessions ~/dev/utilities/claude-sessions
ln -s ~/dev/utilities/claude-sessions/skill ~/.claude/skills/claude-sessions          # as a skill
ln -s ~/dev/utilities/claude-sessions/skill/scripts/claude-sessions ~/.local/bin/     # as a CLI
```

No dependencies beyond python3 and macOS. A skill is enumerated when a Claude
Code window *starts*, so windows that were already open won't see it until
they're restarted.

## How it works

`ps` finds the windows, `lsof` gives each one's working directory, and the
directory maps into `~/.claude/projects/` by replacing `/` and `.` with `-`.
Window positions come from iTerm2/Terminal via the tty each process is on.

Claude Code doesn't hold its transcript file open, so there's no direct
process-to-session handle. Each window is matched in passes, and `doctor` tells
you which one applied:

| how | confidence | when |
| --- | --- | --- |
| `resume` | exact | the session id is on the process command line |
| `start` | strong | the transcript was created moments after the process began |
| `mtime` | a guess | most recently written unclaimed transcript in that directory |
| `fresh` | n/a | the window has no conversation yet |

Because a restored window carries `--resume <id>` on its command line, the
mapping is exact from the first restore onward — it self-heals.

A transcript that already existed *before* a process started is never matched to
it. That matters more than it sounds: hooks and other tooling run headless
`claude -p` jobs whose transcripts land in the same project directory, and a
naive "most recently modified" match will hand your window someone else's
conversation. Transcripts are filtered by their `entrypoint` field — `cli` is a
window you sat in front of, `sdk-cli`/`sdk-py` is a script. Discovery likewise
ignores headless processes, processes with no controlling terminal, and the
helper `claude` children a window forks.

## Two things it won't do to you

**The automatic save never shrinks the snapshot.** The launchd auto-save runs
`save --merge`: a window that's no longer running is remembered (for
`--keep-hours`, default 72) rather than deleted. The failure that actually loses
your work is a restore that half-succeeds followed by an automatic save
overwriting the good snapshot with the smaller one. A save you run yourself
records exactly what is open now (since 13 Nov 2026); add `--merge` to keep the
older windows too. Every snapshot is also copied to
`~/.claude/session-restore.d/` (last 30, plus any with windows still to
restore after a crash) — `list --history` and `restore --source <n>` go back.

**It never fails silently.** `restore` verifies every window it creates, retries,
and prints the exact command for anything it couldn't reopen. `doctor` says out
loud when a window can't be identified or positioned. If the terminal is too busy
to say where its windows are, `save` keeps the last known positions, and `list`
and `doctor` show how old they are.

## Scope

macOS. Drives iTerm2 if it's running, Terminal otherwise — iTerm2 is the
better-tested path. Read-only apart from two files under `~/.claude`
(`session-restore.json`, override with `CLAUDE_SESSIONS_STATE`, with its
history folder and a lock file beside it, and the
generated `sessions.html`). Nothing is sent anywhere.

## Licence

MIT.
