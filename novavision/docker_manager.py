import json
import os
import re
import socket
import sys
import yaml
import shutil
import subprocess
import time

from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from rich.markup import escape
from novavision.credentials import CredentialsError, hosts_match, load_credentials
from novavision.host_metrics import (
    DEFAULT_PORT,
    publisher_is_responding,
    start_host_metrics,
    stop_host_metrics,
)
from novavision.logger import ConsoleLogger

# CSI / OSC sequences from BuildKit and pip progress bars.
_ANSI_ESCAPE = re.compile(
    r"\x1b(?:[@-Z\\-_]|\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])"
)


HOST_ALIAS = "host.docker.internal"
HOST_ALIAS_ENTRY = "host.docker.internal:host-gateway"
SERVER_TYPE_LABELS = {
    "1": "cloud",
    "cloud": "cloud",
    "2": "edge",
    "edge": "edge",
    "3": "local",
    "local": "local",
}


def server_type_label(value):
    """Map a Suite device type or DEVICE_TYPE env value to edge, local, or cloud."""
    if value is None:
        return None
    return SERVER_TYPE_LABELS.get(str(value).strip().lower())
_HOST_ALIAS_PROBE = (
    "import socket\n"
    "socket.setdefaulttimeout(2)\n"
    "try:\n"
    "    socket.getaddrinfo({hostname!r}, 80)\n"
    "except socket.gaierror as exc:\n"
    "    raise SystemExit(1 if exc.errno == socket.EAI_NONAME else 2)\n"
    "except OSError:\n"
    "    raise SystemExit(2)\n"
).format(hostname=HOST_ALIAS)


def _defines_host_alias(extra_hosts):
    if isinstance(extra_hosts, dict):
        return HOST_ALIAS in extra_hosts
    if not isinstance(extra_hosts, list):
        return False
    for item in extra_hosts:
        if not isinstance(item, str):
            continue
        if item.split(":", 1)[0].strip() == HOST_ALIAS:
            return True
    return False


def _service_needs_host_alias(config):
    if not isinstance(config, dict):
        return False
    mode = str(config.get("network_mode") or "")
    if mode.startswith("container:") or mode.startswith("service:"):
        return False
    return not _defines_host_alias(config.get("extra_hosts"))


def _exec_tool_missing(result):
    if result.returncode == 127:
        return True
    text = "{0}\n{1}".format(result.stderr or "", result.stdout or "").lower()
    return "executable file not found" in text


