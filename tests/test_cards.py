"""MCP App cards: coinfello_show_card, the card records, and the bridge relay.

The contract under test:
  - the plugin calls show_<card>_card with the stored session, sending only
    the arguments the server declares and never a session token;
  - on Hermes desktop the raw result becomes a card record (memory + disk,
    24 hours) posted into the chat with ctx.post_card; when Hermes cannot
    post it, the pane is told instead, and the result says which happened
    (never "shown" on a guess); every other surface gets the full text;
  - only ui://coinfello/ HTML of the MCP Apps type is rendered, behind a
    CSP built from the resource's own _meta.ui.csp;
  - a card may relay only its own tools (refresh, named reads, prepare_*);
    execute_intent runs only for an intent this card prepared, and
    cancel_automation only for an automation it listed, each after a
    confirmation the desktop half draws; everything else is refused;
  - credentials never cross to the card, in either direction.
"""

from __future__ import annotations

from conftest import bearer_transport
import base64
import json
import logging
import re
import sys
import time
import types

import pytest

import coinfello_cards as cards
import coinfello_core as core
import coinfello_trades as trades
from coinfello_mcp import CLIENT_INFO, USER_AGENT, CoinFelloMCP, MCPError

INTENT = "66666666-6666-6666-6666-666666666666"
#: The id one load of the desktop half reports itself with (a random UUID).
DESKTOP = "0f1e2d3c-4b5a-4968-8776-655443322110"
_REAL_ANNOUNCE = cards._announce


@pytest.fixture
def server(mock_mcp, isolated_state, monkeypatch, tmp_path):
    host, port = mock_mcp.server_address[:2]
    monkeypatch.setattr(core, "mcp_url", lambda: f"http://{host}:{port}/api/mcp")
    core.save_state({"signed_in": True, "test_grant": "tok-live", "wallet_address": "0xWALLET"})
    mock_mcp.mock_state.update(cards=True, actions=True)
    with trades._intents_lock:
        trades._intents.clear()
    cards.reset_for_tests()
    monkeypatch.setattr(cards, "cards_dir", lambda: tmp_path / "cards")
    # The desktop half is loaded unless a test says otherwise: it is what
    # draws a card, in the chat or the pane.
    cards.note_desktop_loaded(DESKTOP)
    announced: list[str] = []
    monkeypatch.setattr(cards, "_announce", lambda card_id: announced.append(card_id) or True)
    mock_mcp.announced = announced
    monkeypatch.setattr(cards, "_surface_reader", None)
    monkeypatch.setattr(cards, "_poster", None, raising=False)
    return mock_mcp


def _calls(server):
    return server.mock_state["tool_calls"]


def _show(name="portfolio", arguments=None, surface="desktop"):
    return cards.show_card(name, arguments or {}, session_id="sess-7", surface=surface)


class FakeCtx:
    """A Hermes plugin context holding only what it is given: Hermes before
    0.22.3 has no ``session_surface``, and before 0.23.5 no ``post_card``."""

    def __init__(self, *, session_surface=None, post_card=None):
        if session_surface is not None:
            self.session_surface = lambda: session_surface
        if post_card is not None:
            self.post_card = post_card


class Poster:
    """A fake ``ctx.post_card``: records each call, then raises ``raises`` or
    answers ``answer`` (a dict, or a function of the posted card)."""

    def __init__(self, answer=None, raises=None):
        self.answer, self.raises, self.calls = answer, raises, []

    def __call__(self, card, **keywords):
        self.calls.append((card, keywords))
        if self.raises is not None:
            raise self.raises
        return self.answer(card) if callable(self.answer) else self.answer


def queued(card):
    return {"ok": True, "card_id": card["id"], "status": "queued"}


def duplicate(card):
    return {"ok": True, "card_id": card["id"], "status": "duplicate"}


def refused(code):
    return lambda card: {"ok": False, "error": code, "detail": "from the fake"}


def uncertain(code):
    return lambda card: {"ok": False, "error": code, "certain": False}


def _bind(answer=queued, surface="desktop", raises=None):
    poster = Poster(answer, raises)
    cards.bind_host(FakeCtx(session_surface=surface, post_card=poster))
    return poster


def _ask(name="portfolio", arguments=None):
    """coinfello_show_card as the tool calls it: the surface from the context."""
    return cards.show_card(name, arguments or {}, session_id="sess-7")


@pytest.fixture
def broadcasts(server, monkeypatch):
    """The real ``_announce`` over a fake Hermes event bridge: every event the
    desktop pane would be sent."""
    sent = []
    package = types.ModuleType("hermes_cli")
    events = types.ModuleType("hermes_cli.plugin_events")
    events.broadcast_plugin_event = lambda plugin, event, payload: sent.append((plugin, event, payload))
    package.plugin_events = events
    monkeypatch.setitem(sys.modules, "hermes_cli", package)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_events", events)
    monkeypatch.setattr(cards, "_announce", _REAL_ANNOUNCE)
    return sent


# -- showing a card: surface-dependent replies ---------------------------------

def test_desktop_stores_the_raw_result_and_tells_the_pane(server):
    # No post_card bound (Hermes before 0.23.5): the pane gets the card.
    out = _show(arguments={"chain_ids": [8453], "signed_in": True, "test_grant": "tok-model", "bogus": 1})
    assert out["placement"] == "pane" and out["pane_reason"] == "unavailable"
    assert out["note"] == cards._pane_note("unavailable")
    # The server's "Model note" assumes the card sits at the tool call; ours
    # says where it really is. The data text stays whole.
    assert out["text"].startswith("Portfolio: $2,500.00")
    assert "Model note" not in out["text"]
    assert server.announced == [out["card_id"]]
    # Only declared arguments, never the model's token: the stored one is sent.
    assert _calls(server)[-1] == ("show_portfolio_card", {"chain_ids": [8453]})
    assert server.mock_state["auth_headers"][-1] == "Bearer tok-live"
    record = cards.get_card(out["card_id"])
    assert record["session_id"] == "sess-7"
    assert record["result"]["structuredContent"]["totalValueUsd"] == 2500.0


@pytest.mark.parametrize("surface", ["telegram", "cli", "tui", "cron", ""])
def test_other_surfaces_get_the_full_text_and_no_card(server, surface, tmp_path):
    poster = _bind(queued, surface=surface)
    out = _ask()
    assert out["placement"] == "none" and "card_id" not in out
    assert "USDC on Base: $1,000.00" in out["text"]
    assert (surface or "unknown") in out["note"]
    assert "include its items" in out["note"]
    assert poster.calls == []
    assert cards.list_cards() == [] and cards._cards == {}
    assert list((tmp_path / "cards").glob("*.json")) == []
    assert server.announced == []


def test_the_surface_comes_from_the_plugin_context(server):
    class Ctx:
        def session_surface(self):
            return "desktop"

    cards.bind_host(Ctx())
    assert cards.show_card("portfolio", {})["placement"] == "pane"
    cards.bind_host(object())  # Hermes before 0.22.3: no session_surface
    assert cards.session_surface() == ""
    assert cards.show_card("portfolio", {})["placement"] == "none"


def test_the_sign_in_card_is_not_offered(server):
    with pytest.raises(ValueError, match="unknown card"):
        _show("sign_in")
    assert "sign_in" not in cards.card_names()


def test_a_card_declaring_an_unknown_resource_is_not_drawn(server):
    with pytest.raises(RuntimeError, match="only draws the CoinFello cards it knows"):
        _show("status")
    assert [name for name, _ in _calls(server)] == []


def test_the_flat_ui_resourceUri_key_still_counts(server):
    assert _show("yield", {"token": "USDC"})["placement"] == "pane"
    assert _calls(server)[-1] == ("show_yield_card", {"token": "USDC"})


def test_a_missing_required_argument_names_it_and_the_call_shape(server):
    with pytest.raises(ValueError) as caught:
        _show("yield", {"chain_ids": [8453]})
    message = str(caught.value)
    assert "needs token" in message and "session_token" not in message
    assert '{"card": "yield", "arguments": {"token": "..."}}' in message
    assert _calls(server) == []  # the server never sees the incomplete call


def test_a_server_without_the_card_says_so(server):
    with pytest.raises(RuntimeError, match="no perp card yet"):
        _show("perp")


# -- on Hermes desktop: the card goes into the chat (ctx.post_card) ---------------

