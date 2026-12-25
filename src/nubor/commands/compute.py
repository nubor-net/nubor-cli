"""OpenStack compute resources: instances, flavors, networks, images, and disks."""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
import sys
import tempfile

import click
import openstack

from nubor.core import ssh as ssh_helpers
from nubor.core.api import ApiConnection
from nubor.core.config import connect
from nubor.core.confirm import QUIET_OPTION, confirm
from nubor.core.errors import CliError, find_or_exit, http_code, refuse_existing
from nubor.core.output import CLOUD_OPTION, FORMAT_OPTION, emit, emit_change


@click.group()
def compute() -> None:
    """Nova, Neutron, Glance, and Cinder resources."""


# --------------------------------------------------------------------------
# instances (Nova)
# --------------------------------------------------------------------------
@compute.group()
def instances() -> None:
    """Nova server instances."""


@instances.command("list")
@CLOUD_OPTION
@FORMAT_OPTION
def instances_list(cloud_override: str | None, fmt: str) -> None:
    conn = connect(cloud_override)
    rows = [
        {
            "name": s.name,
            "id": s.id,
            "status": s.status,
            "flavor": (s.flavor or {}).get("original_name") or (s.flavor or {}).get("id", ""),
            "image": (s.image or {}).get("id", "") if isinstance(s.image, dict) else "",
            "addresses": _addresses(s),
        }
        for s in conn.compute.servers()
    ]
    emit(rows, ["name", "status", "flavor", "addresses"], fmt)


def _addresses(server) -> str:
    return ",".join(a["addr"] for net in (server.addresses or {}).values() for a in net)


@instances.command("describe")
@click.argument("name_or_id")
@CLOUD_OPTION
@FORMAT_OPTION
def instances_describe(name_or_id: str, cloud_override: str | None, fmt: str) -> None:
    conn = connect(cloud_override)
    server = find_or_exit(conn.compute.find_server, name_or_id, "instance")
    emit([server.to_dict()], list(server.to_dict().keys()), fmt if fmt != "table" else "yaml")


