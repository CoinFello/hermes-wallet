"""MCP App cards: CoinFello's ``show_*_card`` tools, drawn on Hermes desktop.

The model calls ``coinfello_show_card``. The plugin calls the server's
``show_<card>_card`` with the stored session (never a token from the model)
and keeps the raw CallToolResult as a card record. On Hermes desktop, while
the desktop half reports itself loaded, it posts the card into the chat
(``ctx.post_card``, a ``coinfello-card`` directive the desktop half draws);
when Hermes cannot post it, it tells the pane instead
(``plugin.coinfello.card.shown``). Either way the desktop half mounts the
card's HTML in a sandboxed frame and relays the MCP Apps bridge, and the
result tells the model where the card went. Every other surface (Telegram,
CLI, ...), and desktop without the desktop half, gets the card's full text
instead.

What a card may do is decided here and again in the pane (``desktop/plugin.js``
keeps the same tables): its own refresh tool, a few named reads and
``prepare_*`` quotes. Two tools need a human first: ``execute_intent`` (only
for an intent this card prepared, through the trading path) and
``cancel_automation`` (only an automation this card listed). The pane draws
the confirmation from the summary returned here, and only its Confirm button
calls ``card_execute``. Everything else, sign-out, Fello, sign-in, limits and
embed tokens included, is refused.
"""

from __future__ import annotations

import base64
import html as html_lib
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple

try:  # package import inside Hermes; plain import in tests / the dashboard
    from . import coinfello_core as core
    from . import coinfello_earn as earn
    from . import coinfello_trades as trades
except ImportError:  # pragma: no cover
    import coinfello_core as core  # type: ignore[no-redef]
    import coinfello_earn as earn  # type: ignore[no-redef]
    import coinfello_trades as trades  # type: ignore[no-redef]

log = logging.getLogger(__name__)

PLUGIN_ID = "coinfello"
CARD_SHOWN_EVENT = "card.shown"
CARD_URI_PREFIX = "ui://coinfello/"

#: A card record lives a day; the pane lists what is still fresh.
CARD_TTL_SECONDS = 24 * 60 * 60
#: Card HTML is static per deployment; re-read it every ten minutes.
HTML_TTL_SECONDS = 10 * 60
#: A confirmation the pane drew must be answered within this window.
CONFIRM_TTL_SECONDS = 120
#: Relayed calls per card per minute (the pane enforces the same).
CALLS_PER_MINUTE = 30
#: Pane cards kept; the oldest go first.
MAX_CARDS = 50
#: Chat cards kept, apart from the pane's count: each is what a row in the
#: chat draws, so only a card far behind newer ones leaves before its TTL.
#: Bounds the store when an agent loops on cards.
MAX_CHAT_CARDS = 300
#: The transcript directive the desktop half claims; its only attribute is
#: the card record's id.
INLINE_DIRECTIVE = "coinfello-card"
#: Hermes refuses a posted card whose text is longer.
POST_TEXT_MAX = 2000
#: A record's placement while Hermes has not answered its post yet. It turns
#: into ``chat`` or ``pane``; the pane lists neither ``posting`` nor ``chat``.
POSTING = "posting"
_NOT_IN_PANE = frozenset({"chat", POSTING})
#: The desktop half reports itself loaded when it registers and then once a
#: minute (desktop/plugin.js, DESKTOP_BEAT_MS). Without a report this recent
#: it counts as off: a hidden window's timers may run a minute or two late.
DESKTOP_SEEN_TTL_SECONDS = 3 * 60
#: A load of the desktop half names itself with a random UUID.
_INSTANCE_RE = re.compile(r"[A-Za-z0-9-]{8,64}")


class Card(NamedTuple):
    tool: str
    uri: str
    title: str
    relay: frozenset = frozenset()
    confirm: frozenset = frozenset()


_MONEY = frozenset({"execute_intent"})
#: A money card whose execute_intent could not say whether it went out
#: offers "Check status", a read of the status card.
_STATUS = "show_status_card"