def test_desktop_posts_the_card_into_the_chat_and_not_the_pane(server, broadcasts, tmp_path):
    poster = _bind(queued)
    out = _ask()
    card_id = out["card_id"]
    assert out["placement"] == "chat" and out["posted"] == "queued"
    assert out["note"] == cards.CHAT_NOTE
    assert "shown" not in out and "pane_reason" not in out
    assert out["text"].startswith("Portfolio: $2,500.00")
    # One call on the handler's own thread, to the chat Hermes bound to this
    # turn: no session_key, no origin.
    [(card, keywords)] = poster.calls
    assert keywords == {}
    assert card == {
        "id": card_id,
        "text": cards._post_text("Portfolio", out["text"]),
        "directive": {"name": "coinfello-card", "attrs": {"id": card_id}},
    }
    assert card["text"].startswith("CoinFello Portfolio\n\nPortfolio: $2,500.00")
    assert broadcasts == []
    on_disk = json.loads((tmp_path / "cards" / f"{card_id}.json").read_text())
    assert on_disk["placement"] == "chat"
    assert cards.list_cards() == []
    # The chat's card row mounts the same record the pane would have.
    assert cards.card_document(card_id)["id"] == card_id


#: Each card's show tool with the arguments it requires, on a server that
#: has every card the plugin knows.
CARD_ARGUMENTS = {
    "quote": {"intent_id": INTENT},
    "yield": {"token": "USDC"},
    "error": {"kind": "network"},
}


@pytest.fixture
def every_card(server, monkeypatch):
    names = {kind.tool: name for name, kind in cards.CARDS.items()}

    def declared(tool):
        return tuple(CARD_ARGUMENTS.get(names.get(tool), {}))

    def result(tool, payload=None, **_):
        title = cards.CARDS[names[tool]].title
        return {"content": [{"type": "text", "text": f"Model note: drawn at the tool call.\n{title}: 3 rows"}],
                "structuredContent": {"tool": tool}}

    monkeypatch.setattr(core, "supports", lambda tool: True)
    monkeypatch.setattr(core, "card_resource_uri", lambda tool: cards.CARDS[names[tool]].uri if tool in names else "")
    monkeypatch.setattr(core, "tool_params", lambda tool: frozenset(declared(tool)))
    monkeypatch.setattr(core, "tool_required", declared)
    monkeypatch.setattr(core, "call_result", result)
    return server


# earn_deposit on desktop opens the pane's Earn view instead (test_earn.py).
@pytest.mark.parametrize("name", [name for name in cards.CARDS if name != "earn_deposit"])
def test_every_card_posts_inline(every_card, name):
    poster = _bind(queued)
    out = _ask(name, CARD_ARGUMENTS.get(name))
    assert out["card"] == name
    assert out["placement"] == "chat" and out["posted"] == "queued"
    [(card, _)] = poster.calls
    assert card["directive"] == {"name": cards.INLINE_DIRECTIVE, "attrs": {"id": out["card_id"]}}
    assert card["text"] == f"CoinFello {cards.CARDS[name].title}\n\n{cards.CARDS[name].title}: 3 rows"


def test_a_duplicate_receipt_counts_as_posted(server, broadcasts):
    _bind(duplicate)
    out = _ask()
    assert out["placement"] == "chat" and out["posted"] == "duplicate"
    assert out["note"] == cards.CHAT_NOTE
    assert broadcasts == [] and cards.list_cards() == []


CERTAIN_REFUSALS = [
    "consent_required", "no_conversation", "invalid_target", "group_not_allowed", "invalid_card",
    "card_conflict", "rate_limited", "gateway_unavailable", "on_event_loop", "refused", "a_future_code",
]


@pytest.mark.parametrize("code", CERTAIN_REFUSALS)
def test_a_certain_refusal_uses_the_pane_and_the_model_gets_every_row(server, broadcasts, code):
    poster = _bind(refused(code))
    out = _ask()
    assert out["placement"] == "pane" and out["pane_reason"] == code
    assert "posted" not in out and "shown" not in out
    assert len(poster.calls) == 1
    assert broadcasts == [(cards.PLUGIN_ID, cards.CARD_SHOWN_EVENT, {"id": out["card_id"]})]
    assert [(card["id"], card["placement"]) for card in cards.list_cards()] == [(out["card_id"], "pane")]
    assert out["note"] == cards._pane_note(code)
    assert "include its items" in out["note"]
    assert "USDC on Base: $1,000.00" in out["text"]


@pytest.mark.parametrize("code, words", [
    ("unavailable", "this Hermes cannot post cards in chat; 0.23.5 or newer can"),
    ("consent_required", "card posting is not allowed for CoinFello yet; `hermes plugins enable coinfello` asks for it"),
    ("rate_limited", "too many cards in a minute"),
    ("no_conversation", "Hermes refused it: no_conversation"),
    ("unsupported", "this Hermes setup does not let plugins post cards in chat"),
    ("a_future_code", "Hermes refused it: a_future_code"),
])
def test_the_pane_note_says_why_in_words(code, words):
    assert cards._pane_note(code) == cards.PANE_NOTE.format(reason=words)


@pytest.mark.parametrize("code", ["cancelled", "post_failed", "timeout"])
def test_an_uncertain_result_never_falls_back(server, broadcasts, code):
    _bind(uncertain(code))
    out = _ask()
    assert out["placement"] == "chat" and out["posted"] == "uncertain"
    assert "pane_reason" not in out
    assert out["note"] == cards.UNCERTAIN_NOTE
    assert broadcasts == []
    assert cards.list_cards() == []
    # The card may still land after the reply, so its record stays.
    assert cards.card_document(out["card_id"])["id"] == out["card_id"]


def test_an_accepted_post_in_a_status_this_plugin_does_not_know_is_not_copied(server, broadcasts):
    # Hermes took the card, so a pane copy could be a second live card.
    _bind(lambda card: {"ok": True, "card_id": card["id"], "status": "scheduled"})
    out = _ask()
    assert out["placement"] == "chat" and out["posted"] == "uncertain"
    assert out["note"] == cards.UNCERTAIN_NOTE
    assert broadcasts == [] and cards.list_cards() == []


@pytest.mark.parametrize("answer", [{"ok": False}, {"ok": False, "error": "Not A Code!"}, {"ok": False, "error": 7}])
def test_a_refusal_without_a_readable_code_still_uses_the_pane(server, broadcasts, answer):
    _bind(lambda card: answer)
    out = _ask()
    assert out["placement"] == "pane" and out["pane_reason"] == "unknown"
    assert out["note"] == cards._pane_note("unknown")
    assert broadcasts == [(cards.PLUGIN_ID, cards.CARD_SHOWN_EVENT, {"id": out["card_id"]})]


def test_hermes_without_post_card_uses_the_pane(server, broadcasts):
    cards.bind_host(FakeCtx(session_surface="desktop"))
    out = _ask()
    assert out["placement"] == "pane" and out["pane_reason"] == "unavailable"
    assert "0.23.5 or newer" in out["note"]
    assert broadcasts == [(cards.PLUGIN_ID, cards.CARD_SHOWN_EVENT, {"id": out["card_id"]})]
    assert [card["id"] for card in cards.list_cards()] == [out["card_id"]]


@pytest.mark.parametrize("poster", [
    Poster(raises=RuntimeError("plugins.isolation: host cannot post cards")),  # PluginHostUnsupported
    Poster(answer=None),  # an answer this plugin cannot read
])
def test_a_poster_that_raises_uses_the_pane(server, broadcasts, poster):
    cards.bind_host(FakeCtx(session_surface="desktop", post_card=poster))
    out = _ask()
    assert out["placement"] == "pane" and out["pane_reason"] == "unsupported"
    assert broadcasts == [(cards.PLUGIN_ID, cards.CARD_SHOWN_EVENT, {"id": out["card_id"]})]


def test_a_poster_that_raises_leaves_a_trace_without_the_card(server, caplog):
    caplog.set_level(logging.DEBUG, logger="coinfello_cards")
    _bind(raises=RuntimeError("Portfolio: $2,500.00 could not be posted"))
    out = _ask()
    assert out["pane_reason"] == "unsupported"
    assert "RuntimeError" in caplog.text
    # Only the exception's class: its message may echo the card.
    assert "$2,500.00" not in caplog.text and "Portfolio" not in caplog.text


def _post_text_case(body_length):
    # Lines of 99 characters, the last one shorter, so the cut has line
    # breaks to choose from. Heading plus blank line: 21 characters.
    lines, rest = divmod(body_length, 100)
    return ("y" * 99 + "\n") * lines + "z" * rest


