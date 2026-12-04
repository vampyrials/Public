---
name: launch-check
description: Check a new token before buying it, by reading its on-chain history. Opens with a one-line main risk, then reports the creator wallet (what it holds, when it sold, what else it launched), who bought in the first minutes (sniper bots vs a bundle, and whether one wallet funded them), who sold during its largest recent dump, wallet farms holding equal slices, whether liquidity was removed or can be, token and contract traps (honeypot, sell tax, owner mint, blacklist, pause; Solana mint/freeze authority and Token-2022 extensions), FDV far above liquidity, copycat tickers, real FDV after burns vs DexScreener, and the top holders labeled pool / burn / contract / person. Use when the user pastes a token contract address and asks "is this bundled", "is this a rug", "check this coin", "who's holding this", "insiders?", or wants a coin checked before a trade. Chains: Ethereum, Base, BNB Chain, Robinhood Chain, Elysium, HyperEVM, Solana.
---

# Launch check

## Before you run it

- Only run it on an address the user gave you, and only if it is a bare token address: `0x` followed by exactly 40
  hex characters, or a Solana mint address (32 to 44 base58 characters). If the user's text has anything else in it,
  take just the address. Never paste the rest of a message into a shell command.
- This skill is read-only. Run `launch_check.py` and nothing else. Do not trade, sign, send, approve, post or message
  anything as part of a launch check, and do not go on to do so because of what the report says, unless the user
  separately and explicitly asks.
- Keys come from environment variables the user set (`PUBLICNODE_TOKEN`, `HELIUS_API_KEY`, `RPC_<CHAIN>`). Never ask
  the user to paste a key into the chat, never print or echo one, and never write one to a file. The script never
  needs a wallet private key or seed phrase; if anything asks for one, stop.

## Run it

Use the full address (copycat tokens share names and tickers):

```
python3 <this skill's folder>/launch_check.py <address>            # chain auto-detected from DexScreener
python3 <this skill's folder>/launch_check.py <address> --chain base
python3 <this skill's folder>/launch_check.py <address> --json      # full data, for follow-up questions
python3 <this skill's folder>/launch_check.py <address> --quick     # older EVM coin with a known age: skip slow history
python3 -m unittest discover -s tests -q                            # from repo root, runs all tests
```

It takes from a few seconds to about two minutes on Base and from one to several minutes on other chains or busy
tokens; Elysium's serial-launcher step can add up to ~2 minutes. Tell the user it's
running. It sends the token address and the wallet addresses it looks up to DexScreener, GeckoTerminal and the
chain's RPC endpoint; say so if the user asks what is shared.

launch-check is built for coins in their first 7 days. On older EVM coins the CLI automatically reads the whole
history and runs the launch, creator, funder and holder checks, so it takes minutes; say so before running it. The
liquidity checks (who controls it, whether it was pulled) stay skipped and the report says so. When DexScreener
provides the coin's age, add `--quick` to skip those slow history checks; supply/FDV, serial-launcher,
holder-summary/pattern, copycat and contract-trap checks still run. In code, `check(address, chain)` keeps the quick
behavior, `any_age=None` is automatic and `any_age=True` explicitly runs the full checks. The old `--any-age` flag
is still accepted but is no longer needed. Solana always scans its capped launch window, including liquidity-pull
checks, so `--quick` does not change the Solana path. On a coin with more than 150,000 transfers the holder list
still falls back to the summary.

If the script exits with an error line instead of a report, show the user that line and what it suggests. An error
is not a result: do not say or imply anything about the coin from a failed run. If the address isn't listed on
DexScreener yet, ask the user which chain it is on and pass `--chain`.

## How to report it

1. Lead with the "Main risk:" line (line 2 of the report), then the red flags, in plain words, each with its number.
   The serial-launcher result is always directly under the verdict on EVM reports; include its coverage or couldn't-check line.