#: The cards the model may show. Keys are ``coinfello_show_card``'s ``card``.
#: ``show_sign_in_card`` is left out on purpose: the pane has its own sign-in.
#:
#: The yield card and the earn deposit card are one flow in one frame
#: (coinfello-web's ``earnFlowDocument``): both documents carry both
#: renderers, so a row's Deposit calls ``show_earn_deposit_card`` and draws
#: its structuredContent in place, and the deposit card's Browse yields does
#: the same with ``show_yield_card``. The frame stays the card it was shown
#: as, so each table lets it call the other's show tool and everything the
#: drawn deposit card does (prepare, then execute_intent behind the confirm).
CARDS: dict[str, Card] = {
    "portfolio": Card("show_portfolio_card", "ui://coinfello/portfolio-card.html", "Portfolio"),
    "status": Card("show_status_card", "ui://coinfello/status-card.html", "Status"),
    "quote": Card("show_quote_card", "ui://coinfello/quote-card.html", "Quote",
                  frozenset({"prepare_swap", "prepare_send", _STATUS}), _MONEY),
    "automations": Card("show_automations_card", "ui://coinfello/automations-card.html", "Automations",
                        frozenset({"pause_automation"}), frozenset({"cancel_automation"})),
    "needs_you": Card("show_needs_you_card", "ui://coinfello/needs-you-card.html", "Needs you"),
    "error": Card("show_error_card", "ui://coinfello/error-card.html", "Something went wrong"),
    "fund": Card("show_fund_card", "ui://coinfello/fund-card.html", "Fund your wallet"),
    "yield": Card("show_yield_card", "ui://coinfello/yield-card.html", "Yields",
                  frozenset({"show_earn_deposit_card", "prepare_earn_deposit", _STATUS}), _MONEY),
    "lp_ranges": Card("show_lp_ranges_card", "ui://coinfello/lp-ranges-card.html", "LP ranges"),
    "perp": Card("show_perp_card", "ui://coinfello/perp-card.html", "Perps"),
    "send": Card("show_send_card", "ui://coinfello/send-card.html", "Send",
                 frozenset({"prepare_send", _STATUS}), _MONEY),
    "dca": Card("show_dca_card", "ui://coinfello/dca-card.html", "Recurring buy",
                frozenset({"prepare_dca", _STATUS}), _MONEY),
    "earn_deposit": Card("show_earn_deposit_card", "ui://coinfello/earn-deposit-card.html", "Earn",
                         frozenset({"prepare_earn_deposit", "show_yield_card", _STATUS}), _MONEY),
    "spend_limit": Card("show_spend_limit_card", "ui://coinfello/spend-limit-card.html", "Spend limit",
                        frozenset({"prepare_spend_limit"}), _MONEY),
}

#: Every card may ask who is signed in.
ALWAYS_RELAYED = frozenset({"whoami"})

#: What the error card's Retry may call, mirroring coinfello-web's
#: ``RETRYABLE_TOOLS`` (error_card.ts): reads and quotes, never a trade.
RETRYABLE_TOOLS = frozenset({
    "get_activity", "get_balances", "get_deposit_options", "get_gas_price",
    "get_lp_positions", "get_needs_attention", "get_open_orders", "get_positions",
    "get_prices", "get_quote", "get_transfer_status", "get_yields",
    "prepare_send", "prepare_swap", "whoami",
})

#: Refused from every card, whatever a table above says (``privy_*`` too).
NEVER_RELAYED = frozenset({
    "sign_out", "fello_chat", "fello_job_status", "start_browser_sign_in",
    "renew_session", "create_embed_token", "set_daily_limit", "start_limit_change",
    "get_limit_change", "sign_in_card_status", "show_sign_in_card",
})

#: Credential-like keys, compared lowercase with ``_`` and ``-`` removed,
#: dropped from card arguments and results at any depth. Bare ``token`` stays:
#: it is a coin symbol argument (get_yields, prepare_send).
_SECRET_KEYS = frozenset({
    "sessiontoken", "embedtoken", "accesstoken", "refreshtoken", "idtoken",
    "authtoken", "authorization", "bearer", "apikey", "secret", "clientsecret",
    "credentials", "mnemonic", "seed", "seedphrase", "password", "privatekey",
    "cookie",
})
#: Keys that would set a prototype in the card's JavaScript.
_UNSAFE_KEYS = frozenset({"__proto__", "constructor", "prototype"})
_MAX_DEPTH = 24

