"""What a script or an agent sees: rows on stdout, coded errors on stderr."""

from __future__ import annotations

import http.client
import io
import json
import time
import urllib.error
from types import SimpleNamespace
from unittest import mock

import click
import keystoneauth1.exceptions
import openstack.exceptions
import pytest
import yaml
from click.testing import CliRunner
from openstack.container_infrastructure_management.v1.cluster import Cluster

from nubor.cli import main
from nubor.core.api import ApiClient, StoredCredentials, _reply_error

CREATE_INSTANCE = "compute instances create x --flavor f --image i --network n -q"
CREATE_DISK = "compute disks create x --size 5 -q"
CREATE_CLUSTER = "container clusters create x --cluster-template t --node-count 1 -q"


class Thing(SimpleNamespace):
    """Any resource. A field the test does not set is None, as the SDK has it."""

    def __init__(self, name="x", **fields):
        super().__init__(**{"name": name, "id": "id-1", "uuid": "id-1", **fields})

    def __getattr__(self, name):
        return None


def run(command, fmt="json", **kwargs):
    return CliRunner().invoke(main, f"{command} --format {fmt}", **kwargs)


def error_of(result):
    assert "Traceback" not in result.output
    return json.loads(result.stderr.splitlines()[-1])["error"]


def set_mock(conn, path, **config):
    conn.configure_mock(**{f"{path}.{key}": value for key, value in config.items()})


@pytest.fixture
def one_of_each(fake_conn):
    """A cloud where everything is called x."""
    found = Thing()
    fake_conn.compute.find_server.return_value = found
    fake_conn.block_storage.find_volume.return_value = found
    fake_conn.container_infrastructure_management.find_cluster.return_value = found
    fake_conn.container_infrastructure_management.post.return_value = mock.Mock(status_code=202)
    fake_conn.image.images.return_value = [found]
    return fake_conn


# --------------------------------------------------------------------------
# rows
# --------------------------------------------------------------------------
def test_every_cloud_command_takes_format():
    def leaves(group, path=()):
        for name, command in group.commands.items():
            if isinstance(command, click.Group):
                yield from leaves(command, (*path, name))
            else:
                yield " ".join((*path, name)), {param.name for param in command.params}

    without = {
        name
        for name, params in leaves(main)
        if name.startswith(("compute", "container")) and "fmt" not in params
    }
    assert without == {"compute instances ssh", "compute instances ssh-proxy"}


@pytest.mark.parametrize(
    ("resource", "source"),
    [
        ("compute instances", "compute.servers"),
        ("compute images", "image.images"),
        ("compute flavors", "compute.flavors"),
        ("compute networks", "network.networks"),
        ("compute disks", "block_storage.volumes"),
        ("container clusters", "container_infrastructure_management.clusters"),
    ],
)
def test_every_list_gives_the_id(fake_conn, resource, source):
    set_mock(fake_conn, source, return_value=[Thing(properties={"nubor_agent": "true"})])
    assert json.loads(run(f"{resource} list").stdout)[0]["id"] == "id-1"


@pytest.mark.parametrize(
    ("command", "extra"),
    [
        ("compute instances start x", {}),
        ("compute instances stop x", {}),
        ("compute instances reboot x", {}),
        ("compute instances delete x", {}),
        ("compute disks delete x", {}),
        ("container clusters delete x", {}),
        ("container clusters resize x 4", {"node_count": 4}),
    ],
)
def test_a_change_leaves_only_its_row_on_stdout(one_of_each, command, extra):
    rows = [{"name": "x", "id": "id-1", **extra}]
    assert json.loads(run(f"{command} -q").stdout) == rows
    # Also when it asks. YAML, because there one stray space is enough to break it.
    assert yaml.safe_load(run(command, "yaml", input="y\n").stdout) == rows


