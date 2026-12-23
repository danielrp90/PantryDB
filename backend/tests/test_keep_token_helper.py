import importlib.util
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SPEC = importlib.util.spec_from_file_location(
    "keep_token_helper", Path(__file__).resolve().parents[2] / "scripts" / "keep_token_helper.py",
)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)
EMAIL = "private@example.test"
OAUTH = "oauth2_4/private-ephemeral-token"
MASTER = "private-master-token"


@pytest.fixture
def exchange(monkeypatch):
    exchange = Mock(return_value={"Token": MASTER})
    monkeypatch.setitem(sys.modules, "gpsoauth", SimpleNamespace(exchange_token=exchange))
    return exchange


@pytest.mark.parametrize("tty", [False, True])
def test_helper_outputs_only_json_and_masks_interactive_token(monkeypatch, capsys, exchange, tty):
    stdin = io.StringIO(f" {EMAIL} \n" if tty else f" {EMAIL} \n {OAUTH} \n")
    monkeypatch.setattr(stdin, "isatty", lambda: tty)
    monkeypatch.setattr(sys, "stdin", stdin)
    masked = Mock(return_value=OAUTH)
    monkeypatch.setattr(helper.getpass, "getpass", masked)

    assert helper.main() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"email": EMAIL, "master_token": MASTER}
    assert "Alternative Flow" in captured.err
    assert all(secret not in captured.err for secret in (EMAIL, OAUTH, MASTER))
    assert OAUTH not in captured.out
    assert masked.call_count == int(tty)
    if tty:
        assert masked.call_args.kwargs == {"stream": sys.stderr}
    exchange.assert_called_once()
    email, oauth_token, android_id = exchange.call_args.args
    assert (email, oauth_token) == (EMAIL, OAUTH)
    assert re.fullmatch("[0-9a-f]{16}", android_id)


@pytest.mark.parametrize("input_text", ["", f"{EMAIL}\n", f"{EMAIL}\nprivate-password\n"])
def test_helper_rejects_missing_input_or_password(monkeypatch, capsys, exchange, input_text):
    monkeypatch.setattr(sys, "stdin", io.StringIO(input_text))
    assert helper.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "complete oauth2_4/" in captured.err
    assert "private" not in captured.err
    exchange.assert_not_called()


@pytest.mark.parametrize("response", [None, {}, {"Token": "  "}, {"Error": MASTER}])
def test_helper_rejects_invalid_exchange_response(monkeypatch, capsys, exchange, response):
    exchange.return_value = response
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{EMAIL}\n{OAUTH}\n"))
    assert helper.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "rejected the token exchange" in captured.err
    assert "private" not in captured.err


def test_helper_sanitizes_exchange_exception(monkeypatch, capsys, exchange):
    exchange.side_effect = RuntimeError(f"{EMAIL}: {OAUTH}, {MASTER}")
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{EMAIL}\n{OAUTH}\n"))
    assert helper.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "rejected the token exchange" in captured.err
    assert all(secret not in captured.err for secret in (EMAIL, OAUTH, MASTER, "Traceback"))


def test_helper_times_out_hung_exchange(monkeypatch, capsys, exchange):
    release = Event()
    exchange.side_effect = lambda *_: release.wait()
    monkeypatch.setattr(helper, "EXCHANGE_TIMEOUT", 0.05)
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{EMAIL}\n{OAUTH}\n"))
    try:
        assert helper.main() == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "token exchange timed out" in captured.err
        assert all(secret not in captured.err for secret in (EMAIL, OAUTH, MASTER, "Traceback"))
    finally:
        release.set()


def test_helper_reports_missing_dependency(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "gpsoauth", None)
    assert helper.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "pip install gpsoauth" in captured.err


def test_helper_cli_from_repo_root(monkeypatch, tmp_path):
    (tmp_path / "gpsoauth.py").write_text(
        "def exchange_token(email, oauth_token, android_id):\n"
        f"    assert (email, oauth_token) == ({EMAIL!r}, {OAUTH!r})\n"
        f"    return {{'Token': {MASTER!r}}}\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    script = Path(helper.__file__)
    result = subprocess.run(
        [sys.executable, str(script)], cwd=script.parents[1],
        input=f"{EMAIL}\n{OAUTH}\n", capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"email": EMAIL, "master_token": MASTER}
    assert all(secret not in result.stderr for secret in (EMAIL, OAUTH, MASTER))