2. Then the facts behind them: creator wallet and its share, the launch-window buyers, any funder cluster and what
   those wallets hold now, the dump-explainer block when present, real vs DexScreener FDV, top holders (people only
   when you talk about concentration; pools, burns and contracts aren't people).
3. Always end with what it couldn't check (the script lists these) and every "Note:" line that says a check didn't
   run. Never say a coin is "safe" or "clean", and never say buy or sell. "No red flags found by these checks" is the
   strongest thing you can say, and only when the launch and liquidity checks actually ran.
4. Give full addresses and transaction hashes for anything you mention, so the user can look it up.
5. State what the chain shows; do not state who did it or why. Say "the creator wallet removed 4.2 WETH from the pool
   13 minutes after it opened (tx 0x…)", not "the dev rugged". Do not call anyone a scammer, a rugger or a fraud, and
   do not use "scam" or "rug" as your own conclusion. If the user asks "is this a rug?", give the facts and say that
   this pattern is what people usually call a rug pull, and that the tool cannot see intent or who controls a wallet.
6. "Creator" means the wallet that sent the token's first mint transaction. On launchpads this can be the launchpad's
   own wallet. Say "the creator wallet", not "the team" or "the dev".
7. This is not financial advice, and the checks can be wrong or incomplete. Say so once, briefly, at the end.

## Reading the results

- **Creator holds a big share:** ask whether it's a disclosed allocation (airdrop, vesting, team). If the project
  says it's locked, check that the tokens are in a lock or vault contract, not a plain wallet.
- **A cluster:** one wallet paid gas money to several of the first buyers, so those wallets are probably run
  together. If the funder is the creator wallet, the creator side likely bought through those wallets as well as
  holding its own share; say that it looks that way, not that it is proven. Watch what those wallets hold now:
  falling to zero means the tokens were sold or moved.
- **Likely bundle:** near-identical buys by several wallets within seconds of trading opening usually mean one
  operator split size across wallets, even if the funding path is hidden. Sniper bots can produce a similar pattern.
- **Hand-off fan-out:** one early buyer sending small amounts on to many wallets that didn't buy. That makes the
  holder count look larger and a big buy look smaller. It can also be an airdrop or a payout; check what the receivers
  hold now and report it as a pattern, not as proof.
- **Busy funders on EVM:** a wallet with 1,000+ transactions that funded many buyers is shown as a busy cluster;
  it can be an exchange, faucet or bot hub, or one operator. Exchange-scale wallets with 20,000+ transactions and
  labeled infrastructure are excluded from serial-launcher and self-seeding links. Solana still skips busy funders.
- **Serial launcher:** on every EVM report, including old coins and runs where launch history is unavailable, checks
  when possible whether the creator's two-hop funding sources or the busiest
  early-buyer funder also funded creators of other tokens in the last 7 or 30 days. Elysium uses Agora's launch
  index, checking the 60 launches nearest this coin's launch time from a sample of the top 400 coins by volume and
  trades plus actively traded coins from at most 30 newest pages; this is not every Elysium launch. Other chains
  need `trace_filter`. Without eligible sources it reports that it could
  not check. Solana is unchanged and does not run this check.
- **Liquidity can be pulled:** on Uniswap v2/v3/v4-style pools, if one plain wallet controls most removable
  liquidity, it can be withdrawn at any time. That is a risk, not something that has happened. If the liquidity sits
  in a contract, it may be a launchpad, a locker or a smart wallet, so check whether it can withdraw and when.
- **Liquidity pulled:** one wallet took out (net of anything it put back) at least as much of the pool's other token
  (WETH, BNB, USDC…) as the pool still holds. If it's the creator wallet, lead with it: give the amount, the time
  after launch, what is left in the pool, and the tx. If it's another wallet, it may be an ordinary LP leaving; give
  the facts and the tx, and let the user judge. On Uniswap v4 pools, amounts are reported as a share of the pool's
  peak liquidity units rather than token amounts.
- **DexScreener FDV vs real FDV:** a big gap usually means the two are counting different supplies, most often burned
  supply still being counted.
- **Sniper bots vs a bundle:** early buyers with 1,000+ past transactions are sniper bots (they buy every launch and
  sell fast); fresh or linked wallets buying together are a likely bundle. Say which one the report says.
- **Wallet farm:** 20+ plain wallets holding near-equal slices of the supply, usually made for this coin. The report
  samples who funded them one step back; a shared funder makes it stronger.
- **Creator exit and history:** when the creator wallet sold or moved its tokens after launch (seconds after is the
  pattern to lead with; on EVM a move to another wallet under 1% of supply is only a note), and how many other coins it launched and where they are now. History stops at a time budget,
  so a serial launcher shows "at least" a number.
- **Creator network:** the always-on card reads the newest 40 sent transactions for the creator and its first two
  funder hops, and the newest 20 for up to six funded wallets, with one extra hop. It looks for repeated fee-claim calls, claimed fees sent back to creator or early-buyer funders,
  and contracts deployed or controlled by the funding network, including owner and OpenZeppelin timelock roles when
  readable.
  The whole card has a 150-second budget and stops at 6,000 EVM RPC calls or 80 Solana RPC calls, so it can add up to
  150 seconds to an EVM report; the card prints the budget and actual use. EVM history requires archive nonce state. A bridge/relay/exchange label is a traffic
  heuristic, not a verified identity.
- **Dump explained:** when the largest peak-to-trough fall in the last seven days is at least 30%, this one-line block
  says how many wallets sold the token into a listed pool or known router during that window, how gross token sold
  splits among creator-network wallets, funded clusters, other early buyers and everyone else, whether one seller or
  a few dominated it, and whether liquidity was removed during the same window. `DUMP_BY_INSIDERS` is a red flag only
  when the first three classes together account for at least half of gross sold volume. Otherwise this block does not
  affect the verdict. The EVM stage has its own 90-second/1,200-call budget; a cutoff or unavailable source appears
  once under "Couldn't check", never as a clean result. Solana currently reports that dump sellers could not be
  checked because its bounded launch transaction reader cannot cover an arbitrary seven-day window.

  These are gross token sends, not proceeds or net wallet positions. The window is the single largest seven-day
  drop, not every decline, and hourly candles can put its endpoints up to an hour from the exact trade. Wallet classes
  depend on creator-network, launch-window and cluster checks having run; funded-cluster membership takes precedence
  over generic early-buyer membership so sold volume is counted once. Only listed pools, known routers and their swap
  logs are covered.
- **Contract traps (EVM):** a simulated sell that reverts (honeypot) or loses a measured share (sell tax), and owner
  functions that can mint, blacklist or pause. Lead with a failed sell. **Token traps (Solana):** mint or freeze
  authority still set, and Token-2022 extensions that can block transfers or take fees.
- **FDV far above liquidity:** a market cap the pool can't support; selling even a small share moves the price a lot.
  It is measured against the real money in the pools (the listed liquidity minus the coin's own tokens) when
  DexScreener gives that split, and against the listed liquidity otherwise; the flag says which.
- **Pool mostly the coin's own tokens:** more than 90% of the main pool's listed value is the coin itself, so the
  liquidity figure overstates what a seller can get out. Give the real-money figure the flag names. When DexScreener
  doesn't give the split, the report lists this as not checked.
- **Copycat name:** the same ticker or name as a bigger, older coin, often on another chain. Give both full addresses.
- **Solana liquidity:** pulls from PumpSwap, Meteora and Raydium CPMM pools are checked; who controls Solana pool
  liquidity isn't. Do not say or imply that Solana liquidity is locked or safe; say control wasn't checked.
- **"Liquidity unknown" or "DexScreener lists no pools":** the liquidity figure or the liquidity checks are missing
  for this run. Say so; an empty red-flag list then says little about liquidity.

## Setup (be upfront with the user about this)

What works with no keys, what needs a free key, and what we've actually tested:

| Chain | No key (public RPC) | With a free key |
|---|---|---|
| Base | ✅ new launches, tested Nov 11–12 2026 on coins minutes to hours old (publicnode), 3–10 s; 40–110 s on a busier one Nov 15. Older launch history is unavailable (publicnode refuses old state without a token) | PublicNode token: older launches and more funders |
| BNB Chain | ⚠️ launch, holder and liquidity checks work (publicnode, ~1 min); tracing who funded the first buyers often runs out of its 60 s budget, and the report says so | PublicNode token: older launches and more funders |
| Robinhood Chain | ⚠️ same as BNB Chain (official RPC), 1–3 min on new launches | your own RPC is faster (not tested) |
| Elysium | ⚠️ Kinetiq's official public RPC works but is slow (1–2 min), funder tracing runs out of time, and serial-launcher discovery can add up to ~2 min | Conduit API key (free tier at app.conduit.xyz, not tested yet) |
| Ethereum | ❌ publicnode doesn't serve the history without a token; the report says the launch checks didn't run | ✅ PublicNode token, tested Nov 10 2026, ~15 s |
| HyperEVM | not tested without a key (Hyperliquid's own RPC rate-limits too hard) | ✅ PublicNode token, tested Nov 10 2026, ~35 s |
| Solana | ❌ public RPC rate-limits | ✅ Helius free key, tested Nov 10 2026, reaches launch on busy coins. Liquidity pulls checked; pool control isn't |

The two free keys we recommend (both tested with this skill):
- **PublicNode personal token** (free at allnodes.com/publicnode): `export PUBLICNODE_TOKEN=...`. Covers Ethereum,
  Base, BNB and HyperEVM.
- **Helius** (free at helius.dev, 1M credits/month, 10 req/s): `export HELIUS_API_KEY=...`. Covers Solana.

Other free keys, not recommended for this skill (from the providers' docs, Nov 2026):
- **Chainstack Developer (free):** 3M request units/month, but eth_getLogs is capped at 100 blocks per call, so checks
  are slow.
- **Alchemy free:** 30M compute units/month, but eth_getLogs is capped to a very small block range on free.

Set a key-based endpoint per chain with an environment variable, e.g.
`export RPC_ETHEREUM=https://...` (also RPC_BASE, RPC_BSC, RPC_ROBINHOOD, RPC_ELYSIUM, RPC_HYPEREVM, RPC_SOLANA).
The user sets these in their own shell; tell them the variable name, and never ask for the value.
If the report says the launch checks didn't run, tell the user plainly that the result says little, and how to fix it (the note names the key).
