---
name: tutor-code-tour
description: "Add-on for the tutor skill (load it only from inside a tutor session, never on its own): teach a codebase, such as how a feature works end to end, inside Neovim through code-tour's lesson mode. One AST tour walks the feature's route; each box is predicted, taught and checked in turn, with the learner answering in the editor. Applies when the course is about code in a repository the learner has open, the code-tour skill is installed, and `code-tour lesson status` reports enabled."
---

# Tutor add-on: teach through code-tour

This changes **where** tutor teaches, not **how**. Every rule of the tutor skill still
holds: verify before teaching, one reasoning step at a time, record every answer as it
happens, levels earned by evidence, spaced review. Here the lesson happens in the
learner's editor: one code tour walks the code, and each box is a step of the lesson.

Use the code-tour skill for its commands (`code-tour` below is its script). Never edit
source files.

## When it applies

All three, checked at session start (and again on resume):

1. The course is about code the learner can open: "how does checkout work", "teach me
   this repository", "how does feature X work end to end".
2. The code-tour skill is available.
3. `code-tour lesson status` prints `"enabled": true`. Lesson mode is the learner's
   switch (`lesson = true` in code-tour's Neovim setup).

If 1 and 2 hold but lesson mode is off, say once, in one line, that the lesson could
run in Neovim with `lesson = true`, then teach in the chat. If a `lesson` command
fails mid-session (editor closed, mode switched off), continue in the chat from the
same point without fuss.

## Research and curriculum come from the code

- **Understand the feature** the way the code-tour skill says: the persisted graph and
  its views (`code-tour analyze communities`, `gods`, `crossings`, `neighbors SYMBOL`),
  then the source itself, including what the calls do not show (configuration,
  registrations, lookups by name, other repositories).
- **Sources.** Cite code as kind `source-code`, one source per symbol or file region
  the key points rely on: `ref` such as `code-ProviderRegistry.resolve`, `locator`
  `path:start-end@<short commit>`, `title` the symbol. Docs, ADRs and design notes are
  ordinary sources. A claim about behaviour is verified by the code (and a test you ran,
  if you could); a claim about intent needs a written source or the learner's team.
- **Subskills follow the flow**: the stages a request passes through, from the entry
  point to the final effect, cut where a learner would need a new idea. Give each
  subskill a code-tour concept, so you can tell later when its code changes:
  `code-tour concept add "<subskill name>" --members SYMBOL… --summary "<one line>"`.
- **Key points are claims about specific code**: what a box shows, why it is there,
  what would break without it. Each one names its box in `detail` (symbol, plus the
  region once the tour exists).

## The tour is the lesson plan

- Open **one AST tour along the feature's route**: `code-tour ast ENTRY --route
  route.json`, with the level-0 edges in teaching order. Add jumps for what explains
  the behaviour (configuration tables, registrations), as the code-tour skill says.
  Keep the outline it prints: the tour token, the box addresses (`n1`, `n1.r2`) and the
  fill command.
- Choose the detail from the learner's level on the current subskill: `detailed` for
  0-2, `normal` for 3, `overview` for 4-5 (`code-tour adjust --tour T --detail D` as
  levels change).
- **Do not fill ahead of the lesson.** A box's explanation is the "teach" step; writing
  it before the learner has predicted gives the answer away. Fill each box only when
  its key point is taught (below). Boxes ahead of the learner stay unwritten.
- Tell the learner once how it works: step through with the tour keys, answer the
  tutor's questions in the editor with the ask key (`<leader>ar`), and the map and
  progress stay in the chat.

## The teaching cycle, in the editor

For each key point, at its box:

1. **Predict.** `code-tour lesson ask BOX --tour T` with the prediction question as
   Markdown on stdin. The editor takes the learner to the box and shows the question.
   Then wait.
2. **The answer arrives** as a `[code-tour lesson answer]` message with the box, the
   question and the learner's answer. Read it exactly as the tutor skill says (infer
   confidence, never ask for it) and `record_check` it (kind `predict`).
3. **Teach.** Send the reply through the request's `lesson reply` command: one or two
   sentences resolving the prediction (what they guessed, what is true, why). Then fill
   the box's explanation with the fill command (`## nK rK` sections: gist first, then
   the reasoning step), so the explanation sits on the code itself. `mark_taught`.
4. **Check.** Another `lesson ask` on the same box, or on the box where the idea is
   applied, with a check question that follows the tutor's rules. Record the answer
   (kind `check`), reply, and repair before moving on.

The learner may also answer in the chat: treat that the same way. A question the
learner asks about the code (`[code-tour question]`) is not a lesson answer: answer it
through its own `--answer` command, and note any misconception it reveals.

### By level

- **0-2:** as above, with full explanations after each prediction.
- **3:** short gists only; check with "find the flaw" questions (a plausible but wrong
  change to the box's code, and what breaks).
- **4-5:** do not fill explanations. Ask only: why this code is here and not elsewhere,
  what an edge case does, what changes if a line goes. For a **teachback**, ask the
  learner to explain the box to a new teammate; record it (kind `teachback`), then fill
  the box with the correct explanation, noting anything they missed.

### Values and examples

When a check is "predict what this returns" or "what is X after line N", let the
learner predict first, then show real values: a test you ran, `:CodeTourRecord` data,
or `code-tour values` per the code-tour skill (`generated` values are worked out from
the code, never guessed). A wrong predicted line is a precise sign of the wrong model;
probe it and `add_misconception` if it holds.

## Reviews and code that changed

- **Spaced reviews** can run in the editor: open a fresh tour at the reviewed
  subskill's entry, leave every box unwritten, and `lesson ask` the review question in
  the box where the answer lives ("where does the provider name become an object?").
  The learner finding the place counts as part of the answer.
- **On resume**, run `code-tour concept list`. A stale concept means a subskill's code
  changed since it was taught. Re-read that code; where a key point is no longer true,
  correct it with `cite_key_point` (new text and locator) and teach the change, ideally
  as a review tour of the diff (`code-tour ast --review --base <commit in the old
  locator>`). Rewrite the flashcards of corrected key points, as the tutor skill says.

## Flashcards

Cards may quote a few lines of the code (in a code block) and use the key point's
locator as their `source`, for example `src/payments/registry.ts:12-30@a1b2c3d`.
