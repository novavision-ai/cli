import json

import pytest

from novavision import camera
from novavision.cli import NovaVisionCLI

C920 = "usb-046d_HD_Pro_Webcam_C920_8F1A2B3C-video-index0"

PROBE = {
    "version": 1,
    "errors": [],
    "cameras": [
        {"type": "usb_camera", "hardware_id": C920, "hardware_interface": "usb", "path": "/dev/video0", "source": "0",
         "name": "HD Pro Webcam C920", "status": "ok", "width": 1920, "height": 1080, "fps": 30.0},
        {"type": "usb_camera", "hardware_id": None, "path": "/dev/video2", "source": "2", "name": "Cam", "status": "ok"},
        {"type": "basler", "hardware_id": "23456789", "hardware_interface": "usb3", "source": None,
         "name": "acA1920-40uc", "status": "busy", "busy_by": "kapi-sayimi"},
    ],
}


def _target():
    return {
        "folder_name": "6632B8", "web_api": "http://localhost/api/", "device_access_token": "device-token",
        "agent_url": "http://localhost:7001", "agent_token": "agent-key",
    }


def _scan(document=PROBE):
    calls = []

    def scan(target, frames=True):
        calls.append(frames)
        return document

    return scan, calls


class Response:
    def __init__(self, body, status=200):
        self.body = body
        self.status_code = status

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_only_cameras_with_a_stable_identity_are_recorded():
    payload = camera.register_payload(PROBE["cameras"])

    assert payload == [
        {"camera_type": "usb_camera", "hardware_id": C920, "hardware_interface": "usb", "name": "HD Pro Webcam C920", "source": "0"},
        {"camera_type": "basler", "hardware_id": "23456789", "hardware_interface": "usb3", "name": "acA1920-40uc", "source": None},
    ]


def test_describe_tells_size_holder_and_why_a_camera_cannot_be_recorded():
    lines = [camera.describe(c) for c in PROBE["cameras"]]

    assert lines[0] == "HD Pro Webcam C920 · /dev/video0 · 1920x1080 @ 30.0 fps · ok"
    assert lines[1].endswith("no stable identity, cannot be recorded")
    assert lines[2] == "acA1920-40uc · Basler USB3 · #23456789 · busy (kapi-sayimi)"


def _install(home, name="6632B8", token="device-token"):
    root = home / ".novavision"
    (root / "Server" / name).mkdir(parents=True)
    (root / "servers.json").write_text(json.dumps({name: {"id_device": 7, "host": "http://localhost"}}))
    (root / "Server" / name / ".env").write_text(
        f"WEB_API=http://localhost/api\nDEVICE_ACCESS_TOKEN={token}\nDIGINOVA_WSL_SERVICE_PORT=7001\nACCESS_TOKEN=agent-key\n"
    )


def test_target_comes_from_the_installed_server(nv_home):
    _install(nv_home)

    target = camera.find_target()

    assert target["web_api"] == "http://localhost/api"
    assert target["device_access_token"] == "device-token"
    assert target["agent_url"] == "http://localhost:7001"
    assert target["agent_token"] == "agent-key"


def test_scan_asks_the_local_agent_and_waits_for_its_result():
    states = iter([{"status": "running"}, {"status": "done", "result": PROBE}])
    sent = {}

    def post(url, headers, json, timeout):
        sent.update(url=url, headers=headers, json=json)
        return type("R", (), {"status_code": 200, "json": lambda self: {"scan_id": "abc"}, "raise_for_status": lambda self: None})()

    def get(url, headers, timeout):
        return Response(next(states))

    result = camera.scan(_target(), frames=False, post=post, get=get, sleep=lambda s: None)

    assert result == PROBE
    assert sent == {"url": "http://localhost:7001/camera/scan", "headers": {"access-token": "agent-key"}, "json": {"frames": False}}


def test_scan_failure_and_old_agent_are_reported():
    def post_404(url, headers, json, timeout):
        return type("R", (), {"status_code": 404})()

    with pytest.raises(RuntimeError, match="out of date"):
        camera.scan(_target(), post=post_404)

    def post_ok(url, headers, json, timeout):
        return type("R", (), {"status_code": 200, "json": lambda self: {"scan_id": "abc"}, "raise_for_status": lambda self: None})()

    with pytest.raises(RuntimeError, match="boom"):
        camera.scan(_target(), post=post_ok, get=lambda *a, **k: Response({"status": "error", "error": "boom"}))


