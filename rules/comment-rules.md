# Comment Rules

For module, type, or function docstrings and doc comments (such as Python docstrings, JSDoc, Doxygen, Go doc comments, and Rust `///` comments), [docstring-rules.md](docstring-rules.md) takes precedence where the two conflict.

## Writing comments

- Write self-documenting code: prefer clear names and simpler structure over explanatory comments.
- Write a comment when it either signposts a distinct logical block in a multi-branch or multi-step flow (see below) or explains an enduring, non-obvious **why** that cannot be inferred from the code: constraints, invariants, domain definitions, compatibility requirements, surprising behavior, external limitations, or intentionally unusual choices.
- Do not restate individual statements or narrate obvious assignments, function calls, conditions, types, or names.
- State current behavior directly in the present tense. Never reference the current task, prompt, conversation, fix, review feedback, or user instruction in code comments.
- Never record implementation history, diffs, earlier attempts, past bugs, or rejected alternatives (such as "previously", "changed from", "we switched", "rather than X", "instead of X", or "this prevents X"); version control records what changed.
- Judge every comment as if the reader has only the final codebase and no conversation or VCS history; preserve only reasoning needed to maintain the current code correctly.
- When a change makes an existing comment untrue or obsolete, update or remove it in the same change.
- For trivial or single-step code, omit the comment when in doubt.

## Decision-block signpost comments

In multi-branch functions, precedence chains, fallback paths, or error-recovery flows, add a concise one-line comment above each distinct logical block so a reader can scan the cases top to bottom.

- **Use `<Case or condition>: <outcome or rule>` phrasing.** State the condition and behavior concisely (for example, `# No payment record: skip silently.`, `# Single-region fast path: skip cross-region lookup.`, or `# 1. Explicit config overrides environment variables.`).
- **Make domain rules, precedence order, and invariants visible.** Number ordered decision chains (`1.`, `2.`, `3.`), define subtle domain terms (such as what `settled` vs. `pending` or `landed` vs. `merged` means), and call out safety invariants (such as signal masking across a rollback, shared timeout budgets, or re-checking local state after network I/O).
- **Keep signposts brief and present-tense.** Write one short line (two at most for a subtle multi-part invariant) within the project's line-length limit, describing what the block handles now.
- **Skip comments on trivial helpers.** Single-purpose one-liners, straightforward getters, and self-explanatory assignments need no inline comments when the function name and signature already convey everything.

Example:

```python
# Settled means funds were captured; authorized holds are voided on cancel.
def resolve_refund_action(order: Order, payment: Payment | None) -> RefundAction:
    # No payment record (unpaid draft or external invoice): nothing to refund.
    if payment is None:
        return RefundAction.NONE
    # Unsettled authorization: void active holds; skip failed or expired ones.
    if not payment.settled:
        if payment.state is PaymentState.AUTHORIZED:
            return RefundAction.VOID
        return RefundAction.NONE
    # Settled within the refund window, or approved by support:
    # issue an automatic refund to the original payment method.
    if order.within_refund_window() or order.support_override:
        return RefundAction.REFUND
    # Settled past the refund window with no override: queue for manual review.
    return RefundAction.MANUAL_REVIEW
```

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
