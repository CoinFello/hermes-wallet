"""The desktop half's card bridge, from pytest.

Runs tests/card_bridge.test.mjs under node (skipped when node is missing), and
checks that desktop/plugin.js and coinfello_cards.py allow the same tools per
card: the allowlist is enforced in both places, so the two copies must agree.
Cards posted into the chat must use the directive name the desktop half claims,
and mount through the same sandboxed card frame as the pane; the chat tells an
expired card from an unknown one by the words the backend refuses it with.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

import coinfello_cards as cards

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_JS = ROOT / "desktop" / "plugin.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

DUMP = """
const fs = require('fs')
const source = fs.readFileSync(process.argv[1], 'utf8')
const body = source.slice(source.indexOf('/* card-bridge:start */'), source.indexOf('/* card-bridge:end */'))
const tables = new Function(body + '\\nreturn { tools: CARD_TOOLS, always: CARD_ALWAYS_RELAYED, retryable: CARD_RETRYABLE_TOOLS, never: CARD_NEVER_RELAYED }')()
console.log(JSON.stringify(tables))
"""

BEAT_DUMP = """
const fs = require('fs')
const source = fs.readFileSync(process.argv[1], 'utf8')
const body = source.slice(source.indexOf('/* card-bridge:start */'), source.indexOf('/* card-bridge:end */'))
console.log(JSON.stringify(new Function(body + '\\nreturn DESKTOP_BEAT_MS')()))
"""

INLINE_DUMP = """
const fs = require('fs')
const source = fs.readFileSync(process.argv[1], 'utf8')
const body = source.slice(source.indexOf('/* card-bridge:start */'), source.indexOf('/* card-bridge:end */'))
console.log(JSON.stringify(new Function(body + '\\nreturn INLINE_CARD_DIRECTIVE')()))
"""


@needs_node
def test_the_bridge_suite_passes():
    run = subprocess.run(
        [NODE, "--test", str(ROOT / "tests" / "card_bridge.test.mjs")],
        capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "# fail 0" in run.stdout or "fail 0" in run.stdout


@needs_node
def test_pane_and_backend_allow_the_same_tools():
    run = subprocess.run(
        [NODE, "-e", DUMP, str(PLUGIN_JS)],
        capture_output=True, text=True, timeout=60, check=True,
    )
    pane = json.loads(run.stdout)
    backend = {
        card.uri: {"tool": card.tool, "relay": sorted(card.relay), "confirm": sorted(card.confirm)}
        for card in cards.CARDS.values()
    }
    assert {uri: {"tool": t["tool"], "relay": sorted(t["relay"]), "confirm": sorted(t["confirm"])}
            for uri, t in pane["tools"].items()} == backend
    assert sorted(pane["always"]) == sorted(cards.ALWAYS_RELAYED)
    assert sorted(pane["retryable"]) == sorted(cards.RETRYABLE_TOOLS)
    assert sorted(pane["never"]) == sorted(cards.NEVER_RELAYED)


@needs_node
def test_the_inline_directive_name_matches_the_backend():
    # The backend posts the card under this name; the desktop half draws only
    # the name it claims. A mismatch shows every chat card as plain text.
    run = subprocess.run(
        [NODE, "-e", INLINE_DUMP, str(PLUGIN_JS)],
        capture_output=True, text=True, timeout=60, check=True,
    )
    assert json.loads(run.stdout) == cards.INLINE_DIRECTIVE


def _function_source(source: str, name: str) -> str:
    start = source.index(f"function {name}(")
    end = source.find("\nfunction ", start + 1)
    return source[start:] if end == -1 else source[start:end]


def test_inline_cards_mount_through_the_card_frame():
    source = PLUGIN_JS.read_text(encoding="utf-8")
    assert "area: TRANSCRIPT_DIRECTIVE_AREA," in source

    inline = _function_source(source, "InlineCard")
    assert "jsx(CardFrame, {" in inline
    assert "SandboxedFrame" not in inline
    # The cap fitCard is tested with is the one the chat's card is held to.
    assert re.search(r"\bmaxWidth: INLINE_CARD_MAX_WIDTH\b", inline)

    # One frame mounts card documents, and it is the pane's: allow-scripts only.
    frames = re.findall(r"jsx\(SandboxedFrame, \{(.*?)\n\s*\}\)", source, re.S)
    assert len(frames) == source.count("jsx(SandboxedFrame, {") == 3
    card_frames = [frame for frame in frames if re.search(r"\bsrc: card\.src,", frame)]
    assert len(card_frames) == 1
    assert "sandbox: 'allow-scripts'," in card_frames[0]
    assert sorted(set(re.findall(r"sandbox: '([^']*)'", source))) == ["allow-scripts", "allow-scripts allow-forms"]


def _expired_pattern(source: str) -> re.Pattern:
    """The regex ``inlineCardState`` tells an expired card refusal apart with."""
    state = _function_source(source, "inlineCardState")
    found = re.search(r"response\.kind === 'card'\) return /([^/]+)/([a-z]*)\.test\(", state)
    assert found, "inlineCardState no longer reads the card refusal's text"
    pattern, flags = found.groups()
    assert set(flags) <= {"i"}
    return re.compile(pattern, re.I if "i" in flags else 0)


def test_the_backends_expired_refusal_reads_as_expired_in_the_chat(monkeypatch, tmp_path):
    # The chat tells an expired card from an unknown one by the refusal's
    # words: rewording the backend's message must not turn one into the other.
    cards.reset_for_tests()
    monkeypatch.setattr(cards, "cards_dir", lambda: tmp_path / "cards")
    card_id = "a" * 32
    cards.save_card({"id": card_id, "created_at": time.time() - cards.CARD_TTL_SECONDS - 1})
    with pytest.raises(cards.CardRefused) as expired:
        cards.get_card(card_id)
    with pytest.raises(cards.CardRefused) as unknown:
        cards.get_card(card_id)  # gone once it expired
    cards.reset_for_tests()

    pattern = _expired_pattern(PLUGIN_JS.read_text(encoding="utf-8"))
    assert pattern.search(str(expired.value)), str(expired.value)
    assert not pattern.search(str(unknown.value)), str(unknown.value)


@needs_node
def test_the_desktop_beat_fits_well_inside_the_backends_window():
    # A hidden Hermes window may run its timers late (Chromium throttles
    # them to about once a minute): two late beats must not read as "off".
    run = subprocess.run(
        [NODE, "-e", BEAT_DUMP, str(PLUGIN_JS)],
        capture_output=True, text=True, timeout=60, check=True,
    )
    beat_ms = json.loads(run.stdout)
    assert cards.DESKTOP_SEEN_TTL_SECONDS * 1000 >= 3 * beat_ms


def test_register_reports_the_desktop_half_loaded():
    # The backend posts a card, or hands it to the pane, only while the
    # desktop half reports itself; register is where it starts.
    source = PLUGIN_JS.read_text(encoding="utf-8")
    register = source[source.index("  register(ctx) {"):]
    assert re.search(r"reportDesktopLoaded\(\{\s*rest: \(path, options\) => ctx\.rest\(path, options\),"
                     r"\s*onDispose: \(callback\) => ctx\.onDispose\(callback\)", register)


def test_the_desktop_report_paths_are_the_backends_routes():
    api = (ROOT / "dashboard" / "plugin_api.py").read_text(encoding="utf-8")
    source = PLUGIN_JS.read_text(encoding="utf-8")
    assert "rest(`/desktop/${state}`" in source
    assert "report('loaded')" in source and "report('unloaded')" in source
    assert '@router.post("/desktop/loaded")' in api and '@router.post("/desktop/unloaded")' in api
