#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
swap_out-loop.py: Economically optimized Loop Out liquidity rebalancing via Lightning Labs Loop.

Features:
1. Discovers channel candidates with high local liquidity and low outbound fees via LNDg API.
2. Supports hybrid sizing: explicit --amt or dynamic per-channel equilibrium calculations.
3. Two-stage route validation: lncli queryroutes (graph fee evaluation) followed by
   prepay probing (lncli sendpayment with a fake hash) to prove live downstream liquidity.
4. Total economic cost scoring: Loop server fee + on-chain sweep fee + off-chain routing fee +
   foregone local routing revenue (opportunity cost ppm).
5. Interactive arrow-key CLI terminal menu (termios/tty) for intuitive candidate selection.
6. Execution via litloop / loop with minimum 6-block conf_target for economical sweeping.
7. Foreground litloop monitor streaming with safe Ctrl+C detachment.
8. Persistent accounting record store in SQLite (data/loop_out_history.db) with auto-synced CSV export.
"""

import os
import re
import sys
import json
import time
import datetime
import math
import binascii
import shlex
import shutil
import subprocess
import argparse
import configparser
import sqlite3
import csv
import logging
from typing import List, Dict, Any, Tuple, Optional, Union
import requests
from prettytable import PrettyTable

# Global Loop Constants
LOOP_PUBKEY_DEFAULT = "021c97a90a411ff2b10dc2a8e32de2f29d2fa49d41bfbb52bd416e460db0747d0d"
DEFAULT_LIT_LOOP_RPCSERVER = "127.0.0.1:8443"
MIN_LOOP_OUT_SATS = 250_000
MAX_LOOP_OUT_SATS = 240_000_000
DEFAULT_CONF_TARGET = 9
MIN_CONF_TARGET = 6
DEFAULT_PREPAY_SATS = 30_000
DEFAULT_PROBE_STEPS = 2
MAX_PROBE_STEPS = 4
DEFAULT_PROBE_REFINE_STEPS = 3
MAX_PROBE_REFINE_STEPS = 5
MIN_REFINE_BRACKET_RATIO = 0.05  # Early-stop refinement when (hi - lo) < max(MIN_LOOP_OUT_SATS, 5% of initial_amt)
DEFAULT_MAX_THREE_HOP_BRIDGES = 2
DEFAULT_MPP_HEADROOM_PCT = 20.0
MPP_MIN_SHARD_FRACTION = 0.125  # 1/8th shard: LND primary power-of-2 MPP splits (50%, 25%, 12.5%)
PAYMENT_TIMEOUT_RE = re.compile(r"^[1-9]\d*[smh]$")

# ANSI Color Codes
class Colors:
    HEADER = "\033[95m"
    OKBLUE = "\033[94m"
    OKCYAN = "\033[96m"
    OKGREEN = "\033[92m"
    WARNING = "\033[93m"
    FAIL = "\033[91m"
    ENDC = "\033[0m"
    BOLD = "\033[1m"
    HIGHLIGHT = "\033[1;30;46m"  # Bold black on cyan background for menu cursor


def print_color(text: str, color_code: str = "", bold: bool = False):
    """Prints colorized text to stdout."""
    if bold:
        print(f"{color_code}{Colors.BOLD}{text}{Colors.ENDC}")
    else:
        print(f"{color_code}{text}{Colors.ENDC}")


def setup_logger(project_root: str) -> logging.Logger:
    """Sets up rotating file logger."""
    logger = logging.getLogger("swap_out_loop")
    logger.setLevel(logging.INFO)
    logs_dir = os.path.join(project_root, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    log_file = os.path.join(logs_dir, "swap_out-loop.log")

    if not logger.handlers:
        fh = logging.FileHandler(log_file)
        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        fh.setFormatter(formatter)
        logger.addHandler(fh)
    return logger


def load_config() -> Tuple[configparser.ConfigParser, str]:
    """Loads config.ini from parent directory."""
    parent_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(parent_dir)
    config_file_path = os.path.join(project_root, "config.ini")

    config = configparser.ConfigParser()
    if os.path.exists(config_file_path):
        config.read(config_file_path)
    return config, project_root


def parse_last_json_object(raw_text: str) -> Any:
    """
    Parses a single JSON payload or the final object from a stream of concatenated
    JSON objects (e.g., `lncli sendpayment --json` streaming IN_FLIGHT -> FAILED).
    Raises json.JSONDecodeError if no valid JSON object can be decoded.
    """
    text = raw_text.strip()
    if not text:
        raise json.JSONDecodeError("Empty JSON input", text, 0)

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        idx = 0
        last_obj = None
        length = len(text)
        while idx < length:
            while idx < length and text[idx].isspace():
                idx += 1
            if idx >= length:
                break
            obj, end = decoder.raw_decode(text, idx)
            last_obj = obj
            idx = end
        if last_obj is None:
            raise
        return last_obj


def run_command(
    command_args: List[str],
    timeout: int = 60,
    expect_json: bool = False,
    dry_run: bool = False,
    dry_run_output: str = "",
) -> Tuple[bool, Any, Optional[str]]:
    """Runs a subprocess command securely with error handling."""
    if dry_run:
        if expect_json:
            return True, (dry_run_output if isinstance(dry_run_output, dict) else {}), None
        return True, dry_run_output, None

    try:
        process = subprocess.run(
            command_args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = process.stdout.strip()
        stderr = process.stderr.strip()

        if process.returncode != 0:
            err_msg = stderr or stdout or f"Command failed with code {process.returncode}"
            if expect_json and stdout:
                try:
                    data = parse_last_json_object(stdout)
                    return False, data, err_msg
                except json.JSONDecodeError:
                    pass
            return False, stdout, err_msg

        if expect_json:
            try:
                data = parse_last_json_object(stdout)
                return True, data, None
            except json.JSONDecodeError as jde:
                return False, stdout, f"JSON parse error: {jde}"

        return True, stdout, None

    except subprocess.TimeoutExpired:
        return False, None, f"Command timed out after {timeout}s: {' '.join(command_args)}"
    except Exception as e:
        return False, None, f"Execution error: {e}"


def get_config_val(config: Any, section: str, option: str, fallback: Any = "") -> Any:
    """Helper to safely read from ConfigParser or dict."""
    if isinstance(config, configparser.ConfigParser):
        return config.get(section, option, fallback=fallback)
    elif isinstance(config, dict):
        sec = config.get(section, {})
        if isinstance(sec, dict):
            return sec.get(option, fallback)
        return config.get(option, fallback)
    return fallback


def get_lnd_connection_params(config: Any) -> List[str]:
    """Extracts LND connection parameters from config for lncli."""
    params = []
    rpc = get_config_val(config, "lnd", "rpcserver", "").strip()
    tls = get_config_val(config, "lnd", "tlscertpath", "").strip()
    mac = get_config_val(config, "lnd", "macaroonpath", "").strip()
    if rpc:
        params.append(f"--rpcserver={rpc}")
    if tls:
        params.append(f"--tlscertpath={os.path.expanduser(tls)}")
    if mac:
        params.append(f"--macaroonpath={os.path.expanduser(mac)}")
    return params


def _has_cli_flag(tokens: List[str], flag_name: str) -> bool:
    """Checks whether a CLI flag (`--flag`, `--flag=...`, `-flag`, or `-flag=...`) is already present."""
    names = [flag_name]
    if flag_name.startswith("--") and len(flag_name) > 2:
        names.append(flag_name[1:])
    for tok in tokens:
        for name in names:
            if tok == name or tok.startswith(f"{name}="):
                return True
    return False


def _append_loop_connection_args(
    base_cmd: List[str],
    rpcserver: str,
    tlscertpath: str,
    allow_lit_default: bool,
) -> List[str]:
    """Appends non-duplicate `--rpcserver` / `--tlscertpath` flags to a `loop` CLI command."""
    cmd = list(base_cmd)
    has_rpc = _has_cli_flag(cmd, "--rpcserver")
    has_tls = _has_cli_flag(cmd, "--tlscertpath")

    resolved_tls = os.path.expanduser(tlscertpath) if tlscertpath else ""
    if not resolved_tls and not has_tls and allow_lit_default:
        default_lit_tls = os.path.expanduser("~/.lit/tls.cert")
        if os.path.exists(default_lit_tls):
            resolved_tls = default_lit_tls

    resolved_rpc = rpcserver
    if not resolved_rpc and not has_rpc and allow_lit_default and (resolved_tls or has_tls):
        resolved_rpc = DEFAULT_LIT_LOOP_RPCSERVER

    if resolved_rpc and not has_rpc:
        cmd.append(f"--rpcserver={resolved_rpc}")
    if resolved_tls and not has_tls:
        cmd.append(f"--tlscertpath={resolved_tls}")
    return cmd


def resolve_loop_command(config: Any) -> List[str]:
    """Resolves loop / litloop command line structure, honoring [loop] rpcserver & tlscertpath."""
    loop_cmd = str(get_config_val(config, "loop", "loop_command", "litloop") or "").strip() or "litloop"
    rpcserver = str(get_config_val(config, "loop", "rpcserver", "") or "").strip()
    tlscertpath = str(get_config_val(config, "loop", "tlscertpath", "") or "").strip()

    # If litloop is configured (default)
    if loop_cmd == "litloop":
        # Check if litloop binary exists in PATH
        if shutil.which("litloop"):
            return ["litloop"]
        # Fall back to loop binary in PATH with [loop] config or litd IPv4 defaults
        if shutil.which("loop"):
            return _append_loop_connection_args(
                ["loop"],
                rpcserver=rpcserver,
                tlscertpath=tlscertpath,
                allow_lit_default=True,
            )
        return ["litloop"]

    try:
        tokens = shlex.split(loop_cmd)
    except ValueError:
        tokens = loop_cmd.split()

    if not tokens:
        return ["litloop"]

    is_bare_loop = len(tokens) == 1 and os.path.basename(tokens[0]) == "loop"
    return _append_loop_connection_args(
        tokens,
        rpcserver=rpcserver,
        tlscertpath=tlscertpath,
        allow_lit_default=is_bare_loop,
    )


def check_loop_daemon_ready(loop_cmd: List[str], timeout: int = 10) -> Tuple[bool, str]:
    """
    Pre-flight reachability check for `litd`/`loopd` via `<loop_cmd> getinfo`.
    Returns `(is_ready, detail_message)`.
    """
    if not loop_cmd:
        return False, "No loop CLI command resolved."

    cmd = list(loop_cmd) + ["getinfo"]
    success, output, err = run_command(cmd, timeout=max(1, int(timeout)), expect_json=False)
    if success:
        return True, str(output or "").strip()

    detail = (err or str(output or "") or "Loop daemon unreachable").strip()
    return False, detail


def fetch_channels_lndg(config: configparser.ConfigParser) -> List[Dict[str, Any]]:
    """Fetches open active channels from LNDg API."""
    if not config.has_section("lndg") or not config.has_section("credentials"):
        return []

    lndg_url = config.get("lndg", "lndg_api_url", fallback="http://localhost:8889").rstrip("/")
    username = config.get("credentials", "lndg_username", fallback="")
    password = config.get("credentials", "lndg_password", fallback="")

    api_url = f"{lndg_url}/api/channels?limit=1000&is_open=true&is_active=true"
    try:
        resp = requests.get(api_url, auth=(username, password), timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            return data.get("results", [])
    except Exception as e:
        print_color(f"Warning: Failed to fetch channels from LNDg API: {e}", Colors.WARNING)
    return []


def fetch_live_channels_lnd(config: Any, timeout: int = 15) -> Dict[str, Dict[str, Any]]:
    """
    Fetches live open channel balances, reserves, and active status from `lncli listchannels`.
    Keys channels by numeric short channel ID (`scid` on LND v0.21.8+, falling back to `chan_id`).
    Best-effort: returns {} on RPC error so callers cleanly fall back to LNDg data.
    """
    lncli_path = get_config_val(config, "paths", "lncli_path", "lncli")
    lnd_params = get_lnd_connection_params(config)
    cmd = [lncli_path, *lnd_params, "listchannels"]
    success, output, _ = run_command(cmd, timeout=timeout, expect_json=True)
    if not success or not isinstance(output, dict):
        return {}

    live_map: Dict[str, Dict[str, Any]] = {}
    for ch in output.get("channels", []):
        if not isinstance(ch, dict):
            continue
        scid = str(ch.get("scid") or "").strip()
        key = scid if (scid and scid != "0") else str(ch.get("chan_id", "")).strip()
        if key:
            live_map[key] = ch
    return live_map


def reconcile_channels_with_lnd(
    lndg_channels: List[Dict[str, Any]],
    live_channels: Dict[str, Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Reconciles stale LNDg channel records against live `lncli listchannels` data.
    Updates local/remote balance, capacity, live active status, unsettled_balance metadata,
    and negotiated local_chan_reserve_sat without mutating inputs.
    Note: LND's `local_balance` already excludes outgoing unsettled HTLCs, so unsettled_balance
    is recorded as metadata rather than subtracted again.
    """
    if not live_channels:
        return [dict(ch) for ch in lndg_channels], 0

    def _parse_nonneg_int(val: Any) -> Optional[int]:
        if val is None or isinstance(val, bool):
            return None
        try:
            parsed = int(val)
            return parsed if parsed >= 0 else None
        except (TypeError, ValueError):
            return None

    reconciled: List[Dict[str, Any]] = []
    updated_count = 0
    for ch in lndg_channels:
        updated = dict(ch)
        cid = str(ch.get("chan_id", "")).strip()
        live = live_channels.get(cid)
        if isinstance(live, dict):
            matched_any = False
            live_local = _parse_nonneg_int(live.get("local_balance"))
            if live_local is not None:
                updated["local_balance"] = live_local
                matched_any = True
            live_remote = _parse_nonneg_int(live.get("remote_balance"))
            if live_remote is not None:
                updated["remote_balance"] = live_remote
                matched_any = True
            live_cap = _parse_nonneg_int(live.get("capacity"))
            if live_cap is not None and live_cap > 0:
                updated["capacity"] = live_cap
                matched_any = True
            live_unsettled = _parse_nonneg_int(live.get("unsettled_balance"))
            if live_unsettled is not None:
                updated["unsettled_balance"] = live_unsettled
                matched_any = True
            local_constraints = live.get("local_constraints")
            raw_reserve = (
                local_constraints.get("chan_reserve_sat")
                if isinstance(local_constraints, dict) and local_constraints.get("chan_reserve_sat") is not None
                else live.get("local_chan_reserve_sat")
            )
            live_reserve = _parse_nonneg_int(raw_reserve)
            if live_reserve is not None:
                updated["local_chan_reserve_sat"] = live_reserve
                matched_any = True
            if isinstance(live.get("active"), bool):
                updated["is_active"] = live["active"]
                matched_any = True
            if matched_any:
                updated_count += 1
        reconciled.append(updated)
    return reconciled, updated_count