def test_no_installed_server_is_an_error(nv_home):
    with pytest.raises(RuntimeError, match="Install a server"):
        camera.find_target()


def test_register_sends_the_list_with_the_device_token():
    sent = {}

    def post(url, headers, data, timeout):
        sent.update(url=url, headers=headers, data=data)
        return Response({"cameras": [{"id_camera": 31, "name": "C920", "created": True}], "errors": []})

    body = camera.register(_target(), "Depo A", [{"camera_type": "usb_camera", "hardware_id": C920}], post=post)

    assert sent["url"] == "http://localhost/api/device/camera/register"
    assert sent["headers"] == {"Authorization": "Bearer device-token"}
    assert sent["data"]["location"] == "Depo A"
    assert json.loads(sent["data"]["cameras"])[0]["hardware_id"] == C920
    assert body["cameras"][0]["id_camera"] == 31


def test_register_refused_by_suite_raises():
    def post(url, headers, data, timeout):
        return Response({"message": "Only a device can do this."}, status=403)

    with pytest.raises(RuntimeError, match="403"):
        camera.register(_target(), "Depo A", [{"camera_type": "usb_camera"}], post=post)


def _args(*argv):
    return NovaVisionCLI().create_parser().parse_args(["camera", "discover", *argv])


def test_discover_parses():
    args = _args("--register", "--location", "Depo A", "--no-frames")

    assert (args.command, args.action, args.register, args.location, args.no_frames) == ("camera", "discover", True, "Depo A", True)


def test_discover_without_register_only_lists(monkeypatch):
    scan, calls = _scan()
    monkeypatch.setattr(camera, "find_target", lambda *a, **k: _target())
    monkeypatch.setattr(camera, "register", lambda *a, **k: pytest.fail("no Suite call without --register"))

    result = NovaVisionCLI().handle_camera_command(_args("--no-frames"), scan=scan)

    assert len(result["cameras"]) == 3
    assert calls == [False]


def test_register_asks_for_a_location_and_uses_the_chosen_id(monkeypatch):
    scan, _ = _scan()
    monkeypatch.setattr(camera, "find_target", lambda *a, **k: _target())
    posted = {}

    def get(url, headers, timeout):
        return Response([{"id_location": 3, "name": "Depo A"}, {"id_location": 4, "name": "Hat B"}])

    def post(url, headers, data, timeout):
        posted.update(data)
        return Response({"cameras": [], "errors": []})

    NovaVisionCLI().handle_camera_command(_args("--register"), scan=scan, post=post, get=get, ask=lambda prompt: "2")

    assert posted["id_location"] == "4"
    assert "location" not in posted
    assert len(json.loads(posted["cameras"])) == 2


def test_a_typed_name_becomes_a_new_location(monkeypatch):
    scan, _ = _scan()
    monkeypatch.setattr(camera, "find_target", lambda *a, **k: _target())
    posted = {}

    def post(url, headers, data, timeout):
        posted.update(data)
        return Response({"cameras": [], "errors": []})

    NovaVisionCLI().handle_camera_command(
        _args("--register"), scan=scan, post=post, get=lambda *a, **k: Response([]), ask=lambda prompt: "Yeni hat"
    )

    assert posted["location"] == "Yeni hat"
    assert "id_location" not in posted


def test_register_with_nothing_recordable_stops(monkeypatch):
    only_unknown = {"version": 1, "errors": [], "cameras": [PROBE["cameras"][1]]}
    scan, _ = _scan(only_unknown)
    monkeypatch.setattr(camera, "find_target", lambda *a, **k: _target())

    with pytest.raises(SystemExit):
        NovaVisionCLI().handle_camera_command(_args("--register", "--location", "Depo A"), scan=scan)


def test_a_location_name_of_digits_is_sent_as_a_name():
    assert camera.location_field("3") == {"location": "3"}
    assert camera.location_field(3) == {"id_location": "3"}


