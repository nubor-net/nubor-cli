"""The container group: Magnum Kubernetes clusters."""

from __future__ import annotations

from pathlib import Path

import click
import openstack

from nubor.core import kube
from nubor.core.config import connect
from nubor.core.confirm import QUIET_OPTION, confirm
from nubor.core.errors import CliError, find_or_exit, refuse_existing
from nubor.core.output import CLOUD_OPTION, FORMAT_OPTION, emit, emit_change


@click.group()
def container() -> None:
    """Magnum Kubernetes clusters."""


@container.group()
def clusters() -> None:
    """Magnum Kubernetes clusters."""


@clusters.command("list")
@CLOUD_OPTION
@FORMAT_OPTION
def clusters_list(cloud_override: str | None, fmt: str) -> None:
    conn = connect(cloud_override)
    rows = [
        {
            "name": c.name,
            "id": c.uuid,
            "status": c.status,
            "node_count": c.node_count,
            "master_count": c.master_count,
            "keypair": c.keypair,
        }
        for c in conn.container_infrastructure_management.clusters()
    ]
    emit(rows, ["name", "status", "node_count", "master_count", "keypair"], fmt)


@clusters.command("describe")
@click.argument("name_or_id")
@CLOUD_OPTION
@FORMAT_OPTION
def clusters_describe(name_or_id: str, cloud_override: str | None, fmt: str) -> None:
    conn = connect(cloud_override)
    cluster = find_or_exit(
        conn.container_infrastructure_management.find_cluster, name_or_id, "cluster"
    )
    row = {**cluster.to_dict(), "id": cluster.uuid}  # found by name, its `id` is that name
    emit([row], list(row), fmt if fmt != "table" else "yaml")


@clusters.command("create")
@click.argument("name")
@click.option("--cluster-template", required=True, help="Cluster template name or ID.")
@click.option("--node-count", required=True, type=int, help="Number of worker nodes.")
@click.option("--master-count", default=1, type=int, show_default=True)
@click.option("--keypair", default=None, help="Keypair for node access.")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def clusters_create(
    name: str,
    cluster_template: str,
    node_count: int,
    master_count: int,
    keypair: str | None,
    quiet: bool,
    cloud_override: str | None,
    fmt: str,
) -> None:
    """Create a new Kubernetes cluster."""
    conn = connect(cloud_override)
    refuse_existing(conn.container_infrastructure_management.find_cluster, name, "cluster")
    template = find_or_exit(
        conn.container_infrastructure_management.find_cluster_template,
        cluster_template,
        "cluster template",
    )
    confirm(
        [
            f"This will create cluster '{name}':",
            f"  template: {template.name} ({template.uuid})",
            f"  nodes:    {node_count} worker(s), {master_count} master(s)",
        ]
        + ([f"  keypair:  {keypair}"] if keypair else []),
        quiet,
    )
    args: dict = {
        "name": name,
        "cluster_template_id": template.uuid,
        "node_count": node_count,
        "master_count": master_count,
    }
    if keypair:
        args["keypair"] = keypair
    cluster = conn.container_infrastructure_management.create_cluster(**args)
    emit_change(
        f"Created cluster '{name}' (id: {cluster.uuid}). Provisioning takes a while.",
        {"name": name, "id": cluster.uuid},
        fmt,
    )


@clusters.command("delete")
@click.argument("name_or_id")
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def clusters_delete(name_or_id: str, quiet: bool, cloud_override: str | None, fmt: str) -> None:
    """Delete a Kubernetes cluster."""
    conn = connect(cloud_override)
    cluster = find_or_exit(
        conn.container_infrastructure_management.find_cluster, name_or_id, "cluster"
    )
    confirm(
        [
            f"This will delete cluster '{cluster.name}' "
            f"(id: {cluster.uuid}, status: {cluster.status}) and all of its nodes."
        ],
        quiet,
        default=False,
    )
    conn.container_infrastructure_management.delete_cluster(cluster)
    emit_change(
        f"Deleted cluster '{cluster.name}'.", {"name": cluster.name, "id": cluster.uuid}, fmt
    )