@instances.command("create")
@click.argument("name")
@click.option("--flavor", required=True, help="Flavor name or ID.")
@click.option("--image", required=True, help="Image name or ID.")
@click.option("--network", required=True, help="Network name or ID.")
@click.option("--key-name", default=None, help="Keypair to inject.")
@click.option(
    "--static-private-ip",
    is_flag=True,
    help="Reserve a private IP automatically through a persistent Neutron port.",
)
@click.option(
    "--static-external-ip",
    is_flag=True,
    help="Allocate and attach a floating IP automatically.",
)
@click.option(
    "--external-network",
    default=None,
    help="External network name or ID; required only when more than one is available.",
)
@click.option("--wait", is_flag=True, help="Wait until the instance is ACTIVE.")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def instances_create(
    name: str,
    flavor: str,
    image: str,
    network: str,
    key_name: str | None,
    static_private_ip: bool,
    static_external_ip: bool,
    external_network: str | None,
    wait: bool,
    quiet: bool,
    cloud_override: str | None,
    fmt: str,
) -> None:
    """Boot a new instance."""
    conn = connect(cloud_override)
    if not isinstance(conn, ApiConnection):  # there a repeat may finish a half-made one
        refuse_existing(conn.compute.find_server, name, "instance")
    flavor_obj = find_or_exit(conn.compute.find_flavor, flavor, "flavor")
    image_obj = find_or_exit(conn.image.find_image, image, "image")
    network_obj = find_or_exit(conn.network.find_network, network, "network")
    if external_network and not static_external_ip:
        raise click.UsageError("--external-network requires --static-external-ip")
    external_network_obj = (
        _resolve_external_network(conn, external_network) if static_external_ip else None
    )
    confirm(
        [
            f"This will create instance '{name}':",
            f"  flavor:  {flavor_obj.name} ({flavor_obj.id})",
            f"  image:   {image_obj.name} ({image_obj.id})",
            f"  network: {network_obj.name} ({network_obj.id})",
        ]
        + ([f"  keypair: {key_name}"] if key_name else [])
        + (
            ["  private IP: reserve automatically (persistent DHCP port)"]
            if static_private_ip
            else []
        )
        + (
            [
                "  external IP: allocate automatically "
                f"from {external_network_obj.name} ({external_network_obj.id})"
            ]
            if external_network_obj
            else []
        ),
        quiet,
    )
    # Said as it happens: a later step can fail with the instance already there.
    say = functools.partial(click.echo, err=fmt != "table")
    if isinstance(conn, ApiConnection):
        server = conn.create_instance(
            name=name,
            flavor=flavor_obj,
            image=image_obj,
            network=network_obj,
            key_name=key_name,
            static_private=static_private_ip,
            static_external=static_external_ip,
            external_network=external_network_obj,
        )
        if wait:
            server = _wait_for_server(conn, server)
        say(f"Created instance '{server.name}' (id: {server.id}, status: {server.status}).")
        for entries in (server.addresses or {}).values():
            for address in entries:
                say(f"Address: {address.get('addr')}")
        if fmt != "table":
            emit([_created(server)], [], fmt)
        return
    static_port = _reserve_private_port(conn, name, network_obj) if static_private_ip else None
    args: dict = {
        "name": name,
        "flavor_id": flavor_obj.id,
        "image_id": image_obj.id,
        "networks": [{"port": static_port.id}] if static_port else [{"uuid": network_obj.id}],
    }
    if key_name:
        args["key_name"] = key_name
    server = conn.compute.create_server(**args)
    if wait or static_external_ip:
        server = _wait_for_server(conn, server)
    row = _created(server)
    say(f"Created instance '{server.name}' (id: {server.id}, status: {row['status']}).")
    if static_port:
        addresses = ", ".join(
            fixed_ip["ip_address"] for fixed_ip in (getattr(static_port, "fixed_ips", None) or [])
        )
        say(
            f"Reserved private IP{f' {addresses}' if addresses else ''} "
            f"on persistent port '{static_port.name}' (id: {static_port.id})."
        )
        row["private_ip"] = addresses
    if external_network_obj:
        target_port = static_port or _server_port(conn, server, network_obj)
        floating_ip = _reserve_floating_ip(conn, name, external_network_obj, target_port)
        say(f"Reserved external IP {floating_ip.floating_ip_address} (id: {floating_ip.id}).")
        row["external_ip"] = floating_ip.floating_ip_address
    if fmt != "table":
        emit([row], [], fmt)


def _created(server) -> dict:
    return {
        "name": server.name,
        "id": server.id,
        "status": server.status or "BUILD",  # Nova's reply to a create has only the id
        "addresses": _addresses(server),
    }


def _wait_for_server(conn, server):
    try:
        return conn.compute.wait_for_server(server)
    except openstack.exceptions.ResourceFailure as exc:
        server = conn.compute.get_server(server.id)
        fault = getattr(server, "fault", None) or {}
        reason = fault.get("message") or str(exc)
        raise CliError(
            f"instance '{server.name}' (id: {server.id}) entered ERROR: {reason}", "failed"
        ) from None
    except openstack.exceptions.ResourceTimeout:
        raise CliError(
            f"instance '{server.name}' (id: {server.id}) was created but is not ACTIVE yet",
            "timeout",
        ) from None


def _reserve_private_port(conn, instance_name, network):
    port_name = f"{instance_name}-static-private"
    matches = [
        port
        for port in conn.network.ports(network_id=network.id)
        if getattr(port, "name", None) == port_name
    ]
    if len(matches) > 1:
        raise click.ClickException(
            f"multiple ports named '{port_name}' exist on network '{network.name}'"
        )
    if matches:
        port = matches[0]
        if getattr(port, "device_id", None):
            raise click.ClickException(
                f"persistent port '{port_name}' is already attached to device {port.device_id}"
            )
        return port
    return conn.network.create_port(name=port_name, network_id=network.id)


