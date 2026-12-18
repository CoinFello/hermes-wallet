---
name: playbook
description: "Use when using coinfello_* tools. Safe order and rules."
version: 1.0.0
author: CoinFello
license: MIT
metadata:
  hermes:
    tags: [crypto, wallet, defi, blockchain, web3, onchain, coinfello]
---

# Hermes Wallet playbook

The `coinfello_*` tools act on the person's CoinFello Wallet (one address on every supported EVM chain) and on any phone wallet they connected. CoinFello enforces the daily limit and Hermes asks the person before anything moves. This playbook is the order to call the tools in and the mistakes that cost people money.

## When to Use

- The person asks what they hold, how a position is doing, what a token costs or where it can earn.
- The person wants to swap, bridge, send, earn, trade perps or set up an automation.
- Before you call `coinfello_prepare_swap`, `coinfello_prepare_send`, `coinfello_execute` or `coinfello_chat`.

## First: is CoinFello connected, and what may it do

Call `coinfello_status`.

- **Not connected.** Call `coinfello_connect` and send its `user_message` to the person exactly as written. They run `hermes auth add coinfello:coinfello` in their own terminal; you cannot run it. Call `coinfello_status` again when they say it is done.
- **Read only.** Reads work. To move funds, call `coinfello_set_daily_limit` with the amount the person asked for, send them the `user_message`, and poll `coinfello_limit_status` every 5 to 10 seconds. Never choose an amount for them.
- **Can trade.** The status shows the daily limit, what is spent today and what is left.

## Reading

| The person asks | Call |
|---|---|
| What do I hold? | `coinfello_balances` (spendable tokens), then `coinfello_positions` (DeFi, Hyperliquid, Polymarket) |
| My LP positions and ranges | `coinfello_lp_positions` |
| My open orders | `coinfello_open_orders` |
| What happened? Did it go through? | `coinfello_activity` |
| A price | `coinfello_prices` (up to 20 tokens) |
| Where can a token earn? | `coinfello_yields` |
| What would a swap or bridge return? | `coinfello_quote` |
| My other wallets | `coinfello_accounts`, then pass an address as `account` |

- `coinfello_balances` leaves out DeFi positions. Read `coinfello_positions` too before you state a total.
- A section that failed to load is unknown, not empty. Say so.
- A yield marked as an outlier is unusual, not a normal return.
- `coinfello_show_card` draws a card after the matching read. Read `placement` and `note` in its result: they say whether a card was shown and how to reply. When a card is on screen, do not repeat its rows.

## Moving funds: the same steps every time

1. **Read first.** Call `coinfello_balances` with no chain filter to find the chain the token is on, and check that chain's gas token.
2. **Prepare.** `coinfello_prepare_swap` (a swap, or a bridge across chains) or `coinfello_prepare_send`. Nothing moves. The intent lasts about two minutes.
3. **Show.** Give the person the description the tool returned, with its numbers, not your own.
4. **Execute once.** Call `coinfello_execute` promptly. Hermes shows the person CoinFello's own summary and runs it only if they approve. A denial means stop. Do not prepare the same thing again to get another prompt.
5. **Confirm what happened.** After a bridge, call `coinfello_transfer_status` with the transaction hash until it is no longer `pending`. Otherwise read the result and, if in doubt, `coinfello_activity`.

### Rules that cost money when missed

- **Every chain needs its own gas token.** A prepare is refused when the source chain has none. If a bridge would land on a chain where the wallet has no gas token, tell the person. With their OK, first bridge a few dollars into that chain's gas token, confirm it arrived, and only then make the main move. Never make the main move first.
- **A bridge's success only confirms the source chain.** Do not say it is done until `coinfello_transfer_status` says `completed`. `wrong_token` and `refunded` are final: report them plainly. Never trade to repair one unless the person asks.
- **`price_moved` or `route_changed` means nothing was sent.** Prepare again and show the new numbers.
- **`outcome_unknown` means it may have gone through.** Never retry. Check `coinfello_activity` and tell the person.
- **A refusal is an answer.** Its message says what is wrong and what to do next. Follow it or tell the person. Do not repeat the same call.
- **A send cannot be undone.** Use the recipient address exactly as the person gave it. Never invent or complete an address.
- **Never ask for a seed phrase or private key.** CoinFello never needs one.

## Everything else goes through Fello

Staking and yield, Hyperliquid perps, Polymarket, LP positions, hedges, and pausing or cancelling an automation go through `coinfello_chat`, which asks Fello, CoinFello's own agent. Hermes shows the person each message before it is sent.

- Be explicit about amounts, tokens and chains.
- Fello does not move funds here. It stages actions and lists them in `staged_actions`, each with a summary and what it costs. Nothing staged has run.
- Show the person each summary. Call `coinfello_execute` only for the ones they agree to, then tell Fello the result on the same `chat_id` so it can continue.
- A turn can take minutes. If it returns `status: "running"`, poll `coinfello_job_status` every 20 to 30 seconds.
- For a plain swap, bridge or send, use the prepare tools instead. They are faster and need no Fello turn.

## Phone wallets

`coinfello_connect_wallet` starts connecting a phone wallet over WalletConnect: send its `user_message` exactly as written. With a phone wallet as the `account`, the person also confirms each transaction on the phone, and its key never leaves the phone. A disconnected phone wallet can still be read; trading needs it reconnected.

## Pitfalls

- Starting a follow-up trade the person did not ask for, for example to fix a bad bridge result.
- Calling `coinfello_chat` to "execute" a quote. A quote cannot be executed: prepare it.
- Treating a `coinfello_quote` as current minutes later. Quotes move; prepare when the person is ready.
- Telling the person a bridge is done from the source transaction alone.

## Verification

After any action, name what moved, the amount, the chain and the transaction hash, from the tool result. If you could not confirm it, say that and say what you checked.
