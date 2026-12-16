import hashlib
import io
import json
import os
import zipfile
from unittest.mock import Mock, patch

from novavision.installer import Installer


def test_format_host_adds_https_and_trailing_slash(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    assert installer.format_host("alfa.suite.novavision.ai") == "https://alfa.suite.novavision.ai/"


def test_format_host_upgrades_http(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    assert installer.format_host("http://suite.novavision.ai") == "https://suite.novavision.ai/"


def test_format_host_keeps_https(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    assert installer.format_host("https://suite.novavision.ai/") == "https://suite.novavision.ai/"


def test_format_host_normalizes_case_and_default_port(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    assert (
        installer.format_host("HTTPS://Suite.NovaVision.ai:443")
        == "https://suite.novavision.ai/"
    )


def test_request_to_endpoint_sends_bearer_token(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    response = Mock()
    with patch("novavision.installer.requests.get", return_value=response) as get:
        result = installer.request_to_endpoint(
            "get",
            "https://example.test/api",
            auth_token="secret-token",
        )
    get.assert_called_once_with(
        "https://example.test/api",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert result is response


def test_save_server_metadata_stores_server_type(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    folder = nv_home / ".novavision" / "Server" / "abcdef"
    folder.mkdir(parents=True)
    installer._save_server_metadata(
        folder,
        {"id_device": 7, "name": "runner"},
        "https://suite.novavision.ai",
        "ci",
        device_type="edge",
    )
    saved = installer._load_server_metadata()["abcdef"]
    assert saved["type"] == "edge"
    assert saved["id_device"] == 7

    installer._save_server_metadata(
        folder,
        {"id_device": 7, "name": "runner", "device_type": 3},
        "https://suite.novavision.ai",
        "ci",
    )
    assert installer._load_server_metadata()["abcdef"]["type"] == "local"


def test_prepare_local_device_data(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    data = installer._prepare_device_data(
        "local",
        {
            "device_name": "ci-runner",
            "serial": "ABC123",
            "processor": "cpu",
            "cpu": "CI CPU",
            "gpu": "GPU not found",
            "os": "Linux",
            "disk": "1G/1G",
            "memory": "2.00 GB",
            "architecture": "x86_64",
            "platform": "PC",
        },
        "7001",
    )
    assert data["device_type"] == Installer.DEVICE_TYPE_LOCAL
    assert data["os_api_port"] == "7001"
    assert data["name"] == "ci-runner"


def test_select_port_uses_explicit_value(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    assert installer._select_port("7001") == "7001"
    assert installer._select_port("99999") is None


def test_select_port_defaults_when_non_interactive(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.non_interactive = True
    assert installer._select_port() == "7001"


def test_response_error_text_prefers_json_message(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    response = Mock()
    response.status_code = 400
    response.json.return_value = {"message": "bad token"}
    response.text = '{"message": "bad token"}'
    assert "bad token" in installer._response_error_text(response)
    assert "400" in installer._response_error_text(response)


def test_wait_for_server_status_posts_until_open(fake_logger, nv_home):
    server_folder = nv_home / ".novavision" / "Server" / "abcdef"
    server_folder.mkdir(parents=True)
    (server_folder / ".env").write_text(
        "DIGINOVA_WSL_SERVICE_PORT=7001\nSERVER_SSL=0\n", encoding="utf-8"
    )
    installer = Installer(logger=fake_logger)
    loading = Mock(status_code=200)
    loading.json.return_value = {"status": "loading"}
    ready = Mock(status_code=200)
    ready.json.return_value = {"status": "open", "message": "Bootstrap successfully loaded."}
    with patch("novavision.installer.requests.post", side_effect=[loading, ready]) as post:
        with patch("novavision.installer.requests.get") as get:
            with patch("novavision.installer.time.sleep"):
                assert installer._wait_for_server_status(server_folder) is True
    assert post.call_count == 2
    assert post.call_args.args[0] == "http://127.0.0.1:7001/status"
    get.assert_not_called()


def test_wait_for_server_status_uses_https_when_wsl_service_ssl_enabled(fake_logger, nv_home):
    # The server serves HTTPS with a self-signed certificate when <VENDOR>_WSL_SERVICE_SSL=ENABLE,
    # even though SERVER_SSL is 0; plain http to it is dropped and the update is reported as failed.
    server_folder = nv_home / ".novavision" / "Server" / "abcdef"
    server_folder.mkdir(parents=True)
    (server_folder / ".env").write_text(
        "SERVER_SSL=0\nDIGINOVA_WSL_SERVICE_PORT=7001\nDIGINOVA_WSL_SERVICE_SSL=ENABLE\n",
        encoding="utf-8",
    )
    installer = Installer(logger=fake_logger)
    ready = Mock(status_code=200)
    ready.json.return_value = {"status": "open"}
    with patch("novavision.installer.requests.post", return_value=ready) as post:
        assert installer._wait_for_server_status(server_folder) is True
    assert post.call_args.args[0] == "https://127.0.0.1:7001/status"
    assert post.call_args.kwargs.get("verify") is False


def test_response_error_text_reads_field_errors(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    response = Mock()
    response.status_code = 422
    response.json.return_value = [
        {"field": "serial", "message": "This serial has already been taken."}
    ]
    assert installer._response_error_text(response) == (
        "serial: This serial has already been taken. (HTTP 422)"
    )


def test_response_error_text_reports_status_without_html(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    response = Mock()
    response.status_code = 404
    response.json.side_effect = ValueError("not json")
    response.text = "<html><title>Not Found</title><body>nginx</body></html>"
    assert installer._response_error_text(response) == "Request failed (HTTP 404)"

    response.json.side_effect = None
    response.json.return_value = {"message": "Workspace not found"}
    assert (
        installer._response_error_text(response)
        == "Workspace not found (HTTP 404)"
    )


def test_unique_workspaces_keeps_one_row_per_id(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    rows = [
        {"id_workspace_user": 1, "id_workspace": 10, "workspace": {"name": "ci"}},
        {"id_workspace_user": 2, "id_workspace": "10", "workspace": {"name": "ci"}},
        {"id_workspace_user": 3, "id_workspace": 11, "workspace": {"name": "other"}},
    ]
    unique = installer._unique_workspaces(rows)
    assert [row["id_workspace_user"] for row in unique] == [1, 3]


def _json_response(payload, status=200, headers=None):
    response = Mock(status_code=status)
    response.json.return_value = payload
    response.headers = headers or {}
    response.text = json.dumps(payload)
    return response


def _workspace_row(user_id, workspace_id, name, created_at=None):
    workspace = {"name": name, "id": workspace_id}
    if created_at is not None:
        workspace["created_at"] = created_at
    return {
        "id_workspace_user": user_id,
        "id_workspace": workspace_id,
        "workspace": workspace,
    }


def test_fetch_collection_follows_pagination_headers(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    first = _json_response(
        [_workspace_row(1, 10, "old")],
        headers={
            "X-Pagination-Page-Count": "2",
            "X-Pagination-Current-Page": "1",
            "X-Pagination-Per-Page": "1",
        },
    )
    second = _json_response(
        [_workspace_row(2, 11, "new")],
        headers={
            "X-Pagination-Page-Count": "2",
            "X-Pagination-Current-Page": "2",
            "X-Pagination-Per-Page": "1",
        },
    )
    with patch.object(installer, "request_to_endpoint", side_effect=[first, second]) as request:
        rows = installer._fetch_collection(
            "https://suite.novavision.ai/api/workspace/user?expand=workspace",
            "tok",
        )
    assert [row["workspace"]["name"] for row in rows] == ["old", "new"]
    assert request.call_count == 2
    assert "page=2" in request.call_args_list[1].kwargs["endpoint"]
    assert "per-page=1" in request.call_args_list[1].kwargs["endpoint"]
    assert "expand=workspace" in request.call_args_list[1].kwargs["endpoint"]


def test_fetch_collection_keeps_reading_when_server_caps_the_page(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.COLLECTION_PAGE_SIZE = 5
    pages = [
        _json_response([{"id": 1}, {"id": 2}]),
        _json_response([{"id": 3}, {"id": 4}]),
        _json_response([{"id": 5}]),
    ]
    with patch.object(installer, "request_to_endpoint", side_effect=pages) as request:
        rows = installer._fetch_collection("https://example.test/api/items", "tok")
    assert [row["id"] for row in rows] == [1, 2, 3, 4, 5]
    urls = [call.kwargs["endpoint"] for call in request.call_args_list]
    assert "per-page=5" in urls[0]
    assert "page=2" in urls[1] and "per-page=2" in urls[1]
    assert "page=3" in urls[2] and "per-page=2" in urls[2]
    assert request.call_count == 3


def test_fetch_collection_stops_when_the_next_page_repeats(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.COLLECTION_PAGE_SIZE = 2
    page = _json_response([{"id": 1}, {"id": 2}])
    with patch.object(installer, "request_to_endpoint", side_effect=[page, page]) as request:
        rows = installer._fetch_collection("https://example.test/api/items", "tok")
    assert [row["id"] for row in rows] == [1, 2]
    assert request.call_count == 2


def test_fetch_collection_reads_an_items_envelope(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    page = _json_response(
        {
            "items": [{"id": 7}],
            "_meta": {"pageCount": 1, "currentPage": 1, "perPage": 20},
        }
    )
    with patch.object(installer, "request_to_endpoint", return_value=page) as request:
        rows = installer._fetch_collection("https://example.test/api/items", "tok")
    assert rows == [{"id": 7}]
    request.assert_called_once()


def test_fetch_collection_warns_when_the_page_limit_is_hit(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.COLLECTION_MAX_PAGES = 1
    page = _json_response(
        [{"id": 1}],
        headers={
            "X-Pagination-Page-Count": "2",
            "X-Pagination-Current-Page": "1",
            "X-Pagination-Per-Page": "1",
        },
    )
    with patch.object(installer, "request_to_endpoint", return_value=page):
        rows = installer._fetch_collection("https://example.test/api/items", "tok")
    assert rows == [{"id": 1}]
    assert any("Some results were not loaded" in text for text in fake_logger.messages_of("warning"))


def test_get_workspace_id_lists_later_pages_newest_first(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    fake_logger.answers = ["1"]
    first = _json_response(
        [_workspace_row(1, 10, "old", "2024-01-01T00:00:00")],
        headers={
            "X-Pagination-Page-Count": "2",
            "X-Pagination-Current-Page": "1",
            "X-Pagination-Per-Page": "1",
        },
    )
    second = _json_response(
        [_workspace_row(3, 12, "new", "2026-06-01T00:00:00")],
        headers={
            "X-Pagination-Page-Count": "2",
            "X-Pagination-Current-Page": "2",
            "X-Pagination-Per-Page": "1",
        },
    )
    with patch.object(installer, "request_to_endpoint", side_effect=[first, second]):
        assert installer._get_workspace_id("suite.novavision.ai", "tok", None) == (3, "new")
    listed = [
        text
        for text in fake_logger.messages_of("info")
        if text.startswith("1.") or text.startswith("2.")
    ]
    assert listed == ["1. new", "2. old"]


def test_get_workspace_id_finds_a_name_past_the_first_page(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    first = _json_response(
        [_workspace_row(1, 10, "old", "2024-01-01T00:00:00")],
        headers={
            "X-Pagination-Page-Count": "2",
            "X-Pagination-Current-Page": "1",
            "X-Pagination-Per-Page": "1",
        },
    )
    second = _json_response(
        [_workspace_row(3, 12, "new", "2026-06-01T00:00:00")],
        headers={
            "X-Pagination-Page-Count": "2",
            "X-Pagination-Current-Page": "2",
            "X-Pagination-Per-Page": "1",
        },
    )
    with patch.object(installer, "request_to_endpoint", side_effect=[first, second]):
        assert installer._get_workspace_id("https://suite.novavision.ai", "tok", "old") == (
            1,
            "old",
        )


def test_get_workspace_id_orders_undated_workspaces_by_id(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    fake_logger.answers = ["1"]
    page = _json_response(
        [
            _workspace_row(1, 10, "ten"),
            _workspace_row(2, 30, "thirty"),
            _workspace_row(3, 20, "twenty"),
        ],
        headers={
            "X-Pagination-Page-Count": "1",
            "X-Pagination-Current-Page": "1",
            "X-Pagination-Per-Page": "20",
        },
    )
    with patch.object(installer, "request_to_endpoint", return_value=page):
        assert installer._get_workspace_id("https://suite.novavision.ai", "tok", None) == (
            2,
            "thirty",
        )


def test_set_workspace_posts_membership_id(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    response = Mock(status_code=200)
    with patch.object(installer, "request_to_endpoint", return_value=response) as request:
        assert installer._set_workspace("https://suite.novavision.ai/", "tok", 15)
    request.assert_called_once_with(
        method="post",
        endpoint="https://suite.novavision.ai/api/workspace/default/set-workspace",
        data={"id": 15},
        auth_token="tok",
    )


def test_send_deploy_status_keeps_token_out_of_the_url(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    response = Mock(status_code=200)
    endpoint = "https://suite.novavision.ai/api/deployment/default/9"
    with patch.object(installer, "request_to_endpoint", return_value=response) as request:
        installer.send_deploy_status({"is_deploy": 1}, "device-token", endpoint)
    request.assert_called_once_with(
        "put",
        endpoint=endpoint,
        data={"is_deploy": 1},
        auth_token="device-token",
    )
    assert "access-token" not in endpoint


def test_uninstall_confirm_cancels(fake_logger, nv_home):
    server_folder = nv_home / ".novavision" / "Server" / "abcdef"
    server_folder.mkdir(parents=True)
    (nv_home / ".novavision" / "servers.json").write_text(
        '{"abcdef": {"id_device": 42, "host": "https://suite.novavision.ai"}}',
        encoding="utf-8",
    )
    fake_logger.answers = ["n"]
    installer = Installer(logger=fake_logger)
    installer.non_interactive = False
    with patch.object(installer, "_delete_device") as delete_device:
        assert installer.uninstall(token="ci-token", server_name="abcdef") is False
    delete_device.assert_not_called()
    assert server_folder.exists()


def test_select_gpu_picks_first_when_non_interactive(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.non_interactive = True
    device_info = {"gpu": ["GPU-A", "GPU-B"]}
    installer._select_gpu(device_info)
    assert device_info["gpu"] == "GPU-A"


def test_uninstall_deletes_device_and_local_folder(fake_logger, nv_home):
    server_folder = nv_home / ".novavision" / "Server" / "abcdef"
    server_folder.mkdir(parents=True)
    (nv_home / ".novavision" / "servers.json").write_text(
        '{"abcdef": {"id_device": 42, "host": "https://alfa.suite.novavision.ai"}}',
        encoding="utf-8",
    )
    installer = Installer(logger=fake_logger)
    installer.non_interactive = True
    with patch.object(installer, "_delete_device", return_value=True) as delete_device:
        with patch.object(installer.docker, "close_server_apps", return_value=True):
            with patch.object(installer.docker, "stop_server_folder", return_value=True):
                assert installer.uninstall(token="ci-token", server_name="abcdef") is True
    delete_device.assert_called_once_with(
        42, "https://alfa.suite.novavision.ai", "ci-token"
    )
    assert not server_folder.exists()
    assert "abcdef" not in installer._load_server_metadata()


def _write_enabled_server(nv_home):
    server_folder = nv_home / ".novavision" / "Server" / "abcdef"
    server_folder.mkdir(parents=True)
    (nv_home / ".novavision" / "servers.json").write_text(
        '{"abcdef": {"id_device": 42, "host": "https://alfa.suite.novavision.ai", '
        '"service": {"enabled": true, "name": "novavision-server-abcdef"}}}',
        encoding="utf-8",
    )
    return server_folder


def _interactive_installer(fake_logger, answers=None, answer=None):
    if answers is None:
        answers = [answer, "y"] if answer is not None else ["y", "y"]
    fake_logger.answers = list(answers)
    installer = Installer(logger=fake_logger)
    installer.non_interactive = False
    return installer


def test_uninstall_disables_service_when_user_confirms(fake_logger, nv_home):
    server_folder = _write_enabled_server(nv_home)
    installer = _interactive_installer(fake_logger)
    with patch.object(installer.service, "_is_noninteractive", return_value=False):
        with patch.object(installer.service, "_validate_service_privileges", return_value=True):
            with patch.object(installer.service, "disable_server", return_value=True) as disable_server:
                with patch.object(installer, "_delete_device", return_value=True):
                    with patch.object(installer.docker, "close_server_apps", return_value=True):
                        with patch.object(installer.docker, "stop_server_folder", return_value=True):
                            assert installer.uninstall(token="ci-token", server_name="abcdef") is True
    disable_server.assert_called_once_with(server_name="abcdef")
    assert fake_logger.messages_of("question")
    assert not server_folder.exists()


def test_uninstall_disables_service_when_id_is_device_id(fake_logger, nv_home):
    _write_enabled_server(nv_home)
    installer = _interactive_installer(fake_logger)
    with patch.object(installer.service, "_is_noninteractive", return_value=False):
        with patch.object(installer.service, "_validate_service_privileges", return_value=True):
            with patch.object(installer.service, "disable_server", return_value=True) as disable_server:
                with patch.object(installer, "_delete_device", return_value=True):
                    with patch.object(installer.docker, "close_server_apps", return_value=True):
                        with patch.object(installer.docker, "stop_server_folder", return_value=True):
                            assert installer.uninstall(token="ci-token", server_name="42") is True
    disable_server.assert_called_once_with(server_name="abcdef")


def test_uninstall_skips_disable_when_service_not_enabled(fake_logger, nv_home):
    server_folder = nv_home / ".novavision" / "Server" / "abcdef"
    server_folder.mkdir(parents=True)
    (nv_home / ".novavision" / "servers.json").write_text(
        '{"abcdef": {"id_device": 42, "host": "https://alfa.suite.novavision.ai"}}',
        encoding="utf-8",
    )
    installer = Installer(logger=fake_logger)
    installer.non_interactive = True
    with patch.object(installer.service, "disable_server", return_value=True) as disable_server:
        with patch.object(installer, "_delete_device", return_value=True):
            with patch.object(installer.docker, "close_server_apps", return_value=True):
                with patch.object(installer.docker, "stop_server_folder", return_value=True):
                    assert installer.uninstall(token="ci-token", server_name="abcdef") is True
    disable_server.assert_not_called()
    assert not fake_logger.messages_of("question")


def test_uninstall_stops_when_user_declines_service_disable(fake_logger, nv_home):
    server_folder = _write_enabled_server(nv_home)
    installer = _interactive_installer(fake_logger, answers=["y", "n"])
    with patch.object(installer.service, "_is_noninteractive", return_value=False):
        with patch.object(installer.service, "disable_server") as disable_server:
            with patch.object(installer, "_delete_device") as delete_device:
                assert installer.uninstall(token="ci-token", server_name="abcdef") is False
    disable_server.assert_not_called()
    delete_device.assert_not_called()
    assert server_folder.exists()
    assert "abcdef" in installer._load_server_metadata()


def test_uninstall_requires_disable_first_when_non_interactive(fake_logger, nv_home):
    server_folder = _write_enabled_server(nv_home)
    installer = Installer(logger=fake_logger)
    installer.non_interactive = True
    with patch.object(installer.service, "disable_server") as disable_server:
        with patch.object(installer, "_delete_device") as delete_device:
            assert installer.uninstall(token="ci-token", server_name="abcdef") is False
    disable_server.assert_not_called()
    delete_device.assert_not_called()
    assert server_folder.exists()
    assert any("Disable it first" in message for message in fake_logger.messages_of("error"))


def test_uninstall_stops_when_service_disable_fails(fake_logger, nv_home):
    server_folder = _write_enabled_server(nv_home)
    installer = _interactive_installer(fake_logger)
    with patch.object(installer.service, "_is_noninteractive", return_value=False):
        with patch.object(installer.service, "_validate_service_privileges", return_value=True):
            with patch.object(installer.service, "disable_server", return_value=False):
                with patch.object(installer, "_delete_device") as delete_device:
                    assert installer.uninstall(token="ci-token", server_name="abcdef") is False
    delete_device.assert_not_called()
    assert server_folder.exists()
    assert "abcdef" in installer._load_server_metadata()


def test_uninstall_stops_without_privileges_when_user_confirms_disable(fake_logger, nv_home):
    server_folder = _write_enabled_server(nv_home)
    installer = _interactive_installer(fake_logger)
    with patch.object(installer.service, "_is_noninteractive", return_value=False):
        with patch.object(installer.service, "_validate_service_privileges", return_value=False):
            with patch.object(installer.service, "disable_server") as disable_server:
                with patch.object(installer, "_delete_device") as delete_device:
                    assert installer.uninstall(token="ci-token", server_name="abcdef") is False
    disable_server.assert_not_called()
    delete_device.assert_not_called()
    assert server_folder.exists()


def _server_package_zip():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "Server/abcdef/docker-compose.yml",
            "services:\n  wsl:\n    image: new\n",
        )
        archive.writestr("Server/abcdef/modules/runner.py", "updated\n")
        archive.writestr("Server/abcdef/wsl/runtime.txt", "fresh\n")
        archive.writestr("Server/abcdef/.env", "KEEP=0\nAPI_WAIT_PER_NODE=20\n")
        archive.writestr(
            "Server/.env",
            "METRIC_CHANNEL=/ws/new\nROOT_PATH=/opt/package\n",
        )
    return buffer.getvalue()


def _installed_server(nv_home):
    server_folder = nv_home / ".novavision" / "Server" / "abcdef"
    server_folder.mkdir(parents=True)
    (server_folder / "docker-compose.yml").write_text(
        "services:\n  wsl:\n    image: old\n", encoding="utf-8"
    )
    (server_folder / ".env").write_text("KEEP=1\n", encoding="utf-8")
    app_file = server_folder / "apps" / "demo" / "local.txt"
    app_file.parent.mkdir(parents=True)
    app_file.write_text("keep\n", encoding="utf-8")
    (nv_home / ".novavision" / "servers.json").write_text(
        '{"abcdef": {"id_device": 42, "host": "https://suite.novavision.ai", '
        '"workspace": "ci"}}',
        encoding="utf-8",
    )
    return server_folder


def _device_payload():
    return {
        "device_name": "ci-runner",
        "serial": "ABC",
        "processor": "cpu",
        "cpu": "CI CPU",
        "gpu": "GPU",
        "os": "Windows",
        "disk": "1G/1G",
        "memory": "2.00 GB",
        "architecture": "x86_64",
        "platform": "PC",
    }


def test_download_rebuilds_package_before_fetching_it(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    device = {
        "id_device": 42,
        "name": "desk",
        "serial": "D0739F54-2FZ",
        "device_type": 3,
        "os_api_port": "7001",
        "server_package": "old-package",
        "user": {"access_token": "device-token"},
    }
    rebuilt = dict(device)
    rebuilt["server_package"] = "new-package"
    get_response = Mock(status_code=200)
    get_response.json.return_value = device
    put_response = Mock(status_code=200)
    put_response.json.return_value = device
    rebuild_response = Mock(status_code=200)
    rebuild_response.json.return_value = rebuilt
    file_response = Mock(status_code=200, content=b"fresh-zip")
    calls = []

    def request(method, endpoint, data=None, auth_token=None, timeout=None):
        calls.append((method, endpoint, data, auth_token, timeout))
        if "rebuild-server" in endpoint:
            return rebuild_response
        if method == "put":
            return put_response
        if "get-file" in endpoint:
            return file_response
        return get_response

    with patch("novavision.installer.get_system_info", return_value=_device_payload()):
        with patch.object(installer, "request_to_endpoint", side_effect=request):
            content = installer._download_server_package(
                "https://suite.novavision.ai", "user-token", 42
            )

    assert content == b"fresh-zip"
    assert [call[0] for call in calls] == ["get", "put", "post", "get"]
    put_call = calls[1]
    assert put_call[2]["name"] == "desk"
    assert put_call[2]["device_type"] == Installer.DEVICE_TYPE_LOCAL
    assert put_call[2]["os_api_port"] == "7001"
    assert put_call[2]["serial"] == "D0739F54-2FZ"
    rebuild_call = calls[2]
    assert "rebuild-server?id=42" in rebuild_call[1]
    assert "expand=user" in rebuild_call[1]
    assert rebuild_call[3] == "device-token"
    assert rebuild_call[4] == Installer.REBUILD_TIMEOUT_SECONDS
    assert "id=new-package" in calls[-1][1]
    assert calls[-1][3] == "device-token"
    assert "id=old-package" not in calls[-1][1]


def test_download_stops_when_rebuild_fails(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    device = {
        "id_device": 42,
        "name": "desk",
        "device_type": 3,
        "server_package": "old-package",
        "user": {"access_token": "device-token"},
    }
    failed = Mock(status_code=502)
    failed.json.return_value = {"error": "agent missing", "code": "no_agent"}
    calls = []

    def request(method, endpoint, data=None, auth_token=None, timeout=None):
        calls.append(endpoint)
        if "rebuild-server" in endpoint:
            return failed
        response = Mock(status_code=200)
        response.json.return_value = device
        return response

    with patch("novavision.installer.get_system_info", return_value=_device_payload()):
        with patch.object(installer, "request_to_endpoint", side_effect=request):
            assert (
                installer._download_server_package(
                    "https://suite.novavision.ai", "user-token", 42
                )
                is None
            )

    assert not any("get-file" in endpoint for endpoint in calls)
    errors = " ".join(fake_logger.messages_of("error")).lower()
    assert "no_agent" in errors or "build failed" in errors


def test_update_confirm_cancels(fake_logger, nv_home):
    server_folder = _installed_server(nv_home)
    fake_logger.answers = ["n"]
    installer = Installer(logger=fake_logger)
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(installer, "_download_server_package") as download:
            assert installer.update(token="ci-token", server_name="abcdef") is False
    download.assert_not_called()
    assert "image: old" in (server_folder / "docker-compose.yml").read_text(
        encoding="utf-8"
    )


def test_update_applies_package_keeps_apps_and_rebuilds(fake_logger, nv_home):
    server_folder = _installed_server(nv_home)
    installer = Installer(logger=fake_logger)
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(
            installer, "_download_server_package", return_value=_server_package_zip()
        ):
            with patch.object(installer.docker, "_server_is_running", return_value=False):
                with patch.object(installer.docker, "run_docker_compose") as compose:
                    assert (
                        installer.update(
                            token="ci-token", server_name="abcdef", assume_yes=True
                        )
                        is True
                    )
    # Docker's build cache is used unless --no-cache is given (user's decision, 2026-12-16).
    compose.assert_called_once_with(server_folder / "docker-compose.yml", "build")
    assert "image: new" in (server_folder / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    assert (server_folder / "modules" / "runner.py").read_text(encoding="utf-8") == (
        "updated\n"
    )
    assert (server_folder / "wsl" / "runtime.txt").read_text(encoding="utf-8") == (
        "fresh\n"
    )
    env_text = (server_folder / ".env").read_text(encoding="utf-8")
    assert "KEEP=1" in env_text
    assert "KEEP=0" not in env_text
    assert "API_WAIT_PER_NODE=20" in env_text
    assert (server_folder / "apps" / "demo" / "local.txt").read_text(
        encoding="utf-8"
    ) == "keep\n"
    parent_env = (server_folder.parent / ".env").read_text(encoding="utf-8")
    assert "METRIC_CHANNEL=/ws/new" in parent_env
    assert f"ROOT_PATH={server_folder.parent}" in parent_env
    assert "/opt/package" not in parent_env
    saved = installer._load_server_metadata()["abcdef"]
    assert saved["package_sha256"] == installer._package_sha256(_server_package_zip())
    assert saved["id_device"] == 42


def test_update_restarts_a_running_server(fake_logger, nv_home):
    server_folder = _installed_server(nv_home)
    installer = Installer(logger=fake_logger)
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(
            installer, "_download_server_package", return_value=_server_package_zip()
        ):
            with patch.object(installer.docker, "_server_is_running", return_value=True):
                with patch.object(installer.docker, "run_docker_compose") as compose:
                    with patch("novavision.installer.start_host_metrics"):
                        with patch.object(
                            installer, "_wait_for_server_status", return_value=True
                        ):
                            assert (
                                installer.update(
                                    token="ci-token",
                                    server_name="42",
                                    assume_yes=True,
                                )
                                is True
                            )
    assert [call.args[1:] for call in compose.call_args_list] == [
        ("stop",),
        ("build",),
        ("up", "-d", "--force-recreate"),
    ]
    assert "image: new" in (server_folder / "docker-compose.yml").read_text(
        encoding="utf-8"
    )


def test_update_skips_when_package_hash_matches(fake_logger, nv_home):
    server_folder = _installed_server(nv_home)
    package = _server_package_zip()
    metadata = {
        "abcdef": {
            "id_device": 42,
            "host": "https://suite.novavision.ai",
            "workspace": "ci",
            "service": {"enabled": True, "apps": ["demo"]},
            "package_sha256": hashlib.sha256(package).hexdigest(),
        }
    }
    (nv_home / ".novavision" / "servers.json").write_text(
        json.dumps(metadata), encoding="utf-8"
    )
    installer = Installer(logger=fake_logger)
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(installer, "_download_server_package", return_value=package):
            with patch.object(installer.docker, "_server_is_running", return_value=False):
                with patch.object(installer.docker, "run_docker_compose") as compose:
                    assert (
                        installer.update(
                            token="ci-token", server_name="abcdef", assume_yes=True
                        )
                        is True
                    )
    compose.assert_not_called()
    assert "image: old" in (server_folder / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    assert any(
        "same server package" in message for message in fake_logger.messages_of("warning")
    )
    kept = installer._load_server_metadata()["abcdef"]
    assert kept["service"]["enabled"] is True
    assert kept["package_sha256"] == metadata["abcdef"]["package_sha256"]


def test_uninstall_rejects_server_on_a_different_host_than_the_saved_login(
    fake_logger, nv_home
):
    server_folder = nv_home / ".novavision" / "Server" / "abcdef"
    server_folder.mkdir(parents=True)
    (nv_home / ".novavision" / "servers.json").write_text(
        '{"abcdef": {"id_device": 42, "host": "https://alfa.suite.novavision.ai"}}',
        encoding="utf-8",
    )
    installer = Installer(logger=fake_logger)
    with patch.object(installer, "_delete_device") as delete_device:
        assert (
            installer.uninstall(
                token="saved-token",
                server_name="abcdef",
                login_host="https://suite.novavision.ai",
            )
            is False
        )
    delete_device.assert_not_called()
    assert server_folder.exists()
    assert "abcdef" in installer._load_server_metadata()
    assert any(
        "alfa.suite.novavision.ai" in message
        for message in fake_logger.messages_of("error")
    )


def test_update_rejects_server_on_a_different_host_than_the_saved_login(
    fake_logger, nv_home
):
    server_folder = _installed_server(nv_home)
    installer = Installer(logger=fake_logger)
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(installer, "_download_server_package") as download:
            assert (
                installer.update(
                    token="saved-token",
                    server_name="abcdef",
                    assume_yes=True,
                    login_host="https://alfa.suite.novavision.ai",
                )
                is False
            )
    download.assert_not_called()
    assert "image: old" in (server_folder / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    assert any(
        "registered on https://suite.novavision.ai" in message
        for message in fake_logger.messages_of("error")
    )


def _device_info():
    return {
        "device_name": "ci-runner",
        "serial": "ABC123",
        "processor": "cpu",
        "cpu": "CI CPU",
        "gpu": "GPU not found",
        "os": "Linux",
        "disk": "1G/1G",
        "memory": "2.00 GB",
        "architecture": "x86_64",
        "platform": "PC",
    }


def _install(installer, **kwargs):
    options = {
        "device_type": "local",
        "token": "ci-token",
        "host": "https://suite.novavision.ai",
        "workspace": "ci",
    }
    options.update(kwargs)
    previous = os.getcwd()
    try:
        return installer.install(**options)
    finally:
        os.chdir(previous)


def test_install_asks_before_stopping_running_agents(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    fake_logger.answers = [False]
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(
            installer.docker, "running_server_names", return_value=["abcdef"]
        ):
            with patch.object(
                installer.docker, "_cleanup_previous_docker_installations"
            ) as cleanup:
                assert _install(installer) is False
    cleanup.assert_not_called()
    warnings = fake_logger.messages_of("warning")
    assert any(
        "stops every running agent (abcdef)" in message for message in warnings
    )
    assert not any("start" in message.lower() for message in warnings)
    assert any(
        "Install cancelled." in message for message in fake_logger.messages_of("error")
    )


def test_install_warns_without_asking_when_non_interactive(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    fake_logger.answers = [False]
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(
            installer.docker, "running_server_names", return_value=["abcdef", "ghijkl"]
        ):
            with patch.object(
                installer.docker, "_cleanup_previous_docker_installations"
            ) as cleanup:
                with patch(
                    "novavision.installer.get_system_info",
                    return_value={"error": "skip"},
                ):
                    assert _install(installer, non_interactive=True) is False
    cleanup.assert_called_once()
    assert fake_logger.messages_of("question") == []
    warnings = fake_logger.messages_of("warning")
    assert any(
        "stops every running agent (abcdef, ghijkl)" in message for message in warnings
    )
    assert not any("start" in message.lower() for message in warnings)


def test_install_skips_the_agent_warning_when_nothing_is_running(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(installer.docker, "running_server_names", return_value=[]):
            with patch.object(
                installer.docker, "_cleanup_previous_docker_installations"
            ) as cleanup:
                with patch(
                    "novavision.installer.get_system_info",
                    return_value={"error": "skip"},
                ):
                    assert _install(installer) is False
    cleanup.assert_called_once()
    assert fake_logger.messages_of("question") == []
    assert not any(
        "running agent" in message for message in fake_logger.messages_of("warning")
    )


def test_install_continues_after_the_running_agent_warning(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    fake_logger.answers = [True]
    server_folder = nv_home / ".novavision" / "Server" / "newsrv"
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(
            installer.docker, "running_server_names", return_value=["abcdef"]
        ):
            with patch.object(installer.docker, "_cleanup_previous_docker_installations"):
                with patch(
                    "novavision.installer.get_system_info", return_value=_device_info()
                ):
                    with patch.object(
                        installer, "_get_workspace_id", return_value=(15, "ci")
                    ):
                        with patch.object(installer, "_set_workspace", return_value=True):
                            with patch.object(
                                installer,
                                "_register_device",
                                return_value={"id_device": "99", "name": "ci-runner"},
                            ):
                                with patch.object(
                                    installer, "_setup_server", return_value=server_folder
                                ):
                                    with patch(
                                        "novavision.update_listener.start_update_listener"
                                    ):
                                        assert _install(installer, port="7001") is True
    warnings = fake_logger.messages_of("warning")
    assert any(
        "stops every running agent (abcdef)" in message for message in warnings
    )
    assert not any("start" in message.lower() for message in warnings)


CLOUD_DEVICE_INFO = {
    "device_name": "kurum-makine",
    "serial": "ABC123",
    "processor": "gpu",
    "cpu": "CI CPU",
    "gpu": "NVIDIA GeForce RTX 3060",
    "os": "Linux",
    "disk": "1G/1G",
    "memory": "2.00 GB",
    "architecture": "x86_64",
    "platform": "PC",
}


def test_prepare_cloud_device_data_uses_wan_host_option_without_lookup(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.non_interactive = True
    installer.wan_host = "192.168.10.5"
    with patch("novavision.installer.requests.get") as get:
        data = installer._prepare_device_data("cloud", dict(CLOUD_DEVICE_INFO), "7001")
    get.assert_not_called()
    assert data["device_type"] == Installer.DEVICE_TYPE_CLOUD
    assert data["wan_host"] == "192.168.10.5"


def test_prepare_cloud_device_data_falls_back_to_lan_address_offline(fake_logger, nv_home):
    import requests

    installer = Installer(logger=fake_logger)
    installer.non_interactive = True
    with patch(
        "novavision.installer.requests.get",
        side_effect=requests.exceptions.ConnectionError("no route"),
    ) as get, patch.object(Installer, "_lan_address", return_value="172.30.0.10"):
        data = installer._prepare_device_data("cloud", dict(CLOUD_DEVICE_INFO), "7001")
    assert get.call_args.kwargs["timeout"] == 5
    assert data["wan_host"] == "172.30.0.10"


def test_prepare_cloud_device_data_fails_without_any_address(fake_logger, nv_home):
    import requests

    installer = Installer(logger=fake_logger)
    installer.non_interactive = True
    with patch(
        "novavision.installer.requests.get",
        side_effect=requests.exceptions.ConnectionError("no route"),
    ), patch.object(Installer, "_lan_address", return_value=None):
        assert installer._prepare_device_data("cloud", dict(CLOUD_DEVICE_INFO), "7001") is None


def test_lan_address_uses_host_name_when_there_is_no_route():
    sock = Mock()
    sock.connect.side_effect = OSError("Network is unreachable")
    with patch("novavision.installer.socket.socket", return_value=sock), patch(
        "novavision.installer.socket.gethostbyname_ex",
        return_value=("kurum-makine", [], ["127.0.1.1", "172.30.0.10"]),
    ):
        assert Installer._lan_address() == "172.30.0.10"


def test_lan_address_returns_none_for_loopback_only():
    sock = Mock()
    sock.connect.side_effect = OSError("Network is unreachable")
    with patch("novavision.installer.socket.socket", return_value=sock), patch(
        "novavision.installer.socket.gethostbyname_ex", return_value=("h", [], ["127.0.0.1"])
    ):
        assert Installer._lan_address() is None


def _update_running_server(installer, assume_yes, ensure_result=True):
    """Update a running server with the docker calls recorded in order: ("ask", present) / ("ensure", redownload) /
    the compose arguments."""
    events = []
    installer.docker.present_server_images = lambda compose_file: ["img:local"]
    real_ask = installer.docker.ask_redownload

    def ask(present):
        events.append(("ask", tuple(present)))
        return real_ask(present)

    def ensure(compose_file, redownload=None):
        events.append(("ensure", redownload))
        return ensure_result

    installer.docker.ask_redownload = ask
    installer.docker.ensure_images = ensure
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(installer, "_download_server_package", return_value=_server_package_zip()):
            with patch.object(installer.docker, "_server_is_running", return_value=True):
                with patch.object(
                    installer.docker, "run_docker_compose", side_effect=lambda f, *a: events.append(a)
                ):
                    with patch("novavision.installer.start_host_metrics"):
                        with patch.object(installer, "_wait_for_server_status", return_value=True):
                            ok = installer.update(token="ci-token", server_name="42", assume_yes=assume_yes)
    return ok, events


def test_update_asks_about_local_images_before_stopping_the_server(fake_logger, nv_home):
    _installed_server(nv_home)
    fake_logger.answers = ["y", True]
    ok, events = _update_running_server(Installer(logger=fake_logger), assume_yes=False)
    assert ok is True
    assert events.index(("ask", ("img:local",))) < events.index(("stop",)), events
    assert ("ensure", True) in events


def test_update_with_yes_does_not_ask_and_keeps_local_images(fake_logger, nv_home):
    _installed_server(nv_home)
    ok, events = _update_running_server(Installer(logger=fake_logger), assume_yes=True)
    assert ok is True
    assert not [e for e in events if e and e[0] == "ask"]
    assert ("ensure", False) in events


def test_update_restarts_the_server_when_images_cannot_be_downloaded(fake_logger, nv_home):
    _installed_server(nv_home)
    ok, events = _update_running_server(Installer(logger=fake_logger), assume_yes=True, ensure_result=False)
    assert ok is False
    assert ("up", "-d", "--force-recreate") in events
    assert not any(e and e[0] == "build" for e in events)


def test_install_setup_stops_before_build_when_images_cannot_be_downloaded(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.docker.ensure_images = lambda compose_file, redownload=None: False
    with patch.object(installer.docker, "run_docker_compose") as compose:
        assert installer._extract_and_setup_server(_server_package_zip()) is False
    compose.assert_not_called()
    assert any("images" in m for m in fake_logger.messages_of("error"))


def test_update_with_no_cache_builds_from_scratch(fake_logger, nv_home):
    server_folder = _installed_server(nv_home)
    installer = Installer(logger=fake_logger)
    installer.no_cache = True
    with patch.object(installer.docker, "_check_docker_available", return_value=True):
        with patch.object(installer, "_download_server_package", return_value=_server_package_zip()):
            with patch.object(installer.docker, "_server_is_running", return_value=False):
                with patch.object(installer.docker, "run_docker_compose") as compose:
                    assert installer.update(token="ci-token", server_name="abcdef", assume_yes=True) is True
    compose.assert_called_once_with(server_folder / "docker-compose.yml", "build", "--no-cache")


def _warnings(logger):
    return sum(1 for message in logger.messages if message[0] == "warning")


def _build_device(granted, registry=None):
    return {"id_device": 1, "build": {"requested": True, "granted": granted, "registry": registry}}


def test_refused_build_module_warns_and_does_not_log_in(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.docker.registry_login = Mock()

    assert installer._apply_build_grant(_build_device(False), requested=True) is False
    installer.docker.registry_login.assert_not_called()
    assert _warnings(fake_logger) == 1


def test_old_suite_without_build_field_counts_as_refused(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.docker.registry_login = Mock()

    assert installer._apply_build_grant({"id_device": 1}, requested=True) is False
    assert installer._apply_build_grant({"id_device": 1}, requested=False) is False
    assert _warnings(fake_logger) == 1
    installer.docker.registry_login.assert_not_called()


def test_granted_build_module_logs_in_with_the_sent_account(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.docker.registry_login = Mock(return_value=True)
    registry = {"registry": "docker.io", "username": "puller", "token": "read-only"}

    assert installer._apply_build_grant(_build_device(True, registry), requested=True) is True
    installer.docker.registry_login.assert_called_once_with("docker.io", "puller", "read-only")
    assert _warnings(fake_logger) == 0


def test_registry_login_passes_the_token_on_stdin(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    with patch("novavision.docker_manager.subprocess.run", return_value=Mock(returncode=0)) as run:
        assert installer.docker.registry_login("docker.io", "puller", "read-only") is True
    args, kwargs = run.call_args
    assert "read-only" not in args[0]
    assert kwargs["input"] == "read-only"
    assert args[0][-1] == "docker.io"


class _Download:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, chunk_size):
        yield self.payload


def _archive(payload, image="diginova/wslbuild:main"):
    return {"image": image, "url": "https://signed.example/x?sig=1", "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}


def test_granted_archive_is_downloaded_checked_and_loaded(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    present = iter([True])
    installer.docker._image_present = Mock(side_effect=lambda image: next(present, True))
    payload = b"image-archive"
    loads = []

    def run(cmd, **kwargs):
        loads.append(cmd[:2])
        assert open(cmd[3], "rb").read() == payload
        return Mock(returncode=0, stdout="Loaded image: diginova/wslbuild:main", stderr="")

    with patch("novavision.installer.requests.get", return_value=_Download(payload)), patch(
        "novavision.installer.subprocess.run", side_effect=run
    ):
        device = {"build": {"granted": True, "archive": _archive(payload)}}
        assert installer._apply_build_grant(device, requested=True) is True

    assert loads == [["docker", "load"]]
    saved = json.loads((installer.agent_dir / "build_archives.json").read_text())
    assert saved == {"diginova/wslbuild:main": hashlib.sha256(payload).hexdigest()}
    assert not [p for p in installer.agent_dir.iterdir() if p.name.startswith("nv-build-image-")]
    assert "sig=1" not in " ".join(message for _level, message in fake_logger.messages)


def test_a_corrupt_archive_is_not_loaded(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    installer.docker._image_present = Mock(return_value=False)
    archive = _archive(b"expected")
    with patch("novavision.installer.requests.get", return_value=_Download(b"tampered")), patch(
        "novavision.installer.subprocess.run"
    ) as run:
        assert installer._load_build_archive(archive) is False
    run.assert_not_called()
    assert not (installer.agent_dir / "build_archives.json").exists()


def test_an_archive_already_loaded_is_not_downloaded_again(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    archive = _archive(b"same")
    (installer.agent_dir / "build_archives.json").write_text(json.dumps({archive["image"]: archive["sha256"]}))
    installer.docker._image_present = Mock(return_value=True)
    with patch("novavision.installer.requests.get") as get:
        assert installer._load_build_archive(archive) is True
    get.assert_not_called()


def test_granted_without_any_image_source_warns(fake_logger, nv_home):
    installer = Installer(logger=fake_logger)
    assert installer._apply_build_grant({"build": {"granted": True, "archive": None, "registry": None}}, requested=True) is True
    assert _warnings(fake_logger) == 1