_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_ORIGIN_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:\d{1,5})?$")
# The CSP must be the first thing the document's <head> holds, so only a
# document that opens with it (doctype and <html> allowed) is rendered.
_HEAD_RE = re.compile(r"^\s*(?:<!doctype[^>]*>\s*)?(?:<html\b[^>]*>\s*)?<head\b[^>]*>", re.I)
_HTML_TAG_RE = re.compile(r"<html\b[^>]*>", re.I)
_THEME_ATTR_RE = re.compile(r"\sdata-theme\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.I)
# C0 controls but line break and tab, DEL and C1 controls: the TUI and CLI
# print a posted card's text, so an escape sequence in it would reach the
# terminal (C1 includes CSI and OSC, which many terminals obey in UTF-8).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

CHAT_NOTE = (
    "The card is posted in this chat and appears right after your reply "
    "(Hermes desktop). It shows every row, so do not repeat them as a list or "
    "table: write a short framing of what the figures mean and what this "
    "result leaves out, using only figures in `text`. A Confirm on the card "
    "asks the human first and runs there; do not also call "
    "coinfello_execute for it."
)
PANE_NOTE = (
    "No card could be posted in this chat ({reason}), so a live copy went to "
    "the CoinFello pane, which may be closed. `text` is the whole answer: "
    "include its items. A Confirm on the pane's copy asks the human first and "
    "runs there; do not also call coinfello_execute for it."
)
UNCERTAIN_NOTE = (
    "Hermes could not confirm the card reached this chat; it may still appear "
    "after your reply. `text` is the whole answer: include its items. A "
    "Confirm on the card asks the human first and runs there; do not also "
    "call coinfello_execute for it."
)
#: Why a card went to the pane, in the words PANE_NOTE gives the model.
#: Any other code reads "Hermes refused it: <code>".
PANE_REASONS = {
    "unavailable": "this Hermes cannot post cards in chat; 0.23.5 or newer can",
    "consent_required": (
        "card posting is not allowed for CoinFello yet; "
        "`hermes plugins enable coinfello` asks for it"
    ),
    "rate_limited": "too many cards in a minute",
    "unsupported": "this Hermes setup does not let plugins post cards in chat",
}
NO_CARD_NOTE = (
    "No card can be shown on this surface ({surface}): `text` is the whole "
    "answer, so include its items."
)
DESKTOP_OFF_NOTE = (
    "No card can be shown: CoinFello's desktop half is not running in this "
    "Hermes desktop, so there is no card and no Confirm button on screen. "
    "`text` is the whole answer: include its items, and act on it with your "
    "own tools as usual (coinfello_execute asks the human in Hermes first). "
    "For live cards in the chat, the human turns CoinFello on under "
    "Capabilities → Plugins, then runs Reload desktop plugins from the "
    "command palette (Ctrl+K, or Cmd+K on macOS)."
)


class CardRefused(ValueError):
    """The card asked for something it may not do (or no longer may)."""


_lock = threading.RLock()
_cards: dict[str, dict] = {}
_calls: dict[str, list[float]] = {}
_confirms: dict[str, dict] = {}
_html: dict[tuple, tuple[float, dict]] = {}
_surface_reader: Callable[[], str] | None = None
_poster: Callable[..., Any] | None = None


# -- host wiring ----------------------------------------------------------------

def bind_host(ctx: Any) -> None:
    """Keep the plugin context's ``session_surface`` (Hermes >= 0.22.3) and
    ``post_card`` (Hermes >= 0.23.5, experimental there)."""
    global _surface_reader, _poster
    reader = getattr(ctx, "session_surface", None)
    _surface_reader = reader if callable(reader) else None
    poster = getattr(ctx, "post_card", None)
    _poster = poster if callable(poster) else None


def session_surface() -> str:
    """``desktop``, ``cli``, ``telegram``, ... for the running turn; "" if unknown."""
    if _surface_reader is None:
        return ""
    try:
        surface = _surface_reader()
    except Exception:
        return ""
    return surface if isinstance(surface, str) else ""


# -- the desktop half -------------------------------------------------------------
# Only the desktop half (desktop/plugin.js) draws a card, in the chat's row or
# in the pane, and it is opt-in. Without it a posted card is its row's plain
# text, cut to fit and with no Confirm, so the agent gets the card's whole
# text instead. It reports itself through the dashboard API, a separate
# module from the agent tools (and with turn isolation a separate process),
# so the report is a small file beside the card records. The report only
# picks between drawing a card and giving the agent its text: the backend
# stamps the time itself and keeps nothing a card or a tool acts on.

def desktop_path() -> Path:
    """``<hermes home>/coinfello/desktop.json``, beside the card records."""
    return cards_dir().parent / "desktop.json"


def _instance(value: Any) -> str:
    instance = value if isinstance(value, str) else ""
    if not _INSTANCE_RE.fullmatch(instance):
        raise ValueError("Unknown desktop instance.")
    return instance


def _desktop_report() -> dict:
    try:
        report = json.loads(desktop_path().read_text())
    except (OSError, ValueError):
        return {}
    return report if isinstance(report, dict) else {}


def note_desktop_loaded(instance: Any) -> dict:
    """The desktop half's load ``instance`` is running (its register, then a
    beat a minute)."""
    instance = _instance(instance)
    path = desktop_path()
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"instance": instance, "seen_at": time.time()}))
        os.chmod(temp, 0o600)
        temp.replace(path)
    return {"ok": True}


def note_desktop_unloaded(instance: Any) -> dict:
    """The desktop half's load ``instance`` was disposed (turned off, or
    reloaded). Only the load that reported last clears the report: a reload's
    new load may report before the old one's goodbye arrives."""
    instance = _instance(instance)
    with _lock:
        if _desktop_report().get("instance") == instance:
            desktop_path().unlink(missing_ok=True)
    return {"ok": True}


def desktop_loaded() -> bool:
    """Whether the desktop half reported itself in the last three minutes."""
    seen_at = _desktop_report().get("seen_at")
    if not isinstance(seen_at, (int, float)) or isinstance(seen_at, bool):
        return False
    return 0 <= time.time() - seen_at <= DESKTOP_SEEN_TTL_SECONDS


def _announce(card_id: str) -> bool:
    """Tell the desktop half a card is ready. A no-op on Hermes without the
    plugin event bridge (before 0.21.6), or with no desktop attached."""
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event
    except Exception:
        return False
    try:
        broadcast_plugin_event(PLUGIN_ID, CARD_SHOWN_EVENT, {"id": card_id})
    except Exception:
        return False
    return True


# -- secrets + arguments --------------------------------------------------------

def _is_secret(key: str) -> bool:
    return key.lower().replace("_", "").replace("-", "") in _SECRET_KEYS


def strip_secrets(value: Any, depth: int = 0) -> Any:
    """``value`` without credential-like keys at any depth."""
    if depth > _MAX_DEPTH:
        return None
    if isinstance(value, dict):
        return {
            key: strip_secrets(item, depth + 1)
            for key, item in value.items()
            if isinstance(key, str) and not _is_secret(key) and key not in _UNSAFE_KEYS
        }
    if isinstance(value, list):
        return [strip_secrets(item, depth + 1) for item in value]
    return value


