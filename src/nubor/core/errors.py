"""Error handling shared by every command: one line for people, one JSON object
for programs, and never a traceback."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import click
import openstack
from keystoneauth1 import exceptions as keystone_errors

from nubor.core.output import FORMAT_META

# The codes are a contract: programs branch on them. AGENTS.md lists them all.
HTTP_CODES = {
    400: "invalid_request",
    401: "not_logged_in",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "forbidden",  # how Cinder says "over the quota"
    422: "invalid_request",
    429: "rate_limited",
}


def http_code(status: int | None) -> str:
    if status and status >= 500:
        return "unavailable"
    return HTTP_CODES.get(status, "error")


class CliError(click.ClickException):
    """A failure with a stable code. `status` is the HTTP status behind it, for
    callers that branch on one; the process always exits 1."""

    def __init__(
        self,
        message: str,
        code: str = "error",
        *,
        hint: str | None = None,
        status: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.hint = hint
        self.status = status
        self.request_id = request_id
        # Read now: click shows the error once the command's context is gone.
        ctx = click.get_current_context(silent=True)
        self.for_program = ctx is not None and ctx.meta.get(FORMAT_META, "table") != "table"

    def show(self, file: Any = None) -> None:
        if self.for_program:
            fields = {
                "code": self.code,
                "message": self.message,
                "hint": self.hint,
                "request_id": self.request_id,
            }
            # One line, so it is the last line of stderr. JSON is also valid YAML.
            line = json.dumps({"error": {k: v for k, v in fields.items() if v}})
            click.echo(line, file=file, err=True)
            return
        click.echo(f"error: {self.message}", file=file, err=True)
        if self.hint:
            click.echo(f"hint: {self.hint}", file=file, err=True)


def as_cli_error(exc: Exception) -> click.ClickException:
    """Give any failure a code. click's own errors keep their text for people."""
    if isinstance(exc, CliError):
        return exc
    if isinstance(exc, click.ClickException):
        code = "usage" if isinstance(exc, click.UsageError) else "error"
        error = CliError(exc.format_message(), code)
        error.exit_code = exc.exit_code
        return error if error.for_program else exc
    if isinstance(exc, (keystone_errors.ConnectionError, keystone_errors.DiscoveryFailure)):
        return CliError(str(exc), "unreachable")
    if isinstance(exc, openstack.exceptions.NotSupported):  # "no version found": it is down
        return CliError(str(exc), "unavailable")
    if isinstance(exc, openstack.exceptions.ResourceTimeout):
        return CliError(str(exc), "timeout")
    if isinstance(exc, (openstack.exceptions.SDKException, keystone_errors.ClientException)):
        status = getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
        return CliError(
            str(exc),
            http_code(status),
            status=status,
            request_id=getattr(exc, "request_id", None),
        )
    return CliError(
        f"unexpected {type(exc).__name__}: {exc}",
        "internal_error",
        hint="set NUBOR_DEBUG=1 to see where it failed",
    )


# "Several have that name": the SDK sees it in a list, Magnum answers 409 to the name.
SEVERAL = (openstack.exceptions.DuplicateResource, openstack.exceptions.ConflictException)


def find_or_exit(finder: Callable[..., Any], name_or_id: str, resource_label: str) -> Any:
    """Run a `conn.*.find_*(name_or_id, ignore_missing=False)` call and turn
    "none" and "more than one" into errors that say what to do next."""
    try:
        return finder(name_or_id, ignore_missing=False)
    except openstack.exceptions.NotFoundException:
        raise CliError(f"no {resource_label} found matching '{name_or_id}'", "not_found") from None
    except SEVERAL:
        raise CliError(
            f"more than one {resource_label} is named '{name_or_id}'",
            "ambiguous_name",
            hint="use the id instead; the list command shows it with --format json",
        ) from None


def refuse_existing(finder: Callable[..., Any], name: str, resource_label: str) -> None:
    """Stop a create whose name is taken. OpenStack would accept it, so a create
    repeated after a lost reply used to leave two resources behind."""
    # shortcut: two creates at the same moment can still both pass; if that ever
    # matters, the check has to move to the server.
    detail = ""
    try:
        existing = finder(name, ignore_missing=False)
        if not existing:
            return
        # Magnum also answers to names, and then the SDK leaves the name in `id`.
        existing_id = getattr(existing, "uuid", None) or existing.id
        detail = f" (id: {existing_id}, status: {existing.status})"
    except openstack.exceptions.NotFoundException:
        return
    except SEVERAL:
        pass  # which is still a no
    raise CliError(f"{resource_label} '{name}' already exists{detail}", "already_exists")
