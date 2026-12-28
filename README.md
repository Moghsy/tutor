# tutor

A tutor for coding agents (Claude Code and Codex) that teaches you a topic to genuine
mastery and **remembers your progress** between sessions. You never touch a UI or a
file: you talk to your agent, and it reads and writes a small learner database for you.

Start a course in Claude Code on Monday, continue it in Codex on Wednesday: both use the
same store.

## What it does

- **Verifies before it teaches.** Before building a course it reads the materials you
  give it, then researches authoritative sources (official docs, standards, textbooks,
  papers) and cross-checks claims. Every key point cites the source that verifies it,
  and the store refuses to create a course without sources or to teach an uncited
  point. Code and calculations are run when possible, not predicted.
- **Pins down your goal**, then builds the smallest curriculum that reaches it:
  subskills, each with a checklist of 3-6 key points, so nothing gets skipped.
- **Finds where your knowledge ends** with a short placement quiz that narrows in on
  each subskill, so it never re-teaches what you know.
- **Teaches before it tests.** For new material: you predict the next step, it
  explains one reasoning step at a time, then checks you understood. As you advance it
  switches to Socratic questioning, edge cases and "explain it back".
- **Reads your answers properly.** It judges your confidence from how you answer,
  without asking. Confident and wrong is treated as a misconception to repair; right
  but unsure is treated as fragile; "I don't know" is a gap, not a mistake.
- **Levels are earned, not given** (0 unaware → 5 can teach it). The store refuses to
  raise a level without recorded evidence. Levels 1-3 show understanding and need two
  correct answers; level 4 and above also need an unprompted one, such as an answer from
  memory once the idea is no longer fresh.
- **Spaced review in real days**, interleaved across subskills, so what you learn
  sticks.
