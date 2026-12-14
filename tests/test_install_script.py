"""install.sh sets CoinFello's sign-in id through Hermes and never stops on it.

The script runs against a stub `hermes` on a PATH of its own, so no test
reaches a real Hermes profile. The stub logs every call, answers `config get`
and `config set` with the exit code the test gives it, and `config get` prints
a stand-in for a stored value that the script must never show.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

import coinfello_state

ROOT = Path(__file__).resolve().parent.parent
SYSTEM_PATH = "/usr/bin:/bin"
SET_CLIENT_ID = coinfello_state.CLIENT_ID_COMMAND
SIGN_IN = coinfello_state.SIGN_IN_COMMAND
STORED_VALUE = "stored-value-never-printed"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("rsync", path=SYSTEM_PATH) is None,
    reason="needs bash, and rsync in /usr/bin or /bin",
)


def _stub_hermes(tmp_path: Path, *, get_exit: int, set_exit: int) -> tuple[str, Path]:
    """A PATH whose `hermes` is the stub, and the file it logs calls to."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "hermes-calls.log"
    stub = bin_dir / "hermes"
    stub.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        'case "$1 $2" in\n'
        f'  "config get") echo {STORED_VALUE}; exit {get_exit} ;;\n'
        f'  "config set") exit {set_exit} ;;\n'
        "esac\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    return f"{bin_dir}:{SYSTEM_PATH}", log


def _install(tmp_path: Path, path: str) -> tuple[subprocess.CompletedProcess, Path]:
    hermes_home = tmp_path / "hermes-home"
    result = subprocess.run(
        [str(shutil.which("bash")), str(ROOT / "install.sh")],
        env={"PATH": path, "HOME": str(tmp_path), "HERMES_HOME": str(hermes_home)},
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (hermes_home / "plugins" / "coinfello" / "plugin.yaml").exists()
    assert "env-path" not in result.stdout
    assert STORED_VALUE not in result.stdout + result.stderr
    return result, hermes_home


def _calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def _sets(log: Path) -> list[str]:
    return [call for call in _calls(log) if call.startswith("config set")]


def _lists_the_set_before_sign_in(stdout: str) -> bool:
    return SET_CLIENT_ID in stdout and stdout.index(SET_CLIENT_ID) < stdout.index(SIGN_IN)


def test_install_sets_the_client_id_when_the_profile_has_none(tmp_path):
    path, log = _stub_hermes(tmp_path, get_exit=1, set_exit=0)
    result, _ = _install(tmp_path, path)
    assert _sets(log) == [f"config set {coinfello_state.CLIENT_ID_ENV} {coinfello_state.CLIENT_ID}"]
    # It writes this key only, and only through Hermes.
    assert set(_calls(log)) == {
        f"config get {coinfello_state.CLIENT_ID_ENV}",
        f"config set {coinfello_state.CLIENT_ID_ENV} {coinfello_state.CLIENT_ID}",
    }
    assert coinfello_state.CLIENT_ID_ENV in result.stdout
    assert SET_CLIENT_ID not in result.stdout  # nothing left to run by hand
    assert SIGN_IN in result.stdout


def test_install_keeps_a_client_id_already_set(tmp_path):
    path, log = _stub_hermes(tmp_path, get_exit=0, set_exit=0)
    result, _ = _install(tmp_path, path)
    assert _sets(log) == []
    assert SET_CLIENT_ID not in result.stdout


@pytest.mark.skipif(
    shutil.which("hermes", path=SYSTEM_PATH) is not None,
    reason="this machine has hermes in /usr/bin or /bin",
)
def test_install_without_hermes_prints_the_one_command(tmp_path):
    result, _ = _install(tmp_path, SYSTEM_PATH)
    assert _lists_the_set_before_sign_in(result.stdout), result.stdout


def test_install_survives_a_failed_set(tmp_path):
    path, log = _stub_hermes(tmp_path, get_exit=1, set_exit=1)
    result, _ = _install(tmp_path, path)
    assert len(_sets(log)) == 1
    assert _lists_the_set_before_sign_in(result.stdout), result.stdout
