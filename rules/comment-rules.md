# Comment Rules

For module, type, or function docstrings and doc comments (such as Python docstrings, JSDoc, Doxygen, Go doc comments, and Rust `///` comments), [docstring-rules.md](docstring-rules.md) takes precedence where the two conflict.

## Writing comments

- Write self-documenting code: prefer clear names and simpler structure over explanatory comments.
- Write a comment only when it explains an enduring, non-obvious **why** that cannot be inferred from the code: constraints, invariants, compatibility requirements, surprising behavior, external limitations, or intentionally unusual choices.
- Do not comment what the code does or narrate control flow, assignments, function calls, conditions, types, or names.
- Never reference the current task, prompt, conversation, fix, review feedback, or user instruction in code comments.
- Never record implementation history, diffs, earlier attempts, or rejected approaches (such as "previously", "now", "changed from", "we switched", or "instead of the old approach"); version control records what changed.
- Judge every comment as if the reader has only the final codebase and no conversation or VCS history; preserve only reasoning needed to maintain the current code correctly.
- When a change makes an existing comment untrue or obsolete, update or remove it in the same change.
- When in doubt, omit the comment.

## Offer a comment after explaining code

- In an interactive session where you can edit files, when the user asks you to explain code in this project's files, end the reply with an offer to add a one-line comment directly above that code. Make the offer every time; the user decides whether the comment goes in.
- Ask as plain text; if your harness provides a modal question prompt tool, do not use it for this offer.
- Give the exact comment (using the target file's comment syntax) and the `file:line` it goes above, so the user can answer yes or no.
- The comment states the key point of your explanation that the code itself does not show, in one short line that makes sense to a reader who has only the codebase.

Example:

```text
Add this above `src/sync.py:42`?

# The API returns 409 on the first write after a token refresh, so retry once.
```