def tool_arguments(tool: str, arguments: Any) -> dict:
    """Only the arguments the server's schema for ``tool`` declares, minus
    secrets: an argument an older server has not advertised is never sent."""
    if not isinstance(arguments, dict):
        return {}
    declared = core.tool_params(tool)
    return {key: value for key, value in strip_secrets(arguments).items() if key in declared}


def _plain_amount(args: dict) -> dict:
    """A string ``amount`` in the server's own form (".001" -> "0.001"). One
    that does not normalize is sent as it is: the server's refusal comes back
    to the card in readable words."""
    amount = args.get("amount")
    if not isinstance(amount, str):
        return args
    try:
        return {**args, "amount": core.normalize_amount(amount)}
    except ValueError:
        return args


def _missing_required(tool: str, args: dict) -> list[str]:
    """Required arguments ``args`` lacks. A credential the schema requires is
    not counted: the stored session is sent as a header, never an argument."""
    return [key for key in core.tool_required(tool) if key not in args and not _is_secret(key)]


# -- card records -----------------------------------------------------------------

def cards_dir() -> Path:
    """``<hermes home>/coinfello/cards`` (per profile when Hermes says so)."""
    try:
        from hermes_constants import get_hermes_home

        home = Path(get_hermes_home())
    except Exception:
        home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    return home / "coinfello" / "cards"


def _expired(record: dict) -> bool:
    return time.time() - float(record.get("created_at") or 0) > CARD_TTL_SECONDS


def _write(record: dict) -> None:
    directory = cards_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        path = directory / f"{record['id']}.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(record))
        os.chmod(temp, 0o600)
        temp.replace(path)
    except OSError:
        pass  # memory still holds it; the disk copy only survives restarts


def _delete(card_id: str) -> None:
    with _lock:
        _cards.pop(card_id, None)
        _calls.pop(card_id, None)
    try:
        (cards_dir() / f"{card_id}.json").unlink()
    except OSError:
        pass


def _load_disk() -> None:
    """Read the records this copy of the module does not hold, and read again
    the ones it holds as still posting: the dashboard's copy shares records
    with the agent's only through disk, and the agent's writes the placement
    once Hermes answers. Every other record changes only through the copy
    that serves its card, so it is not read again."""
    try:
        paths = list(cards_dir().glob("*.json"))
    except OSError:
        return
    for path in paths:
        card_id = path.stem
        if not _ID_RE.match(card_id):
            continue
        held = _cards.get(card_id)
        if held is not None and held.get("placement") != POSTING:
            continue
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("id") != card_id:
            continue
        if held is None:
            _cards[card_id] = record
        elif isinstance(record.get("placement"), str):
            # Only the placement: a held record's intents are what keeps each
            # Confirm single-use, and the disk copy may predate a Confirm.
            held["placement"] = record["placement"]


def _prune() -> None:
    with _lock:
        _load_disk()
        for card_id in [k for k, v in _cards.items() if _expired(v)]:
            _delete(card_id)
        pane = [record for record in _cards.values() if record.get("placement") not in _NOT_IN_PANE]
        chat = [record for record in _cards.values() if record.get("placement") in _NOT_IN_PANE]
        extra = _oldest_beyond(pane, MAX_CARDS) + _oldest_beyond(chat, MAX_CHAT_CARDS)
        for record in extra:
            _delete(record["id"])


def _oldest_beyond(records: list, keep: int) -> list:
    return sorted(records, key=lambda r: r.get("created_at") or 0)[:-keep]


def save_card(record: dict) -> dict:
    with _lock:
        _cards[record["id"]] = record
        _write(record)
    return record


def get_card(card_id: str) -> dict:
    """A live card record, or CardRefused (unknown, malformed or expired)."""
    card_id = str(card_id or "")
    if not _ID_RE.match(card_id):
        raise CardRefused("Unknown card.")
    with _lock:
        record = _cards.get(card_id)
        if record is None:
            _load_disk()
            record = _cards.get(card_id)
    if record is None:
        raise CardRefused("Unknown card.")
    if _expired(record):
        _delete(card_id)
        raise CardRefused("This card expired. Ask for it again.")
    return record


def list_cards() -> list[dict]:
    """The pane's live cards, newest first, without their payloads. A card
    posted in the chat (or still being posted) is drawn there only: a second
    live copy in the pane would offer a second Confirm and go stale. Records
    written before cards could be posted have no placement and are the pane's."""
    _prune()
    with _lock:
        records = sorted(_cards.values(), key=lambda r: r.get("created_at") or 0, reverse=True)
    return [
        {
            "id": record["id"],
            "card": record.get("card"),
            "title": record.get("title"),
            "uri": record.get("uri"),
            "created_at": record.get("created_at"),
            "session_id": record.get("session_id") or "",
            "placement": record.get("placement") or "pane",
        }
        for record in records
        if record.get("placement") not in _NOT_IN_PANE
    ]


def dismiss_card(card_id: str) -> dict:
    get_card(card_id)
    _delete(card_id)
    return {"ok": True}


def _kind(record: dict) -> Card | None:
    for card in CARDS.values():
        if card.uri == record.get("uri"):
            return card
    return None