def _resolve_external_network(conn, requested):
    if requested:
        network = find_or_exit(conn.network.find_network, requested, "external network")
        if not getattr(network, "is_router_external", False):
            raise click.ClickException(f"network '{network.name}' is not external")
        return network
    networks = [
        network
        for network in conn.network.networks(is_router_external=True)
        if getattr(network, "is_router_external", False)
    ]
    if not networks:
        raise click.ClickException("no external network is available")
    if len(networks) > 1:
        names = ", ".join(sorted(network.name for network in networks))
        raise click.ClickException(
            f"multiple external networks are available ({names}); "
            "select one with --external-network"
        )
    return networks[0]


def _server_port(conn, server, network):
    ports = list(conn.network.ports(device_id=server.id, network_id=network.id))
    if len(ports) != 1:
        raise click.ClickException(
            f"expected one port for instance '{server.name}' on network '{network.name}', "
            f"found {len(ports)}"
        )
    return ports[0]


def _reserve_floating_ip(conn, instance_name, external_network, target_port):
    description = f"nubor static external IP for {instance_name}"
    matches = [
        floating_ip
        for floating_ip in conn.network.ips()
        if getattr(floating_ip, "description", None) == description
        and getattr(floating_ip, "floating_network_id", None) == external_network.id
    ]
    if len(matches) > 1:
        raise click.ClickException(
            f"multiple floating IPs are reserved for instance '{instance_name}'"
        )
    floating_ip = (
        matches[0]
        if matches
        else conn.network.create_ip(
            floating_network_id=external_network.id,
            description=description,
        )
    )
    attached_port_id = getattr(floating_ip, "port_id", None)
    if attached_port_id and attached_port_id != target_port.id:
        raise click.ClickException(
            f"reserved floating IP {floating_ip.floating_ip_address} is already attached elsewhere"
        )
    if not attached_port_id:
        floating_ip = conn.network.update_ip(floating_ip, port_id=target_port.id)
    return floating_ip


@instances.command("delete")
@click.argument("name_or_id")
@click.option("--wait", is_flag=True, help="Wait until the instance is gone.")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def instances_delete(
    name_or_id: str, wait: bool, quiet: bool, cloud_override: str | None, fmt: str
) -> None:
    """Delete an instance."""
    conn = connect(cloud_override)
    server = find_or_exit(conn.compute.find_server, name_or_id, "instance")
    confirm(
        [f"This will delete instance '{server.name}' (id: {server.id}, status: {server.status})."],
        quiet,
        default=False,
    )
    conn.compute.delete_server(server)
    if wait:
        conn.compute.wait_for_delete(server)
    emit_change(f"Deleted instance '{server.name}'.", {"name": server.name, "id": server.id}, fmt)


@instances.command("start")
@click.argument("name_or_id")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def instances_start(name_or_id: str, quiet: bool, cloud_override: str | None, fmt: str) -> None:
    """Start a stopped instance."""
    conn = connect(cloud_override)
    server = find_or_exit(conn.compute.find_server, name_or_id, "instance")
    confirm([f"This will start instance '{server.name}' (status: {server.status})."], quiet)
    conn.compute.start_server(server)
    emit_change(f"Started instance '{server.name}'.", {"name": server.name, "id": server.id}, fmt)


@instances.command("stop")
@click.argument("name_or_id")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def instances_stop(name_or_id: str, quiet: bool, cloud_override: str | None, fmt: str) -> None:
    """Stop a running instance."""
    conn = connect(cloud_override)
    server = find_or_exit(conn.compute.find_server, name_or_id, "instance")
    confirm([f"This will stop instance '{server.name}' (status: {server.status})."], quiet)
    conn.compute.stop_server(server)
    emit_change(f"Stopped instance '{server.name}'.", {"name": server.name, "id": server.id}, fmt)


