#!/usr/bin/env python3

"""Insert or refresh a license header on source files.

The header is read from ``--license-file``, whose sole placeholder ``{{ year }}``
is replaced with the file's copyright years -- drawn from git history plus the
current year. Comment syntax is picked from the file's extension.

Because the header is recognised by the template's fixed license text, any
license works: a matching header is refreshed in place (rewritten only when it
changes), while a leading comment resembling a different license fails the hook
for manual resolution.

Years come from a single ``git log`` covering every path passed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

# The only placeholder the header template supports. Lines carrying it vary from
# render to render and are excluded from the invariant text used to recognise
# our own header.
_YEAR_PLACEHOLDER = "{{ year }}"
# Byte that ``--format=%x00%ad`` emits before each commit's year. A path cannot
# contain it, so it separates commit records from the names under them.
_NUL = "\x00"
# Git matches every pathspec entry against every tree entry, so past this many
# paths one unfiltered walk costs less than a filtered one. Above the threshold
# the names are filtered here instead.
_MAX_PATHSPEC = 200
# A run of this many or more consecutive years collapses to "first-last".
_MIN_RUN_TO_COLLAPSE = 3
# Marks a leading comment block as a license header. A block that matches this
# but not the template's invariant lines fails the hook for manual resolution.
# A bare `copyright` match covers formats like "Copyright (c) 2019 Other Corp".
_LICENSE_SIGNAL = re.compile(r"copyright\b|spdx", re.IGNORECASE)
# ``None`` when git is not on PATH, in which case every file falls back to the
# current year alone.
_GIT = shutil.which("git")


@dataclass(frozen=True)
class CommentStyle:
    """Comment syntax used to render and recognise a leading license block.

    Line styles (e.g. ``# foo``) leave ``block_open``/``block_close`` empty and
    detect a header by a contiguous run of lines beginning with the stripped
    ``line_prefix``. Block styles wrap the body between an opener and a closer;
    detection looks for the contiguous lines from the opener through the closer.
    """

    line_prefix: str
    blank_marker: str
    block_open: str = ""
    block_close: str = ""


_HASH = CommentStyle(line_prefix="# ", blank_marker="#")
_SLASH = CommentStyle(line_prefix="// ", blank_marker="//")
_BLOCK_C = CommentStyle(
    line_prefix=" * ",
    blank_marker=" *",
    block_open="/*",
    block_close=" */",
)

# Map file extension -> comment style. There is no catch-all fallback: a file
# whose extension is absent here is skipped unless it has a shebang. The hash
# group covers every extension the hook's `types_or` selects for the `python`
# and `shell` tags, so the two lists stay in step.
_STYLE_BY_SUFFIX: dict[str, CommentStyle] = {
    **dict.fromkeys(
        (
            ".py",
            ".pyi",
            ".pyw",
            ".pyt",
            ".tac",
            ".wsgi",
            ".gyp",
            ".gypi",
            ".sh",
            ".bash",
            ".zsh",
            ".csh",
            ".bats",
        ),
        _HASH,
    ),
    **dict.fromkeys((".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx"), _SLASH),
    **dict.fromkeys((".css", ".scss"), _BLOCK_C),
}


class HeaderConflictError(Exception):
    """Raised when a file already has a license-like header that is not ours."""


def normalize(years: set[int]) -> str:
    """Render a set of years in compact revised-work notation.

    A run of three or more consecutive years becomes ``"first-last"``; runs of
    one or two years are listed individually. Pieces are joined with ``", "``.
    """
    pieces: list[str] = []
    # Consecutive years share `year - index`, so that value groups each run.
    for _, group in groupby(enumerate(sorted(years)), lambda pair: pair[1] - pair[0]):
        run = [year for _, year in group]
        if len(run) >= _MIN_RUN_TO_COLLAPSE:
            pieces.append(f"{run[0]}-{run[-1]}")
        else:
            pieces.extend(str(year) for year in run)
    return ", ".join(pieces)


def render_header_block(
    template_text: str,
    *,
    year_string: str,
    style: CommentStyle,
) -> list[str]:
    """Render the comment-prefixed header lines from the template text.

    Substitutes ``{{ year }}``, drops surrounding blank lines and outer
    whitespace, and wraps every line in the chosen comment style. Rendered lines
    are right-stripped.
    """
    lines = template_text.replace(_YEAR_PLACEHOLDER, year_string).strip().splitlines()
    body = [
        f"{style.line_prefix}{line}".rstrip() if line.strip() else style.blank_marker
        for line in lines
    ]
    if style.block_open:
        return [style.block_open, *body, style.block_close]
    return body


def build_new_content(
    original: str,
    block_lines: list[str],
    invariant_lines: list[str],
    style: CommentStyle,
) -> str:
    """Return ``original`` with the license header inserted or refreshed.

    On a refresh, the existing header's comment lines are replaced in place;
    everything around them -- including the blank lines the author chose between
    the header and the body -- is left untouched. On a fresh insert the header is
    followed by a single blank line, the spacing both ``ruff format`` and
    ``shfmt`` leave alone. The result always ends with a single newline.

    Raises:
        HeaderConflictError: If the file already carries a license-like leading
            comment block that does not match the template.

    """
    lines = original.splitlines()
    preamble: list[str] = []
    if lines and lines[0].startswith("#!"):
        preamble = [lines[0]]
        lines = lines[1:]

    matched, body = _split_header(lines, invariant_lines, style)
    spaced_body = body if matched else (["", *body] if body else [])
    assembled = (
        [*preamble, "", *block_lines, *spaced_body]
        if preamble
        else [*block_lines, *spaced_body]
    )
    return "\n".join(assembled).rstrip() + "\n"


def process_file(
    path: Path,
    template_text: str,
    *,
    years: set[int],
    invariant_lines: list[str],
) -> bool:
    """Insert or refresh the header on ``path``; return whether action is needed.

    ``years`` already includes the current year.

    Returns:
        bool: ``True`` if the file was rewritten or has a conflicting header
        that needs manual resolution; ``False`` if it was already correct or
        has no known comment syntax.

    """
    original = path.read_text(encoding="utf-8")
    style = _pick_style(path, original)
    if style is None:
        return False
    block_lines = render_header_block(
        template_text,
        year_string=normalize(years),
        style=style,
    )
    try:
        updated = build_new_content(original, block_lines, invariant_lines, style)
    except HeaderConflictError as error:
        msg = (
            f"{path}: {error}; refusing to add a second header. Resolve it manually.\n"
        )
        sys.stderr.write(msg)
        return True
    if updated == original:
        return False
    path.write_text(updated, encoding="utf-8", newline="\n")
    sys.stdout.write(f"Updated {path}\n")
    return True


def main(argv: list[str] | None = None) -> int:
    """Add or refresh the license header on each path passed as an argument.

    Returns:
        int: ``1`` if any file was rewritten or needs manual resolution, else
        ``0``.

    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--license-file",
        type=Path,
        default=Path(__file__).with_name("LICENSE-HEADER-TEMPLATE"),
    )
    parser.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args(argv)

    template_text = args.license_file.read_text(encoding="utf-8")
    # The license text is the part of the template that never varies, so its
    # presence in a leading comment block identifies the block as ours.
    invariant_lines = [
        line
        for line in template_text.splitlines()
        if line.strip() and _YEAR_PLACEHOLDER not in line
    ]
    current_year = dt.datetime.now(dt.UTC).year
    years_by_path = _git_commit_years(args.files)

    needs_action = False
    for path in args.files:
        if process_file(
            path,
            template_text,
            years=years_by_path.get(str(path), set()) | {current_year},
            invariant_lines=invariant_lines,
        ):
            needs_action = True
    return 1 if needs_action else 0


