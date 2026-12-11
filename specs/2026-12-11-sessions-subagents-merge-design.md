# Sessions and subagents merge

Status: approved 2026-12-11. Stacked on PR 182.

## Problem

- Sessions → Subagents duplicated All sessions with a second list, another
  type size, and long summary text.
- Codex subagent threads showed up as separate, same-titled rows in All
  sessions. That made the list unreadable.
- A Codex session header showed only the parent thread's cost. The full cost
  showed only in Agent activity → Group cost.

## Decisions

1. All sessions is the one session list. Sessions → Subagents is removed.
   Subagents nest under their parent row behind a caret. The row cost is the
   group total, with "own $X" below it when child cost is additive (Codex,
   OpenCode). Claude child cost is already in the parent cost.
2. "As rows" is removed. Child rows always nest.
3. More filters adds Subagents (any, with, without), Role, Model, Branch and
   Signal (issue, incomplete, attention). These replace the Issues view.
4. The By branch tab stays. The Branch filter is added beside it.
5. The session header shows the group cost, and its note gives "this session
   alone $X".
6. Less text:
   - The Agent activity summary line, duplicate category text and
     "background" are dropped.
   - A Codex child that repeats the parent title shows its nickname or role.
7. Clicking a child opens its session page.
8. The top-level Subagents page keeps Roles. `#sessions-subagents` redirects
   to `#sessions-all`, filtered to sessions with subagents.

## Follow-up

The explorer's Sessions and Issues renderers can't be reached any more. Remove
them, with their CSS and tests, in a separate change.