@instances.command("reboot")
@click.argument("name_or_id")
@click.option("--hard", is_flag=True, help="Power-cycle instead of requesting a soft reboot.")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def instances_reboot(
    name_or_id: str, hard: bool, quiet: bool, cloud_override: str | None, fmt: str
) -> None:
    """Reboot an instance (soft by default)."""
    conn = connect(cloud_override)
    server = find_or_exit(conn.compute.find_server, name_or_id, "instance")
    reboot_type = "HARD" if hard else "SOFT"
    confirm(
        [
            f"This will {reboot_type.lower()} reboot instance '{server.name}' "
            f"(status: {server.status})."
        ],
        quiet,
    )
    conn.compute.reboot_server(server, reboot_type)
    emit_change(
        f"Rebooted instance '{server.name}' ({reboot_type.lower()}).",
        {"name": server.name, "id": server.id},
        fmt,
    )


@instances.command("ssh-proxy")
@click.argument("command", required=False)
@click.option("--clear", is_flag=True, help="Forget the saved proxy command.")
def instances_ssh_proxy(command: str | None, clear: bool) -> None:
    """Show, set, or clear the proxy `instances ssh` falls back to.

    Once set, a plain `nubor compute instances ssh NAME` tries the direct route
    and goes through the proxy when there is none - no flag to remember:

        nubor compute instances ssh-proxy "cloudflared access ssh --hostname {instance}.ssh.example.net"

    {instance} and {address} are filled in per connection.
    """  # noqa: E501 - the example is a single command, wrapping it would break copy-paste
    if clear:
        ssh_helpers.clear_proxy_command()
        click.echo("Cleared the saved ssh proxy command.")
        return
    if not command:
        click.echo(ssh_helpers.saved_proxy_command() or "(none saved)")
        return
    ssh_helpers.save_proxy_command(command)
    click.echo(f"Saved: {command}")