def _structured(result: Any) -> dict:
    data = (result or {}).get("structuredContent") if isinstance(result, dict) else None
    return data if isinstance(data, dict) else {}


def _payload(result: dict) -> dict:
    """structuredContent, else the JSON text (prepare_* answer as text)."""
    data = _structured(result)
    if data:
        return data
    try:
        parsed = json.loads(core.result_text(result))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _card_intent(result: dict) -> str:
    intent = _structured(result).get("intentId")
    return intent if isinstance(intent, str) else ""


# The intents a card owns live IN its record, with the server's summary:
# the dashboard API (which serves the pane) is a separate module from the
# agent tools, and with turn isolation a separate process, so the trades
# cache the tools fill is not visible to it.

def _own_intent(record: dict, intent: str, summary: dict | None, seconds: float) -> None:
    """Record ``intent`` as this card's. ``summary`` None: the card names it,
    but Hermes holds no server summary for it, so it can never be confirmed."""
    with _lock:
        record.setdefault("intents", {})[intent] = {
            "summary": summary,
            "expires_at": time.time() + max(0.0, float(seconds)),
        }


def _own_card_intent(record: dict, result: dict) -> None:
    """The intent a quote/money card shows: ours only if this Hermes prepared
    it (coinfello_prepare_*, which cached the server's summary)."""
    intent = _card_intent(result)
    if intent:
        _own_intent(record, intent, trades.recall_intent(intent), trades.intent_seconds_left(intent))


# -- showing a card ---------------------------------------------------------------

def _fallback_text(result: dict) -> str:
    """The card's text without the server's first-line "Model note", which
    assumes the card is drawn at the tool call (in Hermes it lands after the
    reply, or in the pane)."""
    lines = core.result_text(result).split("\n")
    if lines and lines[0].startswith("Model note:"):
        lines = lines[1:]
    return "\n".join(lines).strip()


def card_names() -> list[str]:
    return list(CARDS)


def _post_text(title: str, text: str) -> str:
    """What the chat shows where the card is not drawn (TUI, CLI, or the
    desktop half off): the title, a blank line and the card's text without
    control characters, cut at a line break to fit Hermes's limit."""
    heading = f"CoinFello {title}".strip()
    body = _CONTROL_RE.sub(" ", text or "").strip()
    full = f"{heading}\n\n{body}" if body else heading
    if len(full) <= POST_TEXT_MAX:
        return full
    room = full[: POST_TEXT_MAX - 1]
    cut = room.rfind("\n")
    if cut <= len(heading) + 1:  # one long line: no row to keep whole
        cut = len(room)
    return room[:cut].rstrip() + "…"


def _post_inline(record: dict, text: str) -> dict:
    """Post ``record`` into this turn's chat with Hermes's ``post_card``.

    Plain data back: Hermes's own answer, ``unavailable`` on a Hermes without
    the API, and ``unsupported`` when the call raises (``plugins.isolation:
    host``) or answers something unreadable.

    It must run on the tool handler's own thread: Hermes finds the chat from
    the session bound to the calling context, which a thread started here
    would not carry, so the post would be refused as ``no_conversation``.
    """
    if _poster is None:
        return {"ok": False, "error": "unavailable"}
    card = {
        "id": record["id"],
        "text": _post_text(str(record.get("title") or ""), text),
        "directive": {"name": INLINE_DIRECTIVE, "attrs": {"id": record["id"]}},
    }
    try:
        answer = _poster(card)
    except Exception as exc:
        # The class only: Hermes's message may quote the card's text.
        log.debug("post_card raised %s; the card goes to the pane", type(exc).__name__)
        return {"ok": False, "error": "unsupported"}
    return answer if isinstance(answer, dict) else {"ok": False, "error": "unsupported"}


def _placement(answer: dict) -> dict:
    """Where the card is, from ``post_card``'s answer.

    Accepted (queued, or the duplicate receipt of a retry) is in the chat. An
    uncertain answer may still land after the reply, so it gets no pane copy
    either. Anything else, an unknown code included, goes to the pane."""
    status = answer.get("status")
    if answer.get("ok") is True:
        if status in ("queued", "duplicate"):
            return {"placement": "chat", "posted": status}
        return {"placement": "chat", "posted": "uncertain"}
    if answer.get("certain") is False:
        return {"placement": "chat", "posted": "uncertain"}
    code = answer.get("error")
    if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
        code = "unknown"
    return {"placement": "pane", "pane_reason": code}


def _pane_note(code: str) -> str:
    return PANE_NOTE.format(reason=PANE_REASONS.get(code) or f"Hermes refused it: {code}")


def _note(where: dict) -> str:
    if where["placement"] == "pane":
        return _pane_note(where["pane_reason"])
    if where["posted"] == "uncertain":
        return UNCERTAIN_NOTE
    return CHAT_NOTE


def _has_deposit_rows(shown: dict) -> bool:
    """Whether the yield card just shown offers a Deposit on any row (a
    server whose yield card opens the earn deposit card in place)."""
    try:
        rows = _structured(get_card(shown.get("card_id")).get("result")).get("rows")
    except CardRefused:
        return False
    return any(isinstance(row, dict) and row.get("depositable") is True for row in rows or [])


