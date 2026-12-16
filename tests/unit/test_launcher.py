import errno
import socket

import pytest

from job_hire_ai import launcher


@pytest.fixture(autouse=True)
def clear_port_override(monkeypatch):
    monkeypatch.delenv("STREAMLIT_SERVER_PORT", raising=False)


def test_launcher_keeps_available_configured_port(monkeypatch):
    probed = []
    monkeypatch.setattr(launcher.config, "get_option", lambda name: 8501)
    monkeypatch.setattr(launcher, "check_port", probed.append)
    args = launcher.streamlit_args([])
    assert probed == [8501]
    assert "--server.port" not in args


def test_launcher_falls_back_when_port_is_occupied(monkeypatch, capsys):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as existing:
        existing.bind((launcher.LOCAL_ADDRESS, 0))
        existing.listen()
        port = existing.getsockname()[1]
        monkeypatch.setattr(launcher.config, "get_option", lambda name: port)
        assert launcher.streamlit_args([])[-2:] == ["--server.port", "0"]
    assert f"could not use port {port}" in capsys.readouterr().out


def test_launcher_falls_back_when_windows_forbids_port(monkeypatch):
    def blocked(port):
        error = PermissionError(errno.EACCES, "Windows blocked this port")
        error.winerror = 10013
        raise error

    monkeypatch.setattr(launcher.config, "get_option", lambda name: 8501)
    monkeypatch.setattr(launcher, "check_port", blocked)
    assert launcher.streamlit_args([])[-2:] == ["--server.port", "0"]


@pytest.mark.parametrize("override", [["--server.port", "9000"], ["--server.port=9000"]])
def test_launcher_preserves_explicit_port_override(monkeypatch, override):
    def unexpected(port):
        pytest.fail("Explicit port overrides should not be probed")

    monkeypatch.setattr(launcher, "check_port", unexpected)
    assert launcher.streamlit_args(override)[-len(override):] == override


def test_launcher_respects_port_from_environment(monkeypatch):
    probed = []
    monkeypatch.setenv("STREAMLIT_SERVER_PORT", "9001")
    monkeypatch.setattr(launcher.config, "get_option", lambda name: 8501)
    monkeypatch.setattr(launcher, "check_port", probed.append)
    launcher.streamlit_args([])
    assert probed == [9001]