@instances.command("ssh", context_settings={"ignore_unknown_options": True})
@click.argument("name_or_id")
@click.argument("ssh_args", nargs=-1, type=click.UNPROCESSED)
@click.option("--user", default=None, help="SSH login user (default: resolved from metadata).")
@click.option("--key-file", default=None, help="Private key to use (passed to ssh -i).")
@click.option("--internal-ip", is_flag=True, help="Use the fixed IP, not the floating IP.")
@click.option("--dry-run", is_flag=True, help="Print the ssh command instead of running it.")
@click.option(
    "--ephemeral-key/--no-ephemeral-key",
    default=None,
    help="Mint a short-lived key and inject it via instance metadata "
    "(default: on when the instance or image is marked nubor_agent=true).",
)
@click.option(
    "--tunnel-through",
    metavar="HOST",
    default=None,
    help="Reach the instance via ssh -J HOST when there is no route from here. "
    "Defaults to $NUBOR_SSH_TUNNEL.",
)
@click.option(
    "--proxy-command",
    metavar="CMD",
    default=None,
    help="Reach the instance through an identity-aware proxy (Cloudflare Access, Teleport, "
    "Boundary): passed to ssh as ProxyCommand. ssh expands %h/%p; nubor expands "
    "{instance} and {address}. Defaults to $NUBOR_SSH_PROXY_COMMAND, then the saved one.",
)
@click.option(
    "--key-ttl",
    type=click.IntRange(30, 3600),
    default=300,
    show_default=True,
    help="Seconds an injected ephemeral key stays valid.",
)
@CLOUD_OPTION
def instances_ssh(
    name_or_id: str,
    ssh_args: tuple[str, ...],
    user: str | None,
    key_file: str | None,
    internal_ip: bool,
    dry_run: bool,
    ephemeral_key: bool | None,
    tunnel_through: str | None,
    proxy_command: str | None,
    key_ttl: int,
    cloud_override: str | None,
) -> None:
    """SSH into an instance, resolving its address and login user from Nova.

    Everything after the instance name is handed to ssh untouched, so the usual
    flags and remote commands work:

        nubor compute instances ssh web-1 -- -L 8080:localhost:80
        nubor compute instances ssh web-1 -- uptime

    Your own keys are never touched: ssh picks them up from ~/.ssh/config and
    the agent exactly as if you had typed the address yourself.
    """
    conn = connect(cloud_override)
    server = find_or_exit(conn.compute.find_server, name_or_id, "instance")
    # find_server returns a summary record; addresses only come back in full.
    server = conn.compute.get_server(server.id)

    if server.status != "ACTIVE":
        # Nova already knows this. Finding out by way of a login that times out
        # somewhere behind a proxy is the slowest possible way to be told.
        click.echo(f"error: instance '{server.name}' is {server.status}, not ACTIVE", err=True)
        if server.status in {"SHUTOFF", "SHELVED", "SHELVED_OFFLOADED", "PAUSED", "SUSPENDED"}:
            click.echo(f"hint: nubor compute instances start {server.name}", err=True)
        elif server.status == "BUILD":
            click.echo("hint: it is still building; try again shortly", err=True)
        sys.exit(1)

    address = ssh_helpers.pick_address(server, internal_ip)
    if not address:
        which = "fixed" if internal_ip else "any"
        click.echo(f"error: instance '{server.name}' has no {which} IP address", err=True)
        if not internal_ip:
            click.echo("hint: it may still be building, or need a floating IP", err=True)
        sys.exit(1)

    if not user:
        user, source = ssh_helpers.resolve_user(conn, server)
        if not user:
            click.echo(f"error: nothing declares a login user for '{server.name}'", err=True)
            click.echo("hint: pass --user, or declare it once so every tool knows:", err=True)
            click.echo(
                "        openstack image set --property os_admin_user=ubuntu <image>", err=True
            )
            sys.exit(1)
        click.echo(f"# login user '{user}' from {source}", err=True)

    if ephemeral_key is None:  # not forced either way - use it when it will work
        ephemeral_key = ssh_helpers.agent_present(conn, server)

    tunnel = tunnel_through or os.environ.get("NUBOR_SSH_TUNNEL")
    proxy = (
        proxy_command
        or os.environ.get("NUBOR_SSH_PROXY_COMMAND")
        or ssh_helpers.saved_proxy_command()
    )
    if tunnel and proxy:
        # -J is implemented as a ProxyCommand, so setting both means one
        # silently wins. Refuse rather than pick.
        click.echo("error: --tunnel-through and --proxy-command are alternatives", err=True)
        sys.exit(1)

    # Whether anything actually confirmed the address answers. It does not when
    # the route runs through a proxy or a jump host, and a later failure must
    # not then be reported as if the instance had been reached.
    probed = False
    if not dry_run and not tunnel and not (internal_ip and proxy):
        # Try the direct path first and fall back to the proxy on its own, so
        # the common case stays a bare `instances ssh NAME`. The probe is short
        # when there is somewhere to fall back to and patient when there is
        # not, because then the only thing worth waiting for is a booting
        # instance.
        attempts, delay = (1, 1) if proxy else (12, 5)
        if ssh_helpers.wait_for_port(address, attempts=attempts, delay=delay):
            proxy = None  # reachable directly; no need to involve anything else
            probed = True
        elif proxy:
            click.echo(f"# no direct route to {address}, going through the proxy", err=True)
        else:
            # Reported before minting anything: an unreachable address is not
            # the guest's fault, and writing a key we cannot use would only
            # leave litter in the instance's metadata.
            click.echo(f"error: nothing is answering on {address}:22", err=True)
            click.echo("hint: the usual causes, in the order worth checking -", err=True)
            click.echo("        - no floating IP on the instance (or it is not routed)", err=True)
            click.echo("        - a security group that does not allow 22 from here", err=True)
            click.echo("        - the instance is still booting", err=True)
            click.echo("      to go through a proxy or bastion instead, either pass", err=True)
            click.echo("        --proxy-command / --tunnel-through, or save a default:", err=True)
            click.echo(
                f'        nubor compute instances ssh-proxy "{ssh_helpers.EXAMPLE_PROXY_COMMAND}"',
                err=True,
            )
            sys.exit(1)

    if proxy:
        proxy = proxy.format(instance=server.name, address=address)

    workdir = tempfile.mkdtemp(prefix="nubor-ssh-") if ephemeral_key and not dry_run else None
    metadata_key = None
    try:
        if workdir:
            key_file, public_key = ssh_helpers.mint_ephemeral_key(workdir)
            metadata_key = ssh_helpers.inject_key(conn, server, user, public_key, key_ttl)
            click.echo(f"# injected an ephemeral key, valid {key_ttl}s", err=True)

        cmd = ["ssh"]
        if key_file:
            # IdentitiesOnly stops ssh offering every key in the agent first and
            # tripping MaxAuthTries before it reaches this one.
            cmd += ["-i", key_file, "-o", "IdentitiesOnly=yes"]
        if proxy:
            cmd += ["-o", f"ProxyCommand={proxy}"]
        if tunnel:
            # ProxyJump reaches an instance with no route from here by way of
            # one that has. ssh carries the ephemeral key through unchanged.
            cmd += ["-J", tunnel]
        cmd += [f"{user}@{address}", *ssh_args]

        click.echo(f"# {' '.join(cmd)}", err=True)
        if dry_run:
            if ephemeral_key:
                click.echo("# (would inject an ephemeral key first)", err=True)
            return
        key_name = getattr(server, "key_name", None)  # an API reply may leave it out
        if not workdir and key_name:
            # We cannot supply the key, only name the one the instance booted
            # with, so a "Permission denied" has an obvious lead to follow.
            click.echo(f"# instance keypair: {key_name}", err=True)

        base = cmd[: -len(ssh_args)] if ssh_args else cmd
        if workdir and not ssh_helpers.wait_for_key(base):
            if probed:
                # The port answered, so the login is the part that failed.
                click.echo(
                    f"error: {server.name} answers on {address}:22, but it never accepted the key",
                    err=True,
                )
                click.echo(
                    "hint: check 'systemctl status nubor-ssh-agent' in the guest "
                    f"(user '{user}' must exist there)",
                    err=True,
                )
            else:
                # Nothing verified the route, so the guest agent is only one of
                # the candidates and naming it alone would be a guess.
                route = "the jump host" if tunnel else "the proxy command"
                click.echo(f"error: could not log in to {server.name} through {route}", err=True)
                click.echo("hint: any of these, and nothing here can tell them apart -", err=True)
                click.echo(f"        - {route} does not reach {address}:22", err=True)
                click.echo(
                    "        - the guest agent is not running "
                    f"('systemctl status nubor-ssh-agent', user '{user}')",
                    err=True,
                )
                click.echo(
                    "      to see which, run the ssh command printed above by hand", err=True
                )
            sys.exit(1)
        try:
            sys.exit(subprocess.call(cmd))
        except FileNotFoundError:
            click.echo("error: no 'ssh' client found on PATH", err=True)
            sys.exit(1)
    finally:
        # Revoke on the way out, however we leave. The expiry is the backstop
        # for what this cannot cover (SIGKILL, lost network).
        if metadata_key:
            try:
                conn.compute.delete_server_metadata(server, [metadata_key])
            except openstack.exceptions.SDKException as exc:
                click.echo(f"warning: could not revoke ephemeral key ({exc})", err=True)
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)