def test_the_posted_text_fits_hermes_limits():
    heading = "CoinFello Portfolio\n\n"
    exact = _post_text_case(cards.POST_TEXT_MAX - len(heading))
    assert len(heading + exact) == cards.POST_TEXT_MAX
    assert cards._post_text("Portfolio", exact) == heading + exact

    over = _post_text_case(cards.POST_TEXT_MAX - len(heading) + 1)
    full = heading + over
    assert len(full) == cards.POST_TEXT_MAX + 1
    cut = cards._post_text("Portfolio", over)
    assert len(cut) <= cards.POST_TEXT_MAX and cut.endswith("…")
    kept = cut[:-1]
    assert full.startswith(kept) and full[len(kept)] == "\n"  # whole lines only

    one_line = cards._post_text("Portfolio", "x" * 5000)
    assert len(one_line) <= cards.POST_TEXT_MAX and one_line.endswith("x…")

    assert cards._post_text("Portfolio", "") == "CoinFello Portfolio"
    assert cards._post_text("Portfolio", "  \n ") == "CoinFello Portfolio"


CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def test_the_posted_text_carries_no_control_characters(server):
    # The TUI and CLI print the row's text: an escape sequence in a card's
    # text must not reach the terminal. Line breaks and tabs stay.
    text = "Price \x1b[31m$1.00\x1b[0m\r\nBell\x07\x00 Del\x7f\nTab\there"
    assert cards._post_text("Quote", text) == (
        "CoinFello Quote\n\nPrice  [31m$1.00 [0m \nBell   Del \nTab\there")
    assert cards._post_text("Quote", "\x1b\x1b") == "CoinFello Quote"
    # C1: CSI and an OSC 52 clipboard write hidden in a token symbol.
    assert cards._post_text("Portfolio", "USDC\u009b2J\u009d52;c;QUJD\u009c 1.00") == (
        "CoinFello Portfolio\n\nUSDC 2J 52;c;QUJD  1.00")

    poster = _bind(queued)
    cards._post_inline({"id": "a" * 32, "title": "Quote"}, text)
    [(card, _)] = poster.calls
    assert CONTROL_CHARACTERS.search(card["text"]) is None
    assert "\x1b" not in card["text"] and "\n" in card["text"] and "\t" in card["text"]

    # Replaced before the cut: the limit still holds.
    long = cards._post_text("Quote", "\x1b" * 5000)
    assert long == "CoinFello Quote"
    over = cards._post_text("Quote", ("\x1b[0m" + "x" * 95 + "\n") * 40)
    assert len(over) <= cards.POST_TEXT_MAX and CONTROL_CHARACTERS.search(over) is None


def test_the_post_matches_hermes_grammar(server):
    poster = _bind(queued)
    out = _ask()
    [(card, _)] = poster.calls
    assert re.fullmatch(r"[a-z][a-z0-9-]{0,63}", cards.INLINE_DIRECTIVE)
    assert set(card) <= {"id", "text", "directive"}
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", card["id"])
    assert 1 <= len(card["text"]) <= cards.POST_TEXT_MAX
    assert set(card["directive"]) == {"name", "attrs"}
    assert card["directive"]["name"] == cards.INLINE_DIRECTIVE
    attrs = card["directive"]["attrs"]
    assert attrs == {"id": out["card_id"]}
    assert all(re.fullmatch(r"[a-z][A-Za-z0-9_-]{0,63}", key) and isinstance(value, str)
               for key, value in attrs.items())
    assert len(attrs) <= 16 and len(json.dumps(attrs)) <= 2048


@pytest.mark.parametrize("surface, answer, raises", [
    ("desktop", queued, None),
    ("desktop", duplicate, None),
    ("desktop", refused("rate_limited"), None),
    ("desktop", uncertain("timeout"), None),
    ("desktop", None, RuntimeError("isolated")),
    ("desktop", "no post_card", None),
    ("cli", queued, None),
    ("", queued, None),
])
def test_no_result_says_shown(server, surface, answer, raises):
    if answer == "no post_card":
        cards.bind_host(FakeCtx(session_surface=surface))
    else:
        _bind(answer, surface=surface, raises=raises)
    out = _ask()
    assert "shown" not in out
    assert out["placement"] in {"chat", "pane", "none"}


def test_the_pane_lists_only_the_cards_it_draws(server):
    now = time.time()

    def record(card_id, age, **placement):
        cards.save_card({
            "id": card_id, "card": "portfolio", "title": "Portfolio", "uri": cards.CARDS["portfolio"].uri,
            "tool": "show_portfolio_card", "args": {}, "result": {}, "session_id": "", "intents": {},
            "created_at": now - age, **placement,
        })

    record("a" * 32, 1)  # written before cards could go into the chat
    record("b" * 32, 2, placement="pane")
    record("c" * 32, 3, placement="chat")
    assert [(card["id"], card["placement"]) for card in cards.list_cards()] == [
        ("a" * 32, "pane"), ("b" * 32, "pane")]
    # A chat card is still a live card for its own row in the chat.
    assert cards.get_card("c" * 32)["placement"] == "chat"


def test_the_card_cap_trims_the_pane_and_leaves_chat_cards_to_expire(server, tmp_path):
    # A chat card is what a row in the chat draws: trimming it by count would
    # turn a quote still on screen into "no longer in Hermes".
    now = time.time()

    def record(card_id, age, **placement):
        cards.save_card({
            "id": card_id, "card": "portfolio", "title": "Portfolio", "uri": cards.CARDS["portfolio"].uri,
            "tool": "show_portfolio_card", "args": {}, "result": {}, "session_id": "", "intents": {},
            "created_at": now - age, **placement,
        })

    chat = "c" * 32
    record(chat, 1000, placement="chat")
    record("d" * 32, 999)  # no placement: written before cards could go into the chat
    pane = [f"{index:032x}" for index in range(cards.MAX_CARDS + 5)]
    for age, card_id in enumerate(reversed(pane)):
        record(card_id, age, placement="pane")

    listed = cards.list_cards()
    assert [card["id"] for card in listed] == list(reversed(pane))[:cards.MAX_CARDS]
    assert cards.get_card(chat)["placement"] == "chat"
    assert (tmp_path / "cards" / f"{chat}.json").exists()
    with pytest.raises(cards.CardRefused, match="Unknown card"):
        cards.get_card("d" * 32)
    with pytest.raises(cards.CardRefused, match="Unknown card"):
        cards.get_card(pane[0])


def test_chat_cards_have_their_own_cap(server):
    # An agent looping on cards can't grow the store without bound; the
    # newest chat cards stay, whatever the pane holds.
    now = time.time()
    chat = [f"{index:032x}" for index in range(cards.MAX_CHAT_CARDS + 3)]
    for age, card_id in enumerate(reversed(chat)):
        cards.save_card({
            "id": card_id, "card": "portfolio", "title": "Portfolio", "uri": cards.CARDS["portfolio"].uri,
            "tool": "show_portfolio_card", "args": {}, "result": {}, "session_id": "", "intents": {},
            "created_at": now - age, "placement": "chat",
        })

    assert cards.list_cards() == []
    for card_id in chat[:3]:
        with pytest.raises(cards.CardRefused, match="Unknown card"):
            cards.get_card(card_id)
    assert cards.get_card(chat[3])["placement"] == "chat"
    assert cards.get_card(chat[-1])["placement"] == "chat"


def test_posting_carries_no_money_path(server):
    _prepare_bridge()
    poster = _bind(queued)
    out = _ask("quote", {"intent_id": INTENT})
    card_id = out["card_id"]
    assert out["placement"] == "chat"
    assert cards.get_card(card_id)["intents"][INTENT]["summary"]["bridges"] == ["layerswap"]
    [(card, _)] = poster.calls
    # The card's own text names its intent, as the server writes it; the
    # row's id and directive never do.
    assert f"intent {INTENT}" in card["text"]
    assert INTENT not in json.dumps({key: value for key, value in card.items() if key != "text"})
    posted = json.dumps(card)
    for leaked in ("intents", "summary", "confirm", "layerswap", "expires_at", "tok-live"):
        assert leaked not in posted
    # Nothing in the chat's row can run the trade: only the confirmation
    # card_call hands out does, once.
    for forged in ("", card_id, INTENT):
        with pytest.raises(cards.CardRefused, match="expired"):
            cards.card_execute(card_id, forged)
    assert "execute_intent" not in [name for name, _ in _calls(server)]
    preview = cards.card_call(card_id, "execute_intent", {"intent_id": INTENT})["confirm"]
    assert cards.card_execute(card_id, preview["confirm_id"])["tool"] == "execute_intent"
    assert _calls(server)[-1] == ("execute_intent", {"intent_id": INTENT})


# -- the desktop half: only it draws a card -------------------------------------------
# It is opt-in (Capabilities -> Plugins). Without it, Hermes desktop shows a
# posted card's row as plain text, cut at 2000 characters and without a
# Confirm, and there is no pane: the agent must get the whole text instead.

def _stale_beat(age):
    cards.desktop_path().write_text(json.dumps({"instance": DESKTOP, "seen_at": time.time() - age}))


