# nubor for scripts and AI agents

## Using nubor

Add `--format json` to every `compute` and `container` command (only `ssh` and
`ssh-proxy` do not take it).

- stdout has only the result, always as a list, even for one resource.
  Progress and questions go to stderr.
- Exit codes: 0 done, 1 failed, 2 wrong command line.
- When it fails, the last line of stderr is
  `{"error": {"code": ..., "message": ..., "hint": ..., "request_id": ...}}`.
  `hint` and `request_id` may be missing. With exit code 2 it can be plain
  text instead, because a mistyped option is found before `--format` is read.

### Before you change something

- Use the `id` from the lists. Names are not unique.
- Changes ask first. `-q` skips the question: use it only for a change that a
  person asked for. Without `-q` and with nobody to answer, nothing is changed.
- Commands return when the cloud accepts the change, not when it is finished.
  Add `--wait` (instance create and delete) or look at `describe`.
- After a failed or lost create, look before you repeat it. With `--direct`, a
  repeat is safe: a name that is taken gives `already_exists`.
- `images prune` deletes for good. Run it with `--dry-run` first.

### Access

- By default nubor calls the Nubor API. A person logs in with MFA
  (`nubor auth login`), and the session lasts eight hours at most.
- `--direct` calls a private OpenStack with a profile from `clouds.yaml`, with
  everything that profile may do. nubor has no read-only mode: to only look
  around, use a credential with the `reader` role.
- Clusters and `images prune` need `--direct`.
- Never print `clouds.yaml` or a kubeconfig. They hold credentials.

### Error codes

| Code | Meaning |
|---|---|
| `usage` | The command line is wrong |
| `not_found` | Nothing has that name or id |
| `ambiguous_name` | Several things have that name: use the id |
| `already_exists` | The name is taken; the message has the id |
| `not_confirmed` | The answer was no, or nobody answered |
| `not_logged_in` | No valid session or credential: a person must fix it |
| `forbidden` | Not allowed, or over the quota |
| `invalid_request`, `conflict` | The cloud refused the request |
| `not_ready` | The cluster cannot give credentials now |
| `failed` | It was tried and it did not work |
| `timeout` | Still not finished; it may finish later |
| `unreachable` | No answer. A change may have been made all the same |
| `rate_limited`, `unavailable` | Wait, then try again |
| `configuration` | The connection settings are wrong |
| `internal_error` | A bug in nubor. `NUBOR_DEBUG=1` shows where |
| `error` | Anything else: read the message |

Without `--direct`, the Nubor API and its login server can also send codes of
their own, such as `validation_error` or `invalid_grant` (log in again).

## Changing this repository

- Run `pytest`, `ruff check .` and `ruff format --check .`; CI runs the same.
- Tests never touch a network: use the `fake_conn` fixture. Do not try changes
  on a real cloud.
- Use what `src/nubor/core` has: `FORMAT_OPTION`, `emit` and `emit_change` for
  output, `confirm` before a change (`default=False` for deletions), and
  `CliError` with a code for failures. New codes go in the table above.
- Describe changes under `[Unreleased]` in `CHANGELOG.md`. The version is only
  in `src/nubor/__init__.py`, and [RELEASING.md](RELEASING.md) says when to
  change it.