class DockerManager:
    STATUS_MARK = "●"
    ASCII_STATUS_MARK = "*"
    BOOT_START_RETRIES = 3
    BOOT_RETRY_DELAY_SECONDS = 5
    STACK_READY_TIMEOUT_SECONDS = 180
    STACK_READY_INTERVAL_SECONDS = 2
    NVIDIA_WAIT_TIMEOUT_SECONDS = 120
    READY_PORT_KEYS = (
        "DIGINOVA_WSL_SERVICE_PORT",
        "DIGINOVA_MEDIA_SERVICE_PORT",
    )

    MONTHS = [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ]

    def __init__(self, logger):
        self.log = logger or ConsoleLogger()

    def _metadata_path(self):
        return Path.home() / ".novavision" / "servers.json"

    def _load_server_metadata(self):
        metadata_path = self._metadata_path()
        if not metadata_path.exists():
            return {}

        try:
            with open(metadata_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception as e:
            self.log.warning(f"Could not read server metadata: {e}")
            return {}

    def _host_label(self, host):
        if not host:
            return "Unknown"

        netloc = urlparse(host).netloc or host
        hostname = netloc.lower()
        if hostname.startswith("alfa."):
            return "alfa"
        if hostname.startswith("dev."):
            return "dev"
        if "suite.novavision.ai" in hostname:
            return "suite"
        return netloc

    def _format_created_at(self, created_at):
        if not created_at or created_at == "Unknown":
            return "Unknown"

        value = str(created_at).strip()
        normalized = value.replace("Z", "+00:00")

        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            for date_format in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    dt = datetime.strptime(value, date_format)
                    break
                except ValueError:
                    dt = None
            if dt is None:
                return value

        month = self.MONTHS[dt.month - 1]
        return f"{dt.day} {month} {dt.year}, {dt:%H:%M}"

    def _format_server_details(self, folder, metadata):
        server_metadata = metadata.get(folder.name, {})
        created_at = self._format_created_at(
            server_metadata.get("created_at", "Unknown")
        )
        workspace = server_metadata.get("workspace", "Unknown")
        host = server_metadata.get("host")
        host_label = self._host_label(host)
        service = server_metadata.get("service", {})
        service_status = "enabled" if service.get("enabled") else "disabled"
        running_mark = self._running_status_mark(self._server_is_running(folder))

        return (
            f"{running_mark} {escape(folder.name)} | Created: {escape(str(created_at))} "
            f"| Workspace: {escape(str(workspace))} "
            f"| Host: {escape(str(host_label))} | Service: {escape(service_status)}"
        )

    def _visible_server_folders(self, server_path):
        if not server_path or not Path(server_path).is_dir():
            return []
        return sorted(
            [
                item
                for item in Path(server_path).iterdir()
                if item.is_dir() and not item.name.startswith(".")
            ],
            key=lambda folder: folder.name,
        )

    def _server_record(self, folder, metadata):
        server_metadata = metadata.get(folder.name, {})
        created_at = self._format_created_at(
            server_metadata.get("created_at", "Unknown")
        )
        workspace = server_metadata.get("workspace", "Unknown")
        host_label = self._host_label(server_metadata.get("host"))
        service = server_metadata.get("service", {})
        service_status = "enabled" if service.get("enabled") else "disabled"
        running = self._server_is_running(folder)
        return {
            "id": folder.name,
            "folder": folder,
            "running": running,
            "mark": self._running_status_mark(running),
            "type": self._server_type(folder, server_metadata),
            "created": created_at,
            "workspace": workspace,
            "host": host_label,
            "service": service_status,
            "apps": list(self._server_app_compose_files(folder)),
            "name": server_metadata.get("name") or folder.name,
        }

    def _server_type(self, folder, server_metadata):
        env = {}
        if folder is not None:
            env.update(self._read_env_file(folder.parent))
            env.update(self._read_env_file(folder))
        label = server_type_label(env.get("DEVICE_TYPE"))
        if label:
            return label
        metadata = server_metadata or {}
        label = server_type_label(metadata.get("type")) or server_type_label(
            metadata.get("device_type")
        )
        return label or "Unknown"

    def _plain_server_record(self, record):
        return {
            "id": record["id"],
            "name": record["name"],
            "running": record["running"],
            "type": record["type"],
            "created": record["created"],
            "workspace": record["workspace"],
            "host": record["host"],
            "service": record["service"],
            "apps": record["apps"],
        }

    def _print_server_table(self, records, show_apps=True, numbered=False):
        headers = ["", "ID", "Type", "Created", "Workspace", "Host", "Service"]
        if numbered:
            headers = ["#"] + headers
        if show_apps:
            headers.append("Apps")
        rows = []
        for index, record in enumerate(records, start=1):
            row = [
                record["mark"],
                record["id"],
                record["type"],
                record["created"],
                record["workspace"],
                record["host"],
                record["service"],
            ]
            if numbered:
                row = [str(index)] + row
            if show_apps:
                row.append(", ".join(record["apps"]) if record["apps"] else "-")
            rows.append(row)
        self.log.table(headers, rows)

    def _saved_login_host(self):
        try:
            saved = load_credentials()
        except CredentialsError as exc:
            self.log.warning(str(exc))
            return None
        if not saved:
            return None
        return saved.get("host")

    def _restrict_to_login_host(self, folders, metadata):
        login_host = self._saved_login_host()
        if not login_host:
            return list(folders), 0, None
        visible = []
        hidden = 0
        for folder in folders:
            host = (metadata.get(folder.name) or {}).get("host")
            if hosts_match(host, login_host):
                visible.append(folder)
            else:
                hidden += 1
        return visible, hidden, login_host

    def _note_hidden_servers(self, count):
        if count <= 0:
            return
        if count == 1:
            message = "1 server on another host is not shown."
        else:
            message = f"{count} servers on other hosts are not shown."
        self.log.note(message)

    def list_servers(self):
        folders = self._visible_server_folders(Path.home() / ".novavision" / "Server")
        if not folders:
            self.log.error("No server folders found!")
            return False
        metadata = self._load_server_metadata()
        records = [self._server_record(folder, metadata) for folder in folders]
        if getattr(self.log, "json_mode", False):
            self.log.emit_json(
                [self._plain_server_record(record) for record in records]
            )
            return True
        self._print_server_table(records)
        return True

    def show_status(self, server_name=None):
        hidden = 0
        if server_name:
            folder = self.get_server_folder(server_name)
            if not folder:
                return False
            folders = [folder]
        else:
            folders = self._visible_server_folders(
                Path.home() / ".novavision" / "Server"
            )
            if not folders:
                self.log.error("No server folders found!")
                return False
            metadata = self._load_server_metadata()
            folders, hidden, login_host = self._restrict_to_login_host(
                folders, metadata
            )
            if not folders:
                self.log.error(f"No servers found for {login_host}.")
                self._note_hidden_servers(hidden)
                return False

        metadata = self._load_server_metadata()
        payload = []
        json_mode = getattr(self.log, "json_mode", False)
        for folder in folders:
            record = self._server_record(folder, metadata)
            apps = [
                {
                    "id": app_name,
                    "running": self._compose_is_running(compose_file),
                }
                for app_name, compose_file in self._server_app_compose_files(
                    folder
                ).items()
            ]
            plain = self._plain_server_record(record)
            plain["apps"] = apps
            payload.append(plain)
            if json_mode:
                continue
            self._print_server_table([record], show_apps=False)
            if apps:
                self.log.table(
                    ["", "App"],
                    [
                        [self._running_status_mark(app["running"]), app["id"]]
                        for app in apps
                    ],
                    title=f"Apps on {record['id']}",
                )
            else:
                self.log.info(f"No apps found for server {record['id']}.")
        if json_mode:
            self.log.emit_json(payload[0] if server_name and payload else payload)
        else:
            self._note_hidden_servers(hidden)
        return True

    def show_logs(self, resource_type, resource_id, follow=False, tail=None):
        if resource_type == "server":
            folder = self.get_server_folder(resource_id)
            if not folder:
                return False
            compose_file = folder / "docker-compose.yml"
        elif resource_type == "app":
            _, compose_file = self._find_app(resource_id)
            if not compose_file:
                return False
        else:
            self.log.error("Logs are only available for server or app.")
            return False

        if not compose_file.exists():
            self.log.error(f"No docker-compose.yml found in {compose_file.parent}!")
            return False

        args = ["logs"]
        if follow:
            args.append("--follow")
        if tail is not None:
            args.extend(["--tail", str(tail)])
        try:
            self.run_docker_compose(compose_file, *args, capture=False)
            return True
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            self.log.error(f"Error reading logs: {e}")
            return False

    def _stdout_can_encode_status_marks(self, encoding=None, is_tty=None):
        if encoding is None:
            encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        try:
            f"{self.STATUS_MARK}".encode(encoding)
            return True
        except (LookupError, UnicodeEncodeError):
            pass

        # Windows interactive consoles use Unicode APIs even when encoding is cp1252.
        if sys.platform == "win32":
            if is_tty is None:
                try:
                    is_tty = bool(sys.stdout.isatty())
                except Exception:
                    is_tty = False
            return bool(is_tty)
        return False

    def _running_status_mark(self, running):
        glyph = (
            self.STATUS_MARK
            if self._stdout_can_encode_status_marks()
            else self.ASCII_STATUS_MARK
        )
        color = "green" if running else "red"
        return f"[{color}]{glyph}[/{color}]"

    def choose_server_folder(self, server_path):
        folders = self._visible_server_folders(server_path)
        metadata = self._load_server_metadata()

        if not folders:
            self.log.error("No server folders found!")
            return None

        visible_folders, hidden, login_host = self._restrict_to_login_host(
            folders, metadata
        )
        if not visible_folders:
            self.log.error(f"No servers found for {login_host}.")
            self._note_hidden_servers(hidden)
            return None

        records = [self._server_record(folder, metadata) for folder in visible_folders]
        self._print_server_table(records, numbered=len(visible_folders) > 1)
        self._note_hidden_servers(hidden)
        if len(visible_folders) == 1:
            return visible_folders[0]

        index = self.log.ask_index(
            "Enter the number of the server you want to select",
            len(visible_folders),
        )
        if index is None or not (0 <= index < len(visible_folders)):
            self.log.error("Invalid server selection.")
            return None
        return visible_folders[index]

    def get_server_folder(self, server_name=None):
        server_path = Path.home() / ".novavision" / "Server"
        if server_name:
            server_folder = server_path / server_name
            if not server_folder.is_dir():
                self.log.error(f"Server folder not found: {server_name}")
                return None
            return server_folder
        return self.choose_server_folder(server_path)

    def start_server_folder(self, server_folder, retries=1):
        if not server_folder:
            return False

        docker_compose_file = server_folder / "docker-compose.yml"
        if not docker_compose_file.exists():
            self.log.error(f"No docker-compose.yml found in {server_folder}!")
            return False

        other = self._other_running_server(server_folder)
        if other is not None:
            self.log.error(
                f"Server {other.name} is already running. "
                f"Stop it before starting {server_folder.name}."
            )
            return False

        start_host_metrics(self.log)
        started = self._start_server(docker_compose_file, retries=retries)
        if not started:
            self._stop_host_metrics_if_idle()
        return started

    def stop_server_folder(self, server_folder):
        if not server_folder:
            return False

        docker_compose_file = server_folder / "docker-compose.yml"
        if not docker_compose_file.exists():
            self.log.error(f"No docker-compose.yml found in {server_folder}!")
            return False

        try:
            removed = self._bring_server_down(docker_compose_file)
            self.log.success("Server stopped.")
            if removed:
                self.log.success("Server network removed successfully.")
            self._stop_host_metrics_if_idle()
            return True
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            self.log.error(f"Error stopping server: {e}")
            self._stop_host_metrics_if_idle()
            return False

    def _error_is_network_in_use(self, error):
        text = " ".join(
            part
            for part in (
                getattr(error, "stderr", None),
                getattr(error, "stdout", None),
                str(error),
            )
            if part
        ).lower()
        return "active endpoint" in text or ("network" in text and "in use" in text)

    def _bring_server_down(self, compose_file):
        down_error = None
        try:
            self.run_docker_compose(compose_file, "down", "--volumes")
        except subprocess.CalledProcessError as error:
            down_error = error
        removed = self.remove_network(compose_file)
        if down_error and not self._error_is_network_in_use(down_error):
            raise down_error
        return removed

    def _containers_on_network(self, name):
        result = subprocess.run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"network={name}",
                "--format",
                "{{.ID}}\t{{.Names}}\t{{.State}}",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        containers = []
        if result.returncode != 0:
            return containers
        for line in result.stdout.splitlines():
            container_id, _, rest = line.strip().partition("\t")
            container_name, _, state = rest.partition("\t")
            if container_id:
                containers.append(
                    (container_id, container_name or container_id, state or "")
                )
        return containers

    def _network_can_be_released(self, state):
        return state.lower() in ("exited", "dead", "created")

    def _network_docker_name(self, key, config):
        if not isinstance(config, dict):
            return str(key)
        external = config.get("external")
        if isinstance(external, dict) and external.get("name"):
            return str(external["name"])
        if config.get("name"):
            return str(config["name"])
        return str(key)

    def _compose_network_names(self, compose_file):
        names = []
        for key, config in (
            self._load_compose_yaml(compose_file).get("networks") or {}
        ).items():
            name = self._network_docker_name(key, config)
            if name.endswith("-novavision"):
                names.append(name)
        return names

    def _server_network_names(self, compose_file):
        compose_file = Path(compose_file)
        names = list(self._compose_network_names(compose_file))
        for app_file in self._server_app_compose_files(compose_file.parent).values():
            names.extend(self._compose_network_names(app_file))
        seen = []
        for name in names:
            if name not in seen:
                seen.append(name)
        return seen

    def _owned_container_names(self, compose_file):
        compose_file = Path(compose_file)
        names = {name for _, name in self._compose_service_containers(compose_file)}
        for app_file in self._server_app_compose_files(compose_file.parent).values():
            names.update(
                name for _, name in self._compose_service_containers(app_file)
            )
        return names

    def _service_network_names(self, compose_file, service):
        data = self._load_compose_yaml(compose_file)
        services = data.get("services") or {}
        config = services.get(service) if isinstance(services, dict) else None
        if not isinstance(config, dict):
            config = {}
        key_to_name = {}
        for key, net_config in (data.get("networks") or {}).items():
            key_to_name[str(key)] = self._network_docker_name(key, net_config)
        selected = config.get("networks")
        if isinstance(selected, list):
            keys = [str(item) for item in selected]
        elif isinstance(selected, dict):
            keys = [str(item) for item in selected]
        else:
            keys = list(key_to_name)
        return [
            key_to_name.get(key, key)
            for key in keys
            if key_to_name.get(key, key).endswith("-novavision")
        ]

    def _container_network_names(self, container):
        result = subprocess.run(
            [
                "docker",
                "inspect",
                "-f",
                "{{json .NetworkSettings.Networks}}",
                container,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0 or not (result.stdout or "").strip():
            return set()
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            return set()
        if not isinstance(payload, dict):
            return set()
        return set(payload)

    def _ensure_container_networks(self, container, networks):
        connected = self._container_network_names(container)
        for network in networks:
            if network in connected:
                continue
            result = subprocess.run(
                ["docker", "network", "connect", network, container],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                self.log.warning(
                    f"Could not attach {container} to {network}."
                    + (f" {detail}" if detail else "")
                )

    def _remove_one_network(self, name, owned_names):
        last_detail = ""
        for _ in range(5):
            containers = self._containers_on_network(name)
            releasable = []
            busy = []
            for container_id, container_name, state in containers:
                if (
                    container_name in owned_names
                    and self._network_can_be_released(state)
                ):
                    releasable.append(container_id)
                    continue
                busy.append(container_name)
            if busy:
                self.log.warning(
                    f"Network {name} is still used by {', '.join(busy)}."
                )
                return False
            for container_id in releasable:
                subprocess.run(
                    ["docker", "network", "disconnect", "-f", name, container_id],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            result = subprocess.run(
                ["docker", "network", "rm", name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if result.returncode == 0:
                self.log.success(f"Removed network: {name}")
                return True
            last_detail = (result.stderr or result.stdout or "").strip()
            if "not found" in last_detail.lower():
                return True
            time.sleep(0.4)
        self.log.warning(
            f"Failed to remove network {name}."
            + (f" {last_detail}" if last_detail else "")
        )
        return False

    def remove_network(self, compose_file):
        names = self._server_network_names(compose_file)
        if not names:
            return True
        existing = self._docker_network_names()
        owned = self._owned_container_names(compose_file)
        removed = True
        for name in names:
            if name not in existing:
                continue
            if not self._remove_one_network(name, owned):
                removed = False
        return removed

    def get_docker_build_info(self, compose_file):
        try:
            with open(compose_file, "r") as file:
                compose_data = yaml.safe_load(file)

            services = compose_data.get("services", {})
            build_info = {}

            for service, config in services.items():
                image_name = config.get("image")
                build_context = config.get("build", {}).get("context")
                if image_name and build_context:
                    build_info[service] = {
                        "image": image_name,
                        "context": build_context,
                    }

            if not build_info:
                self.log.error("No buildable services found in docker-compose.yml!")
                return None
            return build_info

        except Exception as e:
            self.log.error(f"Failed to read docker-compose.yml: {e}")
            return None

    def manage_docker(
        self,
        command,
        type,
        app_name=None,
        select_server=True,
        close_apps=False,
        server_name=None,
    ):
        default_path = Path.home() / ".novavision"
        server_path = default_path / "Server"

        if command == "start":
            if type == "server":
                if server_name:
                    return self._start_server_with_listener(
                        self.get_server_folder(server_name)
                    )
                server_folder = (
                    self.choose_server_folder(server_path) if select_server else None
                )
                if server_folder is None and not select_server:
                    server_folders = [
                        item for item in server_path.iterdir() if item.is_dir()
                    ]
                    started = True
                    any_started = False
                    for folder in server_folders:
                        if self.start_server_folder(folder):
                            any_started = True
                        else:
                            started = False
                    self._after_server_start(any_started)
                    return started
                server_folder = server_folder or self.choose_server_folder(server_path)
                return self._start_server_with_listener(server_folder)
            elif type == "app":
                return self._start_app(app_name)

        elif command == "stop":
            if type == "server":
                return self._stop_server(
                    server_path,
                    select_server,
                    close_apps=close_apps,
                    server_name=server_name,
                )
            elif type == "app":
                return self._stop_app(app_name)
        return False

    def _start_server_with_listener(self, server_folder):
        return self._after_server_start(self.start_server_folder(server_folder))

    def _after_server_start(self, started):
        if started:
            from novavision.update_listener import start_update_listener

            start_update_listener(self.log)
        return started

    def _docker_compose_command(self):
        if shutil.which("docker"):
            return ["docker", "compose"]
        if shutil.which("docker-compose"):
            return ["docker-compose"]
        return None

    def _without_obsolete_compose_version(self, text):
        lines = text.splitlines(keepends=True)
        kept = []
        removed = False
        for line in lines:
            if not removed and re.match(r"^version\s*:", line):
                removed = True
                continue
            kept.append(line)
        if not removed:
            return None
        return "".join(kept)

    def _compose_file_for_invocation(self, compose_file):
        compose_file = Path(compose_file)
        stripped_path = compose_file.parent / ".novavision-compose.base.yml"
        try:
            text = compose_file.read_text(encoding="utf-8")
        except OSError:
            return compose_file
        stripped = self._without_obsolete_compose_version(text)
        if stripped is None:
            try:
                stripped_path.unlink()
            except OSError:
                pass
            return compose_file
        stripped_path.write_text(stripped, encoding="utf-8")
        return stripped_path

    def _compose_invocation(
        self, compose_file, *args, extra_global=None, extra_files=None
    ):
        compose_command = self._docker_compose_command()
        if not compose_command:
            return None

        compose_file = Path(compose_file)
        command = list(compose_command)
        if extra_global:
            command.extend(extra_global)
        command.extend(
            [
                "--project-directory",
                str(compose_file.parent),
                "-f",
                str(self._compose_file_for_invocation(compose_file)),
            ]
        )
        for extra_file in extra_files or []:
            command.extend(["-f", str(extra_file)])
        command.extend(args)
        return command

    def _compose_config(self, compose_file):
        """The compose file as docker compose resolves it (.env, ${VARS}, profiles); the raw YAML if that fails."""
        command = self._compose_invocation(compose_file, "config", "--format", "json")
        if command:
            try:
                result = subprocess.run(
                    command, capture_output=True, text=True, encoding="utf-8", errors="replace"
                )
                if result.returncode == 0:
                    return json.loads(result.stdout or "{}") or {}
            except (OSError, ValueError):
                pass
        return self._load_compose_yaml(compose_file)

    @staticmethod
    def _dockerfile_bases(compose_file, build):
        """Base images in the FROM lines of a service's Dockerfile; build stages, scratch and ${ARG} images are left
        to docker, which resolves them itself."""
        if isinstance(build, str):
            build = {"context": build}
        if not isinstance(build, dict):
            return []
        context = Path(compose_file).parent / str(build.get("context") or ".")
        dockerfile = context / str(build.get("dockerfile") or "Dockerfile")
        try:
            lines = dockerfile.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        bases, stages = [], set()
        for line in lines:
            parts = line.split()
            if len(parts) < 2 or parts[0].upper() != "FROM":
                continue
            parts = [part for part in parts[1:] if not part.startswith("--")]
            if not parts:
                continue
            image = parts[0]
            if len(parts) >= 3 and parts[1].upper() == "AS":
                stages.add(parts[2].lower())
            if image.lower() in stages or image == "scratch" or "$" in image or image in bases:
                continue
            bases.append(image)
        return bases

    def server_images(self, compose_file):
        """(images the compose runs as they are, base images of the services it builds here)."""
        config = self._compose_config(compose_file)
        services = config.get("services") if isinstance(config, dict) else None
        pulled, bases = [], []
        for service in (services or {}).values():
            if not isinstance(service, dict):
                continue
            if service.get("build"):
                for base in self._dockerfile_bases(compose_file, service["build"]):
                    if base not in bases:
                        bases.append(base)
            elif service.get("image") and "$" not in str(service["image"]) and service["image"] not in pulled:
                pulled.append(service["image"])
        return pulled, bases

    def _image_present(self, image):
        result = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        return result.returncode == 0

    def _pull_image(self, image):
        """None on success, otherwise the end of docker's error output."""
        try:
            with self.log.loading(f"Downloading {image}"):
                subprocess.run(
                    ["docker", "pull", image],
                    check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
            return None
        except subprocess.CalledProcessError as e:
            lines = [line for line in (e.stderr or e.stdout or "").strip().splitlines() if line.strip()]
            return lines[-1] if lines else f"docker pull exited with {e.returncode}"
        except FileNotFoundError as e:
            return str(e)

    def registry_login(self, registry, username, token):
        """docker login with the token on stdin, never on the command line. True on success."""
        try:
            result = subprocess.run(
                ["docker", "login", "--username", username, "--password-stdin", registry],
                input=token, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
        except FileNotFoundError:
            return False
        return result.returncode == 0

    def present_server_images(self, compose_file):
        pulled, bases = self.server_images(compose_file)
        return [image for image in pulled + bases if self._image_present(image)]

    def ask_redownload(self, present):
        """Ask whether images already on this machine should be downloaded again (default: keep them)."""
        if not present:
            return False
        return bool(
            self.log.confirm(
                f"{len(present)} image(s) already on this machine ({', '.join(present)}). Download them again?",
                default=False,
            )
        )

    def ensure_images(self, compose_file, redownload=None):
        """Download the images a server needs before it is built and started.

        Images the compose runs as they are: missing ones are pulled without asking; ones already here only if
        redownload is True (None: the user is asked, default keep). Base images of services built here: missing
        ones are pulled by the build itself; with redownload True the build is told to pull them again
        (self.pull_base_images, read by build_args). Returns False when a missing image could not be pulled.
        """
        pulled, bases = self.server_images(compose_file)
        present = [image for image in pulled + bases if self._image_present(image)]
        if redownload is None:
            redownload = self.ask_redownload(present)
        self.pull_base_images = bool(redownload and any(base in present for base in bases))
        ok, downloaded, again = True, 0, 0
        for image in pulled:
            if image in present and not redownload:
                continue
            error = self._pull_image(image)
            if error is None:
                downloaded += image not in present
                again += image in present
            elif image in present:
                self.log.warning(f"Could not download {image} again ({error}); the image on this machine is used.")
            else:
                self.log.error(f"Could not download image {image}: {error}")
                ok = False
        if ok and (pulled or bases):
            note = f", {again} downloaded again" if again else ""
            note += "; base images are pulled again by the build" if self.pull_base_images else ""
            self.log.info(f"Images ready: {downloaded} downloaded, {len(present)} already on this machine{note}.")
        return ok

    def build_args(self, no_cache=False):
        """docker compose build arguments. Docker's cache is used unless no_cache (the --no-cache option), so an
        unchanged Dockerfile does not download its apt/pip packages again; --pull after ensure_images decided to
        download base images again."""
        args = ["build"] + (["--no-cache"] if no_cache else [])
        return args + (["--pull"] if getattr(self, "pull_base_images", False) else [])

    def ensure_compose_host_alias(self, compose_file):
        """Write host.docker.internal into the compose file when a service lacks it."""
        compose_file = Path(compose_file)
        data = self._load_compose_yaml(compose_file)
        services = data.get("services") or {}
        changed = False
        for config in services.values():
            if not isinstance(config, dict) or not _service_needs_host_alias(config):
                continue
            extra_hosts = config.get("extra_hosts")
            if extra_hosts is None:
                config["extra_hosts"] = [HOST_ALIAS_ENTRY]
            elif isinstance(extra_hosts, list):
                extra_hosts.append(HOST_ALIAS_ENTRY)
            elif isinstance(extra_hosts, dict):
                extra_hosts[HOST_ALIAS] = "host-gateway"
            else:
                continue
            changed = True
        if not changed:
            return False
        compose_file.write_text(
            yaml.safe_dump(data, default_flow_style=False, sort_keys=False),
            encoding="utf-8",
        )
        self.log.info(
            "Wrote host.docker.internal into the server compose file."
        )
        return True

    def _load_compose_yaml(self, compose_file):
        compose_file = Path(compose_file) if compose_file else None
        if not compose_file or not compose_file.exists():
            return {}
        try:
            return yaml.safe_load(compose_file.read_text(encoding="utf-8")) or {}
        except Exception:
            return {}

    def _docker_network_names(self):
        result = subprocess.run(
            ["docker", "network", "ls", "--format", "{{.Name}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            return set()
        return {line.strip() for line in result.stdout.splitlines() if line.strip()}

    def _external_networks_override(self, compose_file):
        compose_file = Path(compose_file)
        existing = self._docker_network_names()
        override_networks = {}
        for key, config in (
            self._load_compose_yaml(compose_file).get("networks") or {}
        ).items():
            if not isinstance(config, dict):
                config = {}
            if config.get("external") is True or isinstance(
                config.get("external"), dict
            ):
                continue
            name = str(config.get("name") or key)
            if name not in existing:
                continue
            override_networks[key] = {"name": name, "external": True}

        override_path = compose_file.parent / ".novavision-compose.networks.yml"
        if not override_networks:
            try:
                override_path.unlink()
            except OSError:
                pass
            return None

        override_path.write_text(
            yaml.safe_dump(
                {"networks": override_networks},
                default_flow_style=False,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        self.log.info(
            "Using existing Docker networks: "
            + ", ".join(item["name"] for item in override_networks.values())
        )
        return override_path

    def _host_gateway_override(self, compose_file):
        # Docker Desktop usually resolves this name, but a Windows engine,
        # a custom container DNS, or an older daemon will not. host-gateway
        # is the same alias already used on Linux and macOS, and it wins
        # over DNS via the container hosts file.
        compose_file = Path(compose_file)
        services = self._load_compose_yaml(compose_file).get("services") or {}
        override_services = {
            key: {"extra_hosts": [HOST_ALIAS_ENTRY]}
            for key, config in services.items()
            if _service_needs_host_alias(config)
        }
        override_path = compose_file.parent / ".novavision-compose.hosts.yml"
        if not override_services:
            try:
                override_path.unlink()
            except OSError:
                pass
            return None

        override_path.write_text(
            yaml.safe_dump(
                {"services": override_services},
                default_flow_style=False,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        self.log.info(
            "Publishing host.docker.internal so containers can reach the host."
        )
        return override_path

    def run_docker_compose(self, compose_file, *args, capture=None):
        should_capture = capture
        if should_capture is None:
            should_capture = bool(getattr(self.log, "log_file_path", None)) and (
                not args or args[0] != "logs"
            )

        extra_global = None
        extra_files = None
        compose_command = self._docker_compose_command()
        if (
            should_capture
            and args
            and args[0] == "build"
            and compose_command
            and compose_command[:2] == ["docker", "compose"]
        ):
            extra_global = ["--progress", "plain"]
        if args and args[0] == "up":
            extra_files = []
            networks = self._external_networks_override(compose_file)
            if networks:
                extra_files.append(networks)
            hosts = self._host_gateway_override(compose_file)
            if hosts:
                extra_files.append(hosts)
            extra_files = extra_files or None

        command = self._compose_invocation(
            compose_file, *args, extra_global=extra_global, extra_files=extra_files
        )
        if not command:
            raise FileNotFoundError("Docker Compose is not available.")

        if not should_capture:
            subprocess.run(command, check=True)
            return

        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        chunks = []
        try:
            self._stream_compose_output(process, chunks)
        finally:
            process.wait()

        combined = b"".join(chunks).decode("utf-8", errors="replace")
        if process.returncode:
            error = subprocess.CalledProcessError(
                process.returncode, command, output=combined
            )
            error.stderr = combined
            raise error

    def _stream_compose_output(self, process, chunks):
        stdout = process.stdout
        pending = b""
        while True:
            chunk = stdout.read(4096)
            if not chunk:
                break
            chunks.append(chunk)
            self.log.write_raw(
                chunk.decode("utf-8", errors="replace").replace("\r", "\n")
            )
            pending += chunk
            pending = self._echo_compose_lines(pending)
        if pending:
            self._echo_compose_lines(pending + b"\n")

    def _echo_compose_lines(self, pending):
        while True:
            newline_at = pending.find(b"\n")
            if newline_at < 0:
                return pending
            line = pending[: newline_at + 1]
            pending = pending[newline_at + 1 :]
            visible = self._visible_compose_line(line)
            if visible:
                self._write_compose_console(visible)

    def _visible_compose_line(self, line):
        text = line.decode("utf-8", errors="replace")
        text = text.split("\r")[-1]
        text = _ANSI_ESCAPE.sub("", text)
        text = text.replace("\x08", "").replace("\x00", "").strip()
        return text

    def _write_compose_console(self, text):
        if getattr(self.log, "quiet", False) or getattr(self.log, "json_mode", False):
            return
        print_stream = getattr(self.log, "print_stream", None)
        if callable(print_stream):
            print_stream(text)
            return
        console = getattr(self.log, "console", None)
        if console is not None:
            console.print(
                text,
                markup=False,
                highlight=False,
                overflow="fold",
                crop=False,
                soft_wrap=True,
            )
            return
        sys.stdout.write(text + "\n")
        sys.stdout.flush()

    def wait_for_docker(
        self, timeout_seconds=300, interval_seconds=5, compose_files=None
    ):
        if not shutil.which("docker"):
            self.log.error("Docker is not installed. Please install Docker first.")
            return False

        deadline = time.time() + timeout_seconds
        with self.log.loading("Waiting for Docker"):
            while time.time() < deadline:
                result = subprocess.run(
                    ["docker", "info"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if result.returncode == 0:
                    break
                time.sleep(interval_seconds)
            else:
                self.log.error(
                    f"Docker did not become available within {timeout_seconds} seconds."
                )
                return False

        self.log.success("Docker is available.")
        if compose_files and any(
            self._compose_uses_nvidia(compose_file) for compose_file in compose_files
        ):
            return self._wait_for_nvidia_runtime(
                timeout_seconds=self.NVIDIA_WAIT_TIMEOUT_SECONDS,
                interval_seconds=interval_seconds,
            )
        return True

    def _compose_uses_nvidia(self, compose_file):
        for config in (
            self._load_compose_yaml(compose_file).get("services") or {}
        ).values():
            if isinstance(config, dict) and str(config.get("runtime", "")).lower() == "nvidia":
                return True
        return False

    def _wait_for_nvidia_runtime(self, timeout_seconds=120, interval_seconds=5):
        deadline = time.time() + timeout_seconds
        with self.log.loading("Waiting for NVIDIA Docker runtime"):
            while time.time() < deadline:
                result = subprocess.run(
                    ["docker", "info", "--format", "{{json .Runtimes}}"],
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0 and "nvidia" in (result.stdout or "").lower():
                    break
                time.sleep(interval_seconds)
            else:
                self.log.error(
                    "NVIDIA Docker runtime did not become available within "
                    f"{timeout_seconds} seconds."
                )
                return False

        self.log.success("NVIDIA Docker runtime is available.")
        return True

    def _read_env_file(self, folder):
        env_path = Path(folder) / ".env" if folder else None
        if not env_path or not env_path.exists():
            return {}

        values = {}
        try:
            for raw_line in env_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
        except OSError:
            return {}
        return values

    def _compose_service_containers(self, compose_file):
        compose_file = Path(compose_file)
        env = self._read_env_file(compose_file.parent)
        containers = []
        for service, config in (
            self._load_compose_yaml(compose_file).get("services") or {}
        ).items():
            if not isinstance(config, dict):
                continue
            name = str(config.get("container_name") or service)
            name = re.sub(
                r"\$\{([^}]+)\}",
                lambda match: str(env.get(match.group(1), match.group(0))),
                name,
            )
            containers.append((service, name))
        return containers

    def _container_running_state(self, name):
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip().lower() == "true"

    def _named_containers_running(self, compose_file):
        return all(
            self._container_running_state(name) is True
            for _, name in self._compose_service_containers(compose_file)
        )

    def _start_existing_named_containers(self, compose_file):
        missing = []
        for service, name in self._compose_service_containers(compose_file):
            running = self._container_running_state(name)
            if running is None:
                missing.append(service)
                continue
            if running:
                if self._running_container_missing_host_alias(
                    compose_file, service, name
                ):
                    self.log.warning(
                        f"Container {name} cannot resolve {HOST_ALIAS}. "
                        "Recreating it with the host alias."
                    )
                    missing.append(service)
                    continue
                self.log.info(f"Container {name} is already running.")
                continue
            self._ensure_container_networks(
                name, self._service_network_names(compose_file, service)
            )
            self.log.info(f"Starting existing container {name}")
            result = subprocess.run(
                ["docker", "start", name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if result.returncode == 0:
                continue
            detail = (result.stderr or result.stdout or "").strip()
            self.log.warning(
                f"Could not start existing container {name}; recreating it."
                + (f" {detail}" if detail else "")
            )
            subprocess.run(
                ["docker", "rm", "-f", name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            missing.append(service)
        return missing

    def _container_extra_hosts(self, name):
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{json .HostConfig.ExtraHosts}}", name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            return None
        raw = (result.stdout or "").strip()
        if not raw or raw == "null":
            return []
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, list):
            return []
        return [str(item) for item in parsed]

    def _container_resolves_host_alias(self, name):
        """True when the name resolves, False when it does not, None if unknown."""
        commands = (
            ["python", "-c", _HOST_ALIAS_PROBE],
            ["python3", "-c", _HOST_ALIAS_PROBE],
            ["getent", "hosts", HOST_ALIAS],
        )
        for command in commands:
            try:
                result = subprocess.run(
                    ["docker", "exec", name, *command],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=8,
                )
            except (OSError, subprocess.TimeoutExpired):
                return None
            if _exec_tool_missing(result):
                continue
            detail = "{0}\n{1}".format(result.stderr or "", result.stdout or "")
            if "Error response from daemon" in detail:
                return None
            if command[0] == "getent":
                if result.returncode == 0:
                    return True
                if result.returncode == 2:
                    return False
                return None
            if result.returncode == 0:
                return True
            if result.returncode == 1 and not (result.stderr or "").strip():
                return False
            return None
        return None

    def _running_container_missing_host_alias(self, compose_file, service, name):
        services = self._load_compose_yaml(compose_file).get("services") or {}
        if not _service_needs_host_alias(services.get(service)):
            return False
        extra_hosts = self._container_extra_hosts(name)
        if extra_hosts is None or _defines_host_alias(extra_hosts):
            return False
        return self._container_resolves_host_alias(name) is False

    def crashed_containers(self, compose_file):
        """Services that are not running after launch.

        A clean exit is a finished one-shot container. A running container is
        available, including one that already restarted. This matches the
        running check used by status and stack readiness.
        """
        command = self._compose_invocation(compose_file, "ps", "-a", "--format", "json")
        if not command:
            return ["Docker Compose is not available."]

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "docker compose ps failed").strip()
            return [detail]

        rows = []
        raw = (result.stdout or "").strip()
        if raw:
            try:
                if raw.startswith("["):
                    parsed = json.loads(raw)
                    rows = parsed if isinstance(parsed, list) else [parsed]
                else:
                    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
            except json.JSONDecodeError:
                return ["Could not read docker compose ps output."]

        seen = {}
        for row in rows:
            if isinstance(row, dict) and row.get("Service"):
                seen[str(row["Service"])] = row

        failures = []
        for service, _name in self._compose_service_containers(compose_file):
            row = seen.get(service)
            if not row:
                failures.append(f"{service} (not created)")
                continue
            state = str(row.get("State") or "").lower()
            exit_code = row.get("ExitCode")
            try:
                exit_code = int(exit_code)
            except (TypeError, ValueError):
                exit_code = None
            if state == "running":
                continue
            if state in ("exited", "dead") and exit_code == 0:
                continue
            exit_label = "unknown" if exit_code is None else str(exit_code)
            failures.append(f"{service} ({state or 'unknown'}, exit {exit_label})")
        return failures

    def metrics_publisher_problem(self):
        if publisher_is_responding(DEFAULT_PORT):
            return None
        return (
            "Host metrics publisher is not responding on port {0}.".format(
                DEFAULT_PORT
            )
        )

    def _ready_ports(self, folder):
        env = self._read_env_file(folder)
        ports = []
        for key in self.READY_PORT_KEYS:
            value = env.get(key)
            if not value:
                continue
            try:
                ports.append((key, int(value)))
            except (TypeError, ValueError):
                self.log.warning(f"Ignoring invalid {key} value: {value}")
        return ports

    def _tcp_port_open(self, host, port, timeout=0.5):
        try:
            with socket.create_connection((str(host), int(port)), timeout=timeout):
                return True
        except OSError:
            return False

    def wait_for_stack_ready(
        self,
        compose_file,
        label="stack",
        folder=None,
        timeout_seconds=None,
        interval_seconds=None,
    ):
        if not compose_file or not Path(compose_file).exists():
            return False

        timeout_seconds = (
            self.STACK_READY_TIMEOUT_SECONDS
            if timeout_seconds is None
            else timeout_seconds
        )
        interval_seconds = (
            self.STACK_READY_INTERVAL_SECONDS
            if interval_seconds is None
            else interval_seconds
        )
        folder = Path(folder) if folder else Path(compose_file).parent
        ports = self._ready_ports(folder)
        deadline = time.time() + timeout_seconds

        with self.log.loading(f"Waiting for {label} to become ready"):
            while time.time() < deadline:
                ports_ready = all(
                    self._tcp_port_open("127.0.0.1", port) for _, port in ports
                )
                if self._named_containers_running(compose_file) and ports_ready:
                    break
                time.sleep(interval_seconds)
            else:
                waiting_for = []
                if not self._named_containers_running(compose_file):
                    waiting_for.append("containers")
                for key, port in ports:
                    if not self._tcp_port_open("127.0.0.1", port):
                        waiting_for.append(f"{key} ({port})")
                detail = ", ".join(waiting_for) or "services"
                self.log.error(
                    f"{label} did not become ready within {timeout_seconds} seconds "
                    f"({detail})."
                )
                return False

        self.log.success(f"{label} is ready.")
        return True

    def start_boot_stack(self, server_folder, app_names=None):
        if not server_folder:
            return False

        server_compose = Path(server_folder) / "docker-compose.yml"
        app_files = self._server_app_compose_files(server_folder)
        compose_files = [server_compose]
        if app_names:
            if "*" in app_names:
                compose_files.extend(app_files.values())
            else:
                compose_files.extend(
                    app_files[name] for name in app_names if name in app_files
                )

        if not self.wait_for_docker(compose_files=compose_files):
            return False
        if not self.start_server_folder(
            server_folder, retries=self.BOOT_START_RETRIES
        ):
            return False
        if not self.wait_for_stack_ready(
            server_compose,
            label=f"server {Path(server_folder).name}",
            folder=server_folder,
        ):
            return False
        return self.start_server_apps(
            server_folder,
            app_names,
            wait_ready=True,
            retries=self.BOOT_START_RETRIES,
        )

    def _start_server(
        self,
        docker_compose_file,
        label="server",
        retries=1,
        retry_delay=None,
    ):
        retries = max(1, int(retries or 1))
        retry_delay = (
            self.BOOT_RETRY_DELAY_SECONDS if retry_delay is None else retry_delay
        )
        previous_containers = set(
            subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True)
            .stdout.strip()
            .split("\n")
        )
        self.log.info(f"Starting {label}")
        last_error = None
        for attempt in range(1, retries + 1):
            try:
                missing_services = self._start_existing_named_containers(
                    docker_compose_file
                )
                services = [
                    service
                    for service, _ in self._compose_service_containers(
                        docker_compose_file
                    )
                ]
                if missing_services or not services:
                    up_args = ["up", "-d"]
                    if (
                        services
                        and missing_services
                        and len(missing_services) < len(services)
                    ):
                        up_args.extend(missing_services)
                    self.run_docker_compose(docker_compose_file, *up_args)
                else:
                    self.log.info(
                        f"All {label} containers already exist; started them in place."
                    )
                result = subprocess.run(
                    ["docker", "ps", "--format", "{{.ID}} {{.Names}} {{.Ports}}"],
                    capture_output=True,
                    text=True,
                )
                self._display_new_containers(result.stdout, previous_containers)
                return True
            except (subprocess.CalledProcessError, FileNotFoundError) as e:
                last_error = e
                detail = (getattr(e, "stderr", None) or str(e)).strip()
                if attempt < retries:
                    self.log.warning(
                        f"Retrying {label} start ({attempt}/{retries}): {detail}"
                    )
                    time.sleep(retry_delay)
        self.log.error(f"Error starting {label}: {last_error}")
        return False

    def _server_app_compose_files(self, server_folder):
        if not server_folder:
            return {}

        server_compose = server_folder / "docker-compose.yml"
        apps = {}
        for compose_file in server_folder.rglob("docker-compose.yml"):
            if compose_file.resolve() == server_compose.resolve():
                continue
            apps[compose_file.parent.name] = compose_file
        return apps

    def _find_app(self, app_name):
        server_path = Path.home() / ".novavision" / "Server"
        if not server_path.is_dir():
            self.log.error("No server folder found.")
            return None, None

        matches = []
        for folder in server_path.iterdir():
            if not folder.is_dir():
                continue
            apps = self._server_app_compose_files(folder)
            if app_name in apps:
                matches.append((folder, apps[app_name]))

        if not matches:
            self.log.error(f"App folder not found: {app_name}")
            return None, None
        if len(matches) > 1:
            servers = ", ".join(folder.name for folder, _ in matches)
            self.log.warning(
                f"App {app_name} was found on multiple servers ({servers}). "
                f"Using server {matches[0][0].name}."
            )
        return matches[0]

    def _compose_is_running(self, compose_file):
        if not compose_file or not Path(compose_file).exists():
            return False

        command = self._compose_invocation(compose_file, "ps", "-q")
        if not command:
            return False

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            return False
        return any(line.strip() for line in result.stdout.splitlines())

    def _server_is_running(self, server_folder):
        if not server_folder:
            return False
        return self._compose_is_running(Path(server_folder) / "docker-compose.yml")

    def running_server_names(self):
        server_path = Path.home() / ".novavision" / "Server"
        return [
            folder.name
            for folder in self._visible_server_folders(server_path)
            if self._server_is_running(folder)
        ]

    def _other_running_server(self, server_folder):
        server_path = Path.home() / ".novavision" / "Server"
        target = Path(server_folder).resolve()
        for folder in self._visible_server_folders(server_path):
            if folder.resolve() == target:
                continue
            if self._server_is_running(folder):
                return folder
        return None

    def _stop_host_metrics_if_idle(self):
        server_path = Path.home() / ".novavision" / "Server"
        for folder in self._visible_server_folders(server_path):
            if self._server_is_running(folder):
                return
        stop_host_metrics(self.log)

    def _require_running_server_for_app(self, app_name):
        server_folder, compose_file = self._find_app(app_name)
        if not compose_file:
            return None

        if not self._server_is_running(server_folder):
            self.log.error(
                f"Server {server_folder.name} is not running. "
                f"Start the server before starting or stopping app {app_name}."
            )
            return None
        return compose_file

    def start_server_apps(
        self, server_folder, app_names=None, wait_ready=False, retries=1
    ):
        if not app_names:
            return True

        apps = self._server_app_compose_files(server_folder)
        if not apps:
            self.log.info("No apps found for this server.")
            return True

        if "*" in app_names:
            selected = apps
        else:
            selected = {}
            for app_name in app_names:
                if app_name in apps:
                    selected[app_name] = apps[app_name]
                else:
                    self.log.warning(f"App not found for this server: {app_name}")

        if not selected:
            self.log.info("No matching apps to start.")
            return True

        started = True
        for app_name, compose_file in selected.items():
            if not self._start_server(
                compose_file, label=f"app {app_name}", retries=retries
            ):
                started = False
                continue
            if wait_ready and not self.wait_for_stack_ready(
                compose_file,
                label=f"app {app_name}",
                folder=compose_file.parent,
            ):
                started = False
        return started

    def _start_app(self, app_name):
        compose_file = self._require_running_server_for_app(app_name)
        if not compose_file:
            return False
        return self._start_server(compose_file, label=f"app {app_name}")

    def _compose_container_ids(self, compose_file):
        if not compose_file or not Path(compose_file).exists():
            return set()

        command = self._compose_invocation(compose_file, "ps", "-a", "-q")
        if not command:
            return set()

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            return set()
        return {line.strip() for line in result.stdout.splitlines() if line.strip()}

    def _running_containers(self):
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.ID}}\t{{.Names}}"],
            capture_output=True,
            text=True,
            check=True,
        )
        containers = []
        for line in result.stdout.strip().splitlines():
            if not line.strip():
                continue
            container_id, _, container_name = line.partition("\t")
            if container_id and container_name:
                containers.append((container_id.strip(), container_name.strip()))
        return containers

    def close_server_apps(self, server_folder):
        if not server_folder:
            return False

        server_compose = server_folder / "docker-compose.yml"
        stopped = []

        try:
            for app_name, compose_file in self._server_app_compose_files(
                server_folder
            ).items():
                try:
                    self.run_docker_compose(compose_file, "stop")
                    self.log.info(f"Stopped app compose: {app_name}")
                except (subprocess.CalledProcessError, FileNotFoundError) as e:
                    self.log.warning(f"Could not stop app compose {compose_file}: {e}")

            server_container_ids = self._compose_container_ids(server_compose)
            for container_id, container_name in self._running_containers():
                if container_id in server_container_ids:
                    continue
                if server_folder.name not in container_name:
                    continue
                subprocess.run(["docker", "stop", container_id], check=True)
                stopped.append(container_name)

            if stopped:
                self.log.success("Stopped apps: " + ", ".join(stopped))
            else:
                self.log.info("No running apps found for this server.")
            return True
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            self.log.error(f"Error stopping server apps: {e}")
            return False

    def _warn_remaining_apps(self, server_folder, close_apps):
        if close_apps or not server_folder:
            return
        apps = self._server_app_compose_files(server_folder)
        if apps:
            self.log.warning(
                f"{len(apps)} app(s) belong to this server and will keep running. "
                "Pass --close-apps to stop them."
            )

    def _stop_server(
        self, server_path, select_server=True, close_apps=False, server_name=None
    ):
        if server_name:
            server_folder = self.get_server_folder(server_name)
            self._warn_remaining_apps(server_folder, close_apps)
            if close_apps:
                self.close_server_apps(server_folder)
            return self.stop_server_folder(server_folder)

        if select_server:
            server_folder = self.choose_server_folder(server_path)
            self._warn_remaining_apps(server_folder, close_apps)
            if close_apps:
                self.close_server_apps(server_folder)
            return self.stop_server_folder(server_folder)

        if not server_path.is_dir():
            return False

        stopped = True
        server_folders = [item for item in server_path.iterdir() if item.is_dir()]
        for folder in server_folders:
            docker_compose_file = folder / "docker-compose.yml"
            if docker_compose_file.exists():
                self._warn_remaining_apps(folder, close_apps)
                if close_apps:
                    self.close_server_apps(folder)
                try:
                    removed = self._bring_server_down(docker_compose_file)
                    self.log.success(f"Server {folder.name} stopped.")
                    if removed:
                        self.log.success(
                            f"Server {folder.name} network removed successfully."
                        )
                except (subprocess.CalledProcessError, FileNotFoundError) as e:
                    self.log.error(f"Error stopping server {folder.name}: {e}")
                    stopped = False
        self._stop_host_metrics_if_idle()
        return stopped

    def _stop_app(self, app_name):
        compose_file = self._require_running_server_for_app(app_name)
        if not compose_file:
            return False

        try:
            self.run_docker_compose(compose_file, "stop")
            self.log.success(f"App {app_name} stopped.")
            return True
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            self.log.error(f"Error stopping app {app_name}: {e}")
            return False

    def _display_new_containers(self, output, previous_containers):
        current_containers = output.strip().split("\n")
        new_containers = []
        for container in current_containers:
            if not container.strip():
                continue
            parts = container.split(" ", 2)
            if len(parts) < 2:
                continue
            container_id = parts[0]
            container_name = parts[1]
            container_ports = parts[2] if len(parts) > 2 else "No ports"
            if container_id not in previous_containers:
                ports = []
                for mapping in container_ports.split(", "):
                    if "->" in mapping:
                        ports.append(mapping.split("->")[1].split("/")[0].strip())
                port_display = ", ".join(ports) if ports else "Not Exposed to Host"
                new_containers.append((container_name, port_display))

        if new_containers:
            self.log.table(
                ["Container", "Host ports"],
                [(name, ports) for name, ports in new_containers],
                title="Started containers",
            )
        else:
            self.log.warning("No containers started.")

    def _check_docker_available(self):
        try:
            subprocess.run(
                ["docker", "info"],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            return True
        except subprocess.CalledProcessError:
            self.log.error(
                "Docker is not available or not running. Please activate docker first."
            )
            return None
        except FileNotFoundError:
            self.log.error("Docker is not installed. Please install docker first.")
            return None

    def _delete_old_containers(self, key):
        server_folder = Path.home() / ".novavision" / "Server" / key

        if not server_folder.is_dir():
            self.log.info(f"No server folder for key={key}, skipping.")
            return True

        try:
            # Tüm compose dosyalarını bul ve ilgili containerları listele
            containers = set()
            for compose_file in server_folder.rglob("docker-compose.yml"):
                build_info = self.get_docker_build_info(compose_file)
                if build_info:
                    for image_name in build_info:
                        result = subprocess.run(
                            [
                                "docker",
                                "ps",
                                "-a",
                                "--filter",
                                f"ancestor={image_name}",
                                "--format",
                                "{{.Names}}",
                            ],
                            capture_output=True,
                            text=True,
                            check=True,
                        )
                        containers.update(
                            name
                            for name in result.stdout.strip().splitlines()
                            if name and key in name
                        )

            # Containerları sil
            for container_name in containers:
                subprocess.run(
                    ["docker", "rm", "-f", container_name],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
                self.log.success(f"Container {container_name} removed.")
            return True
        except Exception as e:
            self.log.error(f"Failed to remove old containers: {e}")
            return None

    def _cleanup_previous_docker_installations(self):
        server_path = Path.home() / ".novavision" / "Server"
        if os.path.exists(server_path):
            self._stop_server(server_path, select_server=False)

            try:
                pattern = re.compile(r"^[A-Za-z0-9]{6}$")
                for server_name in os.listdir(server_path):
                    entry = server_path / server_name
                    if entry.is_dir() and pattern.match(server_name):
                        self._delete_old_containers(server_name)
            except Exception as e:
                self.log.error(f"Error during docker cleanup: {e}")
                return None

        else:
            self.log.warning("No server folder found.")