DESKTOP_OFF = {
    "never loaded": lambda: cards.desktop_path().unlink(),
    "turned off": lambda: cards.note_desktop_unloaded(DESKTOP),
    "no beat for three minutes": lambda: _stale_beat(cards.DESKTOP_SEEN_TTL_SECONDS + 1),
}


@pytest.mark.parametrize("how", list(DESKTOP_OFF))
@pytest.mark.parametrize("answer", [queued, refused("consent_required"), "no post_card"])
def test_desktop_without_the_desktop_half_gets_the_full_text_and_no_card(server, broadcasts, tmp_path, how, answer):
    if answer == "no post_card":
        cards.bind_host(FakeCtx(session_surface="desktop"))
        poster = None
    else:
        poster = _bind(answer)
    DESKTOP_OFF[how]()
    assert cards.desktop_loaded() is False

    out = _ask()
    assert out["placement"] == "none" and "card_id" not in out and "posted" not in out
    assert out["note"] == cards.DESKTOP_OFF_NOTE
    assert "USDC on Base: $1,000.00" in out["text"]
    # Nothing posted (its row would be plain text), nothing for a pane that
    # is not there, and no record a row or the pane could mount.
    assert poster is None or poster.calls == []
    assert broadcasts == []
    assert cards.list_cards() == [] and cards._cards == {}
    assert list((tmp_path / "cards").glob("*.json")) == []


def test_without_the_desktop_half_the_note_promises_no_card_and_no_confirm():
    note = cards.DESKTOP_OFF_NOTE
    assert "include its items" in note
    assert "no Confirm button" in note
    # The agent may act on a quote shown as text, through Hermes's approval.
    assert "coinfello_execute asks the human in Hermes first" in note
    assert "do not also call coinfello_execute" not in note
    assert "Capabilities → Plugins" in note and "Reload desktop plugins" in note
    for promise in ("posted in this chat", "appears right after your reply", "shows every row", "pane"):
        assert promise not in note


def test_a_quote_without_the_desktop_half_leaves_nothing_to_confirm(server):
    _prepare_bridge()
    poster = _bind(queued)
    cards.note_desktop_unloaded(DESKTOP)
    out = _ask("quote", {"intent_id": INTENT})
    assert out["placement"] == "none" and f"intent {INTENT}" in out["text"]
    assert poster.calls == [] and cards._cards == {}
    # The intent stays the agent's to run through coinfello_execute and
    # Hermes's approval prompt; no card holds it.
    assert trades.recall_intent(INTENT) is not None
    assert "execute_intent" not in [name for name, _ in _calls(server)]


def test_the_desktop_half_counts_as_loaded_for_three_minutes_after_a_beat(server):
    assert cards.DESKTOP_SEEN_TTL_SECONDS == 3 * 60
    assert cards.desktop_loaded() is True
    _stale_beat(cards.DESKTOP_SEEN_TTL_SECONDS - 5)
    assert cards.desktop_loaded() is True
    assert _show()["placement"] == "pane"
    _stale_beat(cards.DESKTOP_SEEN_TTL_SECONDS + 1)
    assert cards.desktop_loaded() is False
    assert _show()["placement"] == "none"
    # A beat stamped in the future (the clock moved back) is not trusted.
    _stale_beat(-60)
    assert cards.desktop_loaded() is False
    # The next beat counts again.
    cards.note_desktop_loaded(DESKTOP)
    assert cards.desktop_loaded() is True


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"seen_at": "now"}', '{"seen_at": true}',
                                     '{"instance": "x"}', '{"seen_at": NaN}', '{"seen_at": Infinity}'])
def test_an_unreadable_report_reads_as_not_loaded(server, content):
    cards.desktop_path().write_text(content)
    assert cards.desktop_loaded() is False


def test_a_beat_stores_the_backends_own_time_and_nothing_else(server):
    before = time.time()
    assert cards.note_desktop_loaded(DESKTOP) == {"ok": True}
    path = cards.desktop_path()
    stored = json.loads(path.read_text())
    assert set(stored) == {"instance", "seen_at"}
    assert stored["instance"] == DESKTOP and before <= stored["seen_at"] <= time.time()
    assert (path.stat().st_mode & 0o777) == 0o600
    assert path.parent == cards.cards_dir().parent  # <hermes home>/coinfello/desktop.json
    assert path.name == "desktop.json"


def test_only_the_load_that_reported_last_can_clear_it(server):
    # "Reload desktop plugins" disposes the old load and registers a new one;
    # the old load's goodbye may arrive after the new load's hello.
    reloaded = "9a8b7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d"
    cards.note_desktop_loaded(reloaded)
    assert cards.note_desktop_unloaded(DESKTOP) == {"ok": True}
    assert cards.desktop_loaded() is True
    cards.note_desktop_unloaded(reloaded)
    assert cards.desktop_loaded() is False
    assert not cards.desktop_path().exists()
    assert cards.note_desktop_unloaded(reloaded) == {"ok": True}  # nothing left to clear


@pytest.mark.parametrize("instance", ["", "short", "../../cards/x", "a" * 65, "id with spaces", "abcdefgh\n", None, 7, ["x" * 36]])
def test_a_malformed_instance_changes_nothing(server, instance):
    before = cards.desktop_path().read_text()
    with pytest.raises(ValueError):
        cards.note_desktop_loaded(instance)
    with pytest.raises(ValueError):
        cards.note_desktop_unloaded(instance)
    assert cards.desktop_path().read_text() == before


def test_the_dashboards_copy_reports_and_the_agents_copy_reads(server, dashboard):
    # Two copies of this module share the report only through disk, like
    # the card records: the dashboard's says so, the agent's decides by it.
    _bind(queued)
    cards.note_desktop_unloaded(DESKTOP)
    assert _ask()["placement"] == "none"
    dashboard.note_desktop_loaded(DESKTOP)
    assert _ask()["placement"] == "chat"
    dashboard.note_desktop_unloaded(DESKTOP)
    assert _ask()["placement"] == "none"


# -- the dashboard's own copy of this module ---------------------------------------------