def test_creates_give_the_new_id(fake_conn):
    fake_conn.compute.create_server.return_value = Thing()  # Nova's reply has no status yet
    fake_conn.block_storage.create_volume.return_value = Thing(status="creating")
    fake_conn.container_infrastructure_management.create_cluster.return_value = Thing()

    assert json.loads(run(CREATE_INSTANCE).stdout) == [
        {"name": "x", "id": "id-1", "status": "BUILD", "addresses": ""}
    ]
    assert json.loads(run(CREATE_DISK).stdout) == [
        {"name": "x", "id": "id-1", "status": "creating", "size_gb": 5}
    ]
    assert json.loads(run(CREATE_CLUSTER).stdout) == [{"name": "x", "id": "id-1"}]


def test_a_cluster_found_by_name_shows_its_real_id(fake_conn):
    # What the SDK gives when Magnum answers to a name: that name is left in `id`.
    found = Cluster(id="x", uuid="uuid-1", name="x", status="CREATE_COMPLETE")
    fake_conn.container_infrastructure_management.find_cluster.return_value = found
    assert json.loads(run("container clusters describe x").stdout)[0]["id"] == "uuid-1"
    assert "id: uuid-1" in error_of(run(CREATE_CLUSTER))["message"]


def test_no_matching_images_is_an_empty_list_not_empty_output(fake_conn):
    fake_conn.image.images.return_value = []
    assert json.loads(run("compute images list").stdout) == []


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------
def test_an_error_is_one_json_line_and_stdout_stays_empty(fake_conn):
    fake_conn.compute.find_server.side_effect = openstack.exceptions.NotFoundException()
    result = run("compute instances describe nope")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert error_of(result) == {
        "code": "not_found",
        "message": "no instance found matching 'nope'",
    }


def test_an_ambiguous_name_points_at_the_id(fake_conn):
    fake_conn.compute.find_server.side_effect = openstack.exceptions.DuplicateResource("two")
    magnum = fake_conn.container_infrastructure_management
    magnum.find_cluster.side_effect = openstack.exceptions.ConflictException("two")
    for command in ("compute instances delete x -q", "container clusters delete x -q"):
        error = error_of(run(command))
        assert error["code"] == "ambiguous_name"
        assert "id" in error["hint"]
    fake_conn.compute.delete_server.assert_not_called()
    magnum.delete_cluster.assert_not_called()


def test_an_openstack_refusal_keeps_its_status_and_request_id(fake_conn):
    response = mock.MagicMock(status_code=403, headers={"x-openstack-request-id": "req-7"})
    fake_conn.compute.servers.side_effect = openstack.exceptions.ForbiddenException(
        "Quota exceeded", response=response
    )
    error = error_of(run("compute instances list"))
    assert (error["code"], error["request_id"]) == ("forbidden", "req-7")


def test_a_refused_resize_is_not_reported_as_done(one_of_each):
    refusal = mock.MagicMock(status_code=409, headers={})
    one_of_each.container_infrastructure_management.post.return_value = refusal
    assert error_of(run("container clusters resize x 4 -q"))["code"] == "conflict"


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (keystoneauth1.exceptions.ConnectFailure("no route"), "unreachable"),
        (keystoneauth1.exceptions.DiscoveryFailure("no Keystone there"), "unreachable"),
        (openstack.exceptions.NotSupported("no supported versions"), "unavailable"),
        (openstack.exceptions.ResourceTimeout("too slow"), "timeout"),
    ],
)
def test_an_outage_has_a_code_and_is_one_line_for_people_too(fake_conn, failure, code):
    fake_conn.compute.servers.side_effect = failure
    assert error_of(run("compute instances list"))["code"] == code
    plain = run("compute instances list", "table")
    assert (plain.exit_code, plain.output) == (1, f"error: {failure}\n")


