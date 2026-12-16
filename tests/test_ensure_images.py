"""Install and update fetch the server images in a step of their own (user's request, 2026-12-16): images missing on
the machine are downloaded without asking; images already there are downloaded again only if the user says so (or
--redownload-images). Compiled-image packages run `image:` services; GitHub-source packages build their services, so
the images that come from the internet are the Dockerfile FROM bases (pulled again with `build --pull`)."""
import json
import subprocess

import pytest

from novavision.docker_manager import DockerManager
from novavision.installer import Installer

pytestmark = pytest.mark.real_images

WSL = "localhost:5000/diginova/wsl:latest"
REDIS = "localhost:5000/diginova/redis:latest"
PYTHON = "python:3.12.9-slim"

COMPILED = f"""
services:
  diginova-wsl:
    image: {WSL}
  diginova-redis:
    image: {REDIS}
"""

# Shape of a GitHub-source server package: every service is built here and also names its image.
BUILT = """
services:
  diginova-wsl:
    image: diginova-wsl:latest
    build:
      context: ./wsl
      dockerfile: Dockerfile.prod
"""
DOCKERFILE = f"""ARG BASE=python:3.12
FROM {PYTHON} AS builder
FROM ${{BASE}}
FROM builder
COPY . /opt/project
"""


class FakeDocker:
    """docker CLI stand-in: image inspect, pull, and `compose config` (resolved: None -> fails, so YAML is read)."""

    def __init__(self, present, fail_pull=(), resolved=None):
        self.present = set(present)
        self.fail_pull = set(fail_pull)
        self.resolved = resolved
        self.pulled = []

    def __call__(self, command, *args, **kwargs):
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0 if command[3] in self.present else 1, "", "")
        if command[:2] == ["docker", "pull"]:
            if command[2] in self.fail_pull:
                raise subprocess.CalledProcessError(1, command, "", "pull access denied for x\n")
            self.pulled.append(command[2])
            self.present.add(command[2])
            return subprocess.CompletedProcess(command, 0, "", "")
        if "config" in command:
            if self.resolved is None:
                return subprocess.CompletedProcess(command, 1, "", "no compose")
            return subprocess.CompletedProcess(command, 0, json.dumps(self.resolved), "")
        return subprocess.CompletedProcess(command, 1, "", "")


@pytest.fixture
def compiled(tmp_path):
    path = tmp_path / "docker-compose.yml"
    path.write_text(COMPILED, encoding="utf-8")
    return path


@pytest.fixture
def built(tmp_path):
    (tmp_path / "wsl").mkdir()
    (tmp_path / "wsl" / "Dockerfile.prod").write_text(DOCKERFILE, encoding="utf-8")
    path = tmp_path / "docker-compose.yml"
    path.write_text(BUILT, encoding="utf-8")
    return path


def _manager(fake_logger, monkeypatch, docker):
    monkeypatch.setattr("novavision.docker_manager.subprocess.run", docker)
    # Same on every runner: some CI machines have no docker, and then compose would not even be tried.
    monkeypatch.setattr(DockerManager, "_docker_compose_command", lambda self: ["docker", "compose"])
    return DockerManager(logger=fake_logger)


def test_missing_images_are_pulled_without_asking(fake_logger, monkeypatch, compiled):
    docker = FakeDocker(present=[])
    assert _manager(fake_logger, monkeypatch, docker).ensure_images(compiled) is True
    assert docker.pulled == [WSL, REDIS]
    assert fake_logger.messages_of("question") == []


def test_only_the_images_on_the_machine_are_asked_about(fake_logger, monkeypatch, compiled):
    docker = FakeDocker(present=[WSL])
    fake_logger.answers = [False]
    assert _manager(fake_logger, monkeypatch, docker).ensure_images(compiled) is True
    assert docker.pulled == [REDIS]
    questions = " ".join(fake_logger.messages_of("question"))
    assert WSL in questions and REDIS not in questions


def test_yes_downloads_the_local_images_again(fake_logger, monkeypatch, compiled):
    docker = FakeDocker(present=[WSL, REDIS])
    fake_logger.answers = [True]
    assert _manager(fake_logger, monkeypatch, docker).ensure_images(compiled) is True
    assert docker.pulled == [WSL, REDIS]


def test_the_default_answer_keeps_the_local_images(fake_logger, monkeypatch, compiled):
    docker = FakeDocker(present=[WSL, REDIS])
    assert _manager(fake_logger, monkeypatch, docker).ensure_images(compiled) is True
    assert docker.pulled == []