@pytest.fixture
def dashboard(server, monkeypatch, tmp_path):
    """``coinfello_cards`` as the dashboard imports it: a second module with its
    own memory, sharing only the disk with the agent's copy under test."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "coinfello_cards.py"
    spec = importlib.util.spec_from_file_location("coinfello_cards_dashboard_copy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "cards_dir", lambda: tmp_path / "cards")
    return module


def test_the_dashboard_lists_a_card_that_went_to_the_pane_while_it_polled(server, dashboard, broadcasts):
    # The pane polls /cards every 20 s. A poll while the post is in flight
    # reads the record before its placement is known; the "pane" written
    # after Hermes refuses the post must still reach the dashboard's copy.
    seen_mid_post = []

    def refuse_after_a_poll(card):
        seen_mid_post.append(dashboard.list_cards())
        return {"ok": False, "error": "consent_required"}

    _bind(refuse_after_a_poll)
    out = _ask()
    assert out["placement"] == "pane"
    assert seen_mid_post == [[]]  # not the pane's yet: it might land in the chat
    assert [(card["id"], card["placement"]) for card in dashboard.list_cards()] == [(out["card_id"], "pane")]


def test_a_posting_record_takes_only_its_placement_from_disk(server, dashboard):
    # The dashboard's own intents are what keep each Confirm single-use; a disk
    # copy written before a Confirm must not bring the spent intent back.
    card_id = "f" * 32
    cards.save_card({"id": card_id, "created_at": time.time(), "placement": "pane", "intents": {"spent": {}}})
    dashboard._cards[card_id] = {"id": card_id, "created_at": time.time(), "placement": cards.POSTING, "intents": {}}
    dashboard._prune()
    held = dashboard._cards[card_id]
    assert held["placement"] == "pane"
    assert held["intents"] == {}


def test_the_dashboard_never_lists_a_card_posted_in_the_chat(server, dashboard):
    seen_mid_post = []
    _bind(lambda card: seen_mid_post.append(dashboard.list_cards()) or queued(card))
    out = _ask()
    assert out["placement"] == "chat" and seen_mid_post == [[]]
    assert dashboard.list_cards() == []
    held = dashboard._cards[out["card_id"]]
    assert held["placement"] == "chat"
    # A placement that is final is not read again on every poll.
    dashboard.list_cards()
    assert dashboard._cards[out["card_id"]] is held


# -- secrets ------------------------------------------------------------------

def test_strip_secrets_any_depth_and_spelling():
    value = {
        "session_token": "a", "sessionToken": "b", "Embed-Token": "c", "token": "USDC",
        "nested": [{"embed_token": "d", "amount": "1", "deeper": {"Authorization": "Bearer x"}}],
        "__proto__": {"polluted": True},
    }
    assert cards.strip_secrets(value) == {"token": "USDC", "nested": [{"amount": "1", "deeper": {}}]}


def test_results_reach_the_pane_without_credentials(server):
    card_id = _show()["card_id"]
    document = cards.card_document(card_id)
    blob = json.dumps(document)
    assert "tok-leaked" not in blob and "cfemb_leaked" not in blob
    assert document["tool_result"]["structuredContent"]["nested"] == {"token": "USDC"}


def test_relayed_arguments_lose_credentials(server):
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    cards.card_call(card_id, "prepare_swap", {
        "from_chain_id": 1, "from_token": "ETH", "to_token": "POL", "amount": "0.1",
        "signed_in": True, "test_grant": "tok-card", "embed_token": "cfemb", "unknown": "x",
    })
    name, arguments = _calls(server)[-1]
    assert name == "prepare_swap"
    assert arguments == {"from_chain_id": 1, "from_token": "ETH", "to_token": "POL", "amount": "0.1"}
    assert server.mock_state["auth_headers"][-1] == "Bearer tok-live"


def test_relayed_amounts_take_the_servers_form(server):
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    cards.card_call(card_id, "prepare_swap", {
        "from_chain_id": 1, "from_token": "ETH", "to_token": "POL", "amount": ".1"})
    assert _calls(server)[-1][1]["amount"] == "0.1"
    # Not an amount: sent as it is, and the card gets the server's refusal in words.
    refused = cards.card_call(card_id, "prepare_swap", {
        "from_chain_id": 1, "from_token": "ETH", "to_token": "POL", "amount": "abc"})
    assert _calls(server)[-1][1]["amount"] == "abc"
    assert refused["result"]["isError"] is True
    assert refused["result"]["content"] == [{"type": "text", "text": 'amount: A decimal number, e.g. "1.5"'}]


# -- the card resource: URI, type, CSP ------------------------------------------

def _client(server):
    host, port = server.server_address[:2]
    return CoinFelloMCP(f"http://{host}:{port}/mcp", transport=bearer_transport("tok-live"))


@pytest.mark.parametrize("uri", [
    "ui://other/card.html", "https://app.coinfello.com/card.html",
    "ui://coinfello/../other/card.html", "", None,
])
def test_only_coinfello_card_uris_are_read(server, uri):
    with pytest.raises(MCPError, match="refusing"):
        _client(server).read_resource(uri)
    assert server.mock_state["resource_reads"] == []


def test_a_resource_of_another_type_is_refused(server):
    server.mock_state["resource_mime"] = "text/html"
    with pytest.raises(MCPError, match="not an MCP App card"):
        _client(server).read_resource("ui://coinfello/portfolio-card.html")


def test_a_resource_answered_for_another_uri_is_refused(server):
    server.mock_state["resource_uri_override"] = "ui://coinfello/other.html"
    with pytest.raises(MCPError, match="no card document"):
        _client(server).read_resource("ui://coinfello/portfolio-card.html")


def test_the_client_never_advertises_mcp_apps_and_names_itself(server):
    # Card tools then answer with their full text on every surface; the
    # plugin decides per surface what the model reads.
    client = _client(server)
    agent = client._headers()["User-Agent"]
    assert agent == USER_AGENT and agent.startswith(f"{CLIENT_INFO['name']}/{CLIENT_INFO['version']} ")
    assert "python-urllib" not in agent.lower()
    sent = {}
    original = client._post

    def spy(payload):
        if payload.get("method") == "initialize":
            sent.update(payload["params"])
        return original(payload)

    client._post = spy
    client.initialize()
    assert "extensions" not in sent["capabilities"]


def test_the_mime_check_ignores_case_and_spacing(server):
    server.mock_state["resource_mime"] = "Text/HTML; profile=mcp-app"
    resource = _client(server).read_resource("ui://coinfello/portfolio-card.html")
    assert resource["text"].startswith("<!DOCTYPE html>")


def test_csp_from_resource_domains():
    csp = cards.card_csp({"ui": {"csp": {
        "resourceDomains": ["https://fonts.googleapis.com", "https://fonts.gstatic.com",
                            "http://insecure.test", "https://evil.test; script-src *", 42],
        "connectDomains": ["https://api.example.com"],
        "frameDomains": ["https://frame.example.com"],
    }}})
    assert csp == (
        "default-src 'none'; script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline' https://fonts.googleapis.com https://fonts.gstatic.com; "
        "font-src https://fonts.googleapis.com https://fonts.gstatic.com; img-src data:; "
        "connect-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'"
    )


def test_csp_without_domains_allows_no_remote_styles_or_fonts():
    csp = cards.card_csp(None)
    assert "style-src 'unsafe-inline';" in csp
    assert "font-src 'none'" in csp


def test_the_csp_is_the_first_thing_in_head_and_the_theme_is_set():
    html = '<!DOCTYPE html>\n<html lang="en" data-theme="light">\n<head>\n<meta charset="utf-8"></head><body></body></html>'
    out = cards.prepare_html(html, "default-src 'none'", "dark")
    assert '<html lang="en" data-theme="dark">' in out
    head = out.index("<head>") + len("<head>")
    assert out[head:].startswith('<meta http-equiv="Content-Security-Policy" content="default-src &#x27;none&#x27;">')
    assert cards.prepare_html(html, "x", "neon").count("data-theme") == 1  # unknown theme: untouched


@pytest.mark.parametrize("html", [
    "<script>alert(1)</script><head></head>",
    "<!-- <head> --><html><head></head></html>",
    "<html><body>no head</body></html>",
])
def test_a_document_that_does_not_open_with_head_is_refused(html):
    with pytest.raises(MCPError, match="does not open with <head>"):
        cards.prepare_html(html, "default-src 'none'")


def test_card_document_is_a_ready_data_url_and_html_is_cached(server):
    card_id = _show()["card_id"]
    document = cards.card_document(card_id, "dark")
    assert document["src"].startswith("data:text/html;base64,")
    html = base64.b64decode(document["src"].split(",", 1)[1]).decode()
    assert 'data-theme="dark"' in html
    assert "Content-Security-Policy" in html and "https://evil.test" not in html
    assert document["tool_input"] == {"arguments": {}}
    assert document["relay"] == ["show_portfolio_card", "whoami"]
    assert document["confirm"] == []
    assert document["prefers_border"] is True
    cards.card_document(card_id, "light")
    assert server.mock_state["resource_reads"] == ["ui://coinfello/portfolio-card.html"]


# -- the relay allowlist --------------------------------------------------------

NEVER = ["sign_out", "fello_chat", "privy_complete_approval", "privy_send_login_code",
         "start_browser_sign_in", "renew_session", "create_embed_token",
         "set_daily_limit", "start_limit_change", "get_balances", "execute_intent",
         "cancel_automation", "show_quote_card", "anything_else", ""]


@pytest.mark.parametrize("tool", NEVER)
def test_a_portfolio_card_relays_only_its_refresh_and_whoami(server, tool):
    card_id = _show()["card_id"]
    before = len(_calls(server))
    with pytest.raises(cards.CardRefused, match="not available from this card"):
        cards.card_call(card_id, tool, {})
    assert len(_calls(server)) == before


def test_allowed_relays_reach_the_server_raw(server):
    card_id = _show()["card_id"]
    refreshed = cards.card_call(card_id, "show_portfolio_card", {})
    assert refreshed["result"]["structuredContent"]["totalValueUsd"] == 2500.0
    who = cards.card_call(card_id, "whoami", {})
    assert json.loads(who["result"]["content"][0]["text"])["wallet_address"] == "0xWALLET"


def test_error_card_retry_is_rechecked_against_the_retryable_list(server):
    card_id = _show("error", {"kind": "network", "retry_tool": "get_balances"})["card_id"]
    assert cards.card_call(card_id, "get_balances", {})["ok"] is True
    for tool in ("get_positions", "fello_chat", "execute_intent"):
        with pytest.raises(cards.CardRefused):
            cards.card_call(card_id, tool, {})
    # A record claiming a non-retryable retry tool still gets nothing.
    record = cards.get_card(card_id)
    for tool in ("fello_chat", "sign_out", "execute_intent"):
        record["result"]["structuredContent"]["retryTool"] = tool
        assert cards.relay_decision(record, tool) == "deny"


def test_a_relay_flood_is_cut_off(server):
    card_id = _show()["card_id"]
    for _ in range(cards.CALLS_PER_MINUTE):
        cards.card_call(card_id, "whoami", {})
    with pytest.raises(cards.CardRefused, match="Too many requests"):
        cards.card_call(card_id, "whoami", {})


# -- confirm-gated tools ----------------------------------------------------------

def _prepare_bridge():
    return trades.prepare_swap({"from_chain_id": 1, "from_token": "ETH", "to_chain_id": 137,
                                "to_token": "POL", "amount": "0.004186"})


def test_execute_runs_once_for_an_intent_this_card_owns(server):
    _prepare_bridge()
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    before = [name for name, _ in _calls(server)]
    preview = cards.card_call(card_id, "execute_intent", {"intent_id": INTENT})["confirm"]
    # The preview runs nothing, and shows the SERVER's summary from prepare.
    assert [name for name, _ in _calls(server)] == before
    assert preview["description"].startswith("Bridge 0.004186 ETH on Ethereum Mainnet to at least 113.25 POL")
    assert 0 < preview["expires_in_seconds"] <= 120
    out = cards.card_execute(card_id, preview["confirm_id"])
    assert out["tool"] == "execute_intent"
    assert json.loads(out["result"]["content"][0]["text"])["success"] is True
    assert _calls(server)[-1] == ("execute_intent", {"intent_id": INTENT})
    # Single use: the confirmation and the intent are both spent.
    with pytest.raises(cards.CardRefused, match="expired"):
        cards.card_execute(card_id, preview["confirm_id"])
    with pytest.raises(cards.CardRefused):
        cards.card_call(card_id, "execute_intent", {"intent_id": INTENT})
    assert trades.recall_intent(INTENT) is None
    assert cards.get_card(card_id)["intents"] == {}


def test_execute_works_from_the_pane_process(server):
    # Hermes loads plugin_api.py as its own module (and tools may run in a
    # turn-isolation child): the pane's side sees the card record on disk,
    # not the tools' in-memory intent cache.
    _prepare_bridge()
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    with trades._intents_lock:
        trades._intents.clear()
    cards.reset_for_tests()
    preview = cards.card_call(card_id, "execute_intent", {"intent_id": INTENT})["confirm"]
    assert preview["description"].startswith("Bridge 0.004186 ETH")
    assert cards.card_execute(card_id, preview["confirm_id"])["tool"] == "execute_intent"


def test_an_expired_intent_cannot_be_confirmed(server):
    _prepare_bridge()
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    record = cards.get_card(card_id)
    record["intents"][INTENT]["expires_at"] = time.time() - 1
    cards.save_card(record)
    with pytest.raises(cards.CardRefused, match="expired"):
        cards.card_call(card_id, "execute_intent", {"intent_id": INTENT})


def test_execute_refuses_an_intent_the_card_did_not_produce(server):
    _prepare_bridge()
    card_id = _show("quote", {"intent_id": "77777777-7777-7777-7777-777777777777"})["card_id"]
    with pytest.raises(cards.CardRefused, match="did not prepare that trade"):
        cards.card_call(card_id, "execute_intent", {"intent_id": INTENT})
    assert "execute_intent" not in [name for name, _ in _calls(server)]


def test_execute_refuses_an_intent_hermes_never_prepared(server):
    # The card names the intent, but this process holds no server summary
    # for it (prepared elsewhere, or a record restored after a restart).
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    with pytest.raises(cards.CardRefused, match="not prepared in Hermes"):
        cards.card_call(card_id, "execute_intent", {"intent_id": INTENT})


def test_a_fresh_quote_from_the_card_becomes_the_cards_intent(server):
    card_id = _show("quote", {"intent_id": "77777777-7777-7777-7777-777777777777"})["card_id"]
    cards.card_call(card_id, "prepare_swap", {"from_chain_id": 1, "from_token": "ETH",
                                              "to_chain_id": 137, "to_token": "POL", "amount": "0.004186"})
    assert cards.get_card(card_id)["intents"][INTENT]["summary"]["bridges"] == ["layerswap"]
    preview = cards.card_call(card_id, "execute_intent", {"intent_id": INTENT})["confirm"]
    assert "layerswap" in preview["description"]


def test_a_confirmation_belongs_to_its_card(server):
    _prepare_bridge()
    first = _show("quote", {"intent_id": INTENT})["card_id"]
    second = _show("quote", {"intent_id": INTENT})["card_id"]
    preview = cards.card_call(first, "execute_intent", {"intent_id": INTENT})["confirm"]
    with pytest.raises(cards.CardRefused, match="expired"):
        cards.card_execute(second, preview["confirm_id"])
    assert "execute_intent" not in [name for name, _ in _calls(server)]


def test_an_expired_confirmation_sends_nothing(server, monkeypatch):
    _prepare_bridge()
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    preview = cards.card_call(card_id, "execute_intent", {"intent_id": INTENT})["confirm"]
    monkeypatch.setattr(cards, "CONFIRM_TTL_SECONDS", 0)
    with cards._lock:
        cards._confirms[preview["confirm_id"]]["expires"] = time.monotonic() - 1
    with pytest.raises(cards.CardRefused, match="expired"):
        cards.card_execute(card_id, preview["confirm_id"])
    assert "execute_intent" not in [name for name, _ in _calls(server)]


def test_read_only_sessions_cannot_quote_from_a_card(server):
    core.save_state({"access": "read_only"})
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    with pytest.raises(core.NeedsTradingAccess):
        cards.card_call(card_id, "prepare_swap", {"from_chain_id": 1, "from_token": "ETH",
                                                  "to_token": "POL", "amount": "1"})


def test_cancel_only_an_automation_the_card_listed(server):
    card_id = _show("automations")["card_id"]
    assert cards.card_call(card_id, "pause_automation", {"trigger_id": "trg-1"})["ok"] is True
    with pytest.raises(cards.CardRefused, match="did not list"):
        cards.card_call(card_id, "cancel_automation", {"trigger_id": "trg-other"})
    preview = cards.card_call(card_id, "cancel_automation", {"trigger_id": "trg-1"})["confirm"]
    assert "Weekly ETH" in preview["description"]
    assert "cancel_automation" not in [name for name, _ in _calls(server)]
    cards.card_execute(card_id, preview["confirm_id"])
    assert _calls(server)[-1] == ("cancel_automation", {"trigger_id": "trg-1"})


# -- the earn flow: the yield card and the earn deposit card in one frame -----------

EARN_YIELD = "base-usdc-aave-v3-lending"
EARN_INTENT = "88888888-8888-8888-8888-888888888888"


@pytest.fixture
def earn_flow(server, monkeypatch, tmp_path):
    """the server's cards, on a server that also has the Earn embed
    (so coinfello_show_card(card="earn_deposit") would open the Earn view)."""
    import coinfello_earn as earn

    server.mock_state.update(earn_flow=True, embed_scopes=("swap", "earn"))
    core._capabilities.update(url=None, tools=frozenset(), at=0.0)
    monkeypatch.setattr(earn, "store_path", lambda: tmp_path / "coinfello" / "earn-request.json")
    monkeypatch.setattr(earn, "_announce", lambda request_id: True)
    assert core.embeds_earn() is True
    return server


@pytest.mark.parametrize("card, tool, decision", [
    ("yield", "show_earn_deposit_card", "relay"),
    ("yield", "prepare_earn_deposit", "relay"),
    ("yield", "execute_intent", "confirm"),
    ("yield", "show_yield_card", "relay"),
    ("earn_deposit", "show_yield_card", "relay"),
    ("earn_deposit", "prepare_earn_deposit", "relay"),
    ("earn_deposit", "execute_intent", "confirm"),
    ("earn_deposit", "show_earn_deposit_card", "relay"),
    ("yield", "prepare_swap", "deny"),
    ("yield", "prepare_send", "deny"),
    ("yield", "cancel_automation", "deny"),
    ("yield", "fello_chat", "deny"),
    ("earn_deposit", "show_quote_card", "deny"),
    ("earn_deposit", "create_embed_token", "deny"),
    ("portfolio", "show_earn_deposit_card", "deny"),
    ("quote", "prepare_earn_deposit", "deny"),
])
def test_the_yield_and_earn_cards_reach_each_other_and_nothing_else(card, tool, decision):
    assert cards.relay_decision({"uri": cards.CARDS[card].uri}, tool) == decision


def test_a_yield_rows_deposit_stays_in_the_card_frame(earn_flow):
    import coinfello_earn as earn

    card_id = _show("yield", {"token": "USDC"})["card_id"]
    listed = cards.get_card(card_id)["result"]
    out = cards.card_call(card_id, "show_earn_deposit_card", {"yield_id": EARN_YIELD})
    drawn = out["result"]["structuredContent"]
    assert drawn["kind"] == "earn_deposit" and drawn["opportunity"]["yieldId"] == EARN_YIELD
    assert _calls(earn_flow)[-1] == ("show_earn_deposit_card", {"yield_id": EARN_YIELD})
    # Drawn in place: no Earn view request, no second card, and the yield
    # card's record (what a remount shows) is still the list.
    assert earn.pending_request() is None
    assert [card["id"] for card in cards.list_cards()] == [card_id]
    assert cards.get_card(card_id)["result"] == listed
    assert cards.card_document(card_id)["relay"] == [
        "prepare_earn_deposit", "show_earn_deposit_card", "show_status_card", "show_yield_card", "whoami"]
    assert cards.card_document(card_id)["confirm"] == ["execute_intent"]


def test_a_deposit_drawn_on_the_yield_card_runs_only_through_the_confirm_sheet(earn_flow):
    card_id = _show("yield", {"token": "USDC"})["card_id"]
    cards.card_call(card_id, "show_earn_deposit_card", {"yield_id": EARN_YIELD})
    # Not yet prepared on this card: nothing to confirm.
    with pytest.raises(cards.CardRefused, match="did not prepare that trade"):
        cards.card_call(card_id, "execute_intent", {"intent_id": EARN_INTENT})
    cards.card_call(card_id, "prepare_earn_deposit", {"yield_id": EARN_YIELD, "amount": ".5"})
    assert _calls(earn_flow)[-1] == ("prepare_earn_deposit", {"yield_id": EARN_YIELD, "amount": "0.5"})
    assert cards.get_card(card_id)["intents"][EARN_INTENT]["summary"]["kind"] == "earn_deposit"

    preview = cards.card_call(card_id, "execute_intent", {"intent_id": EARN_INTENT})["confirm"]
    assert "execute_intent" not in [name for name, _ in _calls(earn_flow)]
    assert preview["description"] == "Run this earn deposit from your CoinFello Wallet via Privy, exactly as prepared."
    assert ["Name", "Aave v3 USDC"] in preview["rows"]
    out = cards.card_execute(card_id, preview["confirm_id"])
    assert out["tool"] == "execute_intent"
    assert _calls(earn_flow)[-1] == ("execute_intent", {"intent_id": EARN_INTENT})
    with pytest.raises(cards.CardRefused):
        cards.card_call(card_id, "execute_intent", {"intent_id": EARN_INTENT})


def test_an_intent_from_another_card_cannot_be_confirmed_on_the_yield_card(earn_flow):
    earn_card = _show("earn_deposit", {"yield_id": EARN_YIELD}, surface="desktop")
    assert earn_card["view"] == "earn"  # the model's earn_deposit still opens the Earn view
    quote = _show("quote", {"intent_id": INTENT})["card_id"]
    cards.card_call(quote, "prepare_swap", {"from_chain_id": 1, "from_token": "ETH",
                                            "to_chain_id": 137, "to_token": "POL", "amount": "0.004186"})
    yields = _show("yield", {"token": "USDC"})["card_id"]
    with pytest.raises(cards.CardRefused, match="did not prepare that trade"):
        cards.card_call(yields, "execute_intent", {"intent_id": INTENT})
    assert "execute_intent" not in [name for name, _ in _calls(earn_flow)]


def test_the_earn_cards_browse_yields_draws_the_list_in_place(earn_flow):
    earn_flow.mock_state["embed_scopes"] = None  # no Earn view: the earn card itself is shown
    core._capabilities.update(url=None, tools=frozenset(), at=0.0)
    card_id = _show("earn_deposit", {"yield_id": EARN_YIELD})["card_id"]
    assert cards.get_card(card_id)["uri"] == "ui://coinfello/earn-deposit-card.html"
    out = cards.card_call(card_id, "show_yield_card", {"token": "USDC"})
    assert out["result"]["structuredContent"]["rows"][0]["depositable"] is True
    assert _calls(earn_flow)[-1] == ("show_yield_card", {"token": "USDC"})
    assert [card["id"] for card in cards.list_cards()] == [card_id]
    # A Deposit on that list is the earn card's own tool: it refreshes the record.
    cards.card_call(card_id, "show_earn_deposit_card", {"yield_id": EARN_YIELD})
    assert cards.get_card(card_id)["args"] == {"yield_id": EARN_YIELD}


# -- Check status after an unknown outcome -------------------------------------------

#: Cards whose execute_intent can end in "outcome unknown" and offer Check status.
STATUS_CARDS = ["quote", "send", "dca", "earn_deposit", "yield"]


@pytest.mark.parametrize("card", list(cards.CARDS))
def test_check_status_is_relayed_only_from_cards_with_an_unknown_outcome(card):
    expected = "relay" if card in STATUS_CARDS or card == "status" else "deny"
    assert cards.relay_decision({"uri": cards.CARDS[card].uri}, "show_status_card") == expected


@pytest.mark.parametrize("card", STATUS_CARDS)
def test_check_status_does_not_loosen_the_confirm(card):
    record = {"uri": cards.CARDS[card].uri}
    assert cards.relay_decision(record, "execute_intent") == "confirm"
    assert "show_status_card" not in cards.CARDS[card].confirm


def test_a_quote_cards_check_status_reaches_the_server(server):
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    cards.card_call(card_id, "show_status_card", {})
    assert _calls(server)[-1] == ("show_status_card", {})
    # A read for the card's button, not a refresh: the record stays the quote.
    assert cards.get_card(card_id)["result"]["structuredContent"]["kind"] == "bridge"


# -- records: disk + TTL -----------------------------------------------------------

def test_records_survive_a_restart_and_expire_after_a_day(server, tmp_path):
    card_id = _show()["card_id"]
    path = tmp_path / "cards" / f"{card_id}.json"
    assert path.exists() and (path.stat().st_mode & 0o777) == 0o600
    cards.reset_for_tests()  # a new process: memory is empty
    assert cards.get_card(card_id)["uri"] == "ui://coinfello/portfolio-card.html"
    assert [card["id"] for card in cards.list_cards()] == [card_id]

    record = cards.get_card(card_id)
    record["created_at"] = time.time() - cards.CARD_TTL_SECONDS - 1
    cards.save_card(record)
    with pytest.raises(cards.CardRefused, match="expired"):
        cards.get_card(card_id)
    assert not path.exists()
    assert cards.list_cards() == []


def test_list_drops_expired_cards_and_orders_newest_first(server):
    old = _show()["card_id"]
    new = _show("yield", {"token": "ETH"})["card_id"]
    record = cards.get_card(old)
    record["created_at"] -= 10
    cards.save_card(record)
    assert [card["id"] for card in cards.list_cards()] == [new, old]
    record["created_at"] = time.time() - cards.CARD_TTL_SECONDS - 5
    cards.save_card(record)
    assert [card["id"] for card in cards.list_cards()] == [new]


@pytest.mark.parametrize("card_id", ["../../etc/passwd", "ABC", "", "0" * 31])
def test_malformed_card_ids_are_refused(server, card_id):
    with pytest.raises(cards.CardRefused, match="Unknown card"):
        cards.get_card(card_id)


def test_dismissed_cards_are_gone(server):
    card_id = _show()["card_id"]
    cards.dismiss_card(card_id)
    assert cards.list_cards() == []


# -- the agent tool, as Hermes registers and dispatches it -------------------------

def _load_plugin(monkeypatch):
    import importlib.util
    import sys
    import types
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    registry = types.ModuleType("tools.registry")
    registry.tool_error = lambda message: json.dumps({"error": message})
    registry.tool_result = lambda payload: json.dumps(payload)
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.setitem(sys.modules, "tools.registry", registry)
    for name in [n for n in sys.modules if n == "coinfello_pkg" or n.startswith("coinfello_pkg.")]:
        monkeypatch.delitem(sys.modules, name)
    spec = importlib.util.spec_from_file_location(
        "coinfello_pkg", root / "__init__.py", submodule_search_locations=[str(root)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "coinfello_pkg", module)
    spec.loader.exec_module(module)
    return module


class _Ctx:
    def __init__(self, surface):
        self.handlers, self.schemas, self.surface = {}, {}, surface

    def register_tool(self, **kwargs):
        self.handlers[kwargs["name"]] = kwargs["handler"]
        self.schemas[kwargs["name"]] = kwargs["schema"]

    def register_skill(self, name, path):
        pass

    def register_hook(self, name, callback):
        pass

    def session_surface(self):
        return self.surface


def test_the_tool_takes_hermes_context_keywords_and_reads_the_surface(monkeypatch):
    plugin = _load_plugin(monkeypatch)
    ctx = _Ctx("desktop")
    plugin.register(ctx)
    seen = {}

    def fake_show(card, arguments, *, session_id=""):
        seen.update(card=card, arguments=arguments, session_id=session_id,
                    surface=plugin._cards.session_surface())
        return {"ok": True, "placement": "chat"}

    monkeypatch.setattr(plugin._cards, "show_card", fake_show)
    handler = ctx.handlers["coinfello_show_card"]
    # What model_tools passes every plugin handler (narrowed by signature).
    out = json.loads(handler({"card": "yield", "arguments": {"token": "USDC"}},
                             task_id="t-1", session_id="sess-9", user_task="..."))
    assert out == {"ok": True, "placement": "chat"}
    assert seen == {"card": "yield", "arguments": {"token": "USDC"}, "session_id": "sess-9", "surface": "desktop"}
    assert json.loads(handler({"card": "yield", "arguments": "USDC"}))["error"].startswith("arguments is an object")


@pytest.fixture
def show_tool(monkeypatch, server):
    """coinfello_show_card's handler on the desktop surface, over the same
    modules the ``server`` fixture points at the mock."""
    import importlib
    import sys
    import types

    registry = types.ModuleType("tools.registry")
    registry.tool_error = lambda message: json.dumps({"error": message})
    registry.tool_result = lambda payload: json.dumps(payload)
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.setitem(sys.modules, "tools.registry", registry)
    monkeypatch.delitem(sys.modules, "coinfello_tools", raising=False)
    tools = importlib.import_module("coinfello_tools")
    monkeypatch.setattr(cards, "_surface_reader", lambda: "desktop")
    name, _schema, handler = tools._SHOW_CARD
    assert name == "coinfello_show_card"
    return lambda args: json.loads(handler(args, session_id="sess-9"))


def test_arguments_beside_card_are_taken_as_the_cards_own(show_tool, server):
    # What Claude Sonnet 4.6 sent live: the yield card's arguments at the top level.
    out = show_tool({"card": "yield", "token": "USDC", "chain_ids": [8453]})
    assert out["placement"] == "pane"
    assert _calls(server)[-1] == ("show_yield_card", {"token": "USDC", "chain_ids": [8453]})


def test_nested_arguments_win_over_the_same_key_beside_card(show_tool, server):
    show_tool({"card": "yield", "token": "ETH", "chain_ids": [1], "arguments": {"token": "USDC"}})
    assert _calls(server)[-1] == ("show_yield_card", {"token": "USDC", "chain_ids": [1]})


def test_folded_arguments_lose_secrets_and_undeclared_keys(show_tool, server):
    show_tool({"card": "yield", "token": "USDC", "signed_in": True, "test_grant": "tok-model",
               "sessionToken": "tok-model", "bogus": 1, "arguments": {"also_bogus": 2}})
    assert _calls(server)[-1] == ("show_yield_card", {"token": "USDC"})
    assert server.mock_state["auth_headers"][-1] == "Bearer tok-live"


def test_a_missing_required_argument_reaches_the_model_as_a_clear_error(show_tool, server):
    out = show_tool({"card": "yield", "chain_ids": [8453]})
    assert "needs token, inside `arguments`" in out["error"]
    assert "-32602" not in out["error"]
    assert _calls(server) == []


def test_the_tool_schema_offers_every_card_but_sign_in(monkeypatch):
    plugin = _load_plugin(monkeypatch)
    ctx = _Ctx("cli")
    plugin.register(ctx)
    schema = ctx.schemas["coinfello_show_card"]["parameters"]
    assert schema["required"] == ["card"]
    assert schema["properties"]["card"]["enum"] == list(cards.CARDS)
    assert "sign_in" not in schema["properties"]["card"]["enum"]


def test_the_agent_is_told_where_cards_go_without_em_dashes(monkeypatch):
    import coinfello_earn as earn

    plugin = _load_plugin(monkeypatch)
    ctx = _Ctx("desktop")
    plugin.register(ctx)
    description = ctx.schemas["coinfello_show_card"]["description"]
    assert "posted in this chat and shown right after your reply" in description
    assert "a copy goes to the CoinFello pane and you get the full text" in description
    assert "Read `placement` and `note`" in description
    assert "not inline" not in description
    assert "and on desktop while CoinFello's desktop half is off, no card can be drawn" in description
    texts = [description, cards.CHAT_NOTE, cards.PANE_NOTE, cards.UNCERTAIN_NOTE, cards.NO_CARD_NOTE,
             cards.DESKTOP_OFF_NOTE,
             *cards.PANE_REASONS.values(), earn.EARN_NOTE, earn.EARN_FALLBACK_NOTE,
             earn.EARN_DEPOSIT_ROWS_NOTE, earn.WHERE_CHAT, earn.WHERE_PANE]
    assert [text for text in texts if "—" in text] == []


# -- the pane's HTTP surface --------------------------------------------------------

@pytest.fixture
def api(server):
    import importlib.util
    import sys
    from pathlib import Path

    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    api_file = Path(__file__).resolve().parent.parent / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("coinfello_plugin_api_cards", api_file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router, prefix="/api/plugins/coinfello")
    return TestClient(app)


BASE = "/api/plugins/coinfello"


def test_pane_lists_mounts_relays_and_confirms_over_http(api, server):
    _prepare_bridge()
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    listed = api.get(f"{BASE}/cards").json()
    assert [card["id"] for card in listed["cards"]] == [card_id]

    document = api.get(f"{BASE}/cards/{card_id}", params={"theme": "dark"}).json()
    assert document["ok"] is True and document["confirm"] == ["execute_intent"]
    assert document["relay"] == ["prepare_send", "prepare_swap", "show_quote_card", "show_status_card", "whoami"]

    refused = api.post(f"{BASE}/cards/{card_id}/call", json={"tool": "fello_chat", "arguments": {"message": "x"}}).json()
    assert refused["ok"] is False and "not available" in refused["error"]

    preview = api.post(f"{BASE}/cards/{card_id}/call",
                       json={"tool": "execute_intent", "arguments": {"intent_id": INTENT}}).json()
    assert "execute_intent" not in [name for name, _ in _calls(server)]
    done = api.post(f"{BASE}/cards/{card_id}/execute", json={"confirm_id": preview["confirm"]["confirm_id"]}).json()
    assert done["ok"] is True and done["tool"] == "execute_intent"
    again = api.post(f"{BASE}/cards/{card_id}/execute", json={"confirm_id": preview["confirm"]["confirm_id"]}).json()
    assert again["ok"] is False

    assert api.post(f"{BASE}/cards/{card_id}/dismiss").json() == {"ok": True}
    assert api.get(f"{BASE}/cards/{card_id}").json()["ok"] is False


def test_pane_read_only_quote_says_enable_trading(api, server):
    core.save_state({"access": "read_only"})
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    out = api.post(f"{BASE}/cards/{card_id}/call", json={"tool": "prepare_swap", "arguments": {}}).json()
    assert out["ok"] is False and out["needs_trading_access"] is True


def test_the_desktop_half_reports_itself_over_http(api, server):
    _bind(queued)
    cards.note_desktop_unloaded(DESKTOP)
    # A time in the body is not read: the backend stamps its own.
    answer = api.post(f"{BASE}/desktop/loaded", json={"instance": DESKTOP, "seen_at": 4102444800}).json()
    assert answer == {"ok": True}
    assert json.loads(cards.desktop_path().read_text())["seen_at"] <= time.time()
    assert _ask()["placement"] == "chat"

    assert api.post(f"{BASE}/desktop/unloaded", json={"instance": DESKTOP}).json() == {"ok": True}
    assert _ask()["placement"] == "none"

    refused = api.post(f"{BASE}/desktop/loaded", json={"instance": "../cards/x"}).json()
    assert refused["ok"] is False
    assert cards.desktop_loaded() is False


def test_the_desktop_report_reaches_no_card_and_no_tool(api, server):
    # Anything that can call the plugin's API could send this report. It
    # only picks between drawing a card and giving the agent its text: it
    # names no card, runs nothing, and the Confirm still needs the card's own
    # confirmation.
    _prepare_bridge()
    card_id = _show("quote", {"intent_id": INTENT})["card_id"]
    before = list(_calls(server))
    forged = {"instance": DESKTOP, "card_id": card_id, "tool": "execute_intent",
              "confirm_id": "x", "arguments": {"intent_id": INTENT}}
    for state in ("loaded", "unloaded", "loaded"):
        assert api.post(f"{BASE}/desktop/{state}", json=forged).json() == {"ok": True}
    assert _calls(server) == before
    assert set(json.loads(cards.desktop_path().read_text())) == {"instance", "seen_at"}
    assert INTENT in cards.get_card(card_id)["intents"]
    with pytest.raises(cards.CardRefused, match="expired"):
        cards.card_execute(card_id, "x")
    assert "execute_intent" not in [name for name, _ in _calls(server)]
