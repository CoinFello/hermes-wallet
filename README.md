# Hermes Wallet by CoinFello

![Hermes Wallet by CoinFello](docs/banner.png)

**All of DeFi. One conversation.** Swap, bridge, lend, LP, trade perps, farm
yield, run strategies on a schedule. Hermes Wallet by CoinFello makes your
agent the only DeFi interface you need: tell it what you want and it executes
or automates it from your own wallet, inside a daily limit you set.

You don't need a dozen tabs, a bookmark for every protocol and a prayer that
the front end is still the real one. Tell your agent what you want. It finds
the protocol, the chain and the route, shows you exactly what will happen,
and does it from your own wallet. Want it every Monday, or only when ETH dips
under $3k? Say that instead, and it keeps running after you close the chat.

CoinFello is built by jacobc.eth, who was Lead Managing Director at MetaMask
before he started CoinFello. That background shows in the parts you hope you
never need, like the limits and the approvals.

## Limits the wallet enforces

A rule in a system prompt isn't a limit. The wallet has to enforce it.

You give your agent a daily spending limit, and CoinFello checks it on every
trade, so the agent can't go past it whatever it was told. Lowering the limit
takes effect right away. Raising it needs you to approve the change in your
browser. Hermes also asks before every step (unless you've turned approvals
off), and the prompt shows CoinFello's own summary of it instead of whatever
the model wrote.

## Take it with you

The wallet belongs to your CoinFello account, so it isn't stuck in Hermes.
Sign in at coinfello.com and the same balances, positions and history are
there. You can revoke the agent's access from CoinFello at any time and it
ends right away.

## Recommended models

Onchain actions need a model that gets amounts, chains and multi-step plans
right. CoinFello recommends the flagships: Claude Opus 5 and later (and the
Fable and Mythos lines), GPT-6 Astra, Grok 4.6 and later, and Gemini 3 Pro
and later. On any other model (GLM, Kimi, DeepSeek, Qwen, smaller tiers)
the plugin warns but never blocks:

- the agent passes a one-time notice on to you, the first time it uses
  CoinFello in a chat;
- every approval prompt for a trade or a staged action carries a warning
  line, so you see it even if the agent doesn't relay it;
- the pane shows a notice while your latest chat runs on such a model.

Switch with `/model` and the warnings stop on the next turn. The plugin
learns the model from Hermes's `pre_llm_call` hook, which it only observes:
it adds nothing to the conversation and never blocks a turn.

## How it connects

The plugin talks to CoinFello's MCP server. Sign-in is Hermes's own OAuth:
CoinFello is declared under `oauth:` in `plugin.yaml`, you run
`hermes auth add coinfello:coinfello` once, and Hermes stores, refreshes and
attaches the grant. The plugin never sees a token. The agent gets fast reads
over your wallet (balances, positions, LP ranges, open orders, activity,
prices, yields, quotes) and Fello, CoinFello's DeFi agent, for everything
else. The desktop pane shows the wallet, and on Hermes desktop the cards the
agent shows appear right in the chat.

## What you get

**27 agent tools** (toolset `coinfello`):

| Tool | What it does |
|---|---|
| `coinfello_status` | Connection state, wallet (funding) address, expiry |
| `coinfello_connect` | Tells you the one command to sign in (`hermes auth add coinfello:coinfello`); the agent cannot run it |
| `coinfello_disconnect` | Revoke the session now |
| `coinfello_chat` | Ask Fello to do something; it stages fund-moving actions for `coinfello_execute` (each message needs your approval) |
| `coinfello_job_status` | Poll a running Fello turn (its reply lists staged actions too) |
| `coinfello_balances` / `_positions` / `_lp_positions` / `_open_orders` / `_activity` | Wallet reads |
| `coinfello_quote` | Swap/bridge quote, for comparing (executes nothing, not executable by reference) |
| `coinfello_prepare_swap` / `coinfello_prepare_send` | Validate, price and hold a trade as a 2-minute single-use intent (executes nothing) |
| `coinfello_execute` | Run a prepared intent or a staged Fello action, only after you approve its summary in Hermes |
| `coinfello_transfer_status` | What a swap/bridge actually delivered: completed, wrong_token, refunded, failed |
| `coinfello_yields` / `_prices` | Market reads |
| `coinfello_show_card` | Show a live CoinFello card: posted in the chat on Hermes desktop (in the pane when Hermes cannot post it); other surfaces, and desktop with the desktop half off, get its text |
| `coinfello_set_daily_limit` / `_limit_status` | Lower the daily limit, or ask the human to approve a raise |
| `coinfello_accounts` | List your CoinFello wallets and which one is active (read-only) |
| `coinfello_connect_wallet` | Start connecting a phone wallet over WalletConnect (pairing only) |
| `coinfello_ledger_accounts` | List your Ledger's first accounts with what each holds, so you can tell them apart and pick one |
| `coinfello_ledger_connect` / `_ledger_status` | Connect a Ledger account, optionally with a nickname (you confirm the address on the device); list connected accounts and check the Ledger is plugged in with the Ethereum app open |
| `coinfello_ledger_prepare_send` / `_ledger_send` | Send ETH or USDC from your Ledger's own address: approved in Hermes, then confirmed on the device |