def filter_and_size_candidates(
    channels: List[Dict[str, Any]],
    target_amt: Optional[int] = None,
    min_capacity: int = 3_000_000,
    max_fee_rate: int = 100,
    min_local_ratio: float = 60.0,
    target_local_ratio: float = 50.0,
    blacklist: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Filters channels with high local liquidity & low outbound fee rates.
    Sizes proposed swap amount dynamically or against explicit target_amt.
    """
    if blacklist is None:
        blacklist = []

    candidates = []
    for ch in channels:
        if not ch.get("is_active", True) or not ch.get("is_open", True):
            continue

        pubkey = ch.get("remote_pubkey", "")
        if pubkey in blacklist:
            continue

        capacity = int(ch.get("capacity", 0))
        local_balance = int(ch.get("local_balance", 0))
        local_fee_rate = int(ch.get("local_fee_rate", 0))

        if capacity < min_capacity:
            continue
        if local_fee_rate > max_fee_rate:
            continue

        local_ratio = (local_balance / capacity) * 100 if capacity > 0 else 0
        if local_ratio < min_local_ratio:
            continue

        # Dynamic or fixed sizing (honoring negotiated local_chan_reserve_sat when live LND data is present)
        chan_reserve = max(0, int(ch.get("local_chan_reserve_sat", 0) or 0))
        reserve = max(100_000, int(capacity * 0.05), chan_reserve)
        drainable_surplus = max(0, local_balance - reserve)

        if target_amt is not None and target_amt > 0:
            if drainable_surplus < MIN_LOOP_OUT_SATS:
                continue
            proposed_amt = min(target_amt, drainable_surplus)
        else:
            # Rebalance channel down to target equilibrium ratio (e.g. 50%),
            # never exceeding drainable_surplus so channel reserve is preserved.
            target_local_balance = int(capacity * (target_local_ratio / 100.0))
            proposed_amt = min(local_balance - target_local_balance, drainable_surplus)

        # Clamp proposed amount to Loop limits
        if proposed_amt < MIN_LOOP_OUT_SATS:
            continue
        if proposed_amt > MAX_LOOP_OUT_SATS:
            proposed_amt = MAX_LOOP_OUT_SATS

        candidate = {
            "chan_id": str(ch.get("chan_id", "")),
            "alias": ch.get("alias", f"Node_{pubkey[:8]}"),
            "remote_pubkey": pubkey,
            "capacity": capacity,
            "local_balance": local_balance,
            "local_ratio": local_ratio,
            "local_fee_rate": local_fee_rate,
            "local_chan_reserve_sat": chan_reserve,
            "unsettled_balance": max(0, int(ch.get("unsettled_balance", 0) or 0)),
            "proposed_amt": proposed_amt,
            "drainable_surplus": drainable_surplus,
        }
        candidates.append(candidate)

    # Sort primarily by local_ratio descending, then local_fee_rate ascending
    candidates.sort(key=lambda x: (x["local_ratio"], -x["local_fee_rate"]), reverse=True)
    return candidates


def parse_loop_quote_output(output_text: str, amt: int) -> Dict[str, int]:
    """Parses output from `litloop quote out`."""
    quote = {
        "send_offchain": amt,
        "receive_onchain": amt,
        "estimated_onchain_fee": 0,
        "service_fee": 0,
        "total_loop_fee": 0,
        "prepay_amt": DEFAULT_PREPAY_SATS,
    }

    def _extract_int(line_val: str) -> Optional[int]:
        match = re.search(r"(\d[\d,]*)", line_val)
        if match:
            return int(match.group(1).replace(",", ""))
        return None

    for line in output_text.splitlines():
        line_clean = line.strip()
        if ":" not in line_clean:
            continue
        label, raw_val = line_clean.split(":", 1)
        val = _extract_int(raw_val)
        if val is None:
            continue
        if "Send off-chain" in label:
            quote["send_offchain"] = val
        elif "Receive on-chain" in label:
            quote["receive_onchain"] = val
        elif "Estimated on-chain fee" in label:
            quote["estimated_onchain_fee"] = val
        elif "Loop service fee" in label:
            quote["service_fee"] = val
        elif "Estimated total fee" in label:
            quote["total_loop_fee"] = val
        elif "No show penalty (prepay)" in label or "Prepay" in label:
            quote["prepay_amt"] = val

    # If total_loop_fee was parsed but components were not (standard vs verbose output)
    if quote["total_loop_fee"] > 0 and quote["service_fee"] == 0 and quote["estimated_onchain_fee"] == 0:
        quote["service_fee"] = max(0, quote["total_loop_fee"] - 200)
        quote["estimated_onchain_fee"] = min(quote["total_loop_fee"], 200)
    elif quote["total_loop_fee"] == 0:
        quote["total_loop_fee"] = quote["service_fee"] + quote["estimated_onchain_fee"]

    return quote


def get_loop_quote(
    loop_cmd_parts: List[str],
    amt: int,
    conf_target: int = 9,
    dry_run: bool = False,
) -> Dict[str, int]:
    """Queries litloop quote out for cost estimates."""
    if dry_run:
        # Realistic simulation: 0.1% loop server fee + ~200 sat sweep fee
        service_fee = int(amt * 0.001)
        onchain_fee = 200
        return {
            "send_offchain": amt,
            "receive_onchain": amt - service_fee - onchain_fee,
            "estimated_onchain_fee": onchain_fee,
            "service_fee": service_fee,
            "total_loop_fee": service_fee + onchain_fee,
            "prepay_amt": DEFAULT_PREPAY_SATS,
        }

    cmd = list(loop_cmd_parts) + ["quote", "out", "-v", "--conf_target", str(conf_target), str(amt)]
    success, output, _ = run_command(cmd, timeout=20)
    if success and isinstance(output, str):
        return parse_loop_quote_output(output, amt)

    # Fallback to standard quote if -v unsupported
    cmd_std = list(loop_cmd_parts) + ["quote", "out", "--conf_target", str(conf_target), str(amt)]
    succ_std, out_std, _ = run_command(cmd_std, timeout=20)
    if succ_std and isinstance(out_std, str):
        return parse_loop_quote_output(out_std, amt)

    # Default fallback estimate if offline
    service_fee = int(amt * 0.001)
    return {
        "send_offchain": amt,
        "receive_onchain": amt - service_fee - 200,
        "estimated_onchain_fee": 200,
        "service_fee": service_fee,
        "total_loop_fee": service_fee + 200,
        "prepay_amt": DEFAULT_PREPAY_SATS,
    }


def query_route_to_loop(
    config: configparser.ConfigParser,
    dest_pubkey: str,
    amt: int,
    outgoing_chan_id: str,
    dry_run: bool = False,
    max_fee_sats: Optional[int] = None,
) -> Tuple[bool, int, int]:
    """
    Stage 1: Checks route viability and off-chain routing fees via lncli queryroutes.
    Returns (success, routing_fee_sats, hops_count).
    """
    lncli_path = get_config_val(config, "paths", "lncli_path", "lncli")
    lnd_params = get_lnd_connection_params(config)

    cmd = [
        lncli_path,
        *lnd_params,
        "queryroutes",
        "--dest",
        dest_pubkey,
        "--amt",
        str(amt),
        "--outgoing_chan_id",
        str(outgoing_chan_id),
    ]
    if max_fee_sats is not None and max_fee_sats > 0:
        cmd.extend(["--fee_limit", str(max_fee_sats)])

    success, output, _ = run_command(
        cmd,
        timeout=25,
        expect_json=True,
        dry_run=dry_run,
        dry_run_output={"routes": [{"total_fees": "40", "hops": [{"chan_id": outgoing_chan_id}]}]},
    )

    if success and isinstance(output, dict) and output.get("routes"):
        best_route = output["routes"][0]
        routing_fee = int(best_route.get("total_fees", 0))
        hops_count = len(best_route.get("hops", []))
        return True, routing_fee, hops_count

    return False, 0, 0


def compute_probe_amounts(
    initial_amt: int,
    probe_steps: int = DEFAULT_PROBE_STEPS,
    min_amt: int = MIN_LOOP_OUT_SATS,
) -> List[int]:
    """
    Generates bounded iterative halving probe amounts (e.g. 100% -> 50% -> 25%)
    stopping when probe_steps is exhausted or the next halved amount drops below min_amt.
    """
    if initial_amt <= 0 or probe_steps <= 0:
        return [initial_amt]

    amounts = [initial_amt]
    cur = initial_amt
    for _ in range(probe_steps):
        nxt = cur // 2
        if nxt < min_amt or nxt == cur:
            break
        amounts.append(nxt)
        cur = nxt
    return amounts


def compute_step_probe_timeout(base_timeout: int, step_idx: int) -> int:
    """Decays per-step probe timeout on step-down retries to keep scan wall-clock time bounded."""
    factors = (1.0, 0.7, 0.5, 0.4, 0.35)
    factor = factors[min(max(0, step_idx), len(factors) - 1)]
    if base_timeout <= 5:
        return max(1, base_timeout)
    return min(base_timeout, max(5, round(base_timeout * factor)))


def compute_refine_min_bracket(
    initial_amt: int,
    min_amt: int = MIN_LOOP_OUT_SATS,
    ratio: float = MIN_REFINE_BRACKET_RATIO,
) -> int:
    """
    Computes the minimum bracket width (in satoshis) worth refining via bisection.
    Prevents wasting live HTLC probes chasing small sat deltas.
    """
    proportional = int(max(0, initial_amt) * max(0.0, ratio))
    return max(1, min_amt, proportional)


def compute_bisection_midpoint(
    lo: int,
    hi: int,
    min_bracket_sats: int,
) -> Optional[int]:
    """
    Computes the next binary-search midpoint inside proven bracket (lo, hi).
    Returns None when the bracket is invalid, narrower than min_bracket_sats,
    or cannot produce an integer strictly between lo and hi.
    """
    if hi <= lo or (hi - lo) < max(1, min_bracket_sats):
        return None
    mid = (lo + hi) // 2
    if mid <= lo or mid >= hi:
        return None
    return mid


def fetch_node_channels(
    config: Any,
    pubkey: str,
    timeout: int = 15,
) -> List[Dict[str, Any]]:
    """Fetches gossip channels for a node via `lncli getnodeinfo --include_channels`."""
    if not pubkey:
        return []
    lncli_path = get_config_val(config, "paths", "lncli_path", "lncli")
    lnd_params = get_lnd_connection_params(config)
    cmd = [lncli_path, *lnd_params, "getnodeinfo", "--include_channels", pubkey]
    success, output, _ = run_command(cmd, timeout=timeout, expect_json=True)
    if success and isinstance(output, dict):
        channels = output.get("channels", [])
        if isinstance(channels, list):
            return channels
    return []


def fetch_loop_peer_channels(
    config: Any,
    loop_pubkey: str,
    timeout: int = 15,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Fetches active direct channels into the Loop server node once per run,
    keyed by peer pubkey with inbound routing policy details toward Loop.
    """
    channels = fetch_node_channels(config, loop_pubkey, timeout=timeout)
    peers: Dict[str, List[Dict[str, Any]]] = {}
    for ch in channels:
        if not isinstance(ch, dict):
            continue
        n1 = ch.get("node1_pub", "")
        n2 = ch.get("node2_pub", "")
        if n1 == loop_pubkey and n2 and n2 != loop_pubkey:
            peer_pub = n2
            pol = ch.get("node2_policy")
        elif n2 == loop_pubkey and n1 and n1 != loop_pubkey:
            peer_pub = n1
            pol = ch.get("node1_policy")
        else:
            continue

        if not isinstance(pol, dict) or pol.get("disabled"):
            continue

        try:
            cap = int(ch.get("capacity", 0))
            fee_ppm = int(pol.get("fee_rate_milli_msat", 0))
            fee_base_msat = int(pol.get("fee_base_msat", 0))
            max_htlc_msat = int(pol.get("max_htlc_msat", 0))
        except (TypeError, ValueError):
            continue

        if cap <= 0:
            continue
        max_htlc_sats = (max_htlc_msat // 1000) if max_htlc_msat > 0 else cap
        peers.setdefault(peer_pub, []).append(
            {
                "capacity": cap,
                "fee_rate_ppm": fee_ppm,
                "fee_base_msat": fee_base_msat,
                "max_htlc_sats": max_htlc_sats,
            }
        )
    return peers


def find_three_hop_bridges_to_loop(
    peer_channels: List[Dict[str, Any]],
    remote_pubkey: str,
    dest_pubkey: str,
    loop_peers: Dict[str, List[Dict[str, Any]]],
    amt: int,
    max_routing_fee_ppm: Optional[int] = None,
    max_bridges: int = DEFAULT_MAX_THREE_HOP_BRIDGES,
    local_pubkey: str = "",
    outgoing_chan_id: str = "",
) -> List[str]:
    """
    Identifies up to `max_bridges` lowest-fee 3-hop bridge hubs (`Peer -> Hub -> Loop`)
    whose advertised capacity and max_htlc_msat can carry `amt` within `max_routing_fee_ppm`.
    """
    if not peer_channels or not loop_peers or amt <= 0 or max_bridges <= 0:
        return []

    if not local_pubkey and outgoing_chan_id:
        out_cid = str(outgoing_chan_id)
        for ch in peer_channels:
            if isinstance(ch, dict) and str(ch.get("channel_id", "")) == out_cid:
                n1, n2 = ch.get("node1_pub", ""), ch.get("node2_pub", "")
                local_pubkey = n2 if n1 == remote_pubkey else (n1 if n2 == remote_pubkey else "")
                break

    best_by_hub: Dict[str, Tuple[int, int]] = {}
    for ch in peer_channels:
        if not isinstance(ch, dict):
            continue
        n1 = ch.get("node1_pub", "")
        n2 = ch.get("node2_pub", "")
        if n1 == remote_pubkey:
            hub = n2
            pol = ch.get("node1_policy")
        elif n2 == remote_pubkey:
            hub = n1
            pol = ch.get("node2_policy")
        else:
            continue

        if not hub or hub in (remote_pubkey, dest_pubkey) or (local_pubkey and hub == local_pubkey):
            continue
        if hub not in loop_peers:
            continue
        if not isinstance(pol, dict) or pol.get("disabled"):
            continue

        try:
            hop1_cap = int(ch.get("capacity", 0))
            hop1_ppm = int(pol.get("fee_rate_milli_msat", 0))
            hop1_base_msat = int(pol.get("fee_base_msat", 0))
            hop1_max_htlc_msat = int(pol.get("max_htlc_msat", 0))
        except (TypeError, ValueError):
            continue

        hop1_max_htlc = (hop1_max_htlc_msat // 1000) if hop1_max_htlc_msat > 0 else hop1_cap
        if hop1_cap < amt or hop1_max_htlc < amt:
            continue

        for h2 in loop_peers[hub]:
            if h2["capacity"] < amt or h2["max_htlc_sats"] < amt:
                continue
            total_base_msat = hop1_base_msat + int(h2.get("fee_base_msat", 0))
            base_ppm = round((total_base_msat / (amt * 1000)) * 1_000_000) if total_base_msat > 0 else 0
            total_ppm = hop1_ppm + int(h2["fee_rate_ppm"]) + base_ppm
            if max_routing_fee_ppm is not None and max_routing_fee_ppm > 0 and total_ppm > max_routing_fee_ppm:
                continue
            bottleneck_cap = min(hop1_cap, int(h2["capacity"]))
            score = (total_ppm, -bottleneck_cap)
            prev = best_by_hub.get(hub)
            if prev is None or score < prev:
                best_by_hub[hub] = score

    ranked = sorted(best_by_hub.items(), key=lambda item: item[1])
    return [hub for hub, _ in ranked[:max_bridges]]


def probe_explicit_route_to_loop(
    config: Any,
    hops: List[str],
    amt: int,
    timeout: int = 15,
    outgoing_chan_id: Optional[str] = None,
    max_fee_sats: Optional[int] = None,
) -> Tuple[bool, int, int, Optional[str]]:
    """
    Builds and probes an explicit hop sequence via `lncli buildroute` + `lncli sendtoroute`
    with a random 32-byte fake payment hash.
    When max_fee_sats > 0, rejects routes whose built total_fees exceed max_fee_sats before
    sending an HTLC probe.
    Returns (success, verified_fee, hops_count, error_msg).
    """
    if not hops or len(hops) < 2:
        return False, 0, 0, "Invalid hop list provided"

    lncli_path = get_config_val(config, "paths", "lncli_path", "lncli")
    lnd_params = get_lnd_connection_params(config)

    build_cmd = [
        lncli_path,
        *lnd_params,
        "buildroute",
        "--amt",
        str(amt),
        "--hops",
        ",".join(hops),
    ]
    if outgoing_chan_id:
        build_cmd.extend(["--outgoing_chan_id", str(outgoing_chan_id)])

    succ_build, out_build, err_build = run_command(build_cmd, timeout=timeout, expect_json=True)
    if not succ_build or not isinstance(out_build, dict) or "route" not in out_build:
        return False, 0, 0, err_build or "Explicit route unavailable or buildroute failed"

    route = out_build["route"]
    route_fees = int(route.get("total_fees", 0))
    hops_count = len(route.get("hops", []))
    if max_fee_sats is not None and max_fee_sats > 0 and route_fees > max_fee_sats:
        return False, 0, 0, f"Explicit route fee ({route_fees} sats) exceeds fee limit ({max_fee_sats} sats)"

    fake_payment_hash = binascii.hexlify(os.urandom(32)).decode()
    probe_cmd = [
        lncli_path,
        *lnd_params,
        "sendtoroute",
        f"--payment_hash={fake_payment_hash}",
        "-",
    ]
    try:
        process = subprocess.run(
            probe_cmd,
            input=json.dumps(out_build),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        if process.stdout:
            out_probe = parse_last_json_object(process.stdout)
            failure_code = (out_probe.get("failure") or {}).get("code", "")
            if failure_code in ["INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS", "INCORRECT_PAYMENT_DETAILS"]:
                return True, route_fees, hops_count, None
            for htlc in out_probe.get("htlcs") or []:
                code = (htlc.get("failure") or {}).get("code", "")
                if code in ["INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS", "INCORRECT_PAYMENT_DETAILS"]:
                    return True, route_fees, hops_count, None
            err = (out_probe.get("failure") or {}).get("code") or "Explicit route lacked liquidity"
            return False, 0, 0, err
    except Exception as e:
        return False, 0, 0, str(e)

    return False, 0, 0, "Failed to verify explicit route"


def probe_direct_route_to_loop(
    config: Any,
    remote_pubkey: str,
    dest_pubkey: str,
    amt: int,
    timeout: int = 15,
    outgoing_chan_id: Optional[str] = None,
) -> Tuple[bool, int, int, Optional[str]]:
    """
    Attempts to probe direct 2-hop route: Local -> Peer -> Loop.
    Uses lncli buildroute (scoped to outgoing_chan_id when provided) and
    lncli sendtoroute with a fake payment hash.
    Returns (success, verified_fee, hops_count, error_msg).
    """
    if not remote_pubkey:
        return False, 0, 0, "No remote pubkey provided"

    return probe_explicit_route_to_loop(
        config=config,
        hops=[remote_pubkey, dest_pubkey],
        amt=amt,
        timeout=timeout,
        outgoing_chan_id=outgoing_chan_id,
    )


def probe_three_hop_bridges_to_loop(
    config: Any,
    remote_pubkey: str,
    dest_pubkey: str,
    amt: int,
    bridge_hubs: List[str],
    timeout: int = 15,
    outgoing_chan_id: Optional[str] = None,
    max_fee_sats: Optional[int] = None,
    winning_hops_out: Optional[List[str]] = None,
) -> Tuple[bool, int, int, Optional[str]]:
    """
    Probes candidate 3-hop bridges (`Local -> Peer -> Hub -> Loop`) sequentially
    and returns on the first bridge that proves live downstream liquidity within max_fee_sats.
    """
    if not remote_pubkey or not bridge_hubs:
        return False, 0, 0, "No 3-hop bridge hubs available"

    last_err: Optional[str] = "3-hop bridges lacked liquidity"
    per_bridge_timeout = min(timeout, 10)
    for hub in bridge_hubs:
        hops = [remote_pubkey, hub, dest_pubkey]
        ok, fee, hops_count, err = probe_explicit_route_to_loop(
            config=config,
            hops=hops,
            amt=amt,
            timeout=per_bridge_timeout,
            outgoing_chan_id=outgoing_chan_id,
            max_fee_sats=max_fee_sats,
        )
        if ok:
            if winning_hops_out is not None:
                winning_hops_out[:] = hops
            return True, fee, hops_count, None
        if err:
            last_err = err
    return False, 0, 0, last_err


def _extract_route_hop_pubkeys(route: Any) -> List[str]:
    """Extracts complete hop pubkey sequence from an LND route dict, or [] if incomplete."""
    if not isinstance(route, dict):
        return []
    hops = route.get("hops")
    if not isinstance(hops, list) or len(hops) < 2:
        return []
    pubkeys = [h.get("pub_key", "") for h in hops if isinstance(h, dict) and h.get("pub_key")]
    return pubkeys if len(pubkeys) == len(hops) else []


def _parse_sendpayment_probe_result(output: Any) -> Tuple[bool, int, int, List[str]]:
    """
    Inspects `lncli sendpayment --json` output for proof that a fake-hash probe reached
    the destination (INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS / INCORRECT_PAYMENT_DETAILS).
    Returns (reached_destination, verified_fee_sats, hops_count, hop_pubkeys).
    """
    if not isinstance(output, dict):
        return False, 0, 0, []

    htlcs = output.get("htlcs") or []
    for htlc in htlcs:
        if not isinstance(htlc, dict):
            continue
        failure = htlc.get("failure") or {}
        code = failure.get("code", "")
        if code in ["INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS", "INCORRECT_PAYMENT_DETAILS"]:
            route = htlc.get("route") or {}
            verified_fee = int(route.get("total_fees", 0))
            hops_count = len(route.get("hops") or [])
            return True, verified_fee, hops_count, _extract_route_hop_pubkeys(route)

    failure_reason = output.get("failure_reason", "") or ""
    payment_error = output.get("payment_error", "") or ""
    acceptable_signals = [
        "INCORRECT_PAYMENT_DETAILS",
        "INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS",
        "FAILURE_REASON_INCORRECT_PAYMENT_DETAILS",
    ]
    if any(sig in failure_reason for sig in acceptable_signals) or any(
        sig in payment_error for sig in acceptable_signals
    ):
        if htlcs and isinstance(htlcs[-1], dict):
            last_route = htlcs[-1].get("route") or {}
            verified_fee = int(last_route.get("total_fees", 0))
            hops_count = len(last_route.get("hops") or [])
            return True, verified_fee, hops_count, _extract_route_hop_pubkeys(last_route)
        return True, 0, 0, []

    return False, 0, 0, []


def calculate_max_prepay_routing_fee(prepay_amt: int) -> int:
    """
    Mirrors loopd's default max prepay routing fee cap (~2% of prepay_amt + 10 sats, e.g. 610 sats for 30,000 sats).
    Returns 0 for non-positive prepay_amt.
    """
    if prepay_amt <= 0:
        return 0
    return max(1, int(prepay_amt * 0.02) + 10)


def probe_prepay_reachability(
    config: Any,
    dest_pubkey: str,
    prepay_amt: int,
    outgoing_chan_ids: Union[str, List[str]],
    timeout: int = 15,
    max_fee_sats: Optional[int] = None,
) -> Tuple[bool, int, int, Optional[str]]:
    """
    Pre-flight native LND pathfinder (`SendPaymentV2`) reachability probe for Loop's
    prepayment invoice (typically 30,000 sats) across the exact selected `outgoing_chan_ids`.

    Intentionally does NOT fall back to explicit `buildroute`/`sendtoroute` because `loopd`
    always routes prepayments using LND's native pathfinder restricted to `--channel`.
    Catches small-channel low-fee routing tarpits before initiating a swap that would time out.
    Returns (success, verified_fee_sats, hops_count, error_detail).
    """
    if isinstance(outgoing_chan_ids, str):
        chan_list = [outgoing_chan_ids.strip()] if outgoing_chan_ids.strip() else []
    elif isinstance(outgoing_chan_ids, list):
        chan_list = [str(c).strip() for c in outgoing_chan_ids if str(c).strip()]
    else:
        chan_list = []

    if not dest_pubkey or prepay_amt <= 0 or not chan_list:
        return False, 0, 0, "Invalid prepay reachability probe parameters"

    fee_limit = (
        max_fee_sats
        if (max_fee_sats is not None and max_fee_sats > 0)
        else calculate_max_prepay_routing_fee(prepay_amt)
    )
    eff_timeout = max(1, int(timeout))

    lncli_path = get_config_val(config, "paths", "lncli_path", "lncli")
    lnd_params = get_lnd_connection_params(config)
    fake_payment_hash = binascii.hexlify(os.urandom(32)).decode()

    cmd = [
        lncli_path,
        *lnd_params,
        "sendpayment",
        "--dest",
        dest_pubkey,
        "--amt",
        str(prepay_amt),
        "--payment_hash",
        fake_payment_hash,
    ]
    for cid in chan_list:
        cmd.extend(["--outgoing_chan_id", cid])
    cmd.extend(
        [
            "--timeout",
            f"{eff_timeout}s",
            "--fee_limit",
            str(fee_limit),
            "--force",
            "--json",
        ]
    )

    _, output, cmd_err = run_command(cmd, timeout=eff_timeout + 10, expect_json=True)
    reached, verified_fee, hops_count, _ = _parse_sendpayment_probe_result(output)
    if reached:
        return True, verified_fee, hops_count, None

    err_detail = cmd_err or "LND native pathfinder failed to route prepay"
    if isinstance(output, dict):
        err_detail = output.get("failure_reason") or output.get("payment_error") or err_detail
    return False, 0, 0, err_detail


def send_prepay_probe(
    config: Any,
    dest_pubkey: str,
    amt: int,
    outgoing_chan_id: str,
    remote_pubkey: str = "",
    timeout: int = 20,
    skip_probe: bool = False,
    max_fee_sats: Optional[int] = None,
    bridge_hubs: Optional[List[str]] = None,
    skip_direct_probe: bool = False,
    preferred_hops: Optional[List[str]] = None,
    verified_route_out: Optional[List[str]] = None,
) -> Tuple[bool, int, int, Optional[str]]:
    """
    Stage 2: Live route probe using a random 32-byte fake hash.
    Proves downstream liquidity without risking funds.
    When preferred_hops is supplied (e.g. during bisection refinement), tests that
    known-good explicit hop sequence first to avoid waiting on sendpayment timeouts.
    Falls back to direct 2-hop (`Local -> Peer -> Loop`) and fast 3-hop bridge
    (`Local -> Peer -> Hub -> Loop`) explicit probes when multi-hop sendpayment fails.
    Returns (success, verified_routing_fee, hops_count, error_detail).
    """
    if skip_probe:
        return True, 0, 0, None

    effective_skip_direct = skip_direct_probe
    effective_bridge_hubs = list(bridge_hubs) if bridge_hubs else []

    # 0. Fast-path explicit probe of known-good hops (e.g. from prior bisection lower bound)
    if preferred_hops and len(preferred_hops) >= 2:
        ok_pref, fee_pref, hops_pref, err_pref = probe_explicit_route_to_loop(
            config=config,
            hops=preferred_hops,
            amt=amt,
            timeout=min(timeout, 10),
            outgoing_chan_id=outgoing_chan_id,
            max_fee_sats=max_fee_sats,
        )
        if ok_pref:
            if verified_route_out is not None:
                verified_route_out[:] = list(preferred_hops)
            return True, fee_pref, hops_pref, None

        # Avoid duplicating the exact same failed explicit probe in fallbacks below.
        # 3-hop bridge fallback enforces the same max_fee_sats so always deduplicate it;
        # direct 2-hop fallback can report over-cap routes so only skip it on non-fee failures.
        pref_failed_fee_limit = bool(err_pref and "exceeds fee limit" in err_pref)
        if not pref_failed_fee_limit and remote_pubkey and list(preferred_hops) == [remote_pubkey, dest_pubkey]:
            effective_skip_direct = True
        if (
            remote_pubkey
            and effective_bridge_hubs
            and len(preferred_hops) == 3
            and preferred_hops[0] == remote_pubkey
            and preferred_hops[2] == dest_pubkey
        ):
            effective_bridge_hubs = [h for h in effective_bridge_hubs if h != preferred_hops[1]]

    lncli_path = get_config_val(config, "paths", "lncli_path", "lncli")
    lnd_params = get_lnd_connection_params(config)
    fake_payment_hash = binascii.hexlify(os.urandom(32)).decode()

    cmd = [
        lncli_path,
        *lnd_params,
        "sendpayment",
        "--dest",
        dest_pubkey,
        "--amt",
        str(amt),
        "--payment_hash",
        fake_payment_hash,
        "--outgoing_chan_id",
        str(outgoing_chan_id),
        "--timeout",
        f"{timeout}s",
        "--force",
        "--json",
    ]
    if max_fee_sats is not None and max_fee_sats > 0:
        cmd.extend(["--fee_limit", str(max_fee_sats)])

    _, output, _ = run_command(cmd, timeout=timeout + 10, expect_json=True)

    reached, verified_fee, hops_count, hop_pks = _parse_sendpayment_probe_result(output)
    if reached:
        if verified_route_out is not None and hop_pks:
            verified_route_out[:] = hop_pks
        return True, verified_fee, hops_count, None

    # 2. Multi-hop probe failed. If peer has a direct channel to Loop, probe the direct 2-hop channel!
    succ_dir, fee_dir, hops_dir = False, 0, 0
    if remote_pubkey and not effective_skip_direct:
        succ_dir, fee_dir, hops_dir, _ = probe_direct_route_to_loop(
            config,
            remote_pubkey,
            dest_pubkey,
            amt,
            timeout=timeout,
            outgoing_chan_id=outgoing_chan_id,
        )
        over_cap_dir = (
            max_fee_sats is not None
            and max_fee_sats > 0
            and fee_dir > max_fee_sats
        )
        if succ_dir and not (over_cap_dir and effective_bridge_hubs):
            if verified_route_out is not None:
                verified_route_out[:] = [remote_pubkey, dest_pubkey]
            return True, fee_dir, hops_dir, None

    # 3. Fast 3-hop bridge fallback (Local -> Peer -> Hub -> Loop)
    if remote_pubkey and effective_bridge_hubs:
        bridge_kwargs: Dict[str, Any] = {
            "config": config,
            "remote_pubkey": remote_pubkey,
            "dest_pubkey": dest_pubkey,
            "amt": amt,
            "bridge_hubs": effective_bridge_hubs,
            "timeout": timeout,
            "outgoing_chan_id": outgoing_chan_id,
            "max_fee_sats": max_fee_sats,
        }
        if verified_route_out is not None:
            bridge_kwargs["winning_hops_out"] = verified_route_out
        succ_3h, fee_3h, hops_3h, _ = probe_three_hop_bridges_to_loop(**bridge_kwargs)
        if succ_3h:
            return True, fee_3h, hops_3h, None

    if succ_dir:
        if verified_route_out is not None:
            verified_route_out[:] = [remote_pubkey, dest_pubkey]
        return True, fee_dir, hops_dir, None

    err_detail = "Insufficient liquidity on route to Loop"
    if isinstance(output, dict):
        err_detail = output.get("failure_reason") or output.get("payment_error") or err_detail
    return False, 0, 0, err_detail


def calculate_economic_cost(
    amt: int,
    service_fee: int,
    onchain_fee: int,
    routing_fee: int,
    local_fee_rate: int,
) -> Dict[str, Any]:
    """Computes full economic breakdown including opportunity cost."""
    # Opportunity cost: lost potential routing fee from draining local liquidity
    opportunity_cost = round((amt * local_fee_rate) / 1_000_000)
    total_cost = service_fee + onchain_fee + routing_fee + opportunity_cost
    effective_ppm = round((total_cost / amt) * 1_000_000) if amt > 0 else 0

    return {
        "server_fee": service_fee,
        "onchain_fee": onchain_fee,
        "routing_fee": routing_fee,
        "opportunity_cost": opportunity_cost,
        "total_cost": total_cost,
        "effective_ppm": effective_ppm,
    }


def get_loop_db_path(config: Any) -> Optional[str]:
    """
    Returns the configured or discovered path to Loop's SQLite database (Source of Truth).
    Checks [loop] -> loop_db_path and [paths] -> loop_db_path in config.ini,
    falling back to default ~/.loop/mainnet/loop_sqlite.db.
    """
    db_path = ""
    if hasattr(config, "get"):
        if config.has_section("loop"):
            db_path = config.get("loop", "loop_db_path", fallback="")
        if not db_path and config.has_section("paths"):
            db_path = config.get("paths", "loop_db_path", fallback="")

    if db_path:
        return os.path.expanduser(db_path.strip())

    default_path = os.path.expanduser("~/.loop/mainnet/loop_sqlite.db")
    if os.path.exists(default_path):
        return default_path

    return None


LOOP_STATE_MAP = {
    0: "INITIATED",
    1: "HTLC_PUBLISHED",
    2: "SUCCESS",
    3: "FAILED",
    4: "FAILED",
    5: "INVOICE_SETTLED",
    6: "SUCCESS",
    7: "FAILED",
    8: "HTLC_PUBLISHED",
    9: "PREIMAGE_REVEALED",
}


def fetch_loop_history_from_db(db_path: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Reads Loop Out swaps directly from Loop's SQLite database (Source of Truth)."""
    if not os.path.exists(db_path):
        return []

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sweeps';")
        has_sweeps = cur.fetchone() is not None

        if has_sweeps:
            query = """
            SELECT 
                hex(s.swap_hash) AS swap_id,
                s.initiation_time,
                s.amount_requested AS amount,
                s.label,
                lo.outgoing_chan_set,
                lo.dest_address,
                su.update_state,
                COALESCE(su.server_cost, 0) AS server_cost,
                COALESCE(su.onchain_cost, 0) AS onchain_cost,
                COALESCE(su.offchain_cost, 0) AS offchain_cost,
                sw.completed AS sweep_completed,
                sw.amt AS sweep_amt,
                sb.batch_tx_id
            FROM loopout_swaps lo
            JOIN swaps s ON lo.swap_hash = s.swap_hash
            LEFT JOIN (
                SELECT swap_hash, update_state, server_cost, onchain_cost, offchain_cost,
                       ROW_NUMBER() OVER (PARTITION BY swap_hash ORDER BY update_timestamp DESC) as rn
                FROM swap_updates
            ) su ON lo.swap_hash = su.swap_hash AND su.rn = 1
            LEFT JOIN sweeps sw ON lo.swap_hash = sw.swap_hash
            LEFT JOIN sweep_batches sb ON sw.batch_id = sb.id
            ORDER BY s.initiation_time DESC
            LIMIT ?;
            """
        else:
            query = """
            SELECT 
                hex(s.swap_hash) AS swap_id,
                s.initiation_time,
                s.amount_requested AS amount,
                s.label,
                lo.outgoing_chan_set,
                lo.dest_address,
                su.update_state,
                COALESCE(su.server_cost, 0) AS server_cost,
                COALESCE(su.onchain_cost, 0) AS onchain_cost,
                COALESCE(su.offchain_cost, 0) AS offchain_cost,
                NULL AS sweep_completed,
                NULL AS sweep_amt,
                NULL AS batch_tx_id
            FROM loopout_swaps lo
            JOIN swaps s ON lo.swap_hash = s.swap_hash
            LEFT JOIN (
                SELECT swap_hash, update_state, server_cost, onchain_cost, offchain_cost,
                       ROW_NUMBER() OVER (PARTITION BY swap_hash ORDER BY update_timestamp DESC) as rn
                FROM swap_updates
            ) su ON lo.swap_hash = su.swap_hash AND su.rn = 1
            ORDER BY s.initiation_time DESC
            LIMIT ?;
            """
        cur.execute(query, (limit,))
        rows = []
        for r in cur.fetchall():
            server_fee = int(r["server_cost"])
            onchain_fee = int(r["onchain_cost"])
            routing_fee = int(r["offchain_cost"])
            amt = int(r["amount"])

            sweep_completed = r["sweep_completed"]
            batch_tx_id = r["batch_tx_id"]
            sweep_amt = int(r["sweep_amt"]) if r["sweep_amt"] is not None else 0

            # If onchain fee is 0 in swap_updates but a sweep batch tx exists,
            # estimate/calculate the pending onchain fee from the sweep output
            if onchain_fee == 0 and batch_tx_id and sweep_amt > 0 and amt >= sweep_amt:
                onchain_fee = amt - sweep_amt

            total_cost = server_fee + onchain_fee + routing_fee
            ppm = int((total_cost * 1_000_000) / amt) if amt > 0 else 0

            state_code = r["update_state"]
            if state_code == 1 and batch_tx_id and (sweep_completed == 0 or sweep_completed is False):
                state_str = "PREIMAGE_REVEALED"
            else:
                state_str = LOOP_STATE_MAP.get(state_code, f"STATE_{state_code}" if state_code is not None else "INITIATED")

            raw_time = str(r["initiation_time"])
            formatted_time = raw_time.split(".")[0].replace(" +0000 UTC", "")

            rows.append({
                "swap_id": r["swap_id"].lower(),
                "initiation_time": formatted_time,
                "amount": amt,
                "label": r["label"] or "",
                "outgoing_chan_set": r["outgoing_chan_set"] or "",
                "server_fee": server_fee,
                "onchain_fee": onchain_fee,
                "routing_fee": routing_fee,
                "total_cost": total_cost,
                "effective_ppm": ppm,
                "status": state_str,
            })
        return rows
    finally:
        conn.close()


def fetch_loop_history_from_cli(config: Any, limit: int = 50) -> List[Dict[str, Any]]:
    """Queries loop listswaps via RPC CLI as fallback."""
    loop_cmd = resolve_loop_command(config)
    cmd = list(loop_cmd) + ["listswaps"]
    succ, out, _ = run_command(cmd, timeout=30, expect_json=True)
    if not succ or not isinstance(out, dict) or "swaps" not in out:
        return []

    raw_swaps = [s for s in out.get("swaps", []) if s.get("type") == "LOOP_OUT"]
    raw_swaps.sort(key=lambda s: int(s.get("initiation_time", 0)), reverse=True)

    rows = []
    for s in raw_swaps[:limit]:
        amt = int(s.get("amt", 0))
        server_fee = int(s.get("cost_server", 0))
        onchain_fee = int(s.get("cost_onchain", 0))
        routing_fee = int(s.get("cost_offchain", 0))
        total_cost = server_fee + onchain_fee + routing_fee
        ppm = int((total_cost * 1_000_000) / amt) if amt > 0 else 0

        ns_time = int(s.get("initiation_time", 0))
        if ns_time > 0:
            formatted_time = datetime.datetime.fromtimestamp(ns_time / 1e9, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        else:
            formatted_time = "UNKNOWN"

        chan_set = s.get("outgoing_chan_set", [])
        chan_str = ",".join(str(c) for c in chan_set) if isinstance(chan_set, list) else str(chan_set)

        rows.append({
            "swap_id": s.get("id", "").lower(),
            "initiation_time": formatted_time,
            "amount": amt,
            "label": s.get("label", ""),
            "outgoing_chan_set": chan_str,
            "server_fee": server_fee,
            "onchain_fee": onchain_fee,
            "routing_fee": routing_fee,
            "total_cost": total_cost,
            "effective_ppm": ppm,
            "status": s.get("state", "UNKNOWN"),
        })
    return rows


def fetch_loop_history(config: Any, limit: int = 50) -> Tuple[List[Dict[str, Any]], str]:
    """
    Fetches Loop Out history. First tries direct SQLite read from the configured
    or discovered loop_db_path (Source of Truth). If unavailable, falls back to RPC CLI (listswaps).
    Returns (swaps_list, source_description).
    """
    db_path = get_loop_db_path(config)
    if db_path and os.path.exists(db_path):
        try:
            swaps = fetch_loop_history_from_db(db_path, limit=limit)
            return swaps, f"Loop SQLite DB SOT ({db_path})"
        except Exception:
            pass

    swaps = fetch_loop_history_from_cli(config, limit=limit)
    return swaps, "Loop Daemon RPC (listswaps)"


def export_history_to_csv(swaps: List[Dict[str, Any]], csv_path: str) -> None:
    """Exports swap history records to CSV file."""
    if not swaps:
        return
    os.makedirs(os.path.dirname(os.path.abspath(csv_path)), exist_ok=True)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(swaps[0].keys())
        for s in swaps:
            writer.writerow(list(s.values()))


def read_single_keypress() -> str:
    """Reads a single keypress from standard input in raw mode using unbuffered os.read."""
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        raw_ch = os.read(fd, 1)
        if not raw_ch:
            return ""
        ch = raw_ch.decode("utf-8", errors="ignore")
        if ch == "\x1b":  # Escape sequence or bare Esc
            ready, _, _ = select.select([fd], [], [], 0.05)
            if not ready:
                return "\x1b"
            raw_ch2 = os.read(fd, 1)
            if not raw_ch2:
                return "\x1b"
            ch2 = raw_ch2.decode("utf-8", errors="ignore")
            if ch2 == "[":
                ready2, _, _ = select.select([fd], [], [], 0.05)
                if not ready2:
                    return "\x1b"
                raw_ch3 = os.read(fd, 1)
                if not raw_ch3:
                    return "\x1b"
                ch3 = raw_ch3.decode("utf-8", errors="ignore")
                return f"\x1b[{ch3}"
            return "\x1b"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def _format_swap_size_cell(c: Dict[str, Any]) -> str:
    """Formats candidate swap size cell with '*' if verified via iterative step-down."""
    suffix = "*" if c.get("probe_step_down") else ""
    return f"{c['proposed_amt']:,}{suffix}"


def _format_route_ppm_cell(c: Dict[str, Any]) -> str:
    """Formats candidate routing PPM cell with '!' indicator if over ceiling."""
    amt = c.get("proposed_amt", 0)
    routing_ppm = c.get("routing_ppm")
    if routing_ppm is None:
        routing_ppm = round((c.get("routing_fee", 0) / amt) * 1_000_000) if amt > 0 else 0
    suffix = "!" if c.get("exceeds_fee_cap") else ""
    return f"{routing_ppm:,}{suffix}"


def print_candidates_table(
    candidates: List[Dict[str, Any]],
    show_pubkey: bool = False,
) -> None:
    """Prints a formatted summary table of candidates with fee and cost breakdown."""
    table = PrettyTable()
    fields = [
        "#",
        "Alias",
        "Channel ID",
        "Local %",
        "Swap Size",
        "Loop Fee",
        "Sweep Fee",
        "Route Fee",
        "Route PPM",
        "Opp Cost",
        "Total Cost",
        "Net PPM",
    ]
    if show_pubkey:
        fields.insert(2, "Pubkey")
    table.field_names = fields
    table.align = "r"
    table.align["Alias"] = "l"
    table.align["#"] = "c"
    if show_pubkey:
        table.align["Pubkey"] = "l"
    for idx, c in enumerate(candidates, 1):
        row = [
            f"[{idx}]",
            c["alias"][:20],
            c["chan_id"],
            f"{c['local_ratio']:.1f}%",
            _format_swap_size_cell(c),
            f"{c['server_fee']:,}",
            f"{c['onchain_fee']:,}",
            f"{c['routing_fee']:,}",
            _format_route_ppm_cell(c),
            f"{c['opportunity_cost']:,}",
            f"{c['total_cost']:,}",
            f"{c['effective_ppm']:,}",
        ]
        if show_pubkey:
            pk = c.get("remote_pubkey", "")
            row.insert(2, (pk[:16] + "...") if len(pk) > 16 else pk)
        table.add_row(row)
    print(table)
    if any(c.get("probe_step_down") for c in candidates):
        print_color(
            "  * Stepped-down verified probe liquidity (usable MPP contribution capped to this amount).",
            Colors.WARNING,
        )


def interactive_menu_select(
    candidates: List[Dict[str, Any]],
    target_amt: Optional[int] = None,
    max_channels: int = 3,
    show_pubkey: bool = False,
    config: Optional[Any] = None,
    explicit_max_routing_fee_ppm: Optional[int] = None,
    explicit_leeway_pct: Optional[float] = None,
    mpp_headroom_pct: Optional[float] = None,
) -> Optional[Union[Dict[str, Any], List[Dict[str, Any]]]]:
    """
    Renders an interactive CLI terminal menu with arrow-key navigation,
    Spacebar multi-select toggling, and greedy batching fallback.
    """
    if not candidates:
        return None

    if not sys.stdin.isatty():
        # If target_amt is specified and exceeds first candidate's drainable surplus,
        # greedily pool top candidates to meet target_amt up to max_channels.
        first_cand_capacity = candidates[0].get("drainable_surplus", candidates[0]["proposed_amt"])
        if target_amt is not None and target_amt > first_cand_capacity:
            batch = []
            accumulated = 0
            for c in candidates:
                batch.append(c)
                accumulated += c.get("drainable_surplus", c.get("proposed_amt", 0))
                if accumulated >= target_amt or len(batch) >= max_channels:
                    break
            if len(batch) > 1:
                return batch

        # Non-interactive fallback
        print("\nAvailable Candidates:")
        print_candidates_table(candidates, show_pubkey=show_pubkey)
        try:
            prompt_msg = f"\nSelect candidate [1-{len(candidates)}] (comma-separated for multi) or [q] to cancel: "
            choice = input(prompt_msg).strip().lower()
            if not choice or choice == "q":
                return None
            if "," in choice:
                indices = [int(x.strip()) - 1 for x in choice.split(",") if x.strip().isdigit()]
                valid = [candidates[i] for i in indices if 0 <= i < len(candidates)]
                return valid if valid else None
            if choice.isdigit() and 1 <= int(choice) <= len(candidates):
                return candidates[int(choice) - 1]
        except (EOFError, KeyboardInterrupt):
            pass
        return None

    current_idx = 0
    total = len(candidates)
    selected_indices = set()

    while True:
        # Clear screen segment and render
        print("\x1b[2J\x1b[H", end="")  # Clear screen and move to top-left
        print_color("=== Lightning Loop Out - Economic Channel Selection ===", Colors.HEADER, bold=True)
        print_color(
            "Use [↑/k] & [↓/j] to navigate, [Space] to toggle multi-channel, [a] toggle all, [Enter] to select, [q] to cancel.\n",
            Colors.OKCYAN,
        )

        table = PrettyTable()
        fields = [
            "Sel",
            "Alias",
            "Channel ID",
            "Local %",
            "Swap Size",
            "Loop Fee",
            "Sweep Fee",
            "Route Fee",
            "Route PPM",
            "Opp Cost",
            "Total Cost",
            "Net PPM",
        ]
        if show_pubkey:
            fields.insert(2, "Pubkey")
        table.field_names = fields
        table.align = "r"
        table.align["Alias"] = "l"
        table.align["Sel"] = "c"
        if show_pubkey:
            table.align["Pubkey"] = "l"

        for idx, c in enumerate(candidates):
            is_active_cursor = idx == current_idx
            is_checked = idx in selected_indices

            cursor_mark = "▶" if is_active_cursor else " "
            check_mark = "[✓]" if is_checked else "[ ]"
            sel_display = f"{cursor_mark} {check_mark}"

            row = [
                sel_display,
                c["alias"][:20],
                c["chan_id"],
                f"{c['local_ratio']:.1f}%",
                _format_swap_size_cell(c),
                f"{c['server_fee']:,}",
                f"{c['onchain_fee']:,}",
                f"{c['routing_fee']:,}",
                _format_route_ppm_cell(c),
                f"{c['opportunity_cost']:,}",
                f"{c['total_cost']:,}",
                f"{c['effective_ppm']:,}",
            ]
            if show_pubkey:
                pk = c.get("remote_pubkey", "")
                row.insert(2, (pk[:16] + "...") if len(pk) > 16 else pk)

            if is_active_cursor:
                # Highlight active row in color
                row = [f"{Colors.OKGREEN}{Colors.BOLD}{val}{Colors.ENDC}" for val in row]
            elif is_checked:
                row = [f"{Colors.OKCYAN}{val}{Colors.ENDC}" for val in row]
            table.add_row(row)

        print(table)
        if any(c.get("probe_step_down") for c in candidates):
            print_color(
                "  * Stepped-down verified probe liquidity (usable MPP contribution capped to this amount).",
                Colors.WARNING,
            )
        print()

        if selected_indices:
            sel_list = [candidates[i] for i in sorted(selected_indices)]
            if len(sel_list) == 1:
                swap_size = sel_list[0]["proposed_amt"]
            elif target_amt and target_amt > 0:
                swap_size = min(target_amt, MAX_LOOP_OUT_SATS)
            else:
                swap_size = min(c["proposed_amt"] for c in sel_list)

            est_rf, est_rppm = estimate_multi_channel_routing_fee(sel_list, swap_size)
            combined_surplus = sum(int(c.get("drainable_surplus", c["proposed_amt"])) for c in sel_list)
            sel_prepay = max(
                (int(c.get("prepay_amt", DEFAULT_PREPAY_SATS)) for c in sel_list),
                default=DEFAULT_PREPAY_SATS,
            )
            safe_max = calculate_safe_max_swap_size(
                selected_channels=sel_list,
                config=config if config is not None else {},
                explicit_max_routing_fee_ppm=explicit_max_routing_fee_ppm,
                explicit_leeway_pct=explicit_leeway_pct,
                prepay_amt=sel_prepay,
                mpp_headroom_pct=mpp_headroom_pct,
            )
            ppms = [c["effective_ppm"] for c in sel_list]
            costs = [scale_cost_to_swap_amt(c, swap_size) for c in sel_list]
            min_ppm, max_ppm = min(ppms), max(ppms)
            min_cost, max_cost = min(costs), max(costs)
            ppm_str = f"{min_ppm:,} ppm" if min_ppm == max_ppm else f"{min_ppm:,} – {max_ppm:,} ppm"
            cost_str = f"{min_cost:,} sats" if min_cost == max_cost else f"{min_cost:,} – {max_cost:,} sats"

            safe_max_note = ""
            if safe_max < swap_size:
                ref_amt = safe_max if safe_max >= MIN_LOOP_OUT_SATS else swap_size
                _, footer_slivers = calculate_effective_mpp_liquidity(sel_list, ref_amt)
                sliver_tag = (
                    f" (excl. {len(footer_slivers)} small chan <{MPP_MIN_SHARD_FRACTION * 100:g}%)"
                    if footer_slivers
                    else ""
                )
                if safe_max >= MIN_LOOP_OUT_SATS:
                    safe_max_note = f" | Safe Max: {safe_max:,} sats{sliver_tag}"
                else:
                    safe_max_note = f" | Safe Max: < {MIN_LOOP_OUT_SATS:,} sats{sliver_tag}"

            print_color(
                f"Multi-Select Active ({len(selected_indices)} chans): Fixed Swap Size {swap_size:,} sats "
                f"| Drainable: {combined_surplus:,} sats{safe_max_note} "
                f"| Est Route Fee: {est_rf:,} sats ({est_rppm:,} ppm) "
                f"| Net PPM: {ppm_str} (Est Cost: {cost_str})",
                Colors.OKGREEN if safe_max >= swap_size else Colors.WARNING,
                bold=True,
            )
            print_color("Press [Enter] to execute multi-channel swap with selected channels.", Colors.OKBLUE)
        else:
            selected_cand = candidates[current_idx]
            print_color(
                f"Active: {selected_cand['alias']} | Swap: {selected_cand['proposed_amt']:,} sats | Total Cost: {selected_cand['total_cost']:,} sats ({selected_cand['effective_ppm']} ppm)",
                Colors.OKBLUE,
                bold=True,
            )

        key = read_single_keypress()
        if key in ("\x1b[A", "k", "K"):  # Up
            current_idx = (current_idx - 1) % total
        elif key in ("\x1b[B", "j", "J"):  # Down
            current_idx = (current_idx + 1) % total
        elif key == " ":  # Space toggles selection
            if current_idx in selected_indices:
                selected_indices.remove(current_idx)
            else:
                if len(selected_indices) < max_channels:
                    selected_indices.add(current_idx)
                else:
                    print_color(f"Max channels ({max_channels}) reached!", Colors.WARNING)
                    time.sleep(0.3)
        elif key in ("a", "A"):  # Toggle all up to max_channels
            if len(selected_indices) == min(total, max_channels):
                selected_indices.clear()
            else:
                selected_indices = set(range(min(total, max_channels)))
        elif key in ("\r", "\n"):  # Enter to confirm
            if selected_indices:
                return [candidates[i] for i in sorted(selected_indices)]
            return candidates[current_idx]
        elif key in ("q", "Q", "\x1b"):  # Quit or Escape
            print_color("\nLoop Out selection cancelled.", Colors.WARNING)
            return None



def ppm_to_sats(amt: int, ppm: int) -> int:
    """
    Converts a parts-per-million (PPM) fee rate ceiling into satoshis for a given swap amount.
    Returns 0 if amt <= 0 or ppm <= 0; otherwise at least 1 sat.
    """
    if amt <= 0 or ppm <= 0:
        return 0
    return max(1, round((amt * ppm) / 1_000_000))


def scale_cost_to_swap_amt(channel: Dict[str, Any], total_swap_amt: int) -> int:
    """
    Scales a candidate channel's evaluated total_cost from its probed proposed_amt
    to total_swap_amt so multi-channel cost ranges and logged totals match the
    actual swap volume on forced MPP splits.
    """
    total_cost = int(channel.get("total_cost", 0))
    proposed_amt = int(channel.get("proposed_amt", 0))
    if proposed_amt > 0 and total_swap_amt > 0 and proposed_amt != total_swap_amt:
        return round((total_cost / proposed_amt) * total_swap_amt)
    return total_cost


def estimate_multi_channel_routing_fee(
    selected_channels: List[Dict[str, Any]],
    total_swap_amt: int,
) -> Tuple[int, int]:
    """
    Estimates conservative (worst-case feasible) off-chain routing fee in satoshis and PPM
    for single- or multi-channel Loop Out swaps.

    - For single-channel swaps, returns the probed fee (proportionally scaled if total_swap_amt differs).
    - For multi-channel swaps, allocates total_swap_amt across channels starting from the most expensive
      verified routing rate up to each channel's drainable_surplus. When any single channel can carry
      total_swap_amt (pure route diversity), this equals routing 100% through the costliest channel;
      when MPP splitting is required, it sums the weighted shard costs across required channels.
    """
    if not selected_channels or total_swap_amt <= 0:
        return 0, 0

    if len(selected_channels) == 1:
        c = selected_channels[0]
        proposed = c.get("proposed_amt", 0)
        fee = int(c.get("routing_fee", 0))
        if proposed > 0 and proposed != total_swap_amt:
            est_fee = round((fee / proposed) * total_swap_amt)
        else:
            est_fee = fee
        est_ppm = round((est_fee / total_swap_amt) * 1_000_000) if total_swap_amt > 0 else 0
        return est_fee, est_ppm

    rated = []
    for c in selected_channels:
        proposed = c.get("proposed_amt", 0)
        fee = int(c.get("routing_fee", 0))
        surplus = int(c.get("drainable_surplus", proposed))
        rate = (fee / proposed) if proposed > 0 else 0.0
        rated.append((rate, surplus, proposed, fee))

    # Worst-case feasible allocation: fill highest-rate channels first up to drainable_surplus.
    rated.sort(key=lambda item: item[0], reverse=True)
    remaining = total_swap_amt
    total_fee = 0.0
    for rate, surplus, proposed, fee in rated:
        if remaining <= 0:
            break
        alloc = min(remaining, max(0, surplus))
        if alloc == proposed and proposed > 0:
            total_fee += fee
        else:
            total_fee += alloc * rate
        remaining -= alloc

    # If selected channels combined cannot cover total_swap_amt, price remaining at max rate.
    if remaining > 0 and rated:
        total_fee += remaining * rated[0][0]

    est_fee = round(total_fee)
    est_ppm = round((est_fee / total_swap_amt) * 1_000_000) if total_swap_amt > 0 else 0
    return est_fee, est_ppm


def validate_payment_timeout(payment_timeout: Optional[str]) -> Optional[str]:
    """Validates an optional Go duration string (e.g. '10m', '600s', '1h')."""
    if payment_timeout is None:
        return None
    cleaned = payment_timeout.strip()
    if not cleaned:
        return None
    if not PAYMENT_TIMEOUT_RE.match(cleaned):
        raise ValueError(
            f"Invalid payment_timeout '{cleaned}'. Expected duration like '10m', '600s', or '1h'."
        )
    return cleaned


def calculate_effective_mpp_liquidity(
    selected_channels: List[Dict[str, Any]],
    total_swap_amt: int,
    min_shard_fraction: float = MPP_MIN_SHARD_FRACTION,
) -> Tuple[int, List[Dict[str, Any]]]:
    """
    Computes usable drainable liquidity for MPP splitting alongside any "sliver" channels.

    LND's MPP splitter partitions payments into power-of-2 shards (50%, 25%, 12.5%, ...).
    On multi-channel swaps (len > 1), any channel whose verified drainable surplus is smaller
    than a primary 1/8th shard (total_swap_amt * min_shard_fraction) cannot reliably absorb
    its share of the initial split and is excluded from effective MPP capacity (treated as
    bonus route diversity instead of counted toward Safe Max).

    Single-channel swaps never use MPP sharding and always return (total_drainable, []).
    """
    if not selected_channels:
        return 0, []

    if len(selected_channels) == 1:
        only_surplus = int(selected_channels[0].get("drainable_surplus", selected_channels[0].get("proposed_amt", 0)))
        return max(0, only_surplus), []

    min_shard_sats = int(max(0, total_swap_amt) * max(0.0, min_shard_fraction))
    effective_drainable = 0
    sliver_channels: List[Dict[str, Any]] = []
    for c in selected_channels:
        surplus = max(0, int(c.get("drainable_surplus", c.get("proposed_amt", 0))))
        if surplus < min_shard_sats:
            sliver_channels.append(c)
        else:
            effective_drainable += surplus
    return effective_drainable, sliver_channels


def _get_config_mpp_headroom_pct(config: Any) -> float:
    """Reads [loop] mpp_headroom_pct from config, defaulting to DEFAULT_MPP_HEADROOM_PCT (20%)."""
    raw = get_config_val(config, "loop", "mpp_headroom_pct", DEFAULT_MPP_HEADROOM_PCT)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_MPP_HEADROOM_PCT
    return float(raw)


def validate_multi_channel_liquidity(
    selected_channels: List[Dict[str, Any]],
    total_swap_amt: int,
    max_routing_fee_sats: int,
    prepay_amt: int = DEFAULT_PREPAY_SATS,
    mpp_headroom_pct: float = DEFAULT_MPP_HEADROOM_PCT,
) -> Dict[str, Any]:
    """
    Validates that selected outbound channel(s) have enough combined drainable liquidity
    for the swap amount, routing fee budget, and Loop prepay invoice (with shard-aware MPP headroom).
    Note: drainable_surplus already excludes a conservative 5% (min 100k sat) per-channel reserve.
    """
    if not math.isfinite(mpp_headroom_pct) or mpp_headroom_pct < 0:
        raise ValueError("mpp_headroom_pct must be a finite number >= 0")

    total_drainable = sum(
        int(c.get("drainable_surplus", c.get("proposed_amt", 0)))
        for c in selected_channels
    )
    effective_drainable, sliver_channels = calculate_effective_mpp_liquidity(
        selected_channels, total_swap_amt
    )
    fee_sats = max(0, max_routing_fee_sats)
    prepay_sats = max(0, prepay_amt)
    recommended_required = total_swap_amt + fee_sats + prepay_sats
    headroom_sats = total_drainable - recommended_required
    utilization_pct = (recommended_required / total_drainable * 100.0) if total_drainable > 0 else 100.0

    # Check raw LND reserve spendable capacity (honoring live local_chan_reserve_sat when present)
    raw_spendable = None
    if selected_channels and all("local_balance" in c and "capacity" in c for c in selected_channels):
        raw_spendable = sum(
            max(
                0,
                int(c["local_balance"])
                - max(
                    100_000,
                    int(int(c["capacity"]) * 0.01),
                    max(0, int(c.get("local_chan_reserve_sat", 0) or 0)),
                ),
            )
            for c in selected_channels
        )

    if total_drainable < total_swap_amt:
        shortfall = total_swap_amt - total_drainable
        return {
            "ok": False,
            "severity": "error",
            "total_drainable": total_drainable,
            "effective_drainable": effective_drainable,
            "sliver_channels": sliver_channels,
            "mpp_headroom_pct": mpp_headroom_pct,
            "required_sats": recommended_required,
            "headroom_sats": headroom_sats,
            "utilization_pct": utilization_pct,
            "message": (
                f"Insufficient combined drainable liquidity ({total_drainable:,} sats) for swap amount "
                f"({total_swap_amt:,} sats; shortfall {shortfall:,} sats). Reduce --amt or select additional channels."
            ),
        }

    if raw_spendable is not None and raw_spendable < recommended_required:
        shortfall = recommended_required - raw_spendable
        return {
            "ok": False,
            "severity": "error",
            "total_drainable": total_drainable,
            "effective_drainable": effective_drainable,
            "sliver_channels": sliver_channels,
            "mpp_headroom_pct": mpp_headroom_pct,
            "required_sats": recommended_required,
            "headroom_sats": raw_spendable - recommended_required,
            "utilization_pct": (recommended_required / raw_spendable * 100.0) if raw_spendable > 0 else 100.0,
            "message": (
                f"Insufficient spendable balance above LND channel reserves ({raw_spendable:,} sats) for "
                f"swap + fee budget + prepay ({recommended_required:,} sats; shortfall {shortfall:,} sats). "
                "Reduce --amt or select additional channels."
            ),
        }

    # For multi-channel MPP swaps, LND splits in power-of-2 shards (50%, 25%, 12.5%) and holds
    # concurrent retries in-flight; insufficient headroom or sliver channels (< 12.5% shard size)
    # frequently trigger `commitment transaction dips peer below chan reserve` failures.
    headroom_mult = 1.0 + (mpp_headroom_pct / 100.0)
    required_with_headroom = round(recommended_required * headroom_mult)
    if len(selected_channels) > 1 and effective_drainable < required_with_headroom:
        eff_utilization_pct = (recommended_required / effective_drainable * 100.0) if effective_drainable > 0 else 100.0
        eff_headroom_sats = effective_drainable - recommended_required
        if sliver_channels:
            sliver_desc = ", ".join(
                f"{c.get('alias') or c.get('chan_id', '?')} "
                f"({int(c.get('drainable_surplus', c.get('proposed_amt', 0))):,} sat)"
                for c in sliver_channels
            )
            msg = (
                f"Tight MPP liquidity headroom: {effective_drainable:,} sats effective drainable "
                f"(excluding {len(sliver_channels)} sliver channel(s) < {MPP_MIN_SHARD_FRACTION * 100:g}% shard: {sliver_desc}) "
                f"vs {recommended_required:,} sats needed (swap + fee budget + {prepay_sats:,} sat prepay; "
                f"{eff_utilization_pct:.1f}% utilized; needs ≥{mpp_headroom_pct:g}% headroom). "
                "LND MPP retries may hit channel reserve limits; consider lowering --amt or swapping sliver channels for larger peers."
            )
        else:
            msg = (
                f"Tight MPP liquidity headroom: {total_drainable:,} sats drainable vs {recommended_required:,} sats "
                f"needed (swap + fee budget + {prepay_sats:,} sat prepay; {utilization_pct:.1f}% utilized; "
                f"needs ≥{mpp_headroom_pct:g}% headroom). "
                "LND MPP retries may hit channel reserve limits; consider lowering --amt or adding another channel."
            )
        return {
            "ok": True,
            "severity": "warning",
            "total_drainable": total_drainable,
            "effective_drainable": effective_drainable,
            "sliver_channels": sliver_channels,
            "mpp_headroom_pct": mpp_headroom_pct,
            "required_sats": recommended_required,
            "headroom_sats": eff_headroom_sats,
            "utilization_pct": eff_utilization_pct,
            "message": msg,
        }

    return {
        "ok": True,
        "severity": "ok",
        "total_drainable": total_drainable,
        "effective_drainable": effective_drainable,
        "sliver_channels": sliver_channels,
        "mpp_headroom_pct": mpp_headroom_pct,
        "required_sats": recommended_required,
        "headroom_sats": headroom_sats,
        "utilization_pct": utilization_pct,
        "message": "",
    }


def calculate_safe_max_swap_size(
    selected_channels: List[Dict[str, Any]],
    config: Any,
    explicit_max_routing_fee_ppm: Optional[int] = None,
    explicit_leeway_pct: Optional[float] = None,
    prepay_amt: int = DEFAULT_PREPAY_SATS,
    mpp_headroom_pct: Optional[float] = None,
) -> int:
    """
    Computes the exact maximum swap size (in satoshis) for selected_channels that passes
    validate_multi_channel_liquidity() with severity == "ok" — accounting for routing fee
    budget (PPM ceiling, unbounded probed fee, or leeway), Loop prepay, raw LND channel
    reserves, shard-aware sliver exclusion (<12.5% shard size), and configurable
    multi-channel MPP headroom (default 20%).

    Returns 0 if even MIN_LOOP_OUT_SATS cannot safely fit.
    """
    eff_headroom_pct = (
        float(mpp_headroom_pct)
        if mpp_headroom_pct is not None
        else _get_config_mpp_headroom_pct(config)
    )
    if not math.isfinite(eff_headroom_pct) or eff_headroom_pct < 0:
        raise ValueError("mpp_headroom_pct must be a finite number >= 0")

    if not selected_channels:
        return 0

    total_drainable = sum(
        int(c.get("drainable_surplus", c.get("proposed_amt", 0)))
        for c in selected_channels
    )
    upper = min(total_drainable, MAX_LOOP_OUT_SATS)
    if upper < MIN_LOOP_OUT_SATS:
        return 0

    def _is_safe(amt: int) -> bool:
        est_fee, _ = estimate_multi_channel_routing_fee(selected_channels, amt)
        rf_budget = calculate_max_routing_fee_budget(
            probed_routing_fee=est_fee,
            config=config,
            swap_amt=amt,
            explicit_max_routing_fee_ppm=explicit_max_routing_fee_ppm,
            explicit_leeway_pct=explicit_leeway_pct,
        )
        eff_fee = rf_budget if rf_budget > 0 else est_fee
        check = validate_multi_channel_liquidity(
            selected_channels=selected_channels,
            total_swap_amt=amt,
            max_routing_fee_sats=eff_fee,
            prepay_amt=prepay_amt,
            mpp_headroom_pct=eff_headroom_pct,
        )
        return bool(check["ok"] and check["severity"] == "ok")

    if not _is_safe(MIN_LOOP_OUT_SATS):
        return 0
    if _is_safe(upper):
        return upper

    lo = MIN_LOOP_OUT_SATS
    hi = upper - 1
    best = MIN_LOOP_OUT_SATS
    while lo <= hi:
        mid = (lo + hi) // 2
        if _is_safe(mid):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _get_config_optional_int(config: Any, section: str, option: str) -> Optional[int]:
    """Reads an optional integer config value, returning None if unset or blank."""
    raw = get_config_val(config, section, option, "")
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw
    raw_str = str(raw).strip()
    if not raw_str:
        return None
    return int(raw_str)


def calculate_max_routing_fee_budget(
    probed_routing_fee: int,
    config: Any,
    swap_amt: int = 0,
    explicit_max_routing_fee_ppm: Optional[int] = None,
    explicit_leeway_pct: Optional[float] = None,
) -> int:
    """
    Calculates the max off-chain routing fee budget (in satoshis) to pass to `litloop out`.
    - If explicit_max_routing_fee_ppm == 0, returns 0 (unbounded / loop daemon default).
    - If explicit_max_routing_fee_ppm > 0, converts that PPM ceiling to satoshis for swap_amt.
    - Else if [loop] max_routing_fee_ppm is configured (> 0), converts that PPM ceiling to satoshis.
    - Otherwise applies percentage leeway (default 100% / 2.0x) plus base satoshi buffer (default 500)
      on top of probed_routing_fee.
    """
    if explicit_max_routing_fee_ppm is not None:
        if explicit_max_routing_fee_ppm < 0:
            raise ValueError("explicit_max_routing_fee_ppm must be >= 0")
        if explicit_max_routing_fee_ppm == 0:
            return 0
        if swap_amt <= 0:
            raise ValueError("swap_amt must be > 0 when converting max routing fee PPM to satoshis")
        return ppm_to_sats(swap_amt, explicit_max_routing_fee_ppm)

    cfg_max_ppm = _get_config_optional_int(config, "loop", "max_routing_fee_ppm")
    if cfg_max_ppm is not None and cfg_max_ppm > 0:
        if swap_amt <= 0:
            raise ValueError("swap_amt must be > 0 when converting max_routing_fee_ppm to satoshis")
        return ppm_to_sats(swap_amt, cfg_max_ppm)

    if explicit_leeway_pct is not None:
        leeway_pct = float(explicit_leeway_pct)
    else:
        raw_leeway = get_config_val(config, "loop", "fee_leeway_pct", 100.0)
        leeway_pct = float(raw_leeway) if str(raw_leeway).strip() != "" else 100.0

    raw_base = get_config_val(config, "loop", "fee_leeway_base_sats", 500)
    base_buffer = int(raw_base) if str(raw_base).strip() != "" else 500

    multiplier = 1.0 + (max(0.0, leeway_pct) / 100.0)
    return int(probed_routing_fee * multiplier) + base_buffer


def execute_loop_out(
    config: Any,
    channel_id: Union[str, List[str]],
    amt: int,
    conf_target: int = 9,
    max_routing_fee: int = 0,
    dest_addr: Optional[str] = None,
    alias: str = "",
    payment_timeout: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Executes litloop out / loop out with specified channel(s), amount, conf_target, and fees.
    channel_id can be a single short channel ID string or a list of channel IDs.
    max_routing_fee is in satoshis (passed to --max_swap_routing_fee).
    payment_timeout is an optional Go duration string (e.g., '10m', '600s').
    """
    payment_timeout = validate_payment_timeout(payment_timeout)

    if isinstance(channel_id, list):
        chan_arg = ",".join(str(c) for c in channel_id)
        chan_label = f"{len(channel_id)} chans"
    else:
        chan_arg = str(channel_id)
        chan_label = chan_arg

    if alias:
        if chan_label in alias or f"({chan_label})" in alias:
            label = f"Loop-Out: {alias}"
        else:
            label = f"Loop-Out: {alias} ({chan_label})"
    else:
        label = f"Loop-Out: {chan_label}"

    loop_cmd = resolve_loop_command(config)
    cmd = list(loop_cmd) + [
        "out",
        "--amt",
        str(amt),
        "--channel",
        chan_arg,
        "--conf_target",
        str(conf_target),
        "--label",
        label,
        "--force",
    ]

    if max_routing_fee > 0:
        cmd.extend(["--max_swap_routing_fee", str(max_routing_fee)])
    if dest_addr:
        cmd.extend(["--addr", dest_addr])
    if payment_timeout:
        cmd.extend(["--payment_timeout", payment_timeout])

    if dry_run:
        fake_swap_id = "dry-run-swap-" + binascii.hexlify(os.urandom(16)).decode()
        display_cmd = []
        for idx, token in enumerate(cmd):
            if idx > 0 and cmd[idx - 1] == "--label":
                display_cmd.append(f'"{token}"')
            else:
                display_cmd.append(token)
        print_color(f"  Command: {' '.join(display_cmd)}", Colors.WARNING)
        return {"success": True, "swap_id": fake_swap_id, "dry_run": True}

    print_color(f"\nInitiating Loop Out: {' '.join(cmd)}", Colors.OKBLUE, bold=True)
    success, output, err = run_command(cmd, timeout=120)

    if not success or not output:
        print_color(f"Failed to initiate loop out: {err}", Colors.FAIL, bold=True)
        return {"success": False, "error": err, "dry_run": False}

    # Extract swap ID from output if available
    swap_id = "unknown_swap_id"
    for line in output.splitlines():
        if "Swap initiated" in line or "Swap ID" in line or "swap hash" in line.lower():
            parts = line.split()
            if len(parts) > 1:
                swap_id = parts[-1].strip(".:,")

    print_color("✓ Swap Initiated Successfully!", Colors.OKGREEN, bold=True)
    print_color(output, Colors.OKCYAN)
    return {"success": True, "swap_id": swap_id, "output": output, "dry_run": False}


def evaluate_single_candidate(
    c: Dict[str, Any],
    config: Any,
    loop_cmd: List[str],
    loop_pubkey: str,
    conf_target: int,
    probe_timeout: int,
    skip_prepay_probe: bool,
    print_lock: Optional[Any] = None,
    max_routing_fee_ppm: Optional[int] = None,
    probe_steps: int = DEFAULT_PROBE_STEPS,
    loop_peers: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    local_pubkey: str = "",
    probe_refine_steps: int = DEFAULT_PROBE_REFINE_STEPS,
) -> Optional[Dict[str, Any]]:
    """
    Evaluates a single candidate channel via queryroutes and live prepay probing,
    with bounded iterative halving (e.g. 100% -> 50% -> 25%), smart binary-search
    liquidity refinement on the proven (lo, hi) bracket after step-down, and fast
    3-hop bridge fallback.
    """
    chan_id = c["chan_id"]
    initial_amt = int(c["proposed_amt"])
    alias = c["alias"]
    remote_pubkey = c.get("remote_pubkey", "")

    def log(msg: str):
        if print_lock:
            with print_lock:
                print(msg)
        else:
            print(msg)

    log(f"  → Checking {alias[:20]} ({chan_id}) for {initial_amt:,} sats...")

    probe_amounts = (
        [initial_amt]
        if skip_prepay_probe
        else compute_probe_amounts(initial_amt, probe_steps=probe_steps, min_amt=MIN_LOOP_OUT_SATS)
    )

    peer_channels: Optional[List[Dict[str, Any]]] = None

    def _probe_at_amount(
        target_amt: int,
        step_timeout: int,
        preferred_hops: Optional[List[str]] = None,
        capture_route: bool = False,
    ) -> Tuple[bool, int, int, Optional[str], List[str]]:
        nonlocal peer_channels

        step_max_fee_sats = (
            ppm_to_sats(target_amt, max_routing_fee_ppm)
            if max_routing_fee_ppm is not None and max_routing_fee_ppm > 0
            else None
        )

        # Skip doomed 2-hop direct buildroute when Loop peer graph shows no direct channel capable of target_amt
        step_skip_direct = False
        if loop_peers and remote_pubkey:
            direct_policies = loop_peers.get(remote_pubkey, [])
            step_skip_direct = not any(
                int(p.get("capacity", 0)) >= target_amt and int(p.get("max_htlc_sats", 0)) >= target_amt
                for p in direct_policies
            )

        # Stage 1: queryroutes (read-only graph check)
        route_ok, route_fee, hops = query_route_to_loop(
            config,
            loop_pubkey,
            target_amt,
            chan_id,
            dry_run=False,
            max_fee_sats=step_max_fee_sats,
        )
        if not route_ok:
            return False, 0, 0, "Queryroutes found no route to Loop node", []

        # Prepare 3-hop bridge hubs once per candidate when Loop peer graph is available
        bridge_hubs: Optional[List[str]] = None
        if not skip_prepay_probe and loop_peers and remote_pubkey:
            if peer_channels is None:
                peer_channels = fetch_node_channels(config, remote_pubkey, timeout=min(probe_timeout, 15))
            if peer_channels:
                bridge_hubs = find_three_hop_bridges_to_loop(
                    peer_channels=peer_channels,
                    remote_pubkey=remote_pubkey,
                    dest_pubkey=loop_pubkey,
                    loop_peers=loop_peers,
                    amt=target_amt,
                    max_routing_fee_ppm=max_routing_fee_ppm,
                    max_bridges=DEFAULT_MAX_THREE_HOP_BRIDGES,
                    local_pubkey=local_pubkey,
                    outgoing_chan_id=chan_id,
                )

        # Stage 2: Prepay probe with fake hash (proves live liquidity without spending funds)
        captured_route: List[str] = []
        probe_kwargs: Dict[str, Any] = {
            "config": config,
            "dest_pubkey": loop_pubkey,
            "amt": target_amt,
            "outgoing_chan_id": chan_id,
            "remote_pubkey": remote_pubkey,
            "timeout": step_timeout,
            "skip_probe": skip_prepay_probe,
            "max_fee_sats": step_max_fee_sats,
        }
        if bridge_hubs:
            probe_kwargs["bridge_hubs"] = bridge_hubs
        if step_skip_direct:
            probe_kwargs["skip_direct_probe"] = True
        if preferred_hops:
            probe_kwargs["preferred_hops"] = preferred_hops
        if capture_route:
            probe_kwargs["verified_route_out"] = captured_route

        probe_ok, verified_fee, verified_hops, probe_err = send_prepay_probe(**probe_kwargs)
        if not probe_ok:
            return False, 0, 0, probe_err or "Insufficient liquidity on route to Loop", []

        if skip_prepay_probe:
            eff_fee = route_fee
            eff_hops = hops
        else:
            eff_fee = verified_fee if verified_hops > 0 else route_fee
            eff_hops = verified_hops if verified_hops > 0 else hops
        return True, eff_fee, eff_hops, None, captured_route

    verified_amt: Optional[int] = None
    verified_step_idx = 0
    last_failed_amt: Optional[int] = None
    verified_route: List[str] = []
    actual_fee = 0
    actual_hops = 0
    last_err: Optional[str] = None

    for step_idx, step_amt in enumerate(probe_amounts):
        if step_idx > 0:
            log(f"    ↳ Stepping down probe for {alias[:20]} to {step_amt:,} sats (step {step_idx}/{len(probe_amounts) - 1})...")

        step_timeout = compute_step_probe_timeout(probe_timeout, step_idx)
        ok, fee, hops, err, route_hops = _probe_at_amount(
            step_amt,
            step_timeout,
            capture_route=(not skip_prepay_probe and probe_refine_steps > 0 and step_idx > 0),
        )
        if not ok:
            last_failed_amt = step_amt
            last_err = err
            continue

        verified_amt = step_amt
        verified_step_idx = step_idx
        actual_fee = fee
        actual_hops = hops
        verified_route = route_hops
        break

    if verified_amt is None:
        log(f"    ✗ Prepay probe failed for {alias[:20]}: {last_err}")
        return None

    # Smart bounded binary-search refinement on proven bracket (lo, hi) when a step-down occurred
    step_down_amt = verified_amt
    refine_probes_run = 0
    refine_bracket: Optional[Tuple[int, int]] = None

    def _exceeds_cap(amt_val: int, fee_val: int) -> bool:
        if max_routing_fee_ppm is None or max_routing_fee_ppm <= 0 or amt_val <= 0:
            return False
        return round((fee_val / amt_val) * 1_000_000) > max_routing_fee_ppm

    if (
        not skip_prepay_probe
        and probe_refine_steps > 0
        and verified_step_idx > 0
        and last_failed_amt is not None
        and last_failed_amt > verified_amt
    ):
        lo = verified_amt
        hi = last_failed_amt
        min_bracket_sats = compute_refine_min_bracket(initial_amt)
        lo_exceeds_cap = _exceeds_cap(lo, actual_fee)

        for refine_idx in range(1, probe_refine_steps + 1):
            mid = compute_bisection_midpoint(lo, hi, min_bracket_sats)
            if mid is None:
                log(
                    f"    ↳ Stopping refinement early for {alias[:20]} "
                    f"(bracket {hi - lo:,} < {min_bracket_sats:,} sat threshold)."
                )
                break

            refine_probes_run += 1
            refine_timeout = compute_step_probe_timeout(probe_timeout, verified_step_idx + refine_idx)
            log(
                f"    ↳ Refining {alias[:20]} [{lo:,} .. {hi:,}] "
                f"(step {refine_idx}/{probe_refine_steps}): probing {mid:,} sats..."
            )
            mid_ok, mid_fee, mid_hops, mid_err, mid_route = _probe_at_amount(
                mid,
                refine_timeout,
                preferred_hops=verified_route if verified_route else None,
                capture_route=True,
            )
            if not mid_ok:
                hi = mid
                log(f"      ↓ {mid:,} sats failed ({mid_err}) → bracket [{lo:,} .. {hi:,}]")
                continue

            mid_ppm = round((mid_fee / mid) * 1_000_000) if mid > 0 else 0
            mid_exceeds_cap = _exceeds_cap(mid, mid_fee)
            if not lo_exceeds_cap and mid_exceeds_cap:
                hi = mid
                log(
                    f"      ↓ {mid:,} sats exceeded {max_routing_fee_ppm:,} ppm cap "
                    f"({mid_ppm:,} ppm) → preserving within-cap bracket [{lo:,} .. {hi:,}]"
                )
                continue

            lo = mid
            verified_amt = mid
            actual_fee = mid_fee
            actual_hops = mid_hops
            lo_exceeds_cap = mid_exceeds_cap
            if mid_route:
                verified_route = mid_route
            log(
                f"      ↑ {mid:,} sats verified ({mid_hops} hops, {mid_ppm:,} ppm) "
                f"→ bracket [{lo:,} .. {hi:,}]"
            )

        refine_bracket = (lo, hi)

    # Fetch Loop quote sized accurately to verified_amt (avoids wasted RPCs on failed candidates)
    quote = get_loop_quote(loop_cmd, verified_amt, conf_target=conf_target, dry_run=False)

    routing_ppm = round((actual_fee / verified_amt) * 1_000_000) if verified_amt > 0 else 0
    exceeds_fee_cap = _exceeds_cap(verified_amt, actual_fee)
    stepped_down = verified_amt < initial_amt
    refined = verified_amt > step_down_amt

    cap_note = (
        f" [⚠ exceeds {max_routing_fee_ppm:,} ppm cap]"
        if exceeds_fee_cap
        else ""
    )
    if refined:
        step_note = (
            f" [stepped down & refined from {initial_amt:,} → {verified_amt:,} sats "
            f"(step {step_down_amt:,}, {refine_probes_run} refine probes)]"
        )
    elif stepped_down:
        step_note = f" [stepped down from {initial_amt:,} → {verified_amt:,} sats]"
    else:
        step_note = ""
    log(
        f"    ✓ Route verified with live liquidity for {alias[:20]} "
        f"({actual_hops} hops, {actual_fee:,} sat / {routing_ppm:,} ppm routing fee){step_note}{cap_note}."
    )

    # Economic cost breakdown at verified_amt
    econ = calculate_economic_cost(
        amt=verified_amt,
        service_fee=quote["service_fee"],
        onchain_fee=quote["estimated_onchain_fee"],
        routing_fee=actual_fee,
        local_fee_rate=c["local_fee_rate"],
    )

    c_eval = dict(c)
    c_eval.update(quote)
    c_eval.update(econ)
    c_eval["proposed_amt"] = verified_amt
    c_eval["verified_amt"] = verified_amt
    c_eval["initial_proposed_amt"] = initial_amt
    c_eval["probe_step_down"] = stepped_down
    c_eval["probe_refined"] = refined
    if refine_bracket is not None:
        c_eval["probe_refine_bracket"] = refine_bracket
    if stepped_down:
        orig_surplus = int(c_eval.get("drainable_surplus", verified_amt))
        c_eval["drainable_surplus"] = min(orig_surplus, verified_amt)
    c_eval["routing_ppm"] = routing_ppm
    c_eval["exceeds_fee_cap"] = exceeds_fee_cap
    return c_eval


def monitor_loop(config: configparser.ConfigParser):
    """Streams litloop monitor to terminal with detachment instructions."""
    loop_cmd = resolve_loop_command(config)
    cmd = list(loop_cmd) + ["monitor"]

    print_color("\n" + "=" * 70, Colors.OKCYAN)
    print_color("Streaming Loop Monitor (Real-Time Swaps Progress):", Colors.OKCYAN, bold=True)
    print_color("NOTE: Sweeping requires ~6-9 on-chain block confirmations (~30-60+ min).", Colors.WARNING)
    print_color("You can safely press [Ctrl+C] to detach anytime; loopd runs in the background.", Colors.OKGREEN)
    print_color("=" * 70 + "\n", Colors.OKCYAN)

    try:
        subprocess.run(cmd)
    except KeyboardInterrupt:
        print_color("\nDetached from Loop Monitor. Background loopd will continue processing.", Colors.OKGREEN, bold=True)


def parse_arguments() -> argparse.Namespace:
    """Configures CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Economically optimized Loop Out liquidity rebalancing via litloop."
    )
    parser.add_argument(
        "--amt",
        type=int,
        default=None,
        help=f"Specific amount to loop out in satoshis ({MIN_LOOP_OUT_SATS:,} to {MAX_LOOP_OUT_SATS:,}). If omitted, dynamically calculated per channel.",
    )
    parser.add_argument(
        "-c",
        "--capacity",
        type=int,
        default=None,
        help="Minimum channel capacity in satoshis (default from config or 3,000,000).",
    )
    parser.add_argument(
        "-f",
        "--fee-limit",
        type=int,
        default=None,
        help="Maximum local fee rate in ppm to consider for looping out (default from config or 100).",
    )
    parser.add_argument(
        "-r",
        "--min-ratio",
        type=float,
        default=None,
        help="Minimum local liquidity ratio percentage to qualify as candidate (default 60%%).",
    )
    parser.add_argument(
        "--conf-target",
        type=int,
        default=None,
        help="Confirmation target in blocks for on-chain sweep transaction (minimum 6, default 9).",
    )
    parser.add_argument(
        "--max-routing-fee",
        type=int,
        default=None,
        help="Maximum off-chain swap routing fee ceiling in PPM (e.g., 4000 for 0.4%%). If 0, no fee limit is enforced (uses loop daemon default).",
    )
    parser.add_argument(
        "--fee-leeway-pct",
        type=float,
        default=None,
        help="Percentage leeway added on top of probed routing fee for max off-chain fee limit (default from config or 100%%).",
    )
    parser.add_argument(
        "--mpp-headroom-pct",
        type=float,
        default=None,
        help=f"Minimum percentage liquidity headroom required on multi-channel MPP swaps (default from config or {DEFAULT_MPP_HEADROOM_PCT:g}%%).",
    )
    parser.add_argument(
        "--payment-timeout",
        type=str,
        default=None,
        help="Optional per-attempt off-chain payment timeout passed to litloop out (Go duration, e.g., 10m, 600s).",
    )
    parser.add_argument(
        "--dest-addr",
        type=str,
        default=None,
        help="Custom on-chain Bitcoin address for swept funds (defaults to LND internal wallet).",
    )
    parser.add_argument(
        "--max-channels",
        type=int,
        default=None,
        help="Maximum number of outgoing channels to batch in a multi-channel Loop Out (default from config or 3).",
    )
    parser.add_argument(
        "--channel",
        "--channels",
        type=str,
        default=None,
        help="Optional comma-separated list of short channel IDs to target directly.",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=None,
        help="Number of concurrent worker threads for route probing (default from config or 1). Recommended max: 2.",
    )
    parser.add_argument(
        "--probe-timeout",
        type=int,
        default=None,
        help="Timeout in seconds for individual route prepay probes (default from config or 15s).",
    )
    parser.add_argument(
        "--probe-steps",
        type=int,
        default=None,
        help=f"Maximum iterative halving step-downs when a full-size probe fails (0 to disable, max {MAX_PROBE_STEPS}, default from config or {DEFAULT_PROBE_STEPS}).",
    )
    parser.add_argument(
        "--probe-refine-steps",
        type=int,
        default=None,
        help=f"Maximum binary-search refinement probes after a stepped-down probe succeeds (0 to disable, max {MAX_PROBE_REFINE_STEPS}, default from config or {DEFAULT_PROBE_REFINE_STEPS}).",
    )
    parser.add_argument(
        "--skip-prepay-probe",
        action="store_true",
        help="Skip active prepay probing and rely on queryroutes theoretical fees (not recommended).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate route probing and quote calculation without initiating any real swap.",
    )
    parser.add_argument(
        "--auto-approve",
        action="store_true",
        help="Automatically select and initiate the top (#1) most economical candidate without interactive prompt.",
    )
    parser.add_argument(
        "--history",
        action="store_true",
        help="Display past Loop Out swaps from Loop's database (Source of Truth).",
    )
    parser.add_argument(
        "--csv",
        nargs="?",
        const="default",
        default=None,
        help="Export historical swaps to CSV file (default: data/loop_out_history.csv).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=30,
        help="Maximum number of historical swaps to display (default: 30).",
    )
    parser.add_argument(
        "-p",
        "--pubkey",
        action="store_true",
        help="Display remote pubkeys in candidate table.",
    )
    return parser.parse_args()


def display_history(config: Any, limit: int = 30, csv_path: Optional[str] = None):
    """Prints table of historical loop-out operations from the Source of Truth."""
    swaps, source = fetch_loop_history(config, limit=limit)
    if not swaps:
        print_color(f"No past Loop Out operations found via {source}.", Colors.WARNING)
        return

    print_color(f"\n=== Lightning Loop Out - Historical Swaps ===", Colors.HEADER, bold=True)
    print_color(f"Source of Truth: {source}\n", Colors.OKCYAN)

    table = PrettyTable()
    table.field_names = [
        "Time (UTC)",
        "Swap ID",
        "Label / Channel",
        "Amount (sat)",
        "Server Fee",
        "Onchain Fee",
        "Route Fee",
        "Total Cost",
        "Net PPM",
        "Status",
    ]
    table.align = "r"
    table.align["Time (UTC)"] = "l"
    table.align["Swap ID"] = "l"
    table.align["Label / Channel"] = "l"
    table.align["Status"] = "c"

    for s in swaps:
        disp_label = s.get("label", "")
        if not disp_label:
            chans = s.get("outgoing_chan_set", "")
            disp_label = (chans[:28] + "...") if len(chans) > 28 else chans
        else:
            if disp_label.startswith("Loop-Out: "):
                disp_label = disp_label[10:]
            disp_label = re.sub(r"(\(\d+\s+chans\))(?:\s+\1)+", r"\1", disp_label)

        status = s.get("status", "UNKNOWN")
        status_colored = status
        if status == "SUCCESS":
            status_colored = f"{Colors.OKGREEN}{status}{Colors.ENDC}"
        elif status == "FAILED":
            status_colored = f"{Colors.FAIL}{status}{Colors.ENDC}"
        elif status in ["INITIATED", "HTLC_PUBLISHED", "PREIMAGE_REVEALED"]:
            status_colored = f"{Colors.WARNING}{status}{Colors.ENDC}"

        table.add_row(
            [
                s.get("initiation_time", ""),
                s.get("swap_id", "")[:12] + "...",
                disp_label[:30],
                f"{s.get('amount', 0):,}",
                f"{s.get('server_fee', 0):,}",
                f"{s.get('onchain_fee', 0):,}",
                f"{s.get('routing_fee', 0):,}",
                f"{s.get('total_cost', 0):,}",
                f"{s.get('effective_ppm', 0):,}",
                status_colored,
            ]
        )
    print(table)

    if csv_path:
        export_history_to_csv(swaps, csv_path)
        print_color(f"\n✓ Exported {len(swaps)} records to CSV: {csv_path}", Colors.OKGREEN)


def main():
    args = parse_arguments()
    config, project_root = load_config()
    logger = setup_logger(project_root)

    if args.history:
        csv_target = None
        if args.csv is not None:
            csv_target = (
                args.csv
                if args.csv != "default"
                else os.path.join(project_root, "data", "loop_out_history.csv")
            )
        display_history(config, limit=args.limit, csv_path=csv_target)
        return

    # Configuration defaults
    loop_pubkey = config.get("loop", "loop_pubkey", fallback=LOOP_PUBKEY_DEFAULT)
    min_capacity = args.capacity if args.capacity is not None else config.getint("loop", "min_capacity", fallback=3_000_000)
    max_fee_ppm = args.fee_limit if args.fee_limit is not None else config.getint("loop", "max_local_fee_ppm", fallback=100)
    min_local_ratio = args.min_ratio if args.min_ratio is not None else config.getfloat("loop", "min_local_balance_ratio", fallback=60.0)
    target_local_ratio = config.getfloat("loop", "target_local_ratio", fallback=50.0)
    conf_target = args.conf_target if args.conf_target is not None else config.getint("loop", "conf_target", fallback=DEFAULT_CONF_TARGET)
    probe_timeout = max(
        1,
        args.probe_timeout if args.probe_timeout is not None else config.getint("loop", "probe_timeout", fallback=15),
    )
    probe_steps = (
        args.probe_steps
        if getattr(args, "probe_steps", None) is not None
        else config.getint("loop", "probe_steps", fallback=DEFAULT_PROBE_STEPS)
    )
    raw_probe_refine = getattr(args, "probe_refine_steps", None)
    if isinstance(raw_probe_refine, int) and not isinstance(raw_probe_refine, bool):
        probe_refine_steps = raw_probe_refine
    else:
        try:
            probe_refine_steps = config.getint("loop", "probe_refine_steps", fallback=DEFAULT_PROBE_REFINE_STEPS)
        except ValueError:
            print_color(
                f"Error: [loop] probe_refine_steps must be an integer between 0 and {MAX_PROBE_REFINE_STEPS}.",
                Colors.FAIL,
                bold=True,
            )
            sys.exit(1)
    local_pubkey = get_config_val(config, "info", "node", "").strip()
    effective_max_routing_fee_ppm = (
        args.max_routing_fee
        if args.max_routing_fee is not None
        else _get_config_optional_int(config, "loop", "max_routing_fee_ppm")
    )
    payment_timeout = getattr(args, "payment_timeout", None)
    if payment_timeout is None:
        cfg_pt = get_config_val(config, "loop", "payment_timeout", "").strip()
        payment_timeout = cfg_pt or None
    show_pubkey = bool(getattr(args, "pubkey", False))
    raw_mpp_headroom = getattr(args, "mpp_headroom_pct", None)
    if isinstance(raw_mpp_headroom, (int, float)) and not isinstance(raw_mpp_headroom, bool):
        mpp_headroom_pct = float(raw_mpp_headroom)
    else:
        try:
            mpp_headroom_pct = _get_config_mpp_headroom_pct(config)
        except ValueError:
            print_color("Error: [loop] mpp_headroom_pct must be a valid number >= 0.", Colors.FAIL, bold=True)
            sys.exit(1)

    if not math.isfinite(mpp_headroom_pct) or mpp_headroom_pct < 0:
        print_color("Error: --mpp-headroom-pct must be a finite number >= 0.", Colors.FAIL, bold=True)
        sys.exit(1)

    if probe_steps < 0 or probe_steps > MAX_PROBE_STEPS:
        print_color(f"Error: --probe-steps must be between 0 and {MAX_PROBE_STEPS}.", Colors.FAIL, bold=True)
        sys.exit(1)

    if probe_refine_steps < 0 or probe_refine_steps > MAX_PROBE_REFINE_STEPS:
        print_color(
            f"Error: --probe-refine-steps must be between 0 and {MAX_PROBE_REFINE_STEPS}.",
            Colors.FAIL,
            bold=True,
        )
        sys.exit(1)

    if effective_max_routing_fee_ppm is not None and effective_max_routing_fee_ppm < 0:
        print_color("Error: --max-routing-fee (PPM) must be >= 0.", Colors.FAIL, bold=True)
        sys.exit(1)

    try:
        payment_timeout = validate_payment_timeout(payment_timeout)
    except ValueError as exc:
        print_color(f"Error: {exc}", Colors.FAIL, bold=True)
        sys.exit(1)

    if conf_target < MIN_CONF_TARGET:
        print_color(f"Warning: Minimum conf-target is {MIN_CONF_TARGET} for economical sweeping. Adjusting to {MIN_CONF_TARGET}.", Colors.WARNING)
        conf_target = MIN_CONF_TARGET

    blacklist_raw = config.get("no-swapout", "swapout_blacklist", fallback="")
    blacklist = [pk.strip() for pk in blacklist_raw.split(",") if pk.strip()]

    print_color("=== Lightning Loop Out - Economic Liquidity Optimizer ===", Colors.HEADER, bold=True)
    if args.dry_run:
        print_color("[!] RUNNING IN DRY-RUN SIMULATION MODE (No funds will move)", Colors.WARNING, bold=True)

    loop_cmd = resolve_loop_command(config)
    loop_ready, loop_err = check_loop_daemon_ready(loop_cmd)
    if not loop_ready:
        cmd_str = shlex.join(loop_cmd + ["getinfo"])
        if not args.dry_run:
            print_color(
                f"Error: Loop daemon is unreachable via `{cmd_str}`: {loop_err}",
                Colors.FAIL,
                bold=True,
            )
            print_color(
                "Hint: Ensure `litd`/`loopd` is running (`sudo systemctl start litd`) "
                "and check `[loop] rpcserver` / `[loop] tlscertpath` in config.ini (default: 127.0.0.1:8443).",
                Colors.WARNING,
            )
            sys.exit(1)
        print_color(
            f"Warning: Loop daemon is unreachable via `{cmd_str}` ({loop_err}). "
            "Continuing in --dry-run mode (quotes will use heuristic fallbacks).",
            Colors.WARNING,
        )

    print(f"Fetching channels from LNDg API...")
    channels = fetch_channels_lndg(config)
    if not channels:
        print_color("No channels found or could not connect to LNDg API. Exiting.", Colors.FAIL)
        sys.exit(1)

    live_channels = fetch_live_channels_lnd(config, timeout=min(probe_timeout, 15))
    if live_channels:
        channels, reconciled_cnt = reconcile_channels_with_lnd(channels, live_channels)
        if reconciled_cnt > 0:
            print(f"Reconciled live balances & reserves for {reconciled_cnt} channel(s) via lncli listchannels.")

    print(f"Filtering candidates (min_capacity: {min_capacity:,} sat, max_fee: {max_fee_ppm} ppm, min_ratio: {min_local_ratio}%)...")
    candidates = filter_and_size_candidates(
        channels=channels,
        target_amt=args.amt,
        min_capacity=min_capacity,
        max_fee_rate=max_fee_ppm,
        min_local_ratio=min_local_ratio,
        target_local_ratio=target_local_ratio,
        blacklist=blacklist,
    )

    target_channel_ids = []
    if getattr(args, "channel", None):
        target_channel_ids = [c.strip() for c in args.channel.split(",") if c.strip()]
        candidates = [c for c in candidates if c["chan_id"] in target_channel_ids]
        matched_ids = {c["chan_id"] for c in candidates}
        missing_ids = [cid for cid in target_channel_ids if cid not in matched_ids]
        if missing_ids:
            print_color(
                f"Warning: Requested channel(s) excluded by filters or inactive: {', '.join(missing_ids)}",
                Colors.WARNING,
            )

    if not candidates:
        print_color("No suitable candidate channels found matching criteria.", Colors.WARNING)
        sys.exit(0)

    print_color(f"Found {len(candidates)} channel candidates. Fetching quotes and probing paths to Loop server...", Colors.OKBLUE)

    # Route probing & quote evaluation on top candidates
    loop_peers = (
        fetch_loop_peer_channels(config, loop_pubkey, timeout=min(probe_timeout, 15))
        if not args.skip_prepay_probe
        else {}
    )
    evaluated_candidates = []
    top_candidates = candidates[:8]
    workers = args.workers if args.workers is not None else config.getint("loop", "workers", fallback=1)
    workers = max(1, workers)

    if workers > 1:
        import concurrent.futures
        import threading
        print_color(f"Probing {len(top_candidates)} candidate channels using {workers} concurrent workers...", Colors.OKCYAN)
        print_lock = threading.Lock()
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(
                    evaluate_single_candidate,
                    c=c,
                    config=config,
                    loop_cmd=loop_cmd,
                    loop_pubkey=loop_pubkey,
                    conf_target=conf_target,
                    probe_timeout=probe_timeout,
                    skip_prepay_probe=args.skip_prepay_probe,
                    print_lock=print_lock,
                    max_routing_fee_ppm=effective_max_routing_fee_ppm,
                    probe_steps=probe_steps,
                    loop_peers=loop_peers,
                    local_pubkey=local_pubkey,
                    probe_refine_steps=probe_refine_steps,
                )
                for c in top_candidates
            ]
            for future in concurrent.futures.as_completed(futures):
                res = future.result()
                if res:
                    evaluated_candidates.append(res)
    else:
        for c in top_candidates:
            res = evaluate_single_candidate(
                c=c,
                config=config,
                loop_cmd=loop_cmd,
                loop_pubkey=loop_pubkey,
                conf_target=conf_target,
                probe_timeout=probe_timeout,
                skip_prepay_probe=args.skip_prepay_probe,
                print_lock=None,
                max_routing_fee_ppm=effective_max_routing_fee_ppm,
                probe_steps=probe_steps,
                loop_peers=loop_peers,
                local_pubkey=local_pubkey,
                probe_refine_steps=probe_refine_steps,
            )
            if res:
                evaluated_candidates.append(res)

    if not evaluated_candidates:
        print_color("\nNo candidates passed both queryroutes and prepay probing.", Colors.FAIL, bold=True)
        sys.exit(1)

    # Rank ascending by effective_ppm
    evaluated_candidates.sort(key=lambda x: x["effective_ppm"])

    # Selection
    max_channels = args.max_channels if args.max_channels is not None else config.getint("loop", "max_channels", fallback=3)
    max_channels = max(1, max_channels)
    selected = None
    if args.auto_approve:
        print("\nEvaluated Candidates:")
        print_candidates_table(evaluated_candidates, show_pubkey=show_pubkey)
        top_cap = evaluated_candidates[0].get("drainable_surplus", evaluated_candidates[0]["proposed_amt"])
        if args.amt and args.amt > top_cap:
            batch = []
            acc = 0
            for c in evaluated_candidates:
                batch.append(c)
                acc += c.get("drainable_surplus", c.get("proposed_amt", 0))
                if acc >= args.amt or len(batch) >= max_channels:
                    break
            selected = batch[0] if len(batch) == 1 else batch
        else:
            selected = evaluated_candidates[0]

        if isinstance(selected, list):
            aliases = ", ".join(c["alias"] for c in selected)
            print_color(f"\nAuto-approved batch of {len(selected)} candidates: {aliases}", Colors.OKGREEN, bold=True)
        else:
            print_color(f"\nAuto-approved top candidate: {selected['alias']} ({selected['chan_id']})", Colors.OKGREEN, bold=True)
    else:
        selected = interactive_menu_select(
            evaluated_candidates,
            target_amt=args.amt,
            max_channels=max_channels,
            show_pubkey=show_pubkey,
            config=config,
            explicit_max_routing_fee_ppm=args.max_routing_fee,
            explicit_leeway_pct=args.fee_leeway_pct,
            mpp_headroom_pct=mpp_headroom_pct,
        )

    if not selected:
        print_color("Operation cancelled. No swap initiated.", Colors.WARNING)
        sys.exit(0)

    selected_channels = [selected] if isinstance(selected, dict) else selected

    if len(selected_channels) == 1:
        sel = selected_channels[0]
        chan_ids = sel["chan_id"]
        alias_str = sel["alias"]
        if args.auto_approve and args.amt and args.amt > 0:
            total_swap_amt = min(args.amt, MAX_LOOP_OUT_SATS)
        else:
            total_swap_amt = sel["proposed_amt"]
        probed_routing_fee, est_routing_ppm = estimate_multi_channel_routing_fee(
            selected_channels, total_swap_amt
        )
        total_cost = scale_cost_to_swap_amt(sel, total_swap_amt)
    else:
        chan_ids = [c["chan_id"] for c in selected_channels]
        aliases = [c["alias"] if c.get("alias") else str(c["chan_id"]) for c in selected_channels]
        if len(selected_channels) <= 3 and sum(len(a) for a in aliases) <= 60:
            alias_str = ", ".join(aliases)
        elif len(selected_channels) > 1:
            alias_str = f"{aliases[0]} + {len(selected_channels) - 1} more"
        else:
            alias_str = aliases[0]
        if args.amt and args.amt > 0:
            total_swap_amt = args.amt
        else:
            total_swap_amt = min(c["proposed_amt"] for c in selected_channels)
        total_swap_amt = min(total_swap_amt, MAX_LOOP_OUT_SATS)

        probed_routing_fee, est_routing_ppm = estimate_multi_channel_routing_fee(
            selected_channels, total_swap_amt
        )

        ppms = [c["effective_ppm"] for c in selected_channels]
        costs = [scale_cost_to_swap_amt(c, total_swap_amt) for c in selected_channels]
        total_cost = max(costs)
        min_ppm, max_ppm = min(ppms), max(ppms)
        min_cost, max_cost = min(costs), max(costs)
        ppm_str = f"{min_ppm:,} ppm" if min_ppm == max_ppm else f"{min_ppm:,} – {max_ppm:,} ppm"
        cost_str = f"{min_cost:,} sats" if min_cost == max_cost else f"{min_cost:,} – {max_cost:,} sats"

        print_color(f"\nMulti-Channel Loop Out Outbound Set ({len(selected_channels)} channels):", Colors.OKGREEN, bold=True)
        for idx, sc in enumerate(selected_channels, 1):
            sc_rppm = sc.get("routing_ppm")
            if sc_rppm is None:
                sc_rppm = round((sc["routing_fee"] / sc["proposed_amt"]) * 1_000_000) if sc.get("proposed_amt") else 0
            print(
                f"  [{idx}] {sc['alias']} ({sc['chan_id']}): "
                f"Probed Route Fee: {sc['routing_fee']:,} sat ({sc_rppm:,} ppm), Net PPM: {sc['effective_ppm']:,}"
            )
        print(f"  Fixed Swap Size: {total_swap_amt:,} sats")
        print(f"  Estimated MPP Route Fee: {probed_routing_fee:,} sats ({est_routing_ppm:,} ppm)")
        print(f"  Effective PPM Range: {ppm_str} (Est Cost: {cost_str})")

    # Max routing fee budget (PPM ceiling or configurable leeway)
    max_rf = calculate_max_routing_fee_budget(
        probed_routing_fee=probed_routing_fee,
        config=config,
        swap_amt=total_swap_amt,
        explicit_max_routing_fee_ppm=args.max_routing_fee,
        explicit_leeway_pct=args.fee_leeway_pct,
    )

    # Validate aggregate outbound liquidity & MPP headroom before launching swap
    prepay_amt = max(
        (int(c.get("prepay_amt", DEFAULT_PREPAY_SATS)) for c in selected_channels),
        default=DEFAULT_PREPAY_SATS,
    )
    effective_fee_for_liquidity = max_rf if max_rf > 0 else probed_routing_fee
    liq_check = validate_multi_channel_liquidity(
        selected_channels=selected_channels,
        total_swap_amt=total_swap_amt,
        max_routing_fee_sats=effective_fee_for_liquidity,
        prepay_amt=prepay_amt,
        mpp_headroom_pct=mpp_headroom_pct,
    )

    safe_max_amt = 0
    tight_headroom_accepted = False
    if not liq_check["ok"] or liq_check["severity"] == "warning":
        safe_max_amt = calculate_safe_max_swap_size(
            selected_channels=selected_channels,
            config=config,
            explicit_max_routing_fee_ppm=args.max_routing_fee,
            explicit_leeway_pct=args.fee_leeway_pct,
            prepay_amt=prepay_amt,
            mpp_headroom_pct=mpp_headroom_pct,
        )

        # In interactive TTY sessions, offer to overwrite total_swap_amt with the computed safe max
        # instead of failing or running with risky tight MPP headroom.
        if not args.auto_approve and sys.stdin.isatty() and MIN_LOOP_OUT_SATS <= safe_max_amt < total_swap_amt:
            overwritten_amt = False
            _, safe_slivers = calculate_effective_mpp_liquidity(selected_channels, safe_max_amt)
            sliver_note = ""
            if safe_slivers:
                sliver_names = ", ".join(c.get("alias") or str(c.get("chan_id", "?")) for c in safe_slivers)
                sliver_note = (
                    f"; excluding sliver chan(s) <{MPP_MIN_SHARD_FRACTION * 100:g}% shard: {sliver_names}"
                )
            buffer_note = (
                f" + {mpp_headroom_pct:g}% MPP headroom{sliver_note}"
                if len(selected_channels) > 1
                else ""
            )
            if not liq_check["ok"]:
                print_color(f"\nLiquidity Notice: {liq_check['message']}", Colors.WARNING, bold=True)
                print_color(
                    f"Maximum safe swap size for selected channel(s) "
                    f"(accounting for routing fee, {prepay_amt:,} sat prepay{buffer_note}): "
                    f"{safe_max_amt:,} sats",
                    Colors.OKCYAN,
                    bold=True,
                )
                try:
                    choice = input(
                        f"Overwrite swap size from {total_swap_amt:,} to safe max {safe_max_amt:,} sats? [Y/n]: "
                    ).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    choice = "n"
                if choice in ("", "y", "yes"):
                    total_swap_amt = safe_max_amt
                    overwritten_amt = True
                else:
                    print_color("Operation cancelled by user. No swap initiated.", Colors.WARNING)
                    sys.exit(0)
            else:
                print_color(f"\nWarning: {liq_check['message']}", Colors.WARNING, bold=True)
                print_color(
                    f"Recommended safe max swap size (with ≥{mpp_headroom_pct:g}% MPP headroom{sliver_note}): "
                    f"{safe_max_amt:,} sats",
                    Colors.OKCYAN,
                    bold=True,
                )
                try:
                    choice = input(
                        f"Choose swap size: [1] Overwrite with safe max {safe_max_amt:,} sats (Recommended), "
                        f"[2] Keep {total_swap_amt:,} sats anyway, [q] Cancel [1]: "
                    ).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    choice = "q"
                if choice in ("", "1", "y", "yes"):
                    total_swap_amt = safe_max_amt
                    overwritten_amt = True
                elif choice == "2":
                    tight_headroom_accepted = True
                else:
                    print_color("Operation cancelled by user. No swap initiated.", Colors.WARNING)
                    sys.exit(0)

            if overwritten_amt:
                probed_routing_fee, est_routing_ppm = estimate_multi_channel_routing_fee(
                    selected_channels, total_swap_amt
                )
                max_rf = calculate_max_routing_fee_budget(
                    probed_routing_fee=probed_routing_fee,
                    config=config,
                    swap_amt=total_swap_amt,
                    explicit_max_routing_fee_ppm=args.max_routing_fee,
                    explicit_leeway_pct=args.fee_leeway_pct,
                )
                total_cost = max(scale_cost_to_swap_amt(c, total_swap_amt) for c in selected_channels)
                effective_fee_for_liquidity = max_rf if max_rf > 0 else probed_routing_fee
                liq_check = validate_multi_channel_liquidity(
                    selected_channels=selected_channels,
                    total_swap_amt=total_swap_amt,
                    max_routing_fee_sats=effective_fee_for_liquidity,
                    prepay_amt=prepay_amt,
                    mpp_headroom_pct=mpp_headroom_pct,
                )
                print_color(
                    f"✓ Adjusted Swap Size: {total_swap_amt:,} sats "
                    f"(Est Route Fee: {probed_routing_fee:,} sats / {est_routing_ppm:,} ppm)",
                    Colors.OKGREEN,
                    bold=True,
                )

    if not liq_check["ok"]:
        print_color(f"Error: {liq_check['message']}", Colors.FAIL, bold=True)
        if safe_max_amt >= MIN_LOOP_OUT_SATS:
            print_color(
                f"Hint: Maximum safe swap size for selected channel(s) is {safe_max_amt:,} sats "
                f"(re-run with --amt {safe_max_amt}).",
                Colors.OKCYAN,
            )
        sys.exit(1)

    max_rf_ppm = round((max_rf / total_swap_amt) * 1_000_000) if (max_rf > 0 and total_swap_amt > 0) else 0
    if max_rf > 0:
        if max_rf < probed_routing_fee:
            shortfall = probed_routing_fee - max_rf
            print_color(
                f"Routing Fee Budget: {max_rf:,} sats ({max_rf_ppm:,} ppm) "
                f"[WARNING: {shortfall:,} sats below estimated probed cost of {probed_routing_fee:,} sats ({est_routing_ppm:,} ppm)]",
                Colors.WARNING,
                bold=True,
            )
            if args.auto_approve:
                print_color(
                    "Aborting auto-approved swap because estimated routing fee exceeds configured PPM ceiling.",
                    Colors.FAIL,
                    bold=True,
                )
                sys.exit(1)
        else:
            buffer_sats = max_rf - probed_routing_fee
            print_color(
                f"Routing Fee Budget: {max_rf:,} sats ({max_rf_ppm:,} ppm) "
                f"(Est Probed: {probed_routing_fee:,} sats + {buffer_sats:,} sat headroom)",
                Colors.OKCYAN,
            )
    else:
        print_color(
            "Routing Fee Budget: Unbounded (using Loop daemon default limit)",
            Colors.OKCYAN,
        )

    if liq_check["severity"] == "warning" and not tight_headroom_accepted:
        print_color(f"Warning: {liq_check['message']}", Colors.WARNING, bold=True)
        if safe_max_amt >= MIN_LOOP_OUT_SATS:
            print_color(
                f"Hint: Maximum safe swap size with ≥{mpp_headroom_pct:g}% MPP headroom is {safe_max_amt:,} sats.",
                Colors.OKCYAN,
            )

    # Pre-flight native LND pathfinder check for Loop's prepayment invoice across the exact selected channels.
    # Catches small-channel low-fee routing tarpits before initiating a swap that would time out waiting on prepay.
    prepay_warning = False
    if not args.dry_run and not args.skip_prepay_probe and prepay_amt > 0:
        max_prepay_fee = calculate_max_prepay_routing_fee(prepay_amt)
        print_color(
            f"Probing {prepay_amt:,} sat Loop prepay reachability via LND pathfinder "
            f"(fee cap {max_prepay_fee:,} sats)...",
            Colors.OKCYAN,
        )
        prepay_ok, prepay_fee, prepay_hops, prepay_err = probe_prepay_reachability(
            config=config,
            dest_pubkey=loop_pubkey,
            prepay_amt=prepay_amt,
            outgoing_chan_ids=chan_ids,
            timeout=probe_timeout,
            max_fee_sats=max_prepay_fee,
        )
        if prepay_ok:
            print_color(
                f"✓ Prepay route verified via LND pathfinder "
                f"({prepay_hops} hops, {prepay_fee:,} sat fee).",
                Colors.OKGREEN,
            )
        else:
            prepay_warning = True
            print_color(
                f"Warning: {prepay_amt:,} sat Loop prepay probe failed LND native pathfinding "
                f"within {max_prepay_fee:,} sats ({prepay_err}).",
                Colors.WARNING,
                bold=True,
            )
            print_color(
                "  loopd routes the 30k sat prepay via LND's native pathfinder restricted to the selected channel(s). "
                "Add a channel with a direct/low-fee path to LOOP or check `lncli getmccfg` / `lnd.conf` "
                "(routerrpc.attemptcost, routerrpc.minrtprob, apriori.hopprob).",
                Colors.WARNING,
            )
            if args.auto_approve:
                print_color(
                    "Aborting auto-approved swap because LND native pathfinder failed to route the Loop prepay.",
                    Colors.FAIL,
                    bold=True,
                )
                sys.exit(1)

    # Require explicit confirmation on interactive TTY live runs when routing/headroom/prepay warns,
    # and fail closed on non-TTY live runs (e.g. auto-batched without --auto-approve).
    fee_cap_warning = max_rf > 0 and max_rf < probed_routing_fee
    headroom_warning = liq_check["severity"] == "warning" and not tight_headroom_accepted
    has_exec_warning = fee_cap_warning or headroom_warning or prepay_warning
    if has_exec_warning and not args.auto_approve and not args.dry_run:
        if sys.stdin.isatty():
            try:
                confirm = input("Proceed despite routing/headroom/prepay warning(s)? [y/N]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                confirm = "n"
            if confirm not in ("y", "yes"):
                print_color("Operation cancelled by user. No swap initiated.", Colors.WARNING)
                sys.exit(0)
        else:
            print_color(
                "Aborting non-interactive live swap due to routing fee, MPP liquidity headroom, or prepay reachability warning(s). "
                "Adjust --amt / --max-routing-fee, add channels, or run interactively.",
                Colors.FAIL,
                bold=True,
            )
            sys.exit(1)

    # Execute
    res = execute_loop_out(
        config=config,
        channel_id=chan_ids,
        amt=total_swap_amt,
        conf_target=conf_target,
        max_routing_fee=max_rf,
        dest_addr=args.dest_addr,
        alias=alias_str,
        payment_timeout=payment_timeout,
        dry_run=args.dry_run,
    )

    if res.get("success"):
        chan_ids_str = ",".join(str(c) for c in chan_ids) if isinstance(chan_ids, list) else str(chan_ids)
        logger.info(
            f"Swap initiated for {alias_str} ({chan_ids_str}): "
            f"amt={total_swap_amt} sats, total_cost={total_cost} sats"
        )

        if not args.dry_run:
            monitor_loop(config)


if __name__ == "__main__":
    main()
