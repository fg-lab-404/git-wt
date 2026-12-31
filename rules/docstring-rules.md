# Docstring Rules

"Docstring" here means the documentation attached to a module, type, or function in any language, such as Python docstrings, JSDoc, Doxygen, Go doc comments, and Rust `///` comments. For docstrings, these rules take precedence over [comment-rules.md](comment-rules.md) where the two conflict.

**A docstring is the behavioral contract between an API and its caller.** When you write or edit a docstring, the whole docstring must pass two tests:

1. A caller can use the API correctly from its signature and docstring alone.
2. The docstring stays true if the body is rewritten in any way that keeps the same behavior.

## What to document

- What the API does: the relation between its inputs and its outputs or the end state it leaves. For a type, what an instance represents and which invariants it keeps.
- The meaning of parameters and return values: units, valid ranges, array shapes and dtypes, ordering, ownership, and what a null or empty value means.
- Preconditions and guarantees.
- Side effects and errors a caller needs to know about.
- Implementation details only when callers can observe them or depend on them: complexity bounds, sort stability, thread safety, numeric precision, memory layout.

## How to write it

- Describe the behavior in general terms, in a sentence or two.
- When a specific case is worth mentioning, such as an edge case, show it as an input → output example.
- Use a formula, a shape/dtype spec, or a data layout when it states the behavior more precisely than prose.
- Leave out parameter and return entries that would only repeat a name or type.
- Document only behavior and guarantees the code provides.
- Follow the language's and the project's existing docstring format.
- When a change makes a docstring untrue, update it in the same change.
- Put the reason for a non-obvious implementation choice in an inline comment next to that code.

## Examples

```python
def normalize(values: list[float]) -> list[float]:
    """Rescale values linearly to [0, 1].

    y[i] = (x[i] - min(x)) / (max(x) - min(x))

    Examples:
        [2, 4, 6] -> [0.0, 0.5, 1.0]
        [3, 3] -> [0.0, 0.0]

    Raises:
        ValueError: If `values` is empty.
    """


def merge_settings(base: dict, override: dict) -> dict:
    """Return a new dict with `override` deep-merged into `base`.

    Example:
        merge_settings({"db": {"host": "a", "port": 1}}, {"db": {"port": 2}})
        -> {"db": {"host": "a", "port": 2}}
    """


def create_worktrees(root: Path, repos: list[str], branch: str) -> dict[str, Path]:
    """Check out `branch` in a new worktree for each repo under `root`.

    Example:
        create_worktrees(Path("/src"), ["api", "web"], "feat/login")
        -> {"api": Path("/src/.worktrees/feat/login/api"),
            "web": Path("/src/.worktrees/feat/login/web")}
    """
```