def _pick_style(path: Path, original: str) -> CommentStyle | None:
    """Return the comment style for ``path``, or ``None`` when it is unknown.

    ``original`` is inspected for a ``#!`` shebang when the extension is
    unknown, which covers extensionless shell scripts.
    """
    style = _STYLE_BY_SUFFIX.get(path.suffix.lower())
    if style is not None:
        return style
    return _HASH if original.startswith("#!") else None


def _split_header(
    lines: list[str],
    invariant_lines: list[str],
    style: CommentStyle,
) -> tuple[bool, list[str]]:
    """Split off the leading comment block and say whether it is ours.

    Drops leading blank lines, then inspects the leading comment block defined
    by ``style``.

    Returns:
        tuple[bool, list[str]]: ``(matched, body)``. When ``matched`` is true
        the leading block was ours and ``body`` is everything after it with its
        blank lines intact, so the caller can preserve the author's spacing.
        Otherwise there was no license-like leading block and ``body`` has had
        its leading blanks stripped.

    Raises:
        HeaderConflictError: If the leading comment block looks like a license
            header but does not match the template.

    """
    start = next((i for i, line in enumerate(lines) if line.strip()), len(lines))
    body = lines[start:]

    if style.block_open:
        if not body or not body[0].lstrip().startswith(style.block_open):
            return False, body
        close_token = style.block_close.strip()
        run_end = next(
            (
                i + 1
                for i, line in enumerate(body)
                if line.strip().endswith(close_token)
            ),
            0,
        )
    else:
        line_marker = style.line_prefix.strip()
        run_end = 0
        while run_end < len(body) and body[run_end].startswith(line_marker):
            run_end += 1

    if run_end == 0:
        return False, body
    run_text = "\n".join(body[:run_end])
    if invariant_lines and all(line in run_text for line in invariant_lines):
        return True, body[run_end:]
    if _LICENSE_SIGNAL.search(run_text):
        msg = "existing license-like header does not match the template"
        raise HeaderConflictError(msg)
    return False, body


def _git_commit_years(paths: list[Path]) -> dict[str, set[int]]:
    """Return author-date years per path, from one ``git log`` over all paths.

    ``--name-only`` reports the names each commit touched, so every commit
    record contributes its year to just those paths. Renames are not followed;
    ``--follow`` accepts a single pathspec only.

    Returns an empty mapping when git is unavailable, the paths lie outside a
    repository, or the repository has no commits yet. Paths absent from the
    result have no history.
    """
    if _GIT is None or not paths:
        return {}
    wanted = {str(path) for path in paths}
    command = [
        _GIT,
        # Keep non-ASCII paths unquoted so they match the argv spelling.
        "-c",
        "core.quotePath=false",
        "log",
        # `%x00` is four literal characters; git expands it to a NUL.
        "--format=%x00%ad",
        "--date=format:%Y",
        "--name-only",
    ]
    if len(wanted) <= _MAX_PATHSPEC:
        command += ["--", *sorted(wanted)]
    try:
        # The argv is a fixed literal apart from the paths, which git treats as
        # data because they follow the `--` separator; nothing is shell-parsed.
        result = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return {}
    if result.returncode != 0:
        return {}

    years: dict[str, set[int]] = {}
    for record in result.stdout.split(_NUL)[1:]:
        year, _, names = record.partition("\n")
        if not year.isdigit():
            continue
        for name in names.splitlines():
            if name in wanted:
                years.setdefault(name, set()).add(int(year))
    return years


if __name__ == "__main__":
    sys.exit(main())