@pytest.mark.parametrize("redownload, expected", [(False, []), (True, [WSL, REDIS])])
def test_a_given_choice_is_not_asked(fake_logger, monkeypatch, compiled, redownload, expected):
    docker = FakeDocker(present=[WSL, REDIS])
    assert _manager(fake_logger, monkeypatch, docker).ensure_images(compiled, redownload=redownload) is True
    assert docker.pulled == expected
    assert fake_logger.messages_of("question") == []


def test_a_failed_pull_of_a_missing_image_fails_and_says_why(fake_logger, monkeypatch, compiled):
    docker = FakeDocker(present=[], fail_pull=[REDIS])
    assert _manager(fake_logger, monkeypatch, docker).ensure_images(compiled) is False
    errors = " ".join(fake_logger.messages_of("error"))
    assert REDIS in errors and "pull access denied" in errors


def test_a_failed_download_again_keeps_the_local_image(fake_logger, monkeypatch, compiled):
    docker = FakeDocker(present=[WSL, REDIS], fail_pull=[WSL])
    assert _manager(fake_logger, monkeypatch, docker).ensure_images(compiled, redownload=True) is True
    assert any(WSL in m for m in fake_logger.messages_of("warning"))


def test_image_names_come_from_the_resolved_compose(fake_logger, monkeypatch, compiled):
    # ${REGISTRY}/${TAG} style names: docker compose resolves them; the raw YAML text would not.
    resolved = {"services": {"wsl": {"image": "registry.local/diginova/wsl:main"}}}
    docker = FakeDocker(present=[], resolved=resolved)
    assert _manager(fake_logger, monkeypatch, docker).ensure_images(compiled) is True
    assert docker.pulled == ["registry.local/diginova/wsl:main"]


def test_unresolved_variables_are_left_to_compose(fake_logger, monkeypatch, tmp_path):
    path = tmp_path / "docker-compose.yml"
    path.write_text("services:\n  a:\n    image: ${REGISTRY}/a:${TAG}\n", encoding="utf-8")
    docker = FakeDocker(present=[])
    assert _manager(fake_logger, monkeypatch, docker).ensure_images(path) is True
    assert docker.pulled == []


def test_built_services_bring_their_from_bases(fake_logger, monkeypatch, built):
    manager = _manager(fake_logger, monkeypatch, FakeDocker(present=[]))
    # The built image itself (diginova-wsl:latest) is made here, not downloaded; stages and ${ARG} are skipped.
    assert manager.server_images(built) == ([], [PYTHON])


def test_a_missing_base_is_left_to_the_build(fake_logger, monkeypatch, built):
    docker = FakeDocker(present=[])
    manager = _manager(fake_logger, monkeypatch, docker)
    assert manager.ensure_images(built) is True
    assert docker.pulled == []
    assert fake_logger.messages_of("question") == []
    assert manager.build_args() == ["build"]


@pytest.mark.parametrize("answer, args", [(True, ["build", "--pull"]), (False, ["build"])])
def test_a_local_base_is_asked_about_and_yes_builds_with_pull(fake_logger, monkeypatch, built, answer, args):
    manager = _manager(fake_logger, monkeypatch, FakeDocker(present=[PYTHON]))
    fake_logger.answers = [answer]
    assert manager.ensure_images(built) is True
    assert PYTHON in " ".join(fake_logger.messages_of("question"))
    assert manager.build_args() == args


@pytest.mark.parametrize(
    "assume_yes, non_interactive, flag, expected",
    [(False, False, False, None), (True, False, False, False), (False, True, False, False), (True, False, True, True)],
)
def test_update_and_install_choose_when_to_ask(fake_logger, assume_yes, non_interactive, flag, expected):
    installer = Installer(logger=fake_logger)
    installer.non_interactive = non_interactive
    installer.redownload_images = flag
    assert installer._image_redownload_choice(assume_yes=assume_yes) is expected


# Build cache (user's decision, 2026-12-16): the server image is built with docker's cache unless the command says
# --no-cache, so an unchanged Dockerfile neither downloads apt/pip packages again nor needs the internet.
def test_the_build_uses_the_cache_by_default(fake_logger):
    assert DockerManager(logger=fake_logger).build_args() == ["build"]


def test_no_cache_builds_from_scratch(fake_logger):
    assert DockerManager(logger=fake_logger).build_args(no_cache=True) == ["build", "--no-cache"]


@pytest.mark.parametrize("no_cache, expected", [(False, ["build"]), (True, ["build", "--no-cache"])])
def test_install_and_update_pass_no_cache_to_the_build(fake_logger, no_cache, expected):
    installer = Installer(logger=fake_logger)
    installer.no_cache = no_cache
    assert installer.docker.build_args(no_cache=installer.no_cache) == expected
