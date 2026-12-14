"""The sign-in setup a new user goes through before `hermes auth add`.

Hermes reads the OAuth client id from COINFELLO_OAUTH_CLIENT_ID. Declaring it
under requires_env makes `hermes plugins install` ask for it, and every
fallback the plugin ships names one command, `hermes config set`, which works
in any shell and replaces the .env line instead of appending another.

plugin.yaml is read as text: CI has no YAML parser, so the top-level blocks
are split on their column-0 keys.
"""

from __future__ import annotations

from pathlib import Path

import coinfello_state

ROOT = Path(__file__).resolve().parent.parent
SHIPPED_COPY = ("README.md", "install.sh", "coinfello_core.py", "desktop/plugin.js")

# The oauth: entry exactly as every signed-in user approved it. Hermes
# fingerprints these fields, so any change signs every Hermes user out.
APPROVED_OAUTH_BLOCK = """\
oauth:
  - id: coinfello
    authorize_url: https://app.coinfello.com/api/auth/mcp/authorize
    token_url: https://app.coinfello.com/api/auth/mcp/token
    scopes:
      - offline_access
    client_id_env: COINFELLO_OAUTH_CLIENT_ID
    hosts:
      - app.coinfello.com"""


def _manifest_blocks() -> list[tuple[str, list[str]]]:
    """Each top-level key of plugin.yaml with its lines, in file order."""
    blocks: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    for line in (ROOT / "plugin.yaml").read_text().splitlines():
        if line and not line[0].isspace():
            current = None
            if not line.startswith("#") and ":" in line:
                current = [line]
                blocks.append((line.split(":", 1)[0], current))
            continue
        if current is not None:
            current.append(line)
    return blocks


def _blocks(key: str) -> list[list[str]]:
    return [lines for name, lines in _manifest_blocks() if name == key]


def _entries(block: list[str]) -> list[list[str]]:
    """The `- ...` list entries of a block, each with its continuation lines."""
    entries: list[list[str]] = []
    for line in block[1:]:
        if line.lstrip().startswith("- "):
            entries.append([line])
        elif entries and line.strip():
            entries[-1].append(line)
    return entries


def _client_id_entry() -> list[str]:
    wanted = f"- name: {coinfello_state.CLIENT_ID_ENV}"
    matches = [
        entry
        for block in _blocks("requires_env")
        for entry in _entries(block)
        if entry[0].strip() == wanted
    ]
    assert len(matches) == 1, f"expected one requires_env entry {wanted!r}"
    return matches[0]


def _field(entry: list[str], name: str) -> str:
    values = [
        line.split(":", 1)[1].strip()
        for line in entry[1:]
        if line.strip().startswith(f"{name}:")
    ]
    assert len(values) == 1, f"expected one {name}: in the entry"
    return values[0]


def test_the_client_id_variable_is_required_so_install_asks_for_it():
    # `hermes plugins install` only asks for requires_env; optional_env is
    # never asked, which left every new user pasting a line into .env.
    assert coinfello_state.CLIENT_ID_ENV == "COINFELLO_OAUTH_CLIENT_ID"
    _client_id_entry()
    for block in _blocks("optional_env"):
        assert all(coinfello_state.CLIENT_ID_ENV not in line for line in block)


def test_the_install_question_shows_the_value_to_type():
    # The CLI prints the description next to the question (not prompt:), and
    # the answer must stay visible so a typo can be seen.
    entry = _client_id_entry()
    assert coinfello_state.CLIENT_ID in _field(entry, "description")
    assert coinfello_state.CLIENT_ID in _field(entry, "prompt")
    assert _field(entry, "password") == "false"
    assert all(line.strip() != "secret: true" for line in entry)


def test_the_oauth_entry_is_unchanged_so_existing_sign_ins_stay_valid():
    blocks = _blocks("oauth")
    assert len(blocks) == 1
    assert "\n".join(blocks[0]).rstrip() == APPROVED_OAUTH_BLOCK


def test_no_shipped_file_appends_to_the_env_file():
    # Appending with echo is POSIX-only, can write UTF-16 under PowerShell 5.1
    # and adds a duplicate line on every rerun.
    for name in SHIPPED_COPY:
        text = (ROOT / name).read_text()
        assert "config env-path" not in text, name
        for line in text.splitlines():
            names_the_variable = any(
                token in line for token in (coinfello_state.CLIENT_ID_ENV, "CLIENT_ID_ENV", "envName")
            )
            assert not (names_the_variable and ">>" in line), f"{name}: {line.strip()}"


def test_every_fallback_names_the_same_command():
    command = coinfello_state.CLIENT_ID_COMMAND
    assert command in (ROOT / "README.md").read_text()
    assert command in (ROOT / "install.sh").read_text()
    # The pane builds it from the status payload's client_id_env and client_id.
    assert "`hermes config set ${envName} " in (ROOT / "desktop" / "plugin.js").read_text()


def test_readme_installs_from_the_catalog_by_its_catalog_name():
    # The catalog lists the plugin as hermes-wallet; a name it does not list
    # fails to install.
    readme = (ROOT / "README.md").read_text()
    assert "hermes plugins install hermes-wallet" in readme
    assert "hermes plugins install coinfello" not in readme
