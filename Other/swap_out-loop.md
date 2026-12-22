# Economically Optimized Lightning Loop Out Tool (`swap_out-loop.py`)

## 1. Overview

`Other/swap_out-loop.py` is an interactive CLI tool designed to help Lightning Network node operators rebalance channels with high local liquidity by executing the most economically advantageous **Loop Out** submarine swaps via Lightning Labs Loop (`litloop` / `loopd`).

Rather than simply finding channels with high local balances, `swap_out-loop.py` scores and ranks candidate channels based on their **Total Economic Cost per sat**, incorporating:
1. **Loop Server Service Fee**: The fee charged by Lightning Labs Loop for the swap.
2. **On-Chain Sweep Fee**: The miner fee required to sweep the on-chain HTLC into your LND wallet (or custom cold-storage address).
3. **Off-Chain LN Routing Fee**: The actual network fees incurred across intermediate hops to route payments to the Loop server node (`021c97a90a411ff2b10dc2a8e32de2f29d2fa49d41bfbb52bd416e460db0747d0d`).
4. **Opportunity Cost (Foregone Profit)**: Draining a channel with a high local fee rate (e.g. 500 ppm) forfeits future routing profits, whereas draining a low-fee channel (e.g. 5 ppm) preserves profit margins.

---

## 2. Key Features

- **Hybrid Sizing**:
  - Specify an explicit target amount via `--amt <sats>` (e.g., `--amt 2000000`).
  - Omit `--amt` to let the tool dynamically calculate the exact drain amount needed per channel to bring it down to a healthy equilibrium (default: 50% local ratio), respecting Loop's limits (250,000 to 240,000,000 sats).
- **Two-Stage Route Validation & Real Liquidity Probing**:
  - **Stage 1 (`lncli queryroutes`)**: Fast graph traversal to verify route existence and compute theoretical off-chain hop fees to the Loop server node.
  - **Stage 2 (Mandatory Live Prepay Probe)**: Probes the route with a random 32-byte fake hash via `lncli sendpayment`. Proves actual downstream liquidity without risking funds. Ghost liquidity paths from gossip graphs that fail live probing are automatically filtered out.
  - **Direct 2-Hop & Fast 3-Hop Bridge Fallback**: If multi-hop routes fail due to intermediate bottlenecks or dead gossip nodes, the tool checks if the candidate peer maintains a direct channel to the Loop node (`021c97a9...`) via `lncli buildroute --outgoing_chan_id <chan_id>` + `lncli sendtoroute`, and otherwise probes up to 2 lowest-fee 3-hop bridges (`Local → Peer → Hub → Loop`) within the configured routing fee cap.
  - **Bounded Iterative Halving & Smart Binary-Search Refinement (`--probe-steps <N>`, `--probe-refine-steps <M>`)**: Because single-HTLC probes cannot split via MPP, if a full-size probe fails (e.g., `10M` sats), the tool steps down by half up to `--probe-steps` times (default `2`: `100% → 50% → 25%`, e.g. `10M → 5M → 2.5M`). Once a stepped-down probe succeeds, **bounded binary search (bisection)** refines the proven `(lo, hi)` liquidity bracket up to `--probe-refine-steps` times (default `3`, e.g. `2.5M → 3.75M → 4.375M → 4.6875M`) with fast-path reuse of the winning explicit route hops, early-stopping when the bracket shrinks below `max(250k, 5% of initial)`, fee-cap preservation (never climbing into an over-cap route when `lo` succeeded within cap), and decayed timeouts. Refined stepped-down channels are marked with `*` in the table and their usable MPP contribution is capped to the final verified amount.
  - **Pre-Flight Native LND Prepay Reachability Check**: Before initiating a live swap, probes Loop's prepayment invoice amount (typically `30,000` sats within `loopd`'s ~2% + 10 sat prepay cap, e.g. `610` sats) across the exact selected `--channel` set using LND's native `SendPaymentV2` pathfinder (`lncli sendpayment`, intentionally without explicit `buildroute` fallbacks). Catches small-channel low-fee routing tarpits where the large swap payment routes cleanly but the `30,000` sat prepay times out (`FAILURE_REASON_TIMEOUT`), failing closed in headless/non-TTY modes and requiring explicit `[y/N]` confirmation interactively.
  - **Live `lncli listchannels` Balance & Reserve Reconciliation**: Reconciles LNDg channel records against live `lncli listchannels` balances (supporting both LND v0.21.8+ `scid` and legacy `chan_id`), negotiated `local_chan_reserve_sat`, and live `active` status (best-effort fallback to LNDg when `lncli` is unavailable).
  - **PPM Ceiling Awareness**: When `--max-routing-fee <ppm>` (or `[loop] max_routing_fee_ppm`) is set, the converted satoshi cap is forwarded to `lncli queryroutes` and `lncli sendpayment` via `--fee_limit`, and candidates whose verified `Route PPM` exceeds the cap are flagged with `!` in the selection table.
