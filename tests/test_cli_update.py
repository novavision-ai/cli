import io
import json
import sys

import pytest

from novavision import __version__
from novavision.cli import NovaVisionCLI
from novavision.cli_update import (
    UpdateCheck,
    begin_update_check,
    cache_is_fresh,
    cache_path,
    finish_update_check,
    format_notice,
    is_development_install,
    read_cache,
    running_outside_site_packages,
    version_is_newer,
    write_cache,
)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"status {self.status_code}")

    def json(self):
        return self._payload


def test_version_compare_handles_multi_digit_releases():
    assert version_is_newer("0.1.10", "0.1.9")
    assert not version_is_newer("0.1.7", "0.1.7")
    assert not version_is_newer("0.1.6", "0.1.7")
    assert not version_is_newer("not-a-version", "0.1.7")


def test_fresh_cache_skips_the_network(nv_home, monkeypatch):
    monkeypatch.setattr("novavision.cli_update.is_development_install", lambda: False)
    write_cache("0.2.0", checked_at=1_000)
    monkeypatch.setattr("novavision.cli_update.time.time", lambda: 1_000 + 60)
    monkeypatch.setattr("novavision.cli_update.stdout_is_tty", lambda: True)
    def fail_get(*args, **kwargs):
        raise AssertionError("network check should not run")

    monkeypatch.setattr("novavision.cli_update.requests.get", fail_get)
    check = begin_update_check()
    assert check.latest == "0.2.0"
    assert check.thread is None
    assert cache_is_fresh(read_cache(), now=1_000 + 60)


def test_stale_cache_refreshes_and_notifies(nv_home, monkeypatch):
    monkeypatch.setattr("novavision.cli_update.is_development_install", lambda: False)
    write_cache("0.1.0", checked_at=1_000)
    monkeypatch.setattr("novavision.cli_update.stdout_is_tty", lambda: True)
    monkeypatch.setattr(
        "novavision.cli_update.requests.get",
        lambda *args, **kwargs: FakeResponse({"info": {"version": "9.9.9"}}),
    )
    check = begin_update_check()
    stream = io.StringIO()
    finish_update_check(check, stream=stream)
    assert read_cache()["latest"] == "9.9.9"
    assert stream.getvalue() == format_notice("9.9.9")


def test_failed_refresh_keeps_a_known_newer_release(nv_home, monkeypatch):
    monkeypatch.setattr("novavision.cli_update.is_development_install", lambda: False)
    write_cache("0.2.0", checked_at=1_000)
    monkeypatch.setattr("novavision.cli_update.stdout_is_tty", lambda: True)

    def fail_get(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr("novavision.cli_update.requests.get", fail_get)
    check = begin_update_check()
    stream = io.StringIO()
    finish_update_check(check, stream=stream)
    assert read_cache()["latest"] == "0.2.0"
    assert stream.getvalue() == format_notice("0.2.0")


def test_a_development_install_does_not_check_pypi(monkeypatch):
    monkeypatch.setattr("novavision.cli_update.is_development_install", lambda: True)
    monkeypatch.setattr("novavision.cli_update.stdout_is_tty", lambda: True)
    monkeypatch.setattr(
        "novavision.cli_update.requests.get",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network")),
    )
    assert begin_update_check() is None


def test_check_stays_quiet_for_json_and_pipes(nv_home, monkeypatch):
    monkeypatch.setattr(
        "novavision.cli_update.requests.get",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network")),
    )
    monkeypatch.setattr("novavision.cli_update.stdout_is_tty", lambda: True)
    assert begin_update_check(json_mode=True) is None

    monkeypatch.setattr("novavision.cli_update.stdout_is_tty", lambda: False)
    assert begin_update_check() is None


def test_current_release_does_not_print_a_notice():
    check = UpdateCheck()
    check.latest = __version__
    stream = io.StringIO()
    finish_update_check(check, stream=stream)
    assert stream.getvalue() == ""


def test_notice_recommends_pip():
    assert "Run: pip install --upgrade novavision-cli\n" in format_notice("9.9.9")


def test_development_install_is_detected(monkeypatch):
    monkeypatch.setattr("novavision.cli_update.direct_url_marks_editable", lambda: False)
    monkeypatch.setattr(
        "novavision.cli_update.running_outside_site_packages", lambda: True
    )
    assert is_development_install()

    monkeypatch.setattr(
        "novavision.cli_update.running_outside_site_packages", lambda: False
    )
    assert not is_development_install()
    assert (
        running_outside_site_packages(
            "C:/Python/Lib/site-packages/novavision/cli_update.py"
        )
        is False
    )


def test_run_notifies_after_a_failed_command(monkeypatch, nv_home):
    monkeypatch.setattr(sys, "argv", ["novavision", "whoami"])
    seen = {}
    monkeypatch.setattr(
        "novavision.cli.begin_update_check",
        lambda json_mode=False: seen.setdefault("begin", json_mode) or "token",
    )
    monkeypatch.setattr(
        "novavision.cli.finish_update_check",
        lambda check: seen.setdefault("finish", check),
    )
    with pytest.raises(SystemExit):
        NovaVisionCLI().run()
    assert seen["begin"] is False
    assert seen["finish"] == "token"


def test_json_mode_is_passed_to_the_update_check(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["novavision", "list", "--json"])
    monkeypatch.setattr(NovaVisionCLI, "handle_list_command", lambda self, args: None)
    seen = {}
    monkeypatch.setattr(
        "novavision.cli.begin_update_check",
        lambda json_mode=False: seen.setdefault("begin", json_mode),
    )
    monkeypatch.setattr("novavision.cli.finish_update_check", lambda check: None)
    NovaVisionCLI().run()
    assert seen["begin"] is True


def test_listen_does_not_check_for_cli_updates(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["novavision", "_listen"])
    monkeypatch.setattr("novavision.cli.serve_update_listener", lambda logger: 0)
    called = []
    monkeypatch.setattr(
        "novavision.cli.begin_update_check",
        lambda json_mode=False: called.append("begin"),
    )
    with pytest.raises(SystemExit):
        NovaVisionCLI().run()
    assert called == []


def test_invalid_cache_is_ignored(nv_home):
    path = cache_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"latest": "nope", "checked_at": 1}), encoding="utf-8")
    assert read_cache() is None