# --------------------------------------------------------------------------
# images (Glance)
# --------------------------------------------------------------------------
@compute.group()
def images() -> None:
    """Glance images."""


@images.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include images without nubor_agent=true.")
@CLOUD_OPTION
@FORMAT_OPTION
def images_list(show_all: bool, cloud_override: str | None, fmt: str) -> None:
    """List images carrying the nubor agent (--all for every image).

    An image without nubor_agent=true still boots fine; it just cannot take an
    ephemeral key, so it is hidden here to keep the supported set obvious.
    """
    conn = connect(cloud_override)
    listed = [i for i in conn.image.images() if show_all or ssh_helpers.has_agent_property(i)]
    rows = [
        {
            "name": i.name,
            "id": i.id,
            "status": i.status,
            "size_bytes": i.size,
            "visibility": i.visibility,
            "nubor_agent": ssh_helpers.has_agent_property(i),
        }
        for i in listed
    ]
    columns = ["name", "status", "size_bytes", "visibility"]
    if show_all:
        columns.append("nubor_agent")
    if not rows and not show_all:
        # Silence here would read as "no images", which is a different problem.
        click.echo("No images carry nubor_agent=true. Use --all to see them.", err=True)
        click.echo("hint: openstack image set --property nubor_agent=true <image>", err=True)
        if fmt == "table":
            return
    emit(rows, columns, fmt)