@clusters.command("resize")
@click.argument("name_or_id")
@click.argument("node_count", type=click.IntRange(min=1))
@QUIET_OPTION
@CLOUD_OPTION
@FORMAT_OPTION
def clusters_resize(
    name_or_id: str, node_count: int, quiet: bool, cloud_override: str | None, fmt: str
) -> None:
    """Resize a Kubernetes cluster to NODE_COUNT worker nodes."""
    conn = connect(cloud_override)
    magnum = conn.container_infrastructure_management
    cluster = find_or_exit(magnum.find_cluster, name_or_id, "cluster")
    confirm(
        [
            f"This will resize cluster '{cluster.name}' ({cluster.uuid}):",
            f"  workers: {cluster.node_count} -> {node_count}",
        ],
        quiet,
    )
    # Not cluster.resize(): openstacksdk 4.18 asks without an API version, which
    # Magnum refuses, and fails to read the reply when it does get one.
    reply = magnum.post(
        f"/clusters/{cluster.uuid}/actions/resize",
        json={"node_count": node_count},
        microversion="1.7",
    )
    openstack.exceptions.raise_from_response(reply)
    emit_change(
        f"Resizing cluster '{cluster.name}' to {node_count} worker(s).",
        {"name": cluster.name, "id": cluster.uuid, "node_count": node_count},
        fmt,
    )


@clusters.command("get-credentials")
@click.argument("name_or_id")
@click.option(
    "--kubeconfig",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="File to write. Defaults to $KUBECONFIG's first entry, else ~/.kube/config.",
)
@click.option(
    "--context", "context_name", default=None, help="Context name. Defaults to the cluster name."
)
@CLOUD_OPTION
@FORMAT_OPTION
def clusters_get_credentials(
    name_or_id: str,
    kubeconfig: Path | None,
    context_name: str | None,
    cloud_override: str | None,
    fmt: str,
) -> None:
    """Write kubeconfig credentials for a cluster, so kubectl can reach it.

    Magnum signs a client certificate from a CSR generated here; the private key
    is written into the kubeconfig and never sent to the cloud.
    """
    conn = connect(cloud_override)
    cluster = find_or_exit(
        conn.container_infrastructure_management.find_cluster, name_or_id, "cluster"
    )
    if not cluster.api_address:
        raise CliError(
            f"cluster '{cluster.name}' has no API address yet (status: {cluster.status})",
            "not_ready",
        )

    magnum = conn.container_infrastructure_management
    # tls_disabled lives on the template, not the cluster.
    template = magnum.get_cluster_template(cluster.cluster_template_id)

    ca_pem = client_pem = key_pem = None
    if not template.is_tls_disabled:
        try:
            ca_pem = magnum.get_cluster_certificate(cluster.uuid).pem
            key_pem, csr_pem = kube.new_csr()
            client_pem = magnum.create_cluster_certificate(
                cluster_uuid=cluster.uuid, csr=csr_pem.decode()
            ).pem
        except openstack.exceptions.SDKException as exc:
            # A cluster that failed to build has no CA to sign against, which
            # is the common case here and not worth a traceback.
            raise CliError(
                f"Magnum would not issue a certificate ({exc})",
                "not_ready",
                hint=f"cluster '{cluster.name}' is {cluster.status}",
            ) from None

    context = context_name or cluster.name
    path = kubeconfig or kube.default_path()
    kube.merge(path, *kube.entries(context, cluster.api_address, ca_pem, client_pem, key_pem))
    emit_change(
        f"Wrote credentials for '{cluster.name}' to {path} (context: {context}).",
        {"name": cluster.name, "id": cluster.uuid, "kubeconfig": str(path), "context": context},
        fmt,
    )
