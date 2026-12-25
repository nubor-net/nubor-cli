"""Root command group."""

from __future__ import annotations

import os
from typing import Any

import click

from nubor import __version__
from nubor.commands.auth import auth
from nubor.commands.components import components
from nubor.commands.compute import compute
from nubor.commands.config_cmd import config
from nubor.commands.container import container
from nubor.core.errors import as_cli_error


class RootGroup(click.Group):
    """The one place every failure passes through, so none ends in a traceback."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except (click.exceptions.Exit, click.Abort, BrokenPipeError):
            raise  # not failures of the command; click deals with these itself
        except Exception as exc:
            if os.getenv("NUBOR_DEBUG"):
                raise
            raise as_cli_error(exc) from None


@click.group(cls=RootGroup)
@click.version_option(__version__, prog_name="nubor")
@click.option(
    "--direct",
    is_flag=True,
    help="Use a private OpenStack endpoint directly (break-glass mode).",
)
@click.option("--api-url", default=None, help="Override https://api.nubor.net.")
@click.pass_context
def main(ctx: click.Context, direct: bool, api_url: str | None) -> None:
    """nubor: the command-line client for the Nubor API.

    Scripts and AI agents: use --format json. How it works:
    https://github.com/nubor-net/nubor-cli/blob/master/AGENTS.md
    """
    ctx.ensure_object(dict)
    ctx.obj.update({"direct": direct, "api_url": api_url})


main.add_command(auth)
main.add_command(compute)
main.add_command(components)
main.add_command(config)
main.add_command(container)
