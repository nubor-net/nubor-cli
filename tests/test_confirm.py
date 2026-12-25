from __future__ import annotations

import click
import pytest

from nubor.core.confirm import confirm


def test_quiet_prints_summary_but_never_prompts(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise AssertionError("prompted despite --quiet")

    monkeypatch.setattr("nubor.core.confirm.click.confirm", fail)
    confirm(["about to do a thing"], quiet=True)
    captured = capsys.readouterr()
    assert "about to do a thing" in captured.err
    assert captured.out == ""  # stdout is for the result


def test_accepting_returns(monkeypatch):
    monkeypatch.setattr("nubor.core.confirm.click.confirm", lambda *a, **k: True)
    confirm(["x"], quiet=False)


def test_a_closed_stdin_is_a_no(monkeypatch):
    monkeypatch.setattr("sys.stdin", None)
    with pytest.raises(click.ClickException, match="Aborted"):
        confirm(["x"], quiet=False)


def test_declining_exits_1(monkeypatch):
    monkeypatch.setattr("nubor.core.confirm.click.confirm", lambda *a, **k: False)
    with pytest.raises(click.ClickException, match="Aborted") as excinfo:
        confirm(["x"], quiet=False)
    assert excinfo.value.exit_code == 1