def _earn_on_desktop(arguments: Any, *, session_id: str) -> dict | None:
    """``earn_deposit`` on Hermes desktop. With the server's Earn embed: the
    pane's Earn view (CoinFello's real Earn UI; no typed yield id). Without
    it: the read-only yield card, when the arguments can fill it. None means
    neither applies, so the earn_deposit card is shown as before."""
    if core.embeds_earn():
        return earn.open_from_model(arguments, session_id=session_id)
    chosen = earn.preselect(arguments)
    yield_args = dict(arguments) if isinstance(arguments, dict) else {}
    if chosen.get("token"):
        yield_args.setdefault("token", chosen["token"])
    if chosen.get("chain_id"):
        yield_args.setdefault("chain_ids", [chosen["chain_id"]])
    kind = CARDS["yield"]
    if (not core.supports(kind.tool) or core.card_resource_uri(kind.tool) != kind.uri
            or _missing_required(kind.tool, tool_arguments(kind.tool, yield_args))):
        return None
    shown = show_card("yield", yield_args, session_id=session_id, surface="desktop")
    fallback = earn.EARN_DEPOSIT_ROWS_NOTE if _has_deposit_rows(shown) else earn.EARN_FALLBACK_NOTE
    where = earn.WHERE_CHAT if shown["placement"] == "chat" else earn.WHERE_PANE
    shown["note"] = shown["note"] + " " + fallback.format(where=where, url=core.app_url("/earn"))
    shown["earn_view"] = False
    return shown


def show_card(card: Any, arguments: Any = None, *, session_id: str = "", surface: str | None = None) -> dict:
    """Call ``show_<card>_card``; on desktop, store it and post it into the
    chat, or hand it to the pane when Hermes cannot post it. Desktop without
    the desktop half gets the card's text, like every other surface: nothing
    there could draw it.

    ``earn_deposit`` on desktop opens the pane's Earn view instead, when the
    server has it (see ``_earn_on_desktop``)."""
    name = str(card or "").strip().lower().replace("-", "_")
    kind = CARDS.get(name)
    if kind is None:
        raise ValueError(f"unknown card {card!r}: one of {', '.join(CARDS)}")
    surface = session_surface() if surface is None else surface
    drawn = surface == "desktop" and desktop_loaded()
    if name == "earn_deposit" and drawn:
        routed = _earn_on_desktop(arguments, session_id=session_id)
        if routed is not None:
            return routed
    if not core.supports(kind.tool):
        raise RuntimeError(
            f"This CoinFello server has no {name} card yet ({kind.tool}). Use the "
            "matching coinfello_* read instead."
        )
    declared = core.card_resource_uri(kind.tool)
    if declared != kind.uri:
        raise RuntimeError(
            f"{kind.tool} renders {declared or 'no card'}, not {kind.uri}; this "
            "plugin only draws the CoinFello cards it knows."
        )
    args = tool_arguments(kind.tool, arguments)
    missing = _missing_required(kind.tool, args)
    if missing:
        shape = json.dumps({"card": name, "arguments": {key: "..." for key in missing}})
        raise ValueError(
            f"The {name} card needs {', '.join(missing)}, inside `arguments`: "
            f"call coinfello_show_card as {shape}."
        )
    result = strip_secrets(core.call_result(kind.tool, args))
    text = _fallback_text(result)
    if result.get("isError"):
        raise core.ToolError(text or f"{kind.tool} failed without detail")

    if not drawn:
        return {
            "ok": True,
            "card": name,
            "placement": "none",
            "text": text,
            "note": DESKTOP_OFF_NOTE if surface == "desktop" else NO_CARD_NOTE.format(surface=surface or "unknown"),
        }
    # Saved before the post: the chat's row may fetch this record as soon as
    # Hermes takes it. Marked as posting until Hermes answers (up to 30 s), so
    # the pane does not list it in the meantime and the dashboard's copy
    # reads the placement written below.
    record = save_card({
        "id": secrets.token_hex(16),
        "card": name,
        "title": kind.title,
        "uri": kind.uri,
        "tool": kind.tool,
        "args": args,
        "result": result,
        "session_id": str(session_id or ""),
        "intents": {},
        "created_at": time.time(),
        "placement": POSTING,
    })
    _own_card_intent(record, result)
    save_card(record)
    _prune()
    where = _placement(_post_inline(record, text))
    record["placement"] = where["placement"]
    save_card(record)
    if where["placement"] == "pane":
        _announce(record["id"])
    return {
        "ok": True,
        "card": name,
        "card_id": record["id"],
        **where,
        "text": text,
        "note": _note(where),
    }


# -- the card document ------------------------------------------------------------

def card_csp(resource_meta: Any) -> str:
    """The frame's Content-Security-Policy, from the resource's ``_meta.ui.csp``.

    Only ``resourceDomains`` (https origins) is honored, for styles and fonts.
    ``connectDomains`` and ``frameDomains`` are ignored: a card reaches the
    server only through the host bridge, and never frames anything.
    """
    meta = resource_meta if isinstance(resource_meta, dict) else {}
    ui = meta.get("ui") if isinstance(meta.get("ui"), dict) else {}
    csp = ui.get("csp") if isinstance(ui.get("csp"), dict) else {}
    domains = [
        domain for domain in (csp.get("resourceDomains") or [])
        if isinstance(domain, str) and _ORIGIN_RE.match(domain)
    ]
    sources = " ".join(dict.fromkeys(domains))
    return "; ".join([
        "default-src 'none'",
        "script-src 'unsafe-inline'",
        f"style-src 'unsafe-inline' {sources}".strip(),
        f"font-src {sources}" if sources else "font-src 'none'",
        "img-src data:",
        "connect-src 'none'",
        "frame-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
    ])