def test_a_bug_is_reported_without_a_traceback_unless_asked(fake_conn, monkeypatch):
    fake_conn.compute.servers.side_effect = AttributeError("no such field")
    error = error_of(run("compute instances list"))
    assert error["code"] == "internal_error"
    assert "AttributeError: no such field" in error["message"]

    monkeypatch.setenv("NUBOR_DEBUG", "1")
    assert isinstance(run("compute instances list").exception, AttributeError)


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("compute disks create x", "Missing option '--size'."),
        (
            "compute disks create x --size a",
            "Invalid value for '--size': 'a' is not a valid integer.",
        ),
    ],
)
def test_a_wrong_command_line_exits_2(fake_conn, command, message):
    result = run(command)
    assert result.exit_code == 2
    assert error_of(result) == {"code": "usage", "message": message}
    assert "Usage:" in run(command, "table").output  # as people know it


# --------------------------------------------------------------------------
# changes nobody meant to make
# --------------------------------------------------------------------------
@pytest.mark.parametrize("answer", ["\n", ""], ids=["enter", "nobody-there"])
@pytest.mark.parametrize(
    ("command", "delete"),
    [
        ("compute instances delete x", "compute.delete_server"),
        ("compute disks delete x", "block_storage.delete_volume"),
        ("compute images prune", "image.delete_image"),
        ("container clusters delete x", "container_infrastructure_management.delete_cluster"),
    ],
)
def test_a_deletion_needs_a_typed_yes(one_of_each, command, delete, answer):
    deleted = mock.Mock()
    set_mock(one_of_each, delete, side_effect=deleted)

    result = run(command, input=answer)
    assert result.exit_code == 1
    assert error_of(result)["code"] == "not_confirmed"
    assert ("hint" in error_of(result)) == (answer == "")  # -q is only news if nobody was there
    deleted.assert_not_called()

    assert run(command, input="y\n").exit_code == 0
    deleted.assert_called_once()


@pytest.mark.parametrize(
    "existing",
    [
        {"return_value": Thing(status="BUILD")},
        {"side_effect": openstack.exceptions.DuplicateResource("two")},
        {"side_effect": openstack.exceptions.ConflictException("two")},
    ],
    ids=["one", "several", "several-in-magnum"],
)
@pytest.mark.parametrize(
    ("command", "finder", "create"),
    [
        (CREATE_INSTANCE, "compute.find_server", "compute.create_server"),
        (CREATE_DISK, "block_storage.find_volume", "block_storage.create_volume"),
        (
            CREATE_CLUSTER,
            "container_infrastructure_management.find_cluster",
            "container_infrastructure_management.create_cluster",
        ),
    ],
)
def test_repeating_a_create_does_not_make_a_second_one(
    fake_conn, command, finder, create, existing
):
    set_mock(fake_conn, finder, **existing)
    set_mock(fake_conn, create, side_effect=AssertionError("created again"))
    error = error_of(run(command))
    assert error["code"] == "already_exists"
    assert "side_effect" in existing or "id-1" in error["message"]


def test_a_timed_out_wait_still_names_the_instance(fake_conn):
    fake_conn.compute.create_server.return_value = Thing(status="BUILD")
    fake_conn.compute.wait_for_server.side_effect = openstack.exceptions.ResourceTimeout("slow")
    error = error_of(run(f"{CREATE_INSTANCE} --wait"))
    assert error["code"] == "timeout"
    assert "id-1" in error["message"]


def test_prune_reports_each_image_and_fails_if_one_stays(fake_conn):
    def delete(image):
        if image.name == "stuck":
            raise openstack.exceptions.ConflictException("busy")

    def outcome(result):
        return {row["id"]: row["result"] for row in json.loads(result.stdout)}

    fake_conn.image.images.return_value = [Thing(n, id=n) for n in ("used", "gone", "stuck")]
    fake_conn.image.delete_image.side_effect = delete
    fake_conn.compute.servers.return_value = [Thing(image={"id": "used"})]

    dry = run("compute images prune --dry-run")
    assert dry.exit_code == 0
    assert outcome(dry) == {"used": "in_use", "gone": "would_delete", "stuck": "would_delete"}

    real = run("compute images prune -q")
    assert real.exit_code == 1
    assert outcome(real) == {"used": "in_use", "gone": "deleted", "stuck": "failed"}
    assert error_of(real)["code"] == "failed"