- **Concurrent Worker Probing (`--workers <N>`)**:
  - Probes candidates sequentially by default for zero downstream HTLC collision, or in parallel via `--workers 2` using `ThreadPoolExecutor` with thread-safe output formatting, cutting scanning time in half.
- **Multi-Channel Outbound Candidates & Route Diversity (`--channel <id1>,<id2>...`, `--max-channels <N>`)**:
  - Fixed Net Swap Size: The defined swap amount (`--amt`, e.g. 3,000,000 sats) remains fixed as the total swap volume. Activating multiple channels provides LND with multiple outbound route options and enables Multi-Path Payments (MPP) across chosen peers.
  - Cost & PPM Range: Dynamically calculates and displays the effective cost range (from the cheapest candidate's PPM up to the most expensive candidate's PPM, e.g. `3,569 – 4,570 ppm`), plus the conservative weighted MPP routing fee estimate across selected channels.
  - Bounded Routing Fee Budget (PPM Ceiling or Weighted MPP Leeway): Supports setting an explicit PPM ceiling via `--max-routing-fee <ppm>` (e.g., `4000` for `0.4%`, automatically converted to satoshis for `litloop out --max_swap_routing_fee`). When omitted, computes a conservative weighted MPP routing fee across selected channels (summing shard costs when `--amt` exceeds any single channel's drainable surplus) plus configurable leeway (`fee_leeway_pct` + `fee_leeway_base_sats`).
  - Pre-Flight Liquidity, Shard-Aware MPP Headroom & Safe Max Overwrite: Verifies combined drainable liquidity covers the swap amount, routing fee budget, and Loop prepay invoice, requiring at least `20%` multi-channel MPP headroom by default (configurable via `--mpp-headroom-pct` / `[loop] mpp_headroom_pct`) and excluding "sliver" channels whose verified drainable surplus is smaller than a primary `12.5%` (`1/8`) LND power-of-2 MPP shard from effective Safe Max capacity. When `--amt` exceeds the selected channels' safe capacity, the interactive multi-select footer previews the exact **Safe Max** swap size (noting any excluded sliver channels), and on confirmation offers to **overwrite `--amt` with the safe max** immediately without re-probing (recomputing routing fees and budgets automatically). Headless `--auto-approve` and non-TTY runs remain strictly fail-closed while printing the computed safe max as a `--amt` hint.
  - Passes comma-separated channel IDs directly to `litloop out --channel <id1>,<id2>...` (native Loop daemon feature).
  - Bypasses single-channel bottlenecks, avoids stranded prepayments if a single peer experiences churn or mass channel closures, and optimizes routing path diversity.
- **Interactive Terminal UI with Multi-Select**:
  - Native Python implementation (`termios` and `tty`) with zero Node/npm/npx dependencies.
  - Navigate candidates with `↑` / `↓` (or `k` / `j`) arrow keys, showing real-time highlighted selection and cost breakdown.
  - Press `[Space]` to toggle individual channels (`[✓]`), `[a]` to toggle all up to `--max-channels`, and `[Enter]` to confirm the batch.
  - Displays live fixed swap size, combined drainable liquidity, `Safe Max` (when `--amt` exceeds safe MPP headroom), PPM range (`min – max ppm`), and estimated cost range in real time.
  - Automatically falls back to greedy batching and clean PrettyTable in non-interactive/piped environments.
- **Economical Sweep Timing**:
  - Enforces a minimum confirmation target of 6 blocks (default: 9) to prevent overpaying for fast on-chain sweeps.
  - Omits `--fast` so Loop's swap server batches the on-chain HTLC publication, reducing chain fees.
- **Native Single Source of Truth (SOT) Accounting**:
  - Eliminates custom redundant SQLite databases by directly leveraging Loop daemon's native database (`~/.loop/mainnet/loop_sqlite.db`) as the authoritative Source of Truth.
  - Configurable via `loop_db_path` in `config.ini` (with automatic fallback to `litloop listswaps` RPC).
  - Swaps are automatically tagged on initiation with `--label "Loop-Out: <alias> (<chan_id>)"` to preserve peer and channel metadata directly in `loop.db`.
  - Displays historical swaps, settled costs, and realized PPM with `python Other/swap_out-loop.py --history`.
  - Supports spreadsheet bookkeeping via `--history --csv [optional_path]`.
- **Interactive Monitoring with Safe Detach**:
  - Launches `litloop monitor` directly in the foreground.
  - Node operators can press `[Ctrl+C]` at any time to detach without aborting the swap; background `loopd` continues processing automatically.

---

## 3. Prerequisites & Setup

### Debian NUC Configuration
The tool is designed to run directly on the node host (e.g., Debian NUC) where `lnd`, `litd` (or `loopd`), and `LNDg` are configured:
1. **LND**: Accessible via `lncli` or configured via `[lnd]` in `config.ini`.
2. **Loop Daemon**: Running via Lightning Terminal (`litd`) or standalone `loopd`.
   - On Debian NUC, the user alias is:
     ```bash
     alias litloop="loop --rpcserver=127.0.0.1:8443 --tlscertpath=~/.lit/tls.cert"
     ```
   - `swap_out-loop.py` automatically detects and uses `litloop` or falls back to `loop` with `127.0.0.1:8443` (IPv4 loopback) and `~/.lit/tls.cert`, honoring optional `[loop] rpcserver` and `[loop] tlscertpath` overrides in `config.ini`.
   - Before fetching channels or probing routes, live runs execute a fast `<loop_cmd> getinfo` pre-flight check and abort immediately with an actionable error if `litd`/`loopd` is unreachable (`--dry-run` prints a warning and continues with heuristic quote fallbacks).
3. **LNDg**: Channel balances and fee rates are queried via LNDg REST API.

### Configuration (`config.ini`)
Ensure the following sections are configured in `../config.ini`:
```ini
[credentials]
lndg_username = your_lndg_username
lndg_password = your_lndg_password

[lndg]
lndg_api_url = http://localhost:8889

[no-swapout]
# Add pubkeys you want to filter out for swapout outputs, comma-separated
swapout_blacklist = pubkey1,pubkey2

[loop]
# Path or alias to litloop/loop command. Defaults to litloop or loop
loop_command = litloop
# Path to loop's local SQLite database (Source of Truth for history and swap accounting)
loop_db_path = ~/.loop/mainnet/loop_sqlite.db
# Public key of the Lightning Labs Loop server node
loop_pubkey = 021c97a90a411ff2b10dc2a8e32de2f29d2fa49d41bfbb52bd416e460db0747d0d
# Default confirmation target for sweep transaction (minimum 6 for economical sweep)
conf_target = 9
# Default maximum local fee rate (ppm) to consider for looping out (opportunity cost cap)
max_local_fee_ppm = 100
# Minimum local balance ratio (percentage) on candidate channel to consider
min_local_balance_ratio = 60
# Minimum channel capacity (sats)
min_capacity = 3000000
# Target equilibrium local balance ratio (percentage) for dynamic sizing
target_local_ratio = 50
# Number of concurrent workers for route probing (default: 1, recommendation: 1-2)
workers = 1
# Timeout in seconds for individual route prepay probes (default: 15)
probe_timeout = 15
# Maximum iterative halving step-downs when a full-size probe fails (0 to disable, default: 2 for 100% -> 50% -> 25%)
probe_steps = 2
# Maximum binary-search refinement probes after a stepped-down probe succeeds (0 to disable, max: 5, default: 3)
probe_refine_steps = 3
# Optional default max off-chain routing fee ceiling in PPM (e.g., 4000 for 0.4%). Leave unset to use fee_leeway_pct.
# max_routing_fee_ppm = 4000
# Percentage leeway added on top of probed routing fee for max off-chain fee limit (default: 100 for +100% / 2x headroom)
fee_leeway_pct = 100
# Base satoshis buffer added to fee leeway to absorb base fees and small fluctuations (default: 500)
fee_leeway_base_sats = 500
# Minimum percentage liquidity headroom required on multi-channel MPP swaps (default: 20)
mpp_headroom_pct = 20
# Optional per-attempt off-chain payment timeout passed to litloop out (Go duration, e.g., 10m, 600s)
# payment_timeout = 10m
# Optional Loop daemon connection parameters (used with 'loop' or litloop->loop fallback; defaults to 127.0.0.1:8443 + ~/.lit/tls.cert)
# rpcserver = 127.0.0.1:8443
# tlscertpath = ~/.lit/tls.cert
```

---

## 4. Usage & Command-Line Flags

```bash
# Basic run with dynamic sizing and interactive arrow-key selection
python3 Other/swap_out-loop.py

# Specify an explicit swap amount (e.g., 5,000,000 sats)
python3 Other/swap_out-loop.py --amt 5000000

# Cap off-chain routing fee at 4,000 ppm (automatically converted to sats for litloop out) with 10m payment timeout
python3 Other/swap_out-loop.py --amt 22000000 -f 30 --conf-target 6 --max-routing-fee 4000 --payment-timeout 10m -w 2

# Fast parallel route evaluation with 2 workers
python3 Other/swap_out-loop.py --amt 8000000 --workers 2

# Dry-run simulation (probes routes and fetches live quotes without spending funds)
python3 Other/swap_out-loop.py --dry-run

# Custom thresholds (minimum 5M capacity, max 50 ppm local fee, 70% min local ratio)
python3 Other/swap_out-loop.py --capacity 5000000 --fee-limit 50 --min-ratio 70

# Sweeping to an external cold-storage address with custom 12-block confirmation target
python3 Other/swap_out-loop.py --amt 3000000 --conf-target 12 --dest-addr bc1q...

# Multi-channel batching (e.g., pooling multiple channels up to 8M total)
python3 Other/swap_out-loop.py --amt 8000000 --max-channels 3

# Target specific outgoing channels directly
python3 Other/swap_out-loop.py --channel 1055691691402854401,896468114071224320 --amt 8000000

# Non-interactive / headless automation (automatically selects top-ranked candidate or greedy batch)
python3 Other/swap_out-loop.py --amt 2000000 --auto-approve

# View historical loop-out operations from Loop's SOT database
python3 Other/swap_out-loop.py --history --limit 15

# Export historical swaps directly to CSV
python3 Other/swap_out-loop.py --history --csv
```

### CLI Flag Reference

| Flag | Type | Default | Description |
|---|---|---|---|
| `--amt` | `int` | `None` | Specific amount in sats to loop out (`250,000` to `240,000,000`). If omitted, dynamically calculated. |
| `-c`, `--capacity` | `int` | Config / `3M` | Minimum channel capacity in sats. |
| `-f`, `--fee-limit` | `int` | Config / `100` | Maximum local outbound fee rate in ppm. |
| `-r`, `--min-ratio` | `float` | Config / `60%` | Minimum local balance ratio percentage. |
| `--conf-target` | `int` | Config / `9` | Confirmation target for on-chain sweep (minimum `6`). |
| `-w`, `--workers` | `int` | Config / `1` | Number of concurrent worker threads for route probing (recommended: `1` or `2`). |
| `--probe-timeout` | `int` | Config / `15` | Timeout in seconds for individual route prepay probes (decays on step-down retries). |
| `--probe-steps` | `int` | Config / `2` | Maximum iterative halving step-downs (`100% → 50% → 25%`) when a full-size probe fails (`0` to disable, max `4`). |
| `--probe-refine-steps` | `int` | Config / `3` | Maximum binary-search refinement probes inside the proven `(lo, hi)` bracket after a stepped-down probe succeeds (`0` to disable, max `5`). |
| `--skip-prepay-probe` | `flag` | `False` | Skip active prepay probing and rely on queryroutes theoretical fees (not recommended). |
| `--max-routing-fee`| `int` | Leeway buffer | Upper limit on off-chain routing fees in **PPM** (e.g., `4000` for `0.4%`, automatically converted to satoshis for `litloop out --max_swap_routing_fee`). Set to `0` to omit fee limit (uses Loop daemon default). |
| `--fee-leeway-pct` | `float`| Config / `100%` | Percentage leeway added on top of estimated routing fee for max off-chain fee budget when no PPM cap is set (e.g. `100` = 2x headroom). |
| `--mpp-headroom-pct` | `float`| Config / `20%` | Minimum percentage liquidity headroom required on multi-channel MPP swaps (excludes sliver channels `< 12.5%` shard size from effective Safe Max). |
| `--payment-timeout` | `str` | Loop default (`1h`) | Optional per-attempt off-chain payment timeout passed to `litloop out --payment_timeout` (Go duration, e.g. `10m`, `600s`). Helps prevent canceled swaps from leaving prepay payments retrying for 1+ hour. |
| `--max-channels` | `int` | Config / `3` | Maximum number of outgoing channels to batch in a multi-channel Loop Out. |
| `--channel`, `--channels` | `str` | `None` | Comma-separated list of short channel IDs to target directly. |
| `--dest-addr` | `str` | LND wallet | Custom destination address for swept on-chain funds. |
| `--dry-run` | `flag` | `False` | Simulates candidate selection, live quotes, and route probes without executing. |
| `--auto-approve` | `flag` | `False` | Automatically executes the top-ranked candidate without interactive prompt. |
| `--history` | `flag` | `False` | Prints table of historical swaps from Loop's Source of Truth database. |
| `--csv` | `str` | `None` | Export history to CSV file (defaults to `data/loop_out_history.csv` if no path provided). |
| `--limit` | `int` | `30` | Maximum number of historical swaps to display with `--history`. |
| `-p`, `--pubkey` | `flag` | `False` | Shows remote node pubkeys in candidate table. |

---

## 5. Economic Scoring Formula

For each candidate channel routing amount $A$:
$$\text{Loop Fee} = \text{Server Fee} + \text{On-Chain Sweep Fee}$$
$$\text{Routing Fee} = \text{LN Hop Fees to Loop Node}$$
$$\text{Opportunity Cost} = \text{round}\left(A \times \frac{\text{Local Fee Rate (ppm)}}{1,000,000}\right)$$
$$\text{Total Cost} = \text{Loop Fee} + \text{Routing Fee} + \text{Opportunity Cost}$$
$$\text{Net Effective PPM} = \text{round}\left(\frac{\text{Total Cost}}{A} \times 1,000,000\right)$$

Candidates are sorted ascending by **Net Effective PPM**.

---

## 6. Accounting & Data Persistence (Source of Truth)

Rather than keeping a separate desynchronized database, swap records are read directly from Loop daemon's native SQLite database:
- **Location**: `~/.loop/mainnet/loop_sqlite.db` (configurable via `loop_db_path` in `config.ini`).
- **RPC Fallback**: If the database file is not directly mounted or accessible, queries automatically fall back to `litloop listswaps`.

Each swap initiated by `swap_out-loop.py` is tagged with `--label "Loop-Out: <alias> (<channel_id>)"` to preserve full channel and peer metadata in Loop's own database.

To view past operations:
```bash
# Formatted table view
python3 Other/swap_out-loop.py --history

# Export to CSV spreadsheet
python3 Other/swap_out-loop.py --history --csv
```

---

## 7. Troubleshooting Off-Chain Swap Failures (`FAILURE_REASON_OFFCHAIN`)

If Loop Out swaps fail off-chain despite passing route probing:

1. **Check `lnd.conf` pathfinder attempt cost & live Mission Control (`lncli getmccfg`)**:
   - LND defaults to `routerrpc.attemptcost=100` and `routerrpc.attemptcostppm=1000`. If `attemptcost` or `attemptcostppm` is too low, or if live Mission Control (`lncli getmccfg`) has high a priori `hop_probability` (e.g., `0.85` / `weight=0.9`) and `minrtprob=0.01`, small `30,000` sat Loop prepayments can spend 20+ minutes churning through hundreds of cheap 1–500 ppm small-channel routes instead of taking a proven ~165-sat 3-hop bridge to `LOOP` (even while the multi-million-sat swap payment settles in seconds!). Verify live Mission Control with `lncli getmccfg` (apply without restart via `lncli setmccfg --apriori.hopprob=0.60 --apriori.weight=0.5 --apriori.halflife=45m0s`), raise `routerrpc.attemptcost=500` and `routerrpc.minrtprob=0.05` in `lnd.conf`, or include a channel with a direct/cheap path to `LOOP` in your multi-channel set so the prepay settles immediately.
2. **Keep ≥ 20% Shard-Aware MPP Liquidity Headroom**:
   - LND splits multi-channel MPP payments into power-of-2 shards (`50%`, `25%`, `12.5%`, ...) and keeps slow shards in-flight while retrying. Channels smaller than a `12.5%` (`1/8`) shard cannot reliably carry an initial MPP split, and filling the remaining channels above ~83% (`< 20%` headroom) frequently triggers `commitment transaction dips peer below chan reserve`. Accept the computed `Safe Max` or swap sliver channels for larger peers.
3. **Avoid Stuck 1-Hour Prepay Retries**:
   - Pass `--payment-timeout 10m` (or configure `payment_timeout = 10m` under `[loop]`) so if a swap fails off-chain, `loopd` does not leave the `30,000` sat prepay payment retrying for an hour after the swap is already canceled.