def prepare_html(document: str, csp: str, theme: str = "") -> str:
    """The card's HTML with the CSP as the first element of <head>, and the
    host theme on <html> (so the first paint already matches)."""
    head = _HEAD_RE.match(document or "")
    if head is None:
        raise core.MCPError("the card document does not open with <head>; not rendering it")
    policy = f'<meta http-equiv="Content-Security-Policy" content="{html_lib.escape(csp, quote=True)}">'
    document = document[: head.end()] + policy + document[head.end():]
    if theme in ("light", "dark"):
        document = _HTML_TAG_RE.sub(
            lambda tag: _THEME_ATTR_RE.sub("", tag.group(0))[:-1] + f' data-theme="{theme}">',
            document,
            count=1,
        )
    return document


def _resource(uri: str) -> dict:
    key = (core.mcp_url(), uri)
    with _lock:
        cached = _html.get(key)
    if cached and time.monotonic() - cached[0] < HTML_TTL_SECONDS:
        return cached[1]
    resource = core.read_card_resource(uri)
    with _lock:
        _html[key] = (time.monotonic(), resource)
    return resource


def card_document(card_id: str, theme: str = "") -> dict:
    """Everything the pane needs to mount a card: a ready ``data:`` document,
    the tool input and the raw tool result, and what it may relay."""
    record = get_card(card_id)
    kind = _kind(record)
    if kind is None:
        raise CardRefused("This plugin does not draw that card.")
    resource = _resource(record["uri"])
    document = prepare_html(resource["text"], card_csp(resource.get("_meta")), theme)
    ui = (resource.get("_meta") or {}).get("ui") or {}
    return {
        "ok": True,
        "id": record["id"],
        "card": record.get("card"),
        "title": record.get("title"),
        "uri": record["uri"],
        "src": "data:text/html;base64," + base64.b64encode(document.encode("utf-8")).decode("ascii"),
        "tool_input": {"arguments": record.get("args") or {}},
        "tool_result": record.get("result") or {},
        "relay": sorted(kind.relay | ALWAYS_RELAYED | {kind.tool}),
        "confirm": sorted(kind.confirm),
        "prefers_border": bool(ui.get("prefersBorder")) if isinstance(ui, dict) else False,
        "created_at": record.get("created_at"),
    }


# -- the bridge: relayed calls ----------------------------------------------------

def relay_decision(record: dict, tool: str) -> str:
    """``relay``, ``confirm`` (needs the human first) or ``deny``."""
    tool = str(tool or "")
    kind = _kind(record)
    if kind is None or tool in NEVER_RELAYED or tool.startswith("privy_"):
        return "deny"
    if tool in kind.confirm:
        return "confirm"
    if tool == kind.tool or tool in kind.relay or tool in ALWAYS_RELAYED:
        return "relay"
    if kind.tool == "show_error_card" and tool in RETRYABLE_TOOLS \
            and _structured(record.get("result")).get("retryTool") == tool:
        return "relay"
    return "deny"


def _rate_check(card_id: str) -> None:
    now = time.monotonic()
    with _lock:
        recent = [t for t in _calls.get(card_id, []) if now - t < 60]
        if len(recent) >= CALLS_PER_MINUTE:
            _calls[card_id] = recent
            raise CardRefused("Too many requests from this card. Wait a minute.")
        recent.append(now)
        _calls[card_id] = recent


def _own_prepared(record: dict, result: dict) -> None:
    """A quote this card asked for: its intent is now the card's, with the
    SERVER's summary cached for the confirmation (as coinfello_prepare_* does)."""
    if result.get("isError"):
        return
    payload = _payload(result)
    intent = payload.get("intentId")
    if not isinstance(intent, str) or not intent:
        return
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    try:
        seconds = float(payload.get("expiresInSeconds")) - 10.0
    except (TypeError, ValueError):
        seconds = float(trades.INTENT_TTL_FALLBACK_SECONDS)
    _own_intent(record, intent, summary, min(seconds, float(trades.INTENT_TTL_FALLBACK_SECONDS)))


def card_call(card_id: str, tool: str, arguments: Any = None) -> dict:
    """One ``tools/call`` from a card. A confirm-gated tool is NOT run: the
    answer is the confirmation for the pane to show."""
    record = get_card(card_id)
    tool = str(tool or "").strip()
    decision = relay_decision(record, tool)
    if decision == "deny":
        raise CardRefused(f"{tool or 'That tool'} is not available from this card in Hermes.")
    _rate_check(record["id"])
    arguments = strip_secrets(arguments) if isinstance(arguments, dict) else {}
    if decision == "confirm":
        return {"ok": True, "confirm": _confirmation(record, tool, arguments)}

    args = _plain_amount(tool_arguments(tool, arguments))
    if tool.startswith("prepare_"):
        result = core.trading_call_result(tool, args)
    else:
        result = core.call_result(tool, args)
    result = strip_secrets(result)
    if tool.startswith("prepare_"):
        _own_prepared(record, result)
    kind = _kind(record)
    if kind is not None and tool == kind.tool and not result.get("isError"):
        record["result"] = result
        record["args"] = args
        _own_card_intent(record, result)
    save_card(record)
    return {"ok": True, "result": result}