@images.command("prune")
@click.option("--dry-run", is_flag=True, help="List what would go, then stop.")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def images_prune(dry_run: bool, quiet: bool, cloud_override: str | None, fmt: str) -> None:
    """Delete images carrying neither nubor_agent=true nor nubor_keep=true.

    Mark service images - Octavia amphora, Trove guest, Manila, Magnum node
    images - with nubor_keep=true first. They will never carry the agent, and
    the cloud loses those services without them:

        openstack image set --property nubor_keep=true amphora-x64-haproxy

    Images an instance is booted from are skipped: Glance refuses those anyway,
    and naming them is more useful than a mid-loop error.
    """
    conn = connect(cloud_override)
    doomed = [
        i
        for i in conn.image.images()
        if not ssh_helpers.has_agent_property(i) and not ssh_helpers.is_protected(i)
    ]
    say = functools.partial(click.echo, err=fmt != "table")
    if not doomed:
        say("Nothing to prune: every image carries nubor_agent=true or nubor_keep=true.")
        if fmt != "table":
            emit([], [], fmt)
        return

    try:
        in_use = {
            (s.image or {}).get("id")
            for s in conn.compute.servers(all_projects=True)
            if isinstance(s.image, dict)
        }
    except openstack.exceptions.HttpException as exc:
        # Without admin we only see our own project's servers, so "unused" here
        # would mean "unused BY ME" - not a safe basis for deleting a shared or
        # public image. Say so instead of quietly pruning someone else's boot
        # image.
        raise CliError(
            "cannot list instances across projects, so 'in use' is unknowable",
            http_code(exc.status_code),
            hint="run as an admin, or protect images with nubor_keep=true",
        ) from None

    keep = [i for i in doomed if i.id in in_use]
    doomed = [i for i in doomed if i.id not in in_use]

    lines = [f"skip   {i.name} (an instance is booted from it)" for i in keep]
    lines += [f"delete {i.name} ({i.id})" for i in doomed]
    results = dict.fromkeys((i.id for i in keep), "in_use")
    if dry_run or not doomed:
        for line in lines:
            say(line)
        say(
            f"\nDry run. {len(doomed)} image(s) would be deleted."
            if doomed
            else "\nNothing left to delete."
        )
        results.update(dict.fromkeys((i.id for i in doomed), "would_delete"))
    else:
        confirm(
            [*lines, f"\nThis will permanently delete {len(doomed)} image(s)."],
            quiet,
            default=False,
        )
        for image in doomed:
            try:
                conn.image.delete_image(image)
                say(f"deleted {image.name}")
                results[image.id] = "deleted"
            except openstack.exceptions.SDKException as exc:
                click.echo(f"error: could not delete {image.name}: {exc}", err=True)
                results[image.id] = "failed"
    if fmt != "table":
        rows = [{"name": i.name, "id": i.id, "result": results[i.id]} for i in [*keep, *doomed]]
        emit(rows, [], fmt)
    failed = list(results.values()).count("failed")
    if failed:
        raise CliError(f"{failed} image(s) could not be deleted", "failed")