# --------------------------------------------------------------------------
# through the Nubor API
# --------------------------------------------------------------------------
@pytest.fixture
def api(monkeypatch):
    """The API transport, logged in. The test sets a reply, or an error for a
    write, per path; anything else is an empty list."""
    monkeypatch.delenv("NUBOR_DIRECT")
    session = StoredCredentials("handle", "2030-01-01", "", time.time())
    monkeypatch.setattr(ApiClient, "_stored", lambda self: session)
    replies = {}

    def urlopen(request, timeout):
        reply = replies.get(request.selector, [])
        if isinstance(reply, Exception):
            if request.method != "GET":
                raise reply
            reply = []
        body = json.dumps(reply).encode()
        opened = mock.MagicMock()
        opened.__enter__.return_value = SimpleNamespace(read=lambda: body, headers={}, status=200)
        return opened

    monkeypatch.setattr("nubor.core.api.urllib.request.urlopen", urlopen)
    return replies


def test_an_api_problem_keeps_its_code_and_exits_1(api):
    problem = {
        "title": "Request validation failed",
        "detail": "name",
        "code": "validation_error",
        "request_id": "req-1",
    }
    body = io.BytesIO(json.dumps(problem).encode())
    api["/v1/volumes"] = urllib.error.HTTPError("", 422, "", {}, body)
    result = run(CREATE_DISK)
    assert result.exit_code == 1  # it used to be 422, which a shell cuts to 166
    assert error_of(result) == {
        "code": "validation_error",
        "message": "Request validation failed: name",
        "request_id": "req-1",
    }


@pytest.mark.parametrize(
    "failure", [TimeoutError("timed out"), http.client.IncompleteRead(b"[")], ids=["late", "cut"]
)
def test_a_lost_api_reply_warns_that_the_change_may_be_done(api, failure):
    api["/v1/volumes"] = failure
    error = error_of(run(CREATE_DISK))
    assert error["code"] == "unreachable"
    assert "check before repeating" in error["hint"]


@pytest.mark.parametrize(
    ("status", "body", "code", "message"),
    [
        (
            400,
            b'{"error": "authorization_pending", "error_description": "Still waiting."}',
            "authorization_pending",  # what the login loop waits on, whatever the description
            "Still waiting.",
        ),
        (404, b'{"error": "No such instance"}', "not_found", "No such instance"),
        (502, b"<html>Bad gateway</html>", "unavailable", "request failed (502)"),
        (429, b"", "rate_limited", "request failed (429)"),
    ],
)
def test_other_error_replies_get_a_code_too(status, body, code, message):
    error = _reply_error(status, body)
    assert (error.code, error.message, error.status) == (code, message, status)


def test_prune_does_not_guess_what_other_projects_use(api):
    api["/v1/images"] = [{"id": "i-1", "name": "golden", "properties": {}}]
    result = run("compute images prune --dry-run")
    assert result.exit_code == 1
    assert "--direct" in error_of(result)["message"]


def test_ssh_copes_with_fields_the_api_leaves_out(api, monkeypatch):
    server = {
        "id": "s-1",
        "name": "web",
        "status": "ACTIVE",
        "metadata": {},
        "image": {"id": "i-1"},
        "addresses": {"lan": [{"addr": "10.0.0.5"}]},
    }
    api["/v1/instances"] = [server]
    api["/v1/instances/s-1"] = server
    api["/v1/images"] = [{"id": "i-1", "name": "ubuntu-24.04", "properties": {}}]
    monkeypatch.setattr("nubor.core.ssh.wait_for_port", lambda *a, **k: True)
    with mock.patch("subprocess.call", return_value=0) as called:
        result = CliRunner().invoke(main, "compute instances ssh web")
    assert result.exit_code == 0, result.output
    assert "ubuntu@10.0.0.5" in called.call_args[0][0]