**Optional price check.** When someone asks to compare on Bitpont,
`coinfello_quote` accepts `compare_on_bitpont: true` with token contract
addresses. It can return a separate `comparison.url` for
[USDT to USDC on Ethereum](https://www.bitpont.com/swap/ethereum/usdt/usdc/)
or native USDC from Arbitrum to Base or Base to Ethereum. Symbols alone
are ambiguous. The plugin makes no request to Bitpont. The person opens
the page and enters the amount to compare minimum received, gas and any
extra source fee. Bitpont can charge fees. CoinFello's approvals and
tracking do not cover trades on that site.

**One skill**, `coinfello:playbook`: the order to call these tools in and the
mistakes that cost people money (gas on every chain, a bridge that only
confirmed its source chain, a result that must not be retried). Hermes loads
it when a task calls for it. A test fails if it names a tool the plugin does
not register.

**Desktop pane** (desktop half of the same package):

![Wallet pane: portfolio by network](docs/pane-home.png)
![Activity: every transaction, failed ones included](docs/pane-activity.png)
![Settings: the agent's daily spending limit](docs/pane-settings.png)

Screenshots use demo data.

- **Sign in**: shows the `hermes auth add coinfello:coinfello` command with a
  copy button, and picks the sign-in up on its own once you have approved it
  in your browser.
- **CoinFello Wallet via Privy**: address with copy button and a scannable QR
  to fund it (same address on every EVM network).
- **Phone wallets and modes** (on CoinFello servers with accounts): connect
  a phone wallet with WalletConnect, pick the active wallet in the header, and
  set each wallet's mode (see "Wallets, modes and phone wallets" below).
- **Portfolio**: total value with its 24h move, balances grouped per network
  with token logos, using the same rules as the web Portfolio view
  (`coinfello_portfolio.py` names the web function each rule is ported from).
- **Full portfolio** and **Strategies** open CoinFello's own views in Hermes
  tabs; **Activity** lists every transaction, failed ones included.
- **Settings**: the agent's daily spending limit, your account and sign-out,
  and appearance.
- **Cards** the agent shows appear in the chat. If Hermes cannot post a
  card in the chat, it appears at the top of the pane instead (see below).
- Statusbar connection chip.

## Install

From the Hermes plugin catalog:

```bash
hermes plugins install hermes-wallet
```

It asks for `COINFELLO_OAUTH_CLIENT_ID`: type `coinfello-hermes`
(CoinFello's public sign-in id, not a secret).

From source:

```bash
git clone https://github.com/CoinFello/hermes-wallet.git
cd hermes-wallet
./install.sh                       # copies the plugin into ~/.hermes/plugins/coinfello
hermes plugins enable coinfello    # admits it AND installs its Python deps
```

`./install.sh` sets CoinFello's sign-in id (`COINFELLO_OAUTH_CLIENT_ID`) when
`hermes` is on your PATH.

Restart Hermes. The agent tools appear as `coinfello_*`. The desktop pane
appears after **Reload desktop plugins** in the command palette (Ctrl+K, or
Cmd+K on macOS); the desktop half is opt-in and is listed under
Capabilities → Plugins.

Cards in the chat need Hermes 0.23.5 or newer and your consent: when you
install or enable the plugin, Hermes asks whether CoinFello may **post cards
in chats** (the `conversation.cards` capability). Allow it. A non-interactive
install does not grant it; `hermes plugins enable coinfello` asks again.
Check it with `hermes plugins capabilities coinfello`. Without it, cards
appear in the pane instead. The desktop half draws every card, in the chat
or the pane, so it has to be on too: while it is off, the agent gets each
card's full text instead, as on the CLI.

### Sign in

```bash
hermes auth add coinfello:coinfello
```

If Hermes says `COINFELLO_OAUTH_CLIENT_ID` is not set (you skipped the
question, installed from Hermes desktop, or Hermes was not on your PATH when
you ran `./install.sh`), or the browser says CoinFello does not know the
client, run
`hermes config set COINFELLO_OAUTH_CLIENT_ID coinfello-hermes` once and sign
in again.

`hermes auth add` opens CoinFello in your browser. Sign in, choose what the
agent may do (read only, or trade up to a daily limit), and approve. Hermes
then keeps the grant: it refreshes it before it expires, sends it only to
`app.coinfello.com`, and the plugin's requests go through Hermes's
`credentialed_provider_request`. Check it with
`hermes auth status coinfello:coinfello`. Hermes refuses `hermes auth add` from
an agent session, the messaging gateway or cron, so the agent can only tell you
the command (`coinfello_connect`), never run it.

The sign-in is an OAuth 2.1 authorization-code grant with PKCE against
CoinFello (`/api/auth/mcp/authorize`, `/api/auth/mcp/token`). Access tokens
last an hour; refresh tokens are single-use, and a grant ends 180 days after
you approve it.

## The pane

- **Header:** the CoinFello logo (wordmark follows your theme's text colour),
  connection state, and a **Settings** gear.
- **Home:** the active wallet's card (address + copy, portfolio total and
  24h change, Send / Swap / Earn / Receive, where Receive shows the funding
  QR, and **Full portfolio** / **Strategies** right under them). Below that,
  assets grouped by network and the wallet's activity.
  **Full portfolio** and **Strategies** open CoinFello's own views in Hermes
  tabs (main area) when the server offers them (`create_embed_token` with
  scope `portfolio` / `strategies`, both read-only, so read-only sessions can
  open them): they always show this plugin's account, with no browser,
  cookies or wallet extension involved. Strategies is for browsing the
  catalog, a strategy's details and what is running; to start one, ask the
  agent. On servers without a view, its pill says "Coming to Hermes soon"
  and opens nothing: the browser is not a fallback, because the web app
  reconnects extension wallets, which can sign in as a different account.
  A read-only session or a pending allowance change shows one notice that
  opens Settings.
- **Settings:** the trading allowance (daily limit, what's left in the last
  24 hours, change it without signing in again), the account and sign-out,
  **Appearance** (CoinFello colors), and the server in use.

The styling is one stylesheet scoped to `.cf`, injected at register and
removed on dispose. Surfaces, text, borders, fonts and gain/loss colours come
from the active Hermes theme (`--ui-*`, `--font-*`, `--ui-green`/`--ui-red`).
Buttons and highlights use the theme's accent (`--dt-primary`, the colour of
Hermes' own primary buttons) by default; **Settings > Appearance > CoinFello
colors** switches them to CoinFello's yellow (saved per app with
`ctx.storage`). CoinFello also contributes the logo, serif portfolio figures,
round token icons and rounded cards.

## Signing out

`coinfello_disconnect` (or **Sign out** in Settings) asks CoinFello to revoke
the grant, which ends it at once for every copy of its tokens. Run
`hermes auth logout coinfello:coinfello` to also remove it from Hermes. Turning
off automations for the CoinFello Wallet via Privy in the CoinFello app ends it too.

## Trading from the agent

1. `coinfello_prepare_swap` (or `_send`) asks the server to quote and validate
   the trade (balance, recipient, gas on the source chain) and to hold it as a
   single-use intent for two minutes. Nothing moves.
2. `coinfello_execute` runs it. Before it does, the plugin's `pre_tool_call`
   hook puts it through Hermes' approval prompt, showing the **server's**
   summary of that intent (cached at prepare time, never text the model
   wrote), e.g. *Bridge 0.004186 ETH on Ethereum Mainnet to at least 113.25
   POL on Polygon via layerswap*. Deny, and nothing is sent. The rule key is
   per intent, so an "always" answer never covers another trade.
3. The server executes exactly the prepared arguments: a price below the
   approved minimum (`price_moved`) or a different bridge than the approved
   one (`route_changed`) is refused before anything is broadcast.
4. A bridge's success only confirms the source chain. `coinfello_transfer_status`
   reads the bridge's delivery status and says what arrived: `wrong_token` (e.g. Across
   delivering WETH instead of native POL) and `refunded` are failures to
   report, not to repair with another trade.

`coinfello_chat` gets the same prompt for every message.

### Actions Fello stages

Everything else (staking and yield, Hyperliquid perps, Polymarket, LP
positions, hedges, pausing or cancelling an automation) goes through Fello.
On servers that offer it, `coinfello_chat` asks Fello to
**stage** those actions instead of running them:

1. The reply (from `coinfello_chat`, or `coinfello_job_status` for a long
   turn) lists `staged_actions`: an `intent_id`, the **server's** summary
   (built from the arguments, never from Fello's prose), its `effect`
   (`spend`, `returns`, `automation` or `other`), `usd` and `expires_at`
   (ten minutes). Nothing has run.
2. The plugin registers each one with that summary. The agent shows you the
   summaries and calls `coinfello_execute` with an `intent_id` you agreed to.
   Hermes' approval prompt shows the server's summary with what it costs,
   e.g. *Stake 0.5 ETH on Lido. Staged by Fello (enter_staking_yield). Spends
   ~$1,234.56, charged to the daily limit.* One rule key per intent, so an
   "always" answer never covers another action.
3. The result says which tool ran, its transaction hashes, and whether the
   outcome is unknown (may have gone through: never retry) or the wallet
   needs its automation permission. The agent then tells Fello the result on
   the same `chat_id` so it can continue a multi-step plan.

A spend CoinFello could not price (`usd: null`) is blocked before any prompt:
the server would refuse it. An `intent_id` that did not come from this Hermes
(a prepare or a staged reply) is refused outright, as before. Older servers
never see the `stage_actions` flag.

Approvals follow your Hermes settings: `--yolo` or **Approvals: off** skip
the prompt for these tools too, and non-interactive runs (cron, `-q`) are
refused unless you configured them to auto-approve.

Servers without `prepare_swap` (older CoinFello servers) cannot
prepare trades; `coinfello_transfer_status` then reads the bridge status
directly.

## Cards (MCP Apps)

CoinFello's MCP server ships its views as MCP App cards: `show_<card>_card`
tools whose `_meta.ui.resourceUri` names a `ui://coinfello/...` HTML
document. The agent shows one with `coinfello_show_card` (`portfolio`,
`status`, `quote`, `automations`, `needs_you`, `error`, `fund`, `yield`,
`lp_ranges`, `perp`, `send`, `dca`, `earn_deposit`, `spend_limit`; the
sign-in card is left out, the pane has its own sign-in).

1. The plugin calls the server's card tool with the stored session, sending
   only the arguments the tool's schema declares, never a session token.
2. On **Hermes desktop** (`ctx.session_surface() == "desktop"`), while the
   desktop half is loaded (see below), the raw result becomes a card record
   (memory and `<hermes home>/coinfello/cards/`, 0600, 24 hours), and the
   plugin posts it into the chat with Hermes's `ctx.post_card`: a card row
   holding a `coinfello-card` directive with the record's id, which the
   desktop half draws right after the agent's reply.
   The row's text (the card's title and text) is what other views of the
   chat, such as the TUI, show instead. When Hermes cannot post it (older
   than 0.23.5, no consent, or a refusal such as its rate limit of 6 cards a
   minute), the pane is told instead (`plugin.coinfello.card.shown`) and
   draws the card at its top. The result tells the agent which happened:
   `placement` is `chat` (with `posted`: `queued`, `duplicate`, or
   `uncertain` when Hermes could not confirm it, in which case nothing goes
   to the pane), `pane` (with `pane_reason`) or `none`. On every other
   surface (Telegram, CLI, ...), and on desktop while the desktop half is
   off, the agent gets the card's full text and no card is stored.
3. The card row, or the pane, fetches `/cards/{id}`: the card's HTML with a
   CSP meta tag and the theme injected, as a `data:` URL, plus the tool input
   and result. It mounts it in a `SandboxedFrame` (`allow-scripts` only:
   opaque origin, no storage, no popups) and answers the card's MCP Apps
   bridge. A row whose record is gone or past its 24 hours says so and asks
   for the card again.

Only the desktop half draws a card, and it is opt-in. Without it, a posted
card would be its row's plain text, cut at 2000 characters and with no
Confirm, and there would be no pane. So the desktop half tells the plugin's
backend it is loaded: `POST /desktop/loaded` with a random id for this load
when it registers and again every minute, and `POST /desktop/unloaded` when
Hermes disposes it (turned off, or reloaded). The backend keeps the last
report in `<hermes home>/coinfello/desktop.json` (0600: that id and the
backend's own clock time) and counts the desktop half as loaded for three
minutes after it. Only the load that reported last can clear it, so the old
load's goodbye in a reload cannot. Before the first report, or three
minutes after the last, a desktop chat gets the card's text like any other
surface. A record is written as `posting` until Hermes answers the post,
and the pane's side reads such a record again until it says `chat` or
`pane`, so a card that went to the pane is listed there.

What a card may call, checked in the desktop half and again in Python:

| Card | Relayed | Needs the human's Confirm on the card |
|---|---|---|
| every card | its own `show_*_card` (refresh), `whoami` | |
| quote | `prepare_swap`, `prepare_send`, `show_status_card` | `execute_intent` |
| send / dca | its `prepare_*`, `show_status_card` | `execute_intent` |
| spend_limit | `prepare_spend_limit` | `execute_intent` |
| yield | `show_earn_deposit_card`, `prepare_earn_deposit`, `show_status_card` | `execute_intent` |
| earn_deposit | `prepare_earn_deposit`, `show_yield_card`, `show_status_card` | `execute_intent` |
| automations | `pause_automation` | `cancel_automation` |
| error | its Retry tool, if on the server's retryable list (reads and quotes) | |

The yield and earn deposit cards are one flow in one frame: coinfello-web
builds both documents with both renderers, so a yield row's **Deposit**
calls `show_earn_deposit_card({yield_id})` and draws the result's
`structuredContent` in place, and the deposit card's **Browse yields** does
the same with `show_yield_card`. The desktop half relays these like any
`tools/call` and hands the raw result back; it does not mount a second card
or open the Earn view. The frame keeps the record and allowlist of the card
that was shown, which is why each one lists the other's show tool and the
deposit's prepare and confirm.

`show_status_card` (a read) is relayed from the cards that can end in
"outcome unknown" after `execute_intent`, for their **Check status** button.

`execute_intent` runs only for an intent this card produced and Hermes
prepared (the server's summary, kept with the card record, is what the
confirmation shows), once and before it expires.
`cancel_automation` runs only for an automation the card listed. Sign-out,
Fello, sign-in, embed tokens and daily-limit changes are
never relayed, nor is anything not in the table. Credential-like keys are
stripped from arguments and results in both directions.

The card's CSP: `default-src 'none'; script-src 'unsafe-inline'; style-src
'unsafe-inline' <resourceDomains>; font-src <resourceDomains>; img-src data:;
connect-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'`.

Cards need Hermes 0.22.3 or newer (`ctx.session_surface`); on older Hermes
the tool returns the card's text everywhere. Cards in the chat also need
Hermes 0.23.5 or newer (`ctx.post_card`, which Hermes marks experimental)
and the `conversation.cards` consent; otherwise they go to the pane. The
plugin does not advertise the MCP Apps extension to the server, so card
tools always answer with their full text plus `structuredContent`, on every
surface.

### Swap, Earn and Full portfolio: CoinFello's own UI in Hermes

The pane's **Swap** and **Earn** buttons host coinfello-web's `/embed/swap`
and `/embed/earn` (the app's real components) in a `SandboxedFrame`, and
**Full portfolio** docks `/embed/portfolio` in a main-area tab. One host
serves all three (`desktop/plugin.js`, the `embed-host` section): the frame
loads `<app><path>?theme=dark|light`, says `coinfello:embed-ready`, and gets
a 15-minute token minted for its scope (`POST /embed-token {scope}` ->
`create_embed_token`, never the session token) with a per-mount nonce. A
later token request must echo the nonce, and one within a minute of the
last token stops instead of looping on a dead session. Messages from any
window but the host's own frame are ignored; heights are clamped to
240-1200px.

- **Links**: the sandbox has no `allow-popups`, so an embed asks the pane
  with `coinfello:open-url`; only allowlisted https block explorers open, at
  most once a second. An embed that can do this says so in `embed-ready`
  (`features: ['open-url']`), and its own View button is the only one.
  For older embeds the pane adds one fallback View under the frame.
- **Results** arrive as `coinfello:swap-result` / `coinfello:earn-result`
  (the portfolio view has none). An Earn result says "nothing was sent" only
  for a cancel or failure with no transaction, and anything uncertain asks
  the person to check it.
- **Scopes**: swap needs trading access; Earn is always asked of the server
  (it may mint for browsing); portfolio is minted with a plain read call,
  only when the server's `scope` enum lists `portfolio`.

- **Earn preselects**: `&opportunity=<yield id>`, or `&token=<SYMBOL>&chain_id=<n>`,
  validated and percent-encoded by `coinfello_earn.frame_query`.
- **From the agent**: `coinfello_show_card` with `card="earn_deposit"` on
  Hermes desktop asks the pane to open the Earn view (with any preselect
  from its arguments) instead of the typed-yield-id card, and calls no
  CoinFello tool. The pane opens it only while it is mounted, so the result
  says `placement: "pane"` and `opened: false`, and the agent tells you to
  open the pane if you do not see it. Other surfaces keep the card's text.
  This reuses `coinfello_show_card` rather than adding a tool: it is where
  the agent already goes to deposit, and it keeps the desktop-or-text rule
  in one place. A yield card's Deposit is not this path: it stays in the
  card (see the table above).
- **Read-only sessions** may open Earn: the server decides whether to mint a
  token for browsing, and a refusal is shown in plain words.
- **Older servers** (no `scope` on `create_embed_token`, or one without
  `earn`): no Earn button, a one-line note, and `earn_deposit` on desktop
  shows the `yield` card when it has a token to show (otherwise the deposit
  card, as before). The agent's note says whether its rows offer Deposit.

## Wallets, modes and phone wallets

On CoinFello servers that offer accounts (`list_accounts`; the plugin
feature-detects it, and on older servers shows only the CoinFello wallet),
a CoinFello account can hold several wallets:

- **CoinFello Wallet via Privy**: the wallet CoinFello signs for.
- **Phone wallets** connected with WalletConnect (MetaMask, Rainbow, Trust,
  Coinbase Wallet, Rabby, Zerion, ...). In the pane: account menu > **Add
  wallet** > **Mobile wallet (WalletConnect)**, scan the code, approve the
  connection, then sign ONE message on the phone that links the wallet to your
  CoinFello account (it moves no funds and gives no spending permission). The
  agent can start the same flow (`coinfello_connect_wallet`), but nothing is
  linked without your phone.

Every wallet has a **mode**, set in the pane only (no agent tool can change
it): **Manual Mode** (nothing moves without your approval for that
transaction) or **Automation Mode** (your automations and strategies can run
on their own, within your daily limit; trades your agent proposes still ask
you first). Lowering to Manual applies at once; turning Automation on opens a
one-click approval in your browser. Phone wallets sign every transaction on
your phone, so they only support Manual Mode.

The header picks the **active wallet**; reads and trades use it, and the
agent's tools take an optional `account` to use another one
(`coinfello_accounts` lists them). Trading from a phone wallet: CoinFello
prepares and checks the trade, Hermes asks you to approve it ("You will
confirm N transaction(s) in <wallet> on your phone"), then each transaction is
sent to your phone with WalletConnect `eth_sendTransaction`, one at a time
(an approval must confirm on-chain before the swap is sent), and the hashes
are recorded with CoinFello. If you reject one on the phone or it times out
(5 minutes each), Hermes stops and says exactly what was and wasn't sent.

WalletConnect runs inside the Hermes gateway (`coinfello_wc/`, a vendored copy
of ApeWorX's [walletconnect-py](https://github.com/ApeWorX/walletconnect-py),
Apache-2.0, see `coinfello_wc/_vendor/NOTICE`). Its session keys are kept in
the plugin's private state (written 0600), and sessions survive a gateway
restart. The WalletConnect project id defaults to CoinFello's public one;
override it with the plugin setting `walletconnect_project_id`.

## Sending from a Ledger

A Ledger plugged in over USB can send from its own address, in Manual Mode
only. It is separate from your CoinFello account: the Ledger's address stays in
this plugin, balances are read from each chain's RPC, and CoinFello never sees
it. The daily limit does not apply; instead, nothing is sent unless you approve
it in Hermes **and** confirm it on the device.

1. Plug the Ledger in, unlock it and open the **Ethereum** app. Close Ledger
   Live, which holds the device while it is open.
2. In the pane: account menu > **Add wallet** > **Ledger (USB)** > **Find
   accounts**. It lists the Ledger's first accounts with what each holds,
   without asking anything on the device. Pick one; the Ledger shows its
   address to confirm. Or ask the agent ("show my Ledger accounts", "connect my
   Ledger account 0x..., call it Savings").
3. Pick the Ledger account in the account menu. The wallet card shows its
   balances, **Send** and **Receive**. Send offers only what the account holds;
   you see the recipient, amount and maximum network fee, confirm, then the
   Ledger shows the same send and you confirm it there. The agent does the
   same with `coinfello_ledger_prepare_send` and `coinfello_ledger_send`,
   behind Hermes' approval prompt.

Choosing a Ledger account in the menu is remembered in the pane only; it is
never sent to CoinFello as your active wallet. **Settings > Wallets** lists the
connected Ledger accounts; **Remove from Hermes** forgets one (nothing changes
on the device or on-chain).

Chains: Base, Base Sepolia and Sepolia. Tokens: ETH on each, and USDC on Base.
The Ledger can only show a token's name and amount for tokens Ledger has
signed (`ledger_tokens.json`), so any other token is refused rather than
blind-signed. Ledger signs no testnet tokens, so test ERC-20 sends on Base.

Each chain uses a public RPC by default. To use your own, set
`COINFELLO_RPC_URL_<chainId>` (for example `COINFELLO_RPC_URL_8453`) in
Hermes's env file.

All USB calls run on one dedicated thread: on macOS, hidapi is tied to one
thread's run loop, and calls from the gateway's changing request threads can
crash it.

## Security notes

- The plugin stores no credential and reads none: no `.env`, no `auth.json`.
  `install.sh` sets one non-secret line, `COINFELLO_OAUTH_CLIENT_ID`, through
  `hermes config set`; it never reads `.env`.
  Hermes holds the CoinFello OAuth grant and attaches it to the plugin's
  requests, only for `app.coinfello.com`. The grant can move funds within the
  daily limit you chose; revoke it with `coinfello_disconnect`, or in the
  CoinFello app (CoinFello Wallet via Privy), which ends it immediately.
- Stored by the plugin: non-secret state in Hermes's plugin store
  (`plugin-data/coinfello/state.json`): whether the last request was signed
  in, the wallet address, the access level and a pending limit change.
- **Daily spending limit**: a grant that can trade has one, and CoinFello's
  server enforces it on every trade, whatever the agent was told. Grants can
  also be read-only. The plugin and the agent can only lower the limit; a
  raise returns a link you approve in your browser, and you stay signed in.
- `coinfello_chat` asks Fello to read and plan. On current CoinFello servers
  (coinfello-web#1176 and later) a Fello turn over MCP cannot move funds: it
  tells the agent which trade to prepare, and the trade then goes through
  `prepare_*` and `coinfello_execute`. Hermes still asks you to approve each
  message, as a second guard for older servers where Fello could act.
- Unattended runs (cron, the messaging gateway): sign-in never waits on a
  person; without a grant every tool fails at once with the sign-in command.
  `coinfello_execute` and `coinfello_chat` need Hermes's approval prompt.
- `coinfello_execute` runs only intents this Hermes process prepared, once,
  after you approve the server's summary in Hermes.
- Fast reads (`get_*`) are read-only.
- The desktop half's loaded report (see Cards) keeps only a random id per
  load and the time, and only decides whether a card is drawn or the agent
  gets its text. It names no card, runs no tool and confirms nothing, so a
  forged one cannot move funds.
- Cards in the chat: Hermes saves each posted card's text (its title and the
  same text the agent already got as the tool result) in the chat's history.
  The model never sees that text; it sees only that CoinFello posted a card.
  The row's directive carries only the card record's id. Its text is the
  card's text (for a quote, its figures and intent id), which cannot run
  anything: a Confirm still needs the card's own confirmation. The record,
  with any quote the card can confirm, is kept in
  `<hermes home>/coinfello/cards/` (0600) for 24 hours, then deleted the next
  time CoinFello shows or lists a card.
- Phone wallets: CoinFello never holds their keys; the phone signs and sends
  every transaction. The WalletConnect session keys (which let this Hermes
  ask the phone to sign) are stored only in the plugin's private state
  (0600); disconnecting or removing the wallet in the pane ends the session.

## Privacy and usage data

The plugin sends no telemetry: no analytics SDK, no install id, no heartbeat
or other request made only to be counted. The desktop half's once-a-minute
"loaded" report (see Cards) goes only to the plugin's own backend in Hermes,
never to CoinFello.

It talks to CoinFello's MCP server (`https://app.coinfello.com/api/mcp`), and
while the desktop pane is open it refreshes status and balances every 30-60
seconds (every 5 seconds while it waits for you to sign in). Background work:
the pane's polling while open, and one background request to revoke the
grant when you sign out from the pane. Every request names the client in its `User-Agent`
(`coinfello-hermes-plugin/<version> (Hermes; ...)`). **CoinFello records usage
of its service on its servers**, under the
[CoinFello privacy policy](https://coinfello.com/privacy-policy): at most once a day
per signed-in session, an activity event with your CoinFello account id, the
session's CoinFello Wallet via Privy address, the session id, and the client name and
version. That is how CoinFello counts daily and monthly active users and
installs. Signing out ends the grant; the plugin keeps no other identifier.

Phone wallets: the plugin connects to the WalletConnect relay
(`relay.walletconnect.org`, end-to-end encrypted between Hermes and your
phone) with CoinFello's public project id, and checks transaction receipts on
public RPC endpoints (`*.publicnode.com` and each chain's public RPC).

Other network calls: token and network icons from MetaMask's icon service
(`static.cx.metamask.io`) and CoinFello's site, and block explorers you
choose to open. CoinFello's
cards (see Cards) load their fonts from Google Fonts (`fonts.googleapis.com`,
`fonts.gstatic.com`), the only outside hosts a card's CSP allows, so Google
sees your IP address and the font request when a card is drawn; cards have no
other network access.

## Development

```bash
uv run --no-project --with pytest --with fastapi --with httpx --with 'segno>=1.6,<2' \
  --with 'cryptography>=42,<52' --with 'websockets>=13,<17' pytest tests/
node --test tests/card_bridge.test.mjs   # the pane's card bridge (pytest runs it too when node is installed)
node --test tests/amount.test.mjs        # the pane's amount normalizer (likewise)
node --test tests/embed_host.test.mjs    # the pane's swap/Earn/portfolio embed host (likewise)
```

The test suite runs a local mock of the MCP streamable-HTTP transport, with
no network or real credentials involved.

### Layout

```
├── plugin.yaml            agent-plugin manifest (provides_tools)
├── pyproject.toml         Python deps (segno, hidapi + the WalletConnect client's), installed by Hermes plugin admission
├── __init__.py            register(ctx): registers the agent tools and the approval hook
├── coinfello_mcp.py       stdlib MCP streamable-HTTP client
├── coinfello_state.py     endpoint + non-secret pane state (no credentials)
├── coinfello_core.py      service layer (sign-in steps, reads, status)
├── coinfello_portfolio.py pane portfolio model, ported from the web Portfolio view
├── coinfello_tools.py     tool schemas + handlers
├── coinfello_trades.py    prepare/execute, the approval hook, transfer status
├── coinfello_cards.py     MCP App cards: show, card records, CSP, bridge allowlist
├── coinfello_earn.py      the Earn view: preselects, frame query, the agent's open request
├── coinfello_accounts.py  accounts, active account, modes, phone connect + phone execution
├── coinfello_wc/          WalletConnect manager (+ _vendor/walletconnect, Apache-2.0)
├── coinfello_ledger.py    Ledger over USB: APDUs, connect, prepare and send
├── coinfello_evm.py       chains, amounts, EIP-1559 encoding, keccak-256, JSON-RPC for Ledger sends
├── ledger_tokens.json     ERC-20 tokens a Ledger send may move, with Ledger's signed descriptors
├── dashboard/             web/desktop backend: FastAPI router at /api/plugins/coinfello/
├── desktop/plugin.js      desktop pane + statusbar chip + card frames
└── tests/                 mock-MCP test suite
```

### Roadmap

- **Tier 2**: MetaMask mobile via WalletConnect (QR pairing; transactions
  approved on-device).
- **Tier 3**: MetaMask browser extension embedded in the Hermes desktop app
  (extension-host pane; feasibility spike required).