- **Saves flashcards to Anki** at the end of a session (with the
  [candi](https://github.com/Moghsy/candi) plugin): cards for what you covered,
  checked against the cited sources, straight into a `Tutor::<topic>` deck in
  tanki or Anki, and tanki opened in a new tab if you ask.
- **Shows progress** as a map:

  ```
  Topic: Rust ownership  (target 4/5, active)    overall: █████░░░░░ 50%
  #1    Moves and copies [████████░░] 4/5  points 3/3  ✓ target
  #2    Borrowing rules  [████░░░░░░] 2/5  points 1/2  <- current focus
  #3    Lifetimes        [░░░░░░░░░░] 0/5  points 0/4
  ```

## Requirements

- **Web access for the agent** (its web search and fetch tools), or your own materials:
  the tutor will not teach from memory alone.

- **Python 3.8+** on your `PATH` as `python3`. Nothing else: the store uses only the
  standard library (SQLite included).
- **Claude Code** and/or **Codex** CLI.

## Install in Claude Code

### Option A: one command (Claude Code 2.1.275 or later)

```bash
claude plugin install tutor --marketplace Moghsy/tutor
```

### Option B: from inside Claude Code

```
/plugin marketplace add Moghsy/tutor
/plugin install tutor@tutor
```

### Option C: from a local clone

```bash
git clone https://github.com/Moghsy/tutor.git ~/projects/tutor
claude plugin marketplace add ~/projects/tutor
claude plugin install tutor@tutor
```

Then **restart Claude Code** so it starts the `tutor-store`
server. Check it is running with `/mcp`: you should see `tutor-store` connected. The
skill shows up as `tutor:tutor`.

**Updating:** `claude plugin marketplace update tutor`, then restart.
**Removing:** `claude plugin uninstall tutor@tutor`. Your learning data is kept (see
[Your data](#your-data)).

## Install in Codex

Codex needs the skill copied into `~/.codex/skills/` and the store registered as an MCP
server in `~/.codex/config.toml`. The install script does both:

```bash
git clone https://github.com/Moghsy/tutor.git ~/projects/tutor
~/projects/tutor/scripts/install-codex.sh
```

The script:

1. copies `skills/tutor/SKILL.md` to `~/.codex/skills/tutor/SKILL.md`;
2. backs up your config to `~/.codex/config.toml.bak-tutor`, then appends:

   ```toml
   [mcp_servers.tutor-store]
   command = "python3"
   args = ["/home/you/projects/tutor/server/tutor_store.py"]
   ```

It is safe to re-run: it refreshes the skill and leaves an existing `tutor-store` entry
alone. **Keep the clone where it is**, because the config points at the server inside
it. If you move it, edit the `args` path in `~/.codex/config.toml`.

Restart Codex afterwards. To install by hand instead, do those two steps yourself.

**Updating:** `git -C ~/projects/tutor pull && ~/projects/tutor/scripts/install-codex.sh`

## Using it

Just ask your agent:

| Say | What happens |
|---|---|
| "teach me SQL joins" | Sets a goal, places you, starts teaching |
| "continue my course" / "continue Rust" | Resumes where the last session stopped |
| "what should I review?" | Lists reviews that are due across all courses |
| "show progress" | Shows the skill map |
| "just tell me" / "teach me" | Explains the current point directly, then checks it |
| "harder" / "easier" | Adjusts difficulty |
| "drop this course" | Archives it (after confirming) |
| "go for level 5" | Raises the target to full mastery (also offered when you reach level 4) |
| "save flashcards" | Cards for this session's material, straight into Anki (needs candi) |
| "open tanki" | tanki in a new terminal tab, on the course's deck (needs candi) |
| "where is that from?" | The source behind the current point |

One-off questions ("what is a left join?") get a normal answer. The tutor only starts
when you ask to be taught.

When you stop, the agent writes a session summary for whichever agent picks it up next.

## Optional: learn a codebase in Neovim (tutor-code-tour)

`tutor-code-tour` is a separate add-on that teaches code inside Neovim with
[code-tour.nvim](https://github.com/Moghsy/code-tour). Ask "teach me how checkout works
end to end" and one code tour walks the feature's route: at each box the tutor asks you
to predict, you answer in the editor (`<leader>ar`), and the explanation appears on the
code once you have answered. Progress, levels and reviews are the same as any course;
the map stays in the chat. Code is cited as `source-code` (`path:lines@commit`), and when
the code you learned changes, the tutor notices on resume and teaches the difference.

The tutor never depends on it. Without the add-on, without code-tour, or with lesson
mode off, the tutor teaches in the chat as usual.

1. Install code-tour.nvim and turn on its lesson mode: `opts = { lesson = true }`.
2. Install the add-on:
   - Claude Code: `claude plugin install tutor-code-tour@tutor`
   - Codex: `~/projects/tutor/scripts/install-codex.sh --code-tour`

To remove it: `claude plugin uninstall tutor-code-tour@tutor`, or
`install-codex.sh --no-code-tour`; setting `lesson = false` alone also switches it off.

## Flashcards with candi

Install [candi](https://github.com/Moghsy/candi) alongside the tutor:

```bash
claude plugin install candi --marketplace Moghsy/candi
```

(For Codex: clone it and run its `scripts/install-codex.sh`.) At the end of a session
the tutor offers to save cards for the key points you covered that don't have cards yet,
imports them straight into Anki through tanki (or AnkiConnect), and remembers which key
points are carded so it never makes duplicates. Each card carries its source citation,
and a key point corrected later can have its cards re-saved, updating them in place;
"undo that" removes the last save. See candi's README for the recommended
tanki setting that lets cards be saved while tanki is open.

## Your data

Everything lives in one SQLite file:

```
~/.local/share/tutor/tutor.db      # or $XDG_DATA_HOME/tutor/tutor.db
```

Set `TUTOR_DB=/path/to/file.db` in the MCP server's environment to put it elsewhere
(for example, in a synced folder). Claude Code and Codex share the file as long as both
point at the same path. Back it up by copying it. It stays on your machine; nothing is
sent anywhere except what your agent itself sends to its model.

## How it is built

| Path | What |
|---|---|
| `skills/tutor/SKILL.md` | The teaching method: the agent's instructions |
| `server/tutor_store.py` | Stdio MCP server over SQLite, standard library only |
| `.claude-plugin/`, `.mcp.json` | Claude Code plugin manifest and marketplace |
| `scripts/install-codex.sh` | Codex installer |
| `tests/test_server.py` | End-to-end tests that drive the server over stdio MCP |

The store enforces the rules the skill relies on, so they hold across sessions and
agents: every course has sources and every key point cites one; level raises need
evidence, one level at a time; predictions and low-confidence
answers are not evidence; recall only counts when the idea was inactive; a course
cannot be completed without passing the final assessment.

Run the tests:

```bash
python3 -m unittest discover -s tests
```

## Credits

The teaching method builds on the Socratic tutor skill and on ideas from
[LearnHarness](https://github.com/amosblomqvist/learnharness) (predict-teach-check,
reasoning one step at a time, bracketing placement, retrieval from an inactive state),
restated in this project's own words.
