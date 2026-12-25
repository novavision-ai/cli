"""A machine without an NVIDIA card must not be registered as a GPU device.

Every VM has a virtual VGA adapter, so CPU-only cloud servers got "runtime: nvidia" and their packages did not start.
"""
import subprocess

import pytest

from novavision import utils


def run(monkeypatch, system, answers):
    def check_output(command, **kwargs):
        for part, output in answers.items():
            if part in command:
                return output.encode()
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(utils, "system", system)
    monkeypatch.setattr(utils.subprocess, "check_output", check_output)
    monkeypatch.setattr(utils.subprocess, "call", lambda *args, **kwargs: 0)
    return utils.get_gpu_info()


@pytest.mark.parametrize("lspci, expected", [
    ("00:05.0 VGA compatible controller: Google, Inc. Device a002 (rev 01)", ("Google, Inc. Device a002 (rev 01)", "cpu")),
    ("00:02.0 VGA compatible controller: Intel Corporation UHD Graphics 630", ("Intel Corporation UHD Graphics 630", "cpu")),
    ("01:00.0 VGA compatible controller: NVIDIA Corporation GA102 [RTX 3080]",
     ("NVIDIA Corporation GA102 [RTX 3080]", "gpu")),
    ("00:02.0 VGA compatible controller: Intel Corporation UHD 630\n01:00.0 VGA compatible controller: NVIDIA Corporation TU104",
     ("NVIDIA Corporation TU104", "gpu")),
    ("03:00.0 VGA compatible controller: ASPEED Technology, Inc.\n17:00.0 3D controller: NVIDIA Corporation GA100 [A100]",
     ("NVIDIA Corporation GA100 [A100]", "gpu")),
])
def test_linux_display_adapter(monkeypatch, lspci, expected):
    assert run(monkeypatch, "Linux", {"lspci": lspci}) == expected


def test_linux_nvidia_driver(monkeypatch):
    assert run(monkeypatch, "Linux", {"nvidia-smi": "NVIDIA RTX A4500"}) == ("NVIDIA RTX A4500", "gpu")


def test_linux_without_adapter(monkeypatch):
    assert run(monkeypatch, "Linux", {}) == ("GPU not found", "cpu")


def test_windows(monkeypatch):
    assert run(monkeypatch, "Windows", {"powershell": "Intel(R) UHD Graphics\r\n"}) == (["Intel(R) UHD Graphics"], "cpu")
    names = "Intel(R) UHD Graphics\r\nNVIDIA GeForce RTX 4070\r\n"
    assert run(monkeypatch, "Windows", {"powershell": names}) == (["NVIDIA GeForce RTX 4070", "Intel(R) UHD Graphics"], "gpu")


def test_linux_asks_for_data_centre_cards_too(monkeypatch):
    """A T4 or A100 has no display output: lspci lists it as "3D controller", not as VGA."""
    commands = []
    monkeypatch.setattr(utils, "system", "Linux")
    monkeypatch.setattr(utils.subprocess, "call", lambda *args, **kwargs: 0)
    monkeypatch.setattr(utils.subprocess, "check_output", lambda command, **kwargs: commands.append(command) or b"")
    utils.get_gpu_info()
    assert any("lspci" in command and "3D controller" in command for command in commands)
