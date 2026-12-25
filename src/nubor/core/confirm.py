"""Confirmation prompts for commands that change state."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Sequence

import click

from nubor.core.errors import CliError

QUIET_OPTION = click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Skip confirmation prompts (for scripting).",
)


def confirm(lines: Sequence[str], quiet: bool, *, default: bool = True) -> None:
    """Show what is about to happen and ask before doing it.

    Callers must not have made any state-changing API call before this point:
    declining exits 1 and the guarantee is that nothing happened. Deletions pass
    default=False, so that Enter alone never destroys anything.

    It all goes to stderr: stdout is for the result.
    """
    for line in lines:
        click.echo(line, err=True)
    if quiet:
        return
    hint = None
    try:
        # Not err=True: click still leaves a stray space on stdout with it.
        with contextlib.redirect_stdout(sys.stderr):
            accepted = click.confirm("Do you want to continue?", default=default)
    except (click.Abort, RuntimeError):  # Ctrl-C, or nobody there: stdin is empty or closed
        accepted, hint = False, "add -q to run without being asked"
    if hint or not sys.stdin.isatty():
        click.echo(err=True)  # no Enter was typed, so the question's line is still open
    if not accepted:
        raise CliError("Aborted, nothing was changed", "not_confirmed", hint=hint)