# --------------------------------------------------------------------------
# flavors (Nova)
# --------------------------------------------------------------------------
@compute.group()
def flavors() -> None:
    """Nova instance flavors."""


@flavors.command("list")
@CLOUD_OPTION
@FORMAT_OPTION
def flavors_list(cloud_override: str | None, fmt: str) -> None:
    conn = connect(cloud_override)
    rows = [
        {
            "name": flavor.name,
            "id": flavor.id,
            "vcpus": flavor.vcpus,
            "ram_mb": flavor.ram,
            "disk_gb": flavor.disk,
            "public": flavor.is_public,
        }
        for flavor in conn.compute.flavors()
    ]
    emit(rows, ["name", "vcpus", "ram_mb", "disk_gb", "public"], fmt)


# --------------------------------------------------------------------------
# networks (Neutron)
# --------------------------------------------------------------------------
@compute.group()
def networks() -> None:
    """Neutron networks."""


@networks.command("list")
@CLOUD_OPTION
@FORMAT_OPTION
def networks_list(cloud_override: str | None, fmt: str) -> None:
    conn = connect(cloud_override)
    rows = [
        {
            "name": network.name,
            "id": network.id,
            "status": network.status,
            "shared": network.is_shared,
            "external": network.is_router_external,
            "subnets": ",".join(network.subnet_ids or []),
        }
        for network in conn.network.networks()
    ]
    emit(rows, ["name", "status", "shared", "external", "subnets"], fmt)


# --------------------------------------------------------------------------
# disks (Cinder)
# --------------------------------------------------------------------------
@compute.group()
def disks() -> None:
    """Cinder block-storage volumes."""


@disks.command("list")
@CLOUD_OPTION
@FORMAT_OPTION
def disks_list(cloud_override: str | None, fmt: str) -> None:
    conn = connect(cloud_override)
    rows = [
        {
            "name": v.name,
            "id": v.id,
            "status": v.status,
            "size_gb": v.size,
            "attached_to": ",".join(a.get("server_id", "") for a in (v.attachments or [])),
        }
        for v in conn.block_storage.volumes()
    ]
    emit(rows, ["name", "status", "size_gb", "attached_to"], fmt)


@disks.command("create")
@click.argument("name")
@click.option("--size", required=True, type=int, help="Size in GB.")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def disks_create(name: str, size: int, quiet: bool, cloud_override: str | None, fmt: str) -> None:
    """Create a new volume."""
    conn = connect(cloud_override)
    if not isinstance(conn, ApiConnection):  # as for instances, the API decides
        refuse_existing(conn.block_storage.find_volume, name, "disk")
    confirm([f"This will create disk '{name}' ({size} GB)."], quiet)
    volume = conn.block_storage.create_volume(name=name, size=size)
    emit_change(
        f"Created disk '{volume.name}' (id: {volume.id}, status: {volume.status}).",
        {"name": volume.name, "id": volume.id, "status": volume.status, "size_gb": size},
        fmt,
    )


@disks.command("delete")
@click.argument("name_or_id")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def disks_delete(name_or_id: str, quiet: bool, cloud_override: str | None, fmt: str) -> None:
    """Delete a volume."""
    conn = connect(cloud_override)
    volume = find_or_exit(conn.block_storage.find_volume, name_or_id, "disk")
    confirm(
        [
            f"This will delete disk '{volume.name}' "
            f"(id: {volume.id}, size: {volume.size} GB, status: {volume.status})."
        ],
        quiet,
        default=False,
    )
    conn.block_storage.delete_volume(volume)
    emit_change(f"Deleted disk '{volume.name}'.", {"name": volume.name, "id": volume.id}, fmt)