def _label(key: str) -> str:
    spaced = re.sub(r"(?<=[a-z0-9])([A-Z])", r" \1", key).replace("_", " ")
    return spaced[:1].upper() + spaced[1:].lower()


def summary_rows(summary: dict) -> list[list[str]]:
    """The summary's plain fields as label/value rows (nested parts are in
    the description)."""
    rows = []
    for key, value in summary.items():
        if key == "kind" or isinstance(value, (dict, list)) or value in (None, ""):
            continue
        rows.append([_label(key), str(value)])
    return rows[:12]


def describe_summary(summary: dict) -> str:
    if summary.get("kind") in ("send", "swap", "bridge", "turn"):
        return trades.describe(summary)
    kind = str(summary.get("kind") or "action").replace("_", " ")
    return f"Run this {kind} from your CoinFello Wallet via Privy, exactly as prepared."


def _automation(record: dict, trigger_id: str) -> dict | None:
    for row in _structured(record.get("result")).get("rows") or []:
        if isinstance(row, dict) and row.get("id") == trigger_id:
            return row
    return None


def _owned_intent(record: dict, intent: str) -> dict:
    """This card's live, confirmable intent, or CardRefused."""
    owned = (record.get("intents") or {}).get(intent)
    if not intent or owned is None:
        raise CardRefused("This card did not prepare that trade. Nothing was sent.")
    if not isinstance(owned.get("summary"), dict):
        raise CardRefused("That quote was not prepared in Hermes. Get a fresh one on the card; nothing was sent.")
    if float(owned.get("expires_at") or 0) <= time.time():
        raise CardRefused("That quote expired. Get a fresh one on the card; nothing was sent.")
    return owned


def _confirmation(record: dict, tool: str, arguments: dict) -> dict:
    if tool == "execute_intent":
        intent = str(arguments.get("intent_id") or "").strip()
        owned = _owned_intent(record, intent)
        confirm = {
            "title": "Confirm on-chain",
            "description": describe_summary(owned["summary"]),
            "rows": summary_rows(owned["summary"]),
            "expires_in_seconds": max(1, int(owned["expires_at"] - time.time())),
            "arguments": {"intent_id": intent},
        }
    else:  # cancel_automation
        trigger = str(arguments.get("trigger_id") or "").strip()
        row = _automation(record, trigger)
        if row is None:
            raise CardRefused("This card did not list that automation.")
        confirm = {
            "title": "Cancel automation",
            "description": (
                f"Cancel \"{row.get('name') or trigger}\". It stops for good; "
                "it cannot be resumed from Hermes or the card."
            ),
            "rows": [[label, str(row[key])] for label, key in (("Automation", "name"), ("What it does", "summary"))
                     if row.get(key)],
            "expires_in_seconds": CONFIRM_TTL_SECONDS,
            "arguments": {"trigger_id": trigger},
        }
    confirm_id = secrets.token_urlsafe(16)
    with _lock:
        now = time.monotonic()
        for key in [k for k, v in _confirms.items() if v["expires"] < now]:
            del _confirms[key]
        _confirms[confirm_id] = {
            "card_id": record["id"], "tool": tool, "arguments": confirm["arguments"],
            "expires": now + CONFIRM_TTL_SECONDS,
        }
    return {"confirm_id": confirm_id, "tool": tool, **{k: v for k, v in confirm.items() if k != "arguments"}}


def card_execute(card_id: str, confirm_id: str) -> dict:
    """Run a confirmation the human just accepted in the pane, once."""
    with _lock:
        pending = _confirms.pop(str(confirm_id or ""), None)
    if pending is None or pending["card_id"] != card_id or pending["expires"] < time.monotonic():
        raise CardRefused("This confirmation expired. Nothing was sent.")
    record = get_card(card_id)
    tool, arguments = pending["tool"], pending["arguments"]
    if relay_decision(record, tool) != "confirm":
        raise CardRefused(f"{tool} is not available from this card in Hermes.")
    if tool == "execute_intent":
        intent = arguments["intent_id"]
        _owned_intent(record, intent)
        # Single use, like coinfello_execute: gone before the call goes out.
        with _lock:
            record["intents"].pop(intent, None)
        save_card(record)
        trades.forget_intent(intent)
        result = core.trading_call_result("execute_intent", arguments, timeout=180.0)
    else:
        if _automation(record, arguments["trigger_id"]) is None:
            raise CardRefused("This card did not list that automation.")
        result = core.call_result(tool, arguments)
    return {"ok": True, "tool": tool, "result": strip_secrets(result)}


def reset_for_tests() -> None:
    with _lock:
        _cards.clear()
        _calls.clear()
        _confirms.clear()
        _html.clear()
