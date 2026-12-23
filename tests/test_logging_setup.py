"""setup_logging must keep httpx request URLs (which embed the Telegram bot token) out of INFO logs."""

import logging

import pytest

from core.logging_setup import setup_logging


@pytest.fixture(autouse=True)
def _restore_loggers(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # setup_logging writes logs/ relative to cwd
    yield
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.NOTSET)


def test_httpx_and_httpcore_are_quieted_to_warning():
    setup_logging()
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_httpx_info_request_log_is_suppressed(caplog):
    setup_logging()
    caplog.set_level(logging.INFO)
    logging.getLogger("httpx").info("HTTP Request: POST https://api.telegram.org/bot123:SECRET/getMe")
    assert not [r for r in caplog.records if "SECRET" in r.getMessage()]


def test_main_entrypoint_quiets_httpx_and_httpcore():
    """The service runs main.py (basicConfig), not setup_logging(), so check the real entrypoint in a subprocess."""
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parent.parent
    code = "import logging, main; print(logging.getLogger('httpx').level, logging.getLogger('httpcore').level)"
    out = subprocess.run([sys.executable, "-c", code], cwd=repo, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.split()[-2:] == ["30", "30"]  # logging.WARNING == 30
