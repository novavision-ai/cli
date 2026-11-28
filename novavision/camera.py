"""`novavision camera discover`: find the cameras plugged into this machine and, with --register, record them in Suite.

The search is done by the local agent of the installed server (POST /camera/scan on the agent's port, with the agent's
ACCESS_TOKEN); the agent lists and opens the cameras itself, so nothing like OpenCV or pypylon is installed on the
host. Recording uses the device's own token (DEVICE_ACCESS_TOKEN in the server's .env): Suite takes the device and its
workspace from the token.
"""

import json
import time

import requests

from novavision.update_listener import load_listen_targets, read_env_file

SCAN_TIMEOUT = 120
POLL_SECONDS = 0.7
RECORDABLE_TYPES = ("usb_camera", "basler")


def agent_address(server_folder):
    """The local agent's address and key, from the server's .env."""
    env = {}
    env.update(read_env_file(server_folder.parent / ".env"))
    env.update(read_env_file(server_folder / ".env"))
    port = env.get("DIGINOVA_WSL_SERVICE_PORT")
    if not port:
        return None, None
    scheme = "https" if str(env.get("DIGINOVA_WSL_SERVICE_SSL", "")).lower() in ("1", "true", "enable", "enabled") else "http"
    return f"{scheme}://localhost:{port}", env.get("ACCESS_TOKEN")


def scan(target, frames=True, post=requests.post, get=requests.get, sleep=time.sleep, notify=None):
    """Ask the local agent to scan and wait for its result."""
    url, token = target.get("agent_url"), target.get("agent_token")
    if not url or not token:
        raise RuntimeError("The local agent's address or key is missing in the server's .env.")
    headers = {"access-token": token}
    try:
        started = post(f"{url}/camera/scan", headers=headers, json={"frames": frames}, timeout=30)
    except requests.RequestException:
        raise RuntimeError(f"The local agent at {url} did not answer. Start the server first (novavision start server).")
    if started.status_code == 404:
        raise RuntimeError("The local agent is out of date; update the server to find cameras.")
    started.raise_for_status()
    scan_id = started.json()["scan_id"]
    waited = 0.0
    while waited < SCAN_TIMEOUT:
        state = get(f"{url}/camera/scan/{scan_id}", headers=headers, timeout=30).json()
        if state.get("status") == "done":
            return state["result"]
        if state.get("status") == "error":
            raise RuntimeError(f"camera scan failed: {state.get('error')}")
        sleep(POLL_SECONDS)
        waited += POLL_SECONDS
    raise RuntimeError(f"the camera scan did not finish in {SCAN_TIMEOUT} s")


def recordable(camera):
    return camera.get("type") in RECORDABLE_TYPES and bool(camera.get("hardware_id")) and camera.get("status") != "error"


def register_payload(cameras):
    """What Suite records for each camera that can be recorded."""
    return [
        {
            "camera_type": camera["type"],
            "hardware_id": camera["hardware_id"],
            "hardware_interface": camera.get("hardware_interface"),
            "name": camera.get("name") or camera["hardware_id"],
            "source": camera.get("source"),
        }
        for camera in cameras
        if recordable(camera)
    ]


def describe(camera):
    """One line for the terminal."""
    parts = [camera.get("name") or "?"]
    if camera.get("type") == "basler":
        parts.append("Basler " + ("GigE" if camera.get("hardware_interface") == "gige" else "USB3"))
        if camera.get("hardware_id"):
            parts.append("#" + str(camera["hardware_id"]))
    elif camera.get("path"):
        parts.append(camera["path"])
    if camera.get("width") and camera.get("height"):
        size = f"{camera['width']}x{camera['height']}"
        parts.append(size + (f" @ {camera['fps']} fps" if camera.get("fps") else ""))
    status = camera.get("status", "?")
    if status == "busy" and camera.get("busy_by"):
        status += f" ({camera['busy_by']})"
    elif status == "error" and camera.get("error"):
        status += f" ({camera['error']})"
    parts.append(status)
    if not recordable(camera) and camera.get("status") != "error":
        parts.append("no stable identity, cannot be recorded")
    return " · ".join(parts)


def find_target(server_name=None, home=None):
    """The installed server: its local agent (scan) and its device in Suite (record)."""
    targets = [t for t in load_listen_targets(server_name, home=home)]
    if not targets:
        raise RuntimeError("No installed server was found. Install a server first.")
    if len(targets) > 1 and not server_name:
        names = ", ".join(t["folder_name"] for t in targets)
        raise RuntimeError(f"More than one server is installed ({names}); choose one with --id.")
    target = dict(targets[0])
    target["agent_url"], target["agent_token"] = agent_address(target["server_folder"])
    return target


def require_suite(target):
    if not target.get("web_api") or not target.get("device_access_token"):
        raise RuntimeError("The server's .env has no Suite address or device token; reinstall the server.")


def _headers(target):
    return {"Authorization": f"Bearer {target['device_access_token']}"}


def fetch_locations(target, get=requests.get):
    response = get(f"{target['web_api'].rstrip('/')}/device/camera/locations", headers=_headers(target), timeout=30)
    response.raise_for_status()
    return response.json()


def location_field(location):
    """An existing location goes by its id (int), a new or typed one by its name (a name of digits stays a name)."""
    if isinstance(location, int):
        return {"id_location": str(location)}
    return {"location": str(location)}


def register(target, location, cameras, post=requests.post):
    response = post(
        f"{target['web_api'].rstrip('/')}/device/camera/register",
        headers=_headers(target),
        data=dict(location_field(location), cameras=json.dumps(cameras)),
        timeout=30,
    )
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code not in (200, 201):
        message = body.get("message") if isinstance(body, dict) else None
        raise RuntimeError(f"Suite refused the cameras ({response.status_code}): {message or body}")
    return body
