#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Unit tests for Other/swap_out-loop.py
"""

import configparser
import json

import os
import sys
import tempfile
import sqlite3
import csv
from unittest.mock import patch, MagicMock
import pytest

import importlib.util
from pathlib import Path

script_path = Path(__file__).resolve().parent.parent.parent / "Other" / "swap_out-loop.py"
spec = importlib.util.spec_from_file_location("swap_out_loop", str(script_path))
swap_out_loop = importlib.util.module_from_spec(spec)
sys.modules["swap_out_loop"] = swap_out_loop
spec.loader.exec_module(swap_out_loop)


@pytest.fixture
def sample_channels():
    return [
        {
            "chan_id": "111111111111111111",
            "capacity": 10_000_000,
            "local_balance": 8_500_000,
            "remote_balance": 1_500_000,
            "local_fee_rate": 5,
            "remote_pubkey": "02aaaabbbbcccc1111222233334444555566667777888899990000aaaabbbbcccc",
            "alias": "Cheap-High-Liquidity-Node",
            "is_active": True,
            "is_open": True,
        },
        {
            "chan_id": "222222222222222222",
            "capacity": 10_000_000,
            "local_balance": 9_000_000,
            "remote_balance": 1_000_000,
            "local_fee_rate": 450,  # High fee (high opportunity cost)
            "remote_pubkey": "02bbbbccccdddd1111222233334444555566667777888899990000bbbbccccdddd",
            "alias": "Expensive-High-Liquidity-Node",
            "is_active": True,
            "is_open": True,
        },
        {
            "chan_id": "333333333333333333",
            "capacity": 10_000_000,
            "local_balance": 3_000_000,  # Low local balance (30%)
            "remote_balance": 7_000_000,
            "local_fee_rate": 10,
            "remote_pubkey": "02ccccddddeeee1111222233334444555566667777888899990000ccccddddeeee",
            "alias": "Low-Local-Balance-Node",
            "is_active": True,
            "is_open": True,
        },
        {
            "chan_id": "444444444444444444",
            "capacity": 2_000_000,  # Below min capacity
            "local_balance": 1_800_000,
            "remote_balance": 200_000,
            "local_fee_rate": 10,
            "remote_pubkey": "02ddddeeeeffff1111222233334444555566667777888899990000ddddeeeeffff",
            "alias": "Small-Channel-Node",
            "is_active": True,
            "is_open": True,
        },
        {
            "chan_id": "555555555555555555",
            "capacity": 10_000_000,
            "local_balance": 8_000_000,
            "remote_balance": 2_000_000,
            "local_fee_rate": 15,
            "remote_pubkey": "02blacklist1111111111111111111111111111111111111111111111111111111",
            "alias": "Blacklisted-Node",
            "is_active": True,
            "is_open": True,
        },
        {
            "chan_id": "666666666666666666",
            "capacity": 10_000_000,
            "local_balance": 8_000_000,
            "remote_balance": 2_000_000,
            "local_fee_rate": 15,
            "remote_pubkey": "02inactive11111111111111111111111111111111111111111111111111111111",
            "alias": "Inactive-Node",
            "is_active": False,  # Inactive
            "is_open": True,
        },
    ]


def test_filter_and_size_candidates_dynamic(sample_channels):
    """Test dynamic sizing and filtering with default thresholds."""
    blacklist = ["02blacklist1111111111111111111111111111111111111111111111111111111"]
    candidates = swap_out_loop.filter_and_size_candidates(
        channels=sample_channels,
        target_amt=None,
        min_capacity=3_000_000,
        max_fee_rate=100,
        min_local_ratio=60.0,
        blacklist=blacklist,
    )

    # Only Cheap-High-Liquidity-Node should qualify
    assert len(candidates) == 1
    c = candidates[0]
    assert c["chan_id"] == "111111111111111111"
    assert c["alias"] == "Cheap-High-Liquidity-Node"
    # Dynamic swap amount brings local balance down to 50% (5,000,000), so 8,500,000 - 5,000,000 = 3,500,000
    assert c["proposed_amt"] == 3_500_000


def test_parse_loop_quote_output_verbose():
    sample_quote_output = """
Send off-chain:                           2000000 sat
Receive on-chain:                         1997799 sat

Estimated on-chain fee:                       153 sat
Loop service fee:                            2048 sat
Estimated total fee:                         2201 sat

No show penalty (prepay):                   30000 sat
Conf target:                                    9 block
CLTV expiry delta:                              0 block
Publication deadline:                  2026-09-20 16:41:19 +0200 CEST
"""
    quote = swap_out_loop.parse_loop_quote_output(sample_quote_output, 2_000_000)
    assert quote["send_offchain"] == 2_000_000
    assert quote["receive_onchain"] == 1_997_799
    assert quote["estimated_onchain_fee"] == 153
    assert quote["service_fee"] == 2048
    assert quote["total_loop_fee"] == 2201


def test_parse_loop_quote_output_standard():
    sample_standard_output = """
Send off-chain:                           3500000 sat
Receive on-chain:                         3496000 sat
Estimated total fee:                         4000 sat
"""
    quote = swap_out_loop.parse_loop_quote_output(sample_standard_output, 3_500_000)
    assert quote["send_offchain"] == 3_500_000
    assert quote["receive_onchain"] == 3_496_000
    assert quote["total_loop_fee"] == 4000


def test_calculate_economic_cost():
    """Verify total economic cost calculation and effective PPM."""
    result = swap_out_loop.calculate_economic_cost(
        amt=2_000_000,
        service_fee=2_000,
        onchain_fee=200,
        routing_fee=50,
        local_fee_rate=20,
    )
    assert result["server_fee"] == 2_000
    assert result["onchain_fee"] == 200
    assert result["routing_fee"] == 50
    assert result["opportunity_cost"] == 40
    assert result["total_cost"] == 2_290
    assert result["effective_ppm"] == 1145


def test_queryroutes_parsing_success():
    """Test parsing lncli queryroutes JSON."""
    mock_routes = {
        "routes": [
            {
                "total_time_lock": 967983,
                "total_fees": "120",
                "total_amt": "2000120",
                "hops": [
                    {"chan_id": "111111111111111111", "pub_key": "02aaa..."},
                    {"chan_id": "999999999999999999", "pub_key": "021c97a90a411ff2b10dc2a8e32de2f29d2fa49d41bfbb52bd416e460db0747d0d"},
                ],
            }
        ]
    }
    with patch.object(swap_out_loop, "run_command") as mock_run:
        mock_run.return_value = (True, mock_routes, None)
        success, fee, hops = swap_out_loop.query_route_to_loop(
            config={},
            dest_pubkey="021c97a90a411ff2b10dc2a8e32de2f29d2fa49d41bfbb52bd416e460db0747d0d",
            amt=2_000_000,
            outgoing_chan_id="111111111111111111",
            dry_run=False,
        )
        assert success is True
        assert fee == 120
        assert hops == 2


def test_prepay_probe_success():
    """Test prepay probe detecting INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS as proof of viable route."""
    mock_output = {
        "failure_reason": "FAILURE_REASON_INCORRECT_PAYMENT_DETAILS",
        "payment_error": "incorrect or unknown payment details",
        "htlcs": [
            {
                "failure": {"code": "INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS"},
                "route": {"total_fees": "120", "hops": [{"chan_id": "111"}, {"chan_id": "222"}]},
            }
        ],
    }
    with patch.object(swap_out_loop, "run_command") as mock_run:
        mock_run.return_value = (True, mock_output, None)
        success, fee, hops, err = swap_out_loop.send_prepay_probe(
            config={},
            dest_pubkey="021c97a90a411ff2b10dc2a8e32de2f29d2fa49d41bfbb52bd416e460db0747d0d",
            amt=2_000_000,
            outgoing_chan_id="111111111111111111",
        )
        assert success is True
        assert fee == 120
        assert hops == 2
        assert err is None


def test_prepay_probe_channel_failure():
    """Test prepay probe failing due to lack of intermediate liquidity."""
    mock_output = {
        "failure_reason": "FAILURE_REASON_NO_ROUTE",
        "payment_error": "temporary channel failure",
    }
    with patch.object(swap_out_loop, "run_command") as mock_run:
        mock_run.return_value = (False, mock_output, "Probe failed: no route")
        success, fee, hops, err = swap_out_loop.send_prepay_probe(
            config={},
            dest_pubkey="021c97a90a411ff2b10dc2a8e32de2f29d2fa49d41bfbb52bd416e460db0747d0d",
            amt=2_000_000,
            outgoing_chan_id="111111111111111111",
        )
        assert success is False
        assert "no_route" in err.lower() or "no route" in err.lower() or "temporary channel failure" in err.lower()


def test_probe_direct_route_to_loop_success():
    """Test probe_direct_route_to_loop building direct route and probing with fake hash."""
    build_output = {
        "route": {
            "total_fees": "12206",
            "hops": [{"pub_key": "03peer"}, {"pub_key": "02loop"}],
        }
    }
    probe_output = {
        "failure": {"code": "INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS"}
    }
    with patch.object(swap_out_loop, "run_command", return_value=(True, build_output, None)),          patch("subprocess.run") as mock_subproc:
        mock_subproc.return_value.stdout = json.dumps(probe_output)
        success, fee, hops, err = swap_out_loop.probe_direct_route_to_loop(
            config={},
            remote_pubkey="03peer",
            dest_pubkey="02loop",
            amt=4_880_000,
        )
        assert success is True
        assert fee == 12206
        assert hops == 2
        assert err is None


def test_prepay_probe_fallback_to_direct_route():
    """Test send_prepay_probe falling back to direct route when multi-hop probe fails."""
    fail_output = {
        "failure_reason": "FAILURE_REASON_NO_ROUTE",
        "payment_error": "temporary channel failure",
    }
    with patch.object(swap_out_loop, "run_command", return_value=(False, fail_output, "temporary failure")),          patch.object(swap_out_loop, "probe_direct_route_to_loop", return_value=(True, 12206, 2, None)) as mock_dir:
        success, fee, hops, err = swap_out_loop.send_prepay_probe(
            config={},
            dest_pubkey="021c97a90a411ff2b10dc2a8e32de2f29d2fa49d41bfbb52bd416e460db0747d0d",
            amt=4_880_000,
            outgoing_chan_id="111111111111111111",
            remote_pubkey="03peer",
        )
        assert success is True
        assert fee == 12206
        assert hops == 2
        assert err is None
        mock_dir.assert_called_once()


def test_get_loop_db_path():
    """Test determining loop_db_path from config.ini or default path."""
    config = configparser.ConfigParser()
    config.add_section("loop")
    config.set("loop", "loop_db_path", "/tmp/custom_loop_sqlite.db")
    path = swap_out_loop.get_loop_db_path(config)
    assert path == "/tmp/custom_loop_sqlite.db"


def test_fetch_loop_history_from_db_sot():
    """Test querying Loop Out history directly from Loop's SQLite DB (Source of Truth)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "loop_sqlite.db")
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        cur.execute("""
        CREATE TABLE swaps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            swap_hash BLOB,
            initiation_time TIMESTAMP,
            amount_requested BIGINT,
            label TEXT
        );
        """)
        cur.execute("""
        CREATE TABLE loopout_swaps (
            swap_hash BLOB PRIMARY KEY,
            dest_address TEXT,
            outgoing_chan_set TEXT
        );
        """)
        cur.execute("""
        CREATE TABLE swap_updates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            swap_hash BLOB,
            update_timestamp TIMESTAMP,
            update_state INTEGER,
            server_cost BIGINT,
            onchain_cost BIGINT,
            offchain_cost BIGINT
        );
        """)
        hash1 = bytes.fromhex("11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff")
        cur.execute("INSERT INTO swaps (swap_hash, initiation_time, amount_requested, label) VALUES (?, ?, ?, ?)",
                    (hash1, "2026-09-20 14:00:00", 5000000, "Loop-Out: block-iad-1 (896468114071224320)"))
        cur.execute("INSERT INTO loopout_swaps (swap_hash, dest_address, outgoing_chan_set) VALUES (?, ?, ?)",
                    (hash1, "bc1ptest", "896468114071224320"))
        cur.execute("INSERT INTO swap_updates (swap_hash, update_timestamp, update_state, server_cost, onchain_cost, offchain_cost) VALUES (?, ?, ?, ?, ?, ?)",
                    (hash1, "2026-09-20 14:45:00", 2, 5000, 153, 12206))
        conn.commit()
        conn.close()

        swaps = swap_out_loop.fetch_loop_history_from_db(db_path, limit=10)
        assert len(swaps) == 1
        s0 = swaps[0]
        assert s0["swap_id"] == "11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff"
        assert s0["amount"] == 5000000
        assert s0["server_fee"] == 5000
        assert s0["onchain_fee"] == 153
        assert s0["routing_fee"] == 12206
        assert s0["total_cost"] == 17359
        assert s0["effective_ppm"] == 3471
        assert s0["status"] == "SUCCESS"
        assert "block-iad-1" in s0["label"]


def test_fetch_loop_history_from_cli_fallback():
    """Test querying loop listswaps via RPC CLI when SQLite DB direct access is not used."""
    mock_listswaps = {
        "swaps": [
            {
                "id": "aabbccddeeff",
                "type": "LOOP_OUT",
                "amt": "4000000",
                "state": "SUCCESS",
                "initiation_time": "1726830000000000000",
                "cost_server": "4000",
                "cost_onchain": "150",
                "cost_offchain": "8000",
                "label": "Loop-Out: Sunny Sarah",
                "outgoing_chan_set": ["1055691691402854401"],
            },
            {
                "id": "112233",
                "type": "LOOP_IN",
                "amt": "20000000",
                "state": "SUCCESS",
            }
        ]
    }
    with patch.object(swap_out_loop, "run_command", return_value=(True, mock_listswaps, None)):
        swaps = swap_out_loop.fetch_loop_history_from_cli(config={}, limit=10)
        assert len(swaps) == 1
        assert swaps[0]["swap_id"] == "aabbccddeeff"
        assert swaps[0]["amount"] == 4000000
        assert swaps[0]["total_cost"] == 12150
        assert swaps[0]["status"] == "SUCCESS"


def test_export_history_to_csv():
    """Test exporting parsed history to CSV file."""
    with tempfile.TemporaryDirectory() as tmpdir:
        csv_path = os.path.join(tmpdir, "test_history.csv")
        sample_swaps = [
            {
                "swap_id": "test1234",
                "initiation_time": "2026-09-20 14:00:00",
                "amount": 5000000,
                "label": "Loop-Out: test",
                "outgoing_chan_set": "123456",
                "server_fee": 5000,
                "onchain_fee": 150,
                "routing_fee": 1000,
                "total_cost": 6150,
                "effective_ppm": 1230,
                "status": "SUCCESS",
            }
        ]
        swap_out_loop.export_history_to_csv(sample_swaps, csv_path)
        assert os.path.exists(csv_path)
        with open(csv_path, "r", encoding="utf-8") as f:
            reader = list(csv.DictReader(f))
            assert len(reader) == 1
            assert reader[0]["swap_id"] == "test1234"
            assert reader[0]["total_cost"] == "6150"


def test_dry_run_execution():
    """Verify that dry_run mode does not invoke litloop out or send real funds."""
    with patch.object(swap_out_loop, "run_command") as mock_run:
        result = swap_out_loop.execute_loop_out(
            config={},
            channel_id="111111111111111111",
            amt=2_000_000,
            conf_target=9,
            max_routing_fee=100,
            dest_addr=None,
            dry_run=True,
        )
        assert result["dry_run"] is True
        assert result["success"] is True
        mock_run.assert_not_called()


def test_interactive_menu_select_non_tty():
    """Verify fallback to text input when stdin is not a TTY."""
    sample_candidates = [
        {
            "alias": "Node-A",
            "chan_id": "111",
            "proposed_amt": 2000000,
            "effective_ppm": 1100,
            "local_ratio": 80.0,
            "server_fee": 2000,
            "onchain_fee": 150,
            "routing_fee": 10,
            "opportunity_cost": 40,
            "total_cost": 2200,
        },
        {
            "alias": "Node-B",
            "chan_id": "222",
            "proposed_amt": 3000000,
            "effective_ppm": 1150,
            "local_ratio": 75.0,
            "server_fee": 3000,
            "onchain_fee": 150,
            "routing_fee": 20,
            "opportunity_cost": 60,
            "total_cost": 3230,
        },
    ]

    with patch('sys.stdin.isatty', return_value=False):
        with patch('builtins.input', return_value='1'):
            selected = swap_out_loop.interactive_menu_select(sample_candidates)
            assert selected is not None
            assert selected['chan_id'] == '111'

        with patch('builtins.input', return_value='q'):
            selected = swap_out_loop.interactive_menu_select(sample_candidates)
            assert selected is None


def test_evaluate_single_candidate_success():
    """Test evaluate_single_candidate successfully validating quote, route, and prepay probe."""
    candidate = {
        "chan_id": "111",
        "proposed_amt": 2_000_000,
        "alias": "Test-Peer",
        "local_fee_rate": 10,
        "remote_pubkey": "03peer",
    }
    mock_quote = {"service_fee": 2000, "estimated_onchain_fee": 150}
    with patch.object(swap_out_loop, "get_loop_quote", return_value=mock_quote),          patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 25, 2)),          patch.object(swap_out_loop, "send_prepay_probe", return_value=(True, 25, 2, None)):
        res = swap_out_loop.evaluate_single_candidate(
            c=candidate,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=9,
            probe_timeout=15,
            skip_prepay_probe=False,
        )
        assert res is not None
        assert res["chan_id"] == "111"
        assert res["service_fee"] == 2000
        assert res["routing_fee"] == 25
        assert res["total_cost"] == 2195


def test_ppm_to_sats():
    """Verify PPM-to-satoshi conversion for routing fee ceilings."""
    assert swap_out_loop.ppm_to_sats(22_000_000, 4000) == 88_000
    assert swap_out_loop.ppm_to_sats(5_000_000, 4000) == 20_000
    assert swap_out_loop.ppm_to_sats(3_000_000, 3500) == 10_500
    assert swap_out_loop.ppm_to_sats(22_000_000, 0) == 0
    assert swap_out_loop.ppm_to_sats(0, 4000) == 0
    assert swap_out_loop.ppm_to_sats(250_000, 1) == 1  # minimum 1 sat for positive ppm


def test_calculate_max_routing_fee_budget_default():
    """Verify default fee leeway calculation (100% leeway / 2.0x + 500 sats buffer)."""
    budget = swap_out_loop.calculate_max_routing_fee_budget(
        probed_routing_fee=20_000,
        config={},
        swap_amt=5_000_000,
    )
    # 20,000 * 2.0 + 500 = 40,500
    assert budget == 40_500


def test_calculate_max_routing_fee_budget_explicit_zero_unbounded():
    """Verify that explicit 0 returns 0 (unbounded / loop daemon default) even if config sets a PPM cap."""
    config = configparser.ConfigParser()
    config.add_section("loop")
    config.set("loop", "max_routing_fee_ppm", "4000")
    budget = swap_out_loop.calculate_max_routing_fee_budget(
        probed_routing_fee=20_000,
        config=config,
        swap_amt=5_000_000,
        explicit_max_routing_fee_ppm=0,
    )
    assert budget == 0


def test_calculate_max_routing_fee_budget_explicit_ppm():
    """Verify that explicit positive PPM ceiling converts cleanly to satoshis for swap_amt."""
    budget = swap_out_loop.calculate_max_routing_fee_budget(
        probed_routing_fee=46_054,
        config={},
        swap_amt=22_000_000,
        explicit_max_routing_fee_ppm=4000,
    )
    assert budget == 88_000


def test_calculate_max_routing_fee_budget_config_ppm_fallback():
    """Verify [loop] max_routing_fee_ppm in config.ini applies when CLI flag is omitted."""
    config = configparser.ConfigParser()
    config.add_section("loop")
    config.set("loop", "max_routing_fee_ppm", "3500")
    budget = swap_out_loop.calculate_max_routing_fee_budget(
        probed_routing_fee=10_000,
        config=config,
        swap_amt=10_000_000,
    )
    assert budget == 35_000


def test_calculate_max_routing_fee_budget_cli_leeway_override():
    """Verify that explicit_leeway_pct overrides config."""
    budget = swap_out_loop.calculate_max_routing_fee_budget(
        probed_routing_fee=20_000,
        config={},
        swap_amt=5_000_000,
        explicit_leeway_pct=200.0,
    )
    # 20,000 * 3.0 + 500 = 60,500
    assert budget == 60_500


def test_filter_and_size_candidates_multi_channel_pooling(sample_channels):
    """Verify channels with drainable surplus qualify when target_amt exceeds single channel capacity."""
    blacklist = ["02blacklist1111111111111111111111111111111111111111111111111111111"]
    # User requests 15,000,000 sats (no single channel in sample_channels has 15M)
    candidates = swap_out_loop.filter_and_size_candidates(
        channels=sample_channels,
        target_amt=15_000_000,
        min_capacity=3_000_000,
        max_fee_rate=500,
        min_local_ratio=60.0,
        blacklist=blacklist,
    )
    # Both Cheap (8.5M local) and Expensive (9M local) have drainable surplus >= 250k sats
    assert len(candidates) == 2
    for c in candidates:
        assert c["drainable_surplus"] >= 8_000_000
        assert c["proposed_amt"] <= 15_000_000


def test_interactive_menu_select_multi_channel_non_tty():
    """Verify non-TTY interactive_menu_select returns greedy batch when target_amt exceeds single channel."""
    candidates = [
        {
            "chan_id": "111",
            "alias": "Node-1",
            "proposed_amt": 4_000_000,
            "drainable_surplus": 4_000_000,
            "local_ratio": 90.0,
            "server_fee": 1000,
            "onchain_fee": 150,
            "routing_fee": 1000,
            "opportunity_cost": 0,
            "total_cost": 2150,
            "effective_ppm": 537,
        },
        {
            "chan_id": "222",
            "alias": "Node-2",
            "proposed_amt": 4_000_000,
            "drainable_surplus": 4_000_000,
            "local_ratio": 85.0,
            "server_fee": 1000,
            "onchain_fee": 150,
            "routing_fee": 1200,
            "opportunity_cost": 0,
            "total_cost": 2350,
            "effective_ppm": 587,
        },
        {
            "chan_id": "333",
            "alias": "Node-3",
            "proposed_amt": 4_000_000,
            "drainable_surplus": 4_000_000,
            "local_ratio": 80.0,
            "server_fee": 1000,
            "onchain_fee": 150,
            "routing_fee": 2000,
            "opportunity_cost": 0,
            "total_cost": 3150,
            "effective_ppm": 787,
        },
    ]

    # When target_amt is 7,000,000, first channel alone (4M) is not enough.
    # Non-TTY greedy batching should return 2 channels (111 and 222).
    selected = swap_out_loop.interactive_menu_select(candidates, target_amt=7_000_000, max_channels=3)
    assert selected is not None
    assert isinstance(selected, list)
    assert len(selected) == 2
    assert selected[0]["chan_id"] == "111"
    assert selected[1]["chan_id"] == "222"


def test_parse_arguments_multi_channel():
    """Verify --max-channels and --channel CLI arguments parse correctly."""
    with patch("sys.argv", ["swap_out-loop.py", "--max-channels", "4", "--channel", "111,222"]):
        args = swap_out_loop.parse_arguments()
        assert args.max_channels == 4
        assert args.channel == "111,222"


def test_interactive_menu_select_multi_channel_comma_input():
    """Verify non-TTY interactive_menu_select handles comma-separated manual input."""
    candidates = [
        {"chan_id": "111", "alias": "Node-1", "proposed_amt": 2_000_000, "drainable_surplus": 2_000_000, "local_ratio": 80.0, "server_fee": 500, "onchain_fee": 150, "routing_fee": 100, "opportunity_cost": 0, "total_cost": 750, "effective_ppm": 375},
        {"chan_id": "222", "alias": "Node-2", "proposed_amt": 2_000_000, "drainable_surplus": 2_000_000, "local_ratio": 75.0, "server_fee": 500, "onchain_fee": 150, "routing_fee": 150, "opportunity_cost": 0, "total_cost": 800, "effective_ppm": 400},
        {"chan_id": "333", "alias": "Node-3", "proposed_amt": 2_000_000, "drainable_surplus": 2_000_000, "local_ratio": 70.0, "server_fee": 500, "onchain_fee": 150, "routing_fee": 200, "opportunity_cost": 0, "total_cost": 850, "effective_ppm": 425},
    ]
    with patch("sys.stdin.isatty", return_value=False):
        with patch("builtins.input", return_value="1,3"):
            selected = swap_out_loop.interactive_menu_select(candidates, target_amt=None, max_channels=3)
            assert isinstance(selected, list)
            assert len(selected) == 2
            assert selected[0]["chan_id"] == "111"
            assert selected[1]["chan_id"] == "333"


def test_execute_loop_out_multi_channel_real_command():
    """Verify execute_loop_out formats command arguments correctly for real execution."""
    with patch.object(swap_out_loop, "resolve_loop_command", return_value=["litloop"]):
        with patch.object(swap_out_loop, "run_command", return_value=(True, "Swap initiated: 12345", None)) as mock_run:
            res = swap_out_loop.execute_loop_out(
                config={},
                channel_id=["111", "222"],
                amt=6_000_000,
                conf_target=9,
                max_routing_fee=1500,
                dest_addr="bc1qtestaddr",
                alias="Multi-Peer",
                dry_run=False,
            )
            assert res["success"] is True
            assert res["swap_id"] == "12345"
            mock_run.assert_called_once()
            called_cmd = mock_run.call_args[0][0]
            assert "--channel" in called_cmd
            chan_idx = called_cmd.index("--channel")
            assert called_cmd[chan_idx + 1] == "111,222"
            assert "--amt" in called_cmd
            amt_idx = called_cmd.index("--amt")
            assert called_cmd[amt_idx + 1] == "6000000"
            assert "--max_swap_routing_fee" in called_cmd
            fee_idx = called_cmd.index("--max_swap_routing_fee")
            assert called_cmd[fee_idx + 1] == "1500"
            assert "--addr" in called_cmd
            addr_idx = called_cmd.index("--addr")
            assert called_cmd[addr_idx + 1] == "bc1qtestaddr"


def test_multi_channel_fixed_amount_and_max_fee_budget():
    """Verify that multi-channel execution keeps target_amt fixed, logs channels, and bases fee budget on max route fee."""
    mock_candidates = [
        {
            "chan_id": "896468114071224320",
            "alias": "block-iad-1",
            "proposed_amt": 3_000_000,
            "drainable_surplus": 3_000_000,
            "local_ratio": 99.0,
            "server_fee": 3049,
            "onchain_fee": 163,
            "routing_fee": 7494,
            "opportunity_cost": 0,
            "total_cost": 10706,
            "effective_ppm": 3569,
        },
        {
            "chan_id": "1028289662652973056",
            "alias": "allNice | torq.co",
            "proposed_amt": 3_000_000,
            "drainable_surplus": 3_000_000,
            "local_ratio": 95.4,
            "server_fee": 3049,
            "onchain_fee": 163,
            "routing_fee": 10497,
            "opportunity_cost": 0,
            "total_cost": 13709,
            "effective_ppm": 4570,
        },
    ]

    mock_args = MagicMock()
    mock_args.history = False
    mock_args.capacity = 3_000_000
    mock_args.fee_limit = 100
    mock_args.min_ratio = 60.0
    mock_args.amt = 3_000_000  # User specified 3,000,000 sats
    mock_args.conf_target = 9
    mock_args.max_routing_fee = None
    mock_args.fee_leeway_pct = None  # Falls back to config [loop] fee_leeway_pct = 100.0
    mock_args.dest_addr = None
    mock_args.dry_run = True
    mock_args.auto_approve = False
    mock_args.max_channels = 3
    mock_args.channel = None
    mock_args.workers = 1
    mock_args.probe_timeout = 15
    mock_args.skip_prepay_probe = False
    mock_args.payment_timeout = None
    mock_args.pubkey = False
    mock_args.probe_steps = None

    config = configparser.ConfigParser()
    config.add_section("loop")
    config.set("loop", "fee_leeway_pct", "100.0")
    config.set("loop", "fee_leeway_base_sats", "500")

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args),          patch.object(swap_out_loop, "load_config", return_value=(config, "/tmp")),          patch.object(swap_out_loop, "setup_logger") as mock_setup_logger,          patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")),          patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10000000, "local_balance": 8000000, "local_fee_rate": 5, "chan_id": "111", "alias": "node"}]),          patch.object(swap_out_loop, "filter_and_size_candidates", return_value=mock_candidates),          patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}),          patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c),          patch.object(swap_out_loop, "interactive_menu_select", return_value=mock_candidates),          patch.object(swap_out_loop, "execute_loop_out", return_value={"success": True, "swap_id": "mock-swap-id", "dry_run": True}) as mock_exec:

        mock_logger = MagicMock()
        mock_setup_logger.return_value = mock_logger

        swap_out_loop.main()

        mock_logger.info.assert_called_once()
        log_call_msg = mock_logger.info.call_args[0][0]
        assert "block-iad-1, allNice | torq.co" in log_call_msg
        assert "896468114071224320,1028289662652973056" in log_call_msg
        # execute_loop_out must be called with amt=3,000,000 (NOT 6,000,000)
        assert mock_exec.call_args[1]["amt"] == 3_000_000
        # max_routing_fee must be based on max(7494, 10497) = 10497 -> 10497 * 2.0 + 500 = 21494
        assert mock_exec.call_args[1]["max_routing_fee"] == 21_494
        # channel_id list contains both channels
        assert mock_exec.call_args[1]["channel_id"] == ["896468114071224320", "1028289662652973056"]


def test_execute_loop_out_label_deduplication():
    # Verify execute_loop_out does not duplicate (X chans) if already in alias
    with patch.object(swap_out_loop, "resolve_loop_command", return_value=["litloop"]):
        with patch.object(swap_out_loop, "run_command", return_value=(True, "Swap initiated: 999", None)) as mock_run:
            # Case 1: alias already contains (2 chans)
            swap_out_loop.execute_loop_out(
                config={},
                channel_id=["111", "222"],
                amt=3_000_000,
                alias="block-iad-1 + 1 more (2 chans)",
                dry_run=False,
            )
            cmd1 = mock_run.call_args[0][0]
            label_idx1 = cmd1.index("--label")
            assert cmd1[label_idx1 + 1] == "Loop-Out: block-iad-1 + 1 more (2 chans)"

            # Case 2: alias without channel count
            swap_out_loop.execute_loop_out(
                config={},
                channel_id=["111", "222"],
                amt=3_000_000,
                alias="block-iad-1 + 1 more",
                dry_run=False,
            )
            cmd2 = mock_run.call_args[0][0]
            label_idx2 = cmd2.index("--label")
            assert cmd2[label_idx2 + 1] == "Loop-Out: block-iad-1 + 1 more (2 chans)"


def test_fetch_loop_history_from_db_preimage_revealed():
    # Verify fetch_loop_history_from_db maps state 1 to PREIMAGE_REVEALED when sweep is pending
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "loop_sqlite.db")
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        cur.execute('''
        CREATE TABLE swaps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            swap_hash BLOB,
            initiation_time TIMESTAMP,
            amount_requested BIGINT,
            label TEXT
        );
        ''')
        cur.execute('''
        CREATE TABLE loopout_swaps (
            swap_hash BLOB PRIMARY KEY,
            dest_address TEXT,
            outgoing_chan_set TEXT
        );
        ''')
        cur.execute('''
        CREATE TABLE swap_updates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            swap_hash BLOB,
            update_timestamp TIMESTAMP,
            update_state INTEGER,
            server_cost BIGINT,
            onchain_cost BIGINT,
            offchain_cost BIGINT
        );
        ''')
        cur.execute('''
        CREATE TABLE sweep_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            confirmed BOOLEAN NOT NULL DEFAULT FALSE,
            batch_tx_id TEXT
        );
        ''')
        cur.execute('''
        CREATE TABLE sweeps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            swap_hash BLOB NOT NULL,
            batch_id INTEGER NOT NULL,
            outpoint TEXT NOT NULL,
            amt BIGINT NOT NULL,
            completed BOOLEAN NOT NULL DEFAULT FALSE
        );
        ''')

        hash1 = bytes.fromhex("da536e98a98a16a15030d8f5224f41aaeebec1eb07d096285aaa34fd13d5379a")
        cur.execute(
            "INSERT INTO swaps (swap_hash, initiation_time, amount_requested, label) VALUES (?, ?, ?, ?)",
            (hash1, "2026-09-21 17:34:59", 3000000, "Loop-Out: block-iad-1 + 1 more (2 chans)")
        )
        cur.execute(
            "INSERT INTO loopout_swaps (swap_hash, dest_address, outgoing_chan_set) VALUES (?, ?, ?)",
            (hash1, "bc1ptest", "896468114071224320,1028289662652973056")
        )
        cur.execute(
            "INSERT INTO swap_updates (swap_hash, update_timestamp, update_state, server_cost, onchain_cost, offchain_cost) VALUES (?, ?, ?, ?, ?, ?)",
            (hash1, "2026-09-21 18:53:55", 1, 0, 0, 74)
        )
        cur.execute(
            "INSERT INTO sweep_batches (confirmed, batch_tx_id) VALUES (?, ?)",
            (False, "393404e4c9c51490fa638cf2a25690ca70e2354bd0dc0d5fea7553f1bd6b40ff")
        )
        cur.execute(
            "INSERT INTO sweeps (swap_hash, batch_id, outpoint, amt, completed) VALUES (?, ?, ?, ?, ?)",
            (hash1, 1, "e3e3:6", 2999887, False)
        )
        conn.commit()
        conn.close()

        swaps = swap_out_loop.fetch_loop_history_from_db(db_path, limit=10)
        assert len(swaps) == 1
        s0 = swaps[0]
        assert s0["status"] == "PREIMAGE_REVEALED"
        assert s0["routing_fee"] == 74
        assert s0["onchain_fee"] == 113
        assert s0["total_cost"] == 187
        assert s0["effective_ppm"] == 62


def test_display_history_deduplication_and_formatting(capsys):
    # Verify display_history cleans 'Loop-Out: ' prefix and deduplicates redundant channel count
    mock_swaps = [
        {
            "swap_id": "da536e98a98a16a15030d8f5224f41aaeebec1eb07d096285aaa34fd13d5379a",
            "initiation_time": "2026-09-21 17:34:59",
            "amount": 3000000,
            "label": "Loop-Out: block-iad-1 + 1 more (2 chans) (2 chans)",
            "outgoing_chan_set": "896468114071224320,1028289662652973056",
            "server_fee": 0,
            "onchain_fee": 113,
            "routing_fee": 74,
            "total_cost": 187,
            "effective_ppm": 62,
            "status": "PREIMAGE_REVEALED",
        }
    ]

    config = configparser.ConfigParser()
    config.add_section("loop")
    config.set("loop", "loop_db_path", "/nonexistent/path/db.sqlite")

    with patch.object(swap_out_loop, "get_loop_db_path", return_value=None),          patch.object(swap_out_loop, "fetch_loop_history_from_cli", return_value=mock_swaps):
        swap_out_loop.display_history(config, limit=5)

    captured = capsys.readouterr().out
    assert "block-iad-1 + 1 more (2 chans)" in captured
    assert "(2 chans) (2 chans)" not in captured
    assert "PREIMAGE_REVEALED" in captured


def test_estimate_multi_channel_routing_fee_route_diversity():
    """When any single channel covers total_swap_amt, worst-case fee equals max single-channel fee."""
    channels = [
        {"proposed_amt": 3_000_000, "drainable_surplus": 5_000_000, "routing_fee": 7_494},
        {"proposed_amt": 3_000_000, "drainable_surplus": 5_000_000, "routing_fee": 10_497},
    ]
    fee, ppm = swap_out_loop.estimate_multi_channel_routing_fee(channels, total_swap_amt=3_000_000)
    assert fee == 10_497
    assert ppm == 3_499


def test_estimate_multi_channel_routing_fee_forced_mpp_split():
    """When total_swap_amt forces MPP across channels, estimate sums weighted shard fees (worst-case order)."""
    # Reproduces real debian-nuc 22M swap across Authenticity (3,442 ppm) + block-iad-1 (4,860 ppm)
    channels = [
        {"proposed_amt": 13_380_136, "drainable_surplus": 13_380_136, "routing_fee": 46_054},
        {"proposed_amt": 9_385_344, "drainable_surplus": 9_385_344, "routing_fee": 45_612},
    ]
    fee, ppm = swap_out_loop.estimate_multi_channel_routing_fee(channels, total_swap_amt=22_000_000)
    # Worst-case: 9,385,344 on block-iad-1 (45,612) + 12,614,656 on Authenticity (~43,419) = ~89,031 sats (~4,047 ppm)
    assert 88_900 <= fee <= 89_200
    assert 4_040 <= ppm <= 4_055


def test_validate_multi_channel_liquidity_insufficient_error():
    """Hard-blocks when combined drainable surplus cannot cover swap_amt + routing fee."""
    channels = [
        {"drainable_surplus": 10_000_000, "proposed_amt": 10_000_000},
        {"drainable_surplus": 5_000_000, "proposed_amt": 5_000_000},
    ]
    res = swap_out_loop.validate_multi_channel_liquidity(
        selected_channels=channels,
        total_swap_amt=20_000_000,
        max_routing_fee_sats=80_000,
        prepay_amt=30_000,
    )
    assert res["ok"] is False
    assert res["severity"] == "error"


def test_validate_multi_channel_liquidity_tight_mpp_headroom_warning():
    """Warns when multi-channel combined surplus has <10% MPP split headroom."""
    channels = [
        {"drainable_surplus": 13_380_136, "proposed_amt": 13_380_136},
        {"drainable_surplus": 9_385_344, "proposed_amt": 9_385_344},
    ]
    res = swap_out_loop.validate_multi_channel_liquidity(
        selected_channels=channels,
        total_swap_amt=22_000_000,
        max_routing_fee_sats=88_000,
        prepay_amt=30_000,
    )
    assert res["ok"] is True
    assert res["severity"] == "warning"


def test_validate_multi_channel_liquidity_healthy_ok():
    """Passes cleanly when combined drainable surplus has ample MPP headroom."""
    channels = [
        {"drainable_surplus": 15_000_000, "proposed_amt": 15_000_000},
        {"drainable_surplus": 15_000_000, "proposed_amt": 15_000_000},
    ]
    res = swap_out_loop.validate_multi_channel_liquidity(
        selected_channels=channels,
        total_swap_amt=20_000_000,
        max_routing_fee_sats=80_000,
        prepay_amt=30_000,
    )
    assert res["ok"] is True
    assert res["severity"] == "ok"


def test_parse_last_json_object_streaming_ndjson():
    """run_command/parse_last_json_object handles multi-object JSON streams from lncli sendpayment --json."""
    stream = (
        '{"status": "IN_FLIGHT", "htlcs": []}\n'
        '{"status": "FAILED", "failure_reason": "FAILURE_REASON_INCORRECT_PAYMENT_DETAILS", '
        '"htlcs": [{"failure": {"code": "INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS"}, "route": {"total_fees": "420", "hops": [{}, {}]}}]}'
    )
    parsed = swap_out_loop.parse_last_json_object(stream)
    assert isinstance(parsed, dict)
    assert parsed["status"] == "FAILED"
    assert parsed["failure_reason"] == "FAILURE_REASON_INCORRECT_PAYMENT_DETAILS"


def test_prepay_probe_passes_fee_limit_force_and_outgoing_chan_id():
    """Verify send_prepay_probe forwards --fee_limit and --force, and direct fallback forwards --outgoing_chan_id."""
    fail_out = {"failure_reason": "FAILURE_REASON_TIMEOUT"}
    build_out = {"route": {"total_fees": "12000", "hops": [{"pub_key": "03peer"}, {"pub_key": "02loop"}]}}
    probe_out = {"failure": {"code": "INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS"}}

    with patch.object(swap_out_loop, "run_command", side_effect=[(False, fail_out, "timeout"), (True, build_out, None)]) as mock_run, \
         patch("subprocess.run") as mock_subproc:
        mock_subproc.return_value.stdout = json.dumps(probe_out)
        ok, fee, hops, err = swap_out_loop.send_prepay_probe(
            config={},
            dest_pubkey="02loop",
            amt=5_000_000,
            outgoing_chan_id="999888777",
            remote_pubkey="03peer",
            timeout=15,
            max_fee_sats=20_000,
        )
        assert ok is True
        assert fee == 12_000
        assert hops == 2
        assert err is None

        sendpay_cmd = mock_run.call_args_list[0][0][0]
        assert "--force" in sendpay_cmd
        assert "--fee_limit" in sendpay_cmd
        assert sendpay_cmd[sendpay_cmd.index("--fee_limit") + 1] == "20000"

        buildroute_cmd = mock_run.call_args_list[1][0][0]
        assert "--outgoing_chan_id" in buildroute_cmd
        assert buildroute_cmd[buildroute_cmd.index("--outgoing_chan_id") + 1] == "999888777"


def test_evaluate_single_candidate_skip_prepay_probe_preserves_route_fee():
    """Regression: --skip-prepay-probe must keep queryroutes fee & hops instead of zeroing them."""
    candidate = {
        "chan_id": "111",
        "proposed_amt": 5_000_000,
        "alias": "Peer-Skip",
        "local_fee_rate": 10,
        "remote_pubkey": "03peer",
    }
    mock_quote = {"service_fee": 5000, "estimated_onchain_fee": 150, "prepay_amt": 30_000}
    with patch.object(swap_out_loop, "get_loop_quote", return_value=mock_quote), \
         patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 12_500, 3)), \
         patch.object(swap_out_loop, "send_prepay_probe", return_value=(True, 0, 0, None)):
        res = swap_out_loop.evaluate_single_candidate(
            c=candidate,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=9,
            probe_timeout=15,
            skip_prepay_probe=True,
        )
        assert res is not None
        assert res["routing_fee"] == 12_500
        assert res["routing_ppm"] == 2_500


def test_evaluate_single_candidate_flags_over_max_routing_fee_ppm():
    """Verify evaluate_single_candidate computes routing_ppm and marks exceeds_fee_cap when over PPM ceiling."""
    candidate = {
        "chan_id": "896468114071224320",
        "proposed_amt": 9_385_344,
        "alias": "block-iad-1",
        "local_fee_rate": 0,
        "remote_pubkey": "02peer",
    }
    mock_quote = {"service_fee": 9428, "estimated_onchain_fee": 153, "prepay_amt": 30_000}
    with patch.object(swap_out_loop, "get_loop_quote", return_value=mock_quote), \
         patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 7260, 10)), \
         patch.object(swap_out_loop, "send_prepay_probe", return_value=(True, 45_612, 2, None)):
        res = swap_out_loop.evaluate_single_candidate(
            c=candidate,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            max_routing_fee_ppm=4000,
        )
        assert res is not None
        assert res["routing_ppm"] == 4_860
        assert res["exceeds_fee_cap"] is True


def test_parse_loop_quote_output_prepay_and_commas():
    """Verify parse_loop_quote_output extracts prepay_amt and handles commas/'sats'."""
    sample = """
Send off-chain:                          22,000,000 sats
Receive on-chain:                        21,977,793 sats
Estimated on-chain fee:                         153 sats
Loop service fee:                            22,054 sats
Estimated total fee:                         22,207 sats
No show penalty (prepay):                    30,000 sats
"""
    q = swap_out_loop.parse_loop_quote_output(sample, 22_000_000)
    assert q["send_offchain"] == 22_000_000
    assert q["service_fee"] == 22_054
    assert q["estimated_onchain_fee"] == 153
    assert q["total_loop_fee"] == 22_207
    assert q["prepay_amt"] == 30_000


def test_filter_and_size_candidates_dynamic_respects_drainable_surplus(sample_channels):
    """Dynamic sizing with very low target_local_ratio must never exceed drainable_surplus."""
    candidates = swap_out_loop.filter_and_size_candidates(
        channels=[sample_channels[0]],  # 10M cap, 8.5M local -> reserve 500k -> drainable 8.0M
        target_amt=None,
        min_capacity=3_000_000,
        max_fee_rate=100,
        min_local_ratio=60.0,
        target_local_ratio=1.0,  # would request 8.4M without clamp
    )
    assert len(candidates) == 1
    assert candidates[0]["proposed_amt"] == 8_000_000
    assert candidates[0]["proposed_amt"] <= candidates[0]["drainable_surplus"]


def test_execute_loop_out_payment_timeout_and_dry_run_parity(capsys):
    """Verify --payment_timeout validation/forwarding and dry_run output includes --addr & --payment_timeout."""
    with patch.object(swap_out_loop, "resolve_loop_command", return_value=["litloop"]):
        res = swap_out_loop.execute_loop_out(
            config={},
            channel_id=["111", "222"],
            amt=5_000_000,
            conf_target=6,
            max_routing_fee=20_000,
            dest_addr="bc1qexample",
            alias="Test",
            payment_timeout="15m",
            dry_run=True,
        )
        assert res["success"] is True
        out = capsys.readouterr().out
        assert "--addr bc1qexample" in out
        assert "--payment_timeout 15m" in out
        assert "--max_swap_routing_fee 20000" in out

    for bad_timeout in ("badvalue", "0s", "0m", "0h", "00m"):
        with pytest.raises(ValueError, match="payment_timeout"):
            swap_out_loop.execute_loop_out(
                config={},
                channel_id="111",
                amt=5_000_000,
                payment_timeout=bad_timeout,
                dry_run=True,
            )


def test_parse_arguments_probe_timeout_defaults_none_and_ppm_flags():
    """Verify --probe-timeout defaults to None (honoring config.ini) and --payment-timeout parses."""
    with patch("sys.argv", ["swap_out-loop.py", "--max-routing-fee", "4000", "--payment-timeout", "10m"]):
        args = swap_out_loop.parse_arguments()
        assert args.probe_timeout is None
        assert args.max_routing_fee == 4000
        assert args.payment_timeout == "10m"


def test_main_max_routing_fee_ppm_converts_to_sats():
    """Verify main() converts --max-routing-fee 4000 (PPM) to 20,000 sats on a 5M swap."""
    mock_candidates = [
        {
            "chan_id": "111",
            "alias": "Peer-A",
            "remote_pubkey": "02aaa",
            "proposed_amt": 5_000_000,
            "drainable_surplus": 8_000_000,
            "local_ratio": 90.0,
            "server_fee": 5000,
            "onchain_fee": 153,
            "routing_fee": 12_500,
            "routing_ppm": 2_500,
            "prepay_amt": 30_000,
            "opportunity_cost": 50,
            "total_cost": 17_703,
            "effective_ppm": 3_541,
            "exceeds_fee_cap": False,
        }
    ]
    mock_args = MagicMock()
    mock_args.history = False
    mock_args.capacity = None
    mock_args.fee_limit = None
    mock_args.min_ratio = None
    mock_args.amt = 5_000_000
    mock_args.conf_target = 6
    mock_args.max_routing_fee = 4000  # 4,000 ppm -> 20,000 sats
    mock_args.fee_leeway_pct = None
    mock_args.dest_addr = None
    mock_args.dry_run = True
    mock_args.auto_approve = True
    mock_args.max_channels = 3
    mock_args.channel = None
    mock_args.workers = 1
    mock_args.probe_timeout = None
    mock_args.skip_prepay_probe = False
    mock_args.payment_timeout = "10m"
    mock_args.pubkey = False
    mock_args.probe_steps = None

    config = configparser.ConfigParser()
    config.add_section("loop")
    config.set("loop", "probe_timeout", "25")

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
         patch.object(swap_out_loop, "load_config", return_value=(config, "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_000_000, "local_fee_rate": 10, "chan_id": "111", "alias": "Peer-A"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=mock_candidates), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c) as mock_eval, \
         patch.object(swap_out_loop, "execute_loop_out", return_value={"success": True, "swap_id": "dry", "dry_run": True}) as mock_exec:
        swap_out_loop.main()
        # probe_timeout read from config (25), max_routing_fee_ppm passed (4000)
        assert mock_eval.call_args[1]["probe_timeout"] == 25
        assert mock_eval.call_args[1]["max_routing_fee_ppm"] == 4000
        # 5,000,000 * 4000 / 1,000,000 = 20,000 sats
        assert mock_exec.call_args[1]["max_routing_fee"] == 20_000
        assert mock_exec.call_args[1]["payment_timeout"] == "10m"


def test_validate_single_channel_at_drainable_surplus_no_false_positive():
    """Single channel sized exactly to drainable_surplus (5% reserve already excluded) must pass."""
    channels = [
        {
            "capacity": 10_000_000,
            "local_balance": 9_850_000,
            "drainable_surplus": 9_350_000,
            "proposed_amt": 9_350_000,
        }
    ]
    res = swap_out_loop.validate_multi_channel_liquidity(
        selected_channels=channels,
        total_swap_amt=9_350_000,
        max_routing_fee_sats=37_400,
        prepay_amt=30_000,
    )
    assert res["ok"] is True
    assert res["severity"] == "ok"


def test_main_aborts_auto_approve_when_probed_fee_exceeds_ppm_cap():
    """Headless --auto-approve must abort cleanly when probed fee exceeds --max-routing-fee PPM ceiling."""
    mock_candidates = [
        {
            "chan_id": "896468114071224320",
            "alias": "block-iad-1",
            "remote_pubkey": "02peer",
            "proposed_amt": 9_385_344,
            "drainable_surplus": 9_385_344,
            "local_ratio": 98.9,
            "server_fee": 9428,
            "onchain_fee": 153,
            "routing_fee": 45_612,  # 4,860 ppm
            "routing_ppm": 4_860,
            "prepay_amt": 30_000,
            "opportunity_cost": 0,
            "total_cost": 55_193,
            "effective_ppm": 5_881,
            "exceeds_fee_cap": True,
        }
    ]
    mock_args = MagicMock()
    mock_args.history = False
    mock_args.capacity = None
    mock_args.fee_limit = None
    mock_args.min_ratio = None
    mock_args.amt = 9_385_344
    mock_args.conf_target = 6
    mock_args.max_routing_fee = 4000  # 4,000 ppm < 4,860 ppm
    mock_args.fee_leeway_pct = None
    mock_args.dest_addr = None
    mock_args.dry_run = False
    mock_args.auto_approve = True
    mock_args.max_channels = 3
    mock_args.channel = None
    mock_args.workers = 1
    mock_args.probe_timeout = 15
    mock_args.skip_prepay_probe = False
    mock_args.payment_timeout = None
    mock_args.pubkey = False
    mock_args.probe_steps = None

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_885_344, "local_fee_rate": 0, "chan_id": "896468114071224320", "alias": "block-iad-1"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=mock_candidates), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "execute_loop_out") as mock_exec:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 1
        mock_exec.assert_not_called()


def test_main_fails_fast_on_negative_max_routing_fee_or_bad_timeout():
    """main() rejects negative --max-routing-fee or malformed --payment-timeout before probing."""
    for bad_fee, bad_pt in [(-100, None), (None, "invalid")]:
        mock_args = MagicMock()
        mock_args.history = False
        mock_args.capacity = None
        mock_args.fee_limit = None
        mock_args.min_ratio = None
        mock_args.amt = 5_000_000
        mock_args.conf_target = 6
        mock_args.max_routing_fee = bad_fee
        mock_args.fee_leeway_pct = None
        mock_args.dest_addr = None
        mock_args.dry_run = True
        mock_args.auto_approve = False
        mock_args.max_channels = 3
        mock_args.channel = None
        mock_args.workers = 1
        mock_args.probe_timeout = 15
        mock_args.skip_prepay_probe = False
        mock_args.payment_timeout = bad_pt
        mock_args.pubkey = False
        mock_args.probe_steps = None

        with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
             patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
             patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
             patch.object(swap_out_loop, "fetch_channels_lndg") as mock_fetch:
            with pytest.raises(SystemExit) as exc_info:
                swap_out_loop.main()
            assert exc_info.value.code == 1
            mock_fetch.assert_not_called()


def test_run_command_parses_streaming_json_objects():
    """run_command(expect_json=True) decodes the last JSON object from streaming lncli output."""
    stream_out = '{"status": "IN_FLIGHT"}\n{"status": "FAILED", "failure_reason": "FAILURE_REASON_INCORRECT_PAYMENT_DETAILS"}'
    mock_proc = MagicMock()
    mock_proc.returncode = 0
    mock_proc.stdout = stream_out
    mock_proc.stderr = ""
    with patch("subprocess.run", return_value=mock_proc) as mock_sub:
        ok, data, err = swap_out_loop.run_command(["lncli", "sendpayment", "--json"], expect_json=True)
        assert ok is True
        assert err is None
        assert data["status"] == "FAILED"
        assert mock_sub.call_args[1]["stdin"] is swap_out_loop.subprocess.DEVNULL


def test_read_single_keypress_pty_arrow_and_bare_esc():
    """Verify unbuffered os.read in read_single_keypress handles PTY arrow escape sequences and bare Esc."""
    import pty
    import threading
    import time

    master_fd, slave_fd = pty.openpty()
    try:
        def send_after_setraw(payload: bytes):
            time.sleep(0.03)
            os.write(master_fd, payload)

        with os.fdopen(slave_fd, "r", encoding="utf-8", closefd=False) as slave_file:
            with patch.object(sys, "stdin", slave_file):
                for payload, expected in [(b"\x1b[A", "\x1b[A"), (b"\x1b[B", "\x1b[B"), (b"\x1b", "\x1b")]:
                    t = threading.Thread(target=send_after_setraw, args=(payload,), daemon=True)
                    t.start()
                    assert swap_out_loop.read_single_keypress() == expected
                    t.join(timeout=1.0)
    finally:
        os.close(master_fd)
        os.close(slave_fd)


def test_main_fails_closed_non_tty_live_with_warning():
    """Non-TTY live execution must fail closed when fee cap or MPP headroom warnings trigger."""
    mock_candidates = [
        {
            "chan_id": "1048065478812368897",
            "alias": "Authenticity",
            "remote_pubkey": "02aaa",
            "proposed_amt": 13_380_136,
            "drainable_surplus": 13_380_136,
            "local_ratio": 94.2,
            "server_fee": 13_423,
            "onchain_fee": 153,
            "routing_fee": 46_054,
            "routing_ppm": 3_442,
            "prepay_amt": 30_000,
            "opportunity_cost": 401,
            "total_cost": 60_031,
            "effective_ppm": 4_487,
            "exceeds_fee_cap": False,
        },
        {
            "chan_id": "896468114071224320",
            "alias": "block-iad-1",
            "remote_pubkey": "02bbb",
            "proposed_amt": 9_385_344,
            "drainable_surplus": 9_385_344,
            "local_ratio": 98.9,
            "server_fee": 9_428,
            "onchain_fee": 153,
            "routing_fee": 45_612,
            "routing_ppm": 4_860,
            "prepay_amt": 30_000,
            "opportunity_cost": 0,
            "total_cost": 55_193,
            "effective_ppm": 5_881,
            "exceeds_fee_cap": True,
        },
    ]
    mock_args = MagicMock()
    mock_args.history = False
    mock_args.capacity = None
    mock_args.fee_limit = None
    mock_args.min_ratio = None
    mock_args.amt = 22_000_000
    mock_args.conf_target = 6
    mock_args.max_routing_fee = 4000
    mock_args.fee_leeway_pct = None
    mock_args.dest_addr = None
    mock_args.dry_run = False
    mock_args.auto_approve = False
    mock_args.max_channels = 3
    mock_args.channel = None
    mock_args.workers = 1
    mock_args.probe_timeout = 15
    mock_args.skip_prepay_probe = False
    mock_args.payment_timeout = None
    mock_args.pubkey = False
    mock_args.probe_steps = None

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 15_000_000, "local_balance": 14_000_000, "local_fee_rate": 10, "chan_id": "1", "alias": "a"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=mock_candidates), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch("sys.stdin.isatty", return_value=False), \
         patch.object(swap_out_loop, "execute_loop_out") as mock_exec:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 1
        mock_exec.assert_not_called()


def test_main_unbounded_fee_uses_probed_routing_fee_for_liquidity_check():
    """When --max-routing-fee 0 (unbounded) is set, liquidity check must still include probed_routing_fee."""
    mock_candidates = [
        {
            "chan_id": "111",
            "alias": "Peer-A",
            "remote_pubkey": "02aaa",
            "proposed_amt": 5_000_000,
            "drainable_surplus": 8_000_000,
            "local_ratio": 90.0,
            "server_fee": 5000,
            "onchain_fee": 153,
            "routing_fee": 18_500,
            "routing_ppm": 3_700,
            "prepay_amt": 30_000,
            "opportunity_cost": 50,
            "total_cost": 23_703,
            "effective_ppm": 4_741,
            "exceeds_fee_cap": False,
        }
    ]
    mock_args = MagicMock()
    mock_args.history = False
    mock_args.capacity = None
    mock_args.fee_limit = None
    mock_args.min_ratio = None
    mock_args.amt = 5_000_000
    mock_args.conf_target = 6
    mock_args.max_routing_fee = 0  # unbounded -> max_rf == 0
    mock_args.fee_leeway_pct = None
    mock_args.dest_addr = None
    mock_args.dry_run = True
    mock_args.auto_approve = True
    mock_args.max_channels = 3
    mock_args.channel = None
    mock_args.workers = 1
    mock_args.probe_timeout = 15
    mock_args.skip_prepay_probe = False
    mock_args.payment_timeout = None
    mock_args.pubkey = False
    mock_args.probe_steps = None

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_000_000, "local_fee_rate": 10, "chan_id": "111", "alias": "Peer-A"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=mock_candidates), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "validate_multi_channel_liquidity", wraps=swap_out_loop.validate_multi_channel_liquidity) as mock_val, \
         patch.object(swap_out_loop, "execute_loop_out", return_value={"success": True, "swap_id": "dry", "dry_run": True}):
        swap_out_loop.main()
        assert mock_val.call_args[1]["max_routing_fee_sats"] == 18_500


def test_scale_cost_to_swap_amt_forced_mpp(capsys):
    """Multi-channel Est Cost and logged total_cost must scale proportionally to total_swap_amt."""
    c1 = {"proposed_amt": 13_380_136, "total_cost": 60_031}
    c2 = {"proposed_amt": 9_385_344, "total_cost": 55_193}
    assert swap_out_loop.scale_cost_to_swap_amt(c1, 22_000_000) == 98_705
    assert swap_out_loop.scale_cost_to_swap_amt(c2, 22_000_000) == 129_377
    assert swap_out_loop.scale_cost_to_swap_amt(c1, 13_380_136) == 60_031


def test_compute_probe_amounts():
    """Verify bounded iterative halving sequence respects probe_steps and min_amt floor."""
    assert swap_out_loop.compute_probe_amounts(18_000_000, probe_steps=2) == [18_000_000, 9_000_000, 4_500_000]
    assert swap_out_loop.compute_probe_amounts(18_000_000, probe_steps=0) == [18_000_000]
    assert swap_out_loop.compute_probe_amounts(400_000, probe_steps=2, min_amt=250_000) == [400_000]
    assert swap_out_loop.compute_probe_amounts(600_000, probe_steps=2, min_amt=250_000) == [600_000, 300_000]
    assert swap_out_loop.compute_probe_amounts(100_000, probe_steps=2, min_amt=250_000) == [100_000]


def test_fetch_loop_peer_channels_parses_active_inbound_policies():
    """Verify fetch_loop_peer_channels extracts active peer->LOOP policies and ignores disabled/missing ones."""
    loop_pk = "02loop"
    mock_nodeinfo = {
        "channels": [
            {
                "channel_id": "1",
                "capacity": "75000000",
                "node1_pub": "03hub1",
                "node2_pub": loop_pk,
                "node1_policy": {
                    "disabled": False,
                    "fee_rate_milli_msat": "2977",
                    "fee_base_msat": "0",
                    "max_htlc_msat": "74250000000",
                },
                "node2_policy": {"disabled": False, "fee_rate_milli_msat": "0"},
            },
            {
                "channel_id": "2",
                "capacity": "50000000",
                "node1_pub": loop_pk,
                "node2_pub": "03hub_disabled",
                "node1_policy": {"disabled": False, "fee_rate_milli_msat": "0"},
                "node2_policy": {
                    "disabled": True,
                    "fee_rate_milli_msat": "1000",
                    "fee_base_msat": "0",
                    "max_htlc_msat": "49500000000",
                },
            },
            {
                "channel_id": "3",
                "capacity": "15000000",
                "node1_pub": loop_pk,
                "node2_pub": "03hub2",
                "node1_policy": {"disabled": False, "fee_rate_milli_msat": "0"},
                "node2_policy": {
                    "disabled": False,
                    "fee_rate_milli_msat": "3755",
                    "fee_base_msat": "1000",
                    "max_htlc_msat": "14850000000",
                },
            },
        ]
    }
    with patch.object(swap_out_loop, "run_command", return_value=(True, mock_nodeinfo, None)):
        peers = swap_out_loop.fetch_loop_peer_channels({}, loop_pk)
        assert "03hub1" in peers
        assert "03hub2" in peers
        assert "03hub_disabled" not in peers
        assert peers["03hub1"][0]["capacity"] == 75_000_000
        assert peers["03hub1"][0]["fee_rate_ppm"] == 2977
        assert peers["03hub1"][0]["max_htlc_sats"] == 74_250_000
        assert peers["03hub2"][0]["fee_rate_ppm"] == 3755

    with patch.object(swap_out_loop, "run_command", return_value=(False, "", "rpc error")):
        assert swap_out_loop.fetch_loop_peer_channels({}, loop_pk) == {}


def test_find_three_hop_bridges_to_loop_ranking_and_caps():
    """Verify 3-hop bridge discovery ranks by total PPM, respects capacity/max_htlc, and enforces fee cap."""
    peer_pk = "03lndnode08"
    loop_pk = "02loop"
    loop_peers = {
        "03hub_cheap": [{"capacity": 75_000_000, "fee_rate_ppm": 2977, "fee_base_msat": 0, "max_htlc_sats": 74_000_000}],
        "03hub_mid": [{"capacity": 15_000_000, "fee_rate_ppm": 3755, "fee_base_msat": 0, "max_htlc_sats": 14_850_000}],
        "03hub_expensive": [{"capacity": 100_000_000, "fee_rate_ppm": 5500, "fee_base_msat": 0, "max_htlc_sats": 99_000_000}],
    }
    peer_channels = [
        {
            "capacity": "75000000",
            "node1_pub": peer_pk,
            "node2_pub": "03hub_cheap",
            "node1_policy": {"disabled": False, "fee_rate_milli_msat": "51", "fee_base_msat": "0", "max_htlc_msat": "74000000000"},
        },
        {
            "capacity": "15000000",
            "node1_pub": peer_pk,
            "node2_pub": "03hub_mid",
            "node1_policy": {"disabled": False, "fee_rate_milli_msat": "680", "fee_base_msat": "0", "max_htlc_msat": "14850000000"},
        },
        {
            "capacity": "100000000",
            "node1_pub": peer_pk,
            "node2_pub": "03hub_expensive",
            "node1_policy": {"disabled": False, "fee_rate_milli_msat": "500", "fee_base_msat": "0", "max_htlc_msat": "99000000000"},
        },
    ]

    # At 18M with 4500 ppm cap: hub_mid excluded (cap 15M < 18M), hub_expensive excluded (6000 > 4500)
    bridges_18m = swap_out_loop.find_three_hop_bridges_to_loop(
        peer_channels=peer_channels,
        remote_pubkey=peer_pk,
        dest_pubkey=loop_pk,
        loop_peers=loop_peers,
        amt=18_000_000,
        max_routing_fee_ppm=4500,
        max_bridges=2,
    )
    assert bridges_18m == ["03hub_cheap"]

    # At 9M with 4500 ppm cap: both hub_cheap (3028 ppm) and hub_mid (4435 ppm) qualify, sorted cheapest first
    bridges_9m = swap_out_loop.find_three_hop_bridges_to_loop(
        peer_channels=peer_channels,
        remote_pubkey=peer_pk,
        dest_pubkey=loop_pk,
        loop_peers=loop_peers,
        amt=9_000_000,
        max_routing_fee_ppm=4500,
        max_bridges=2,
    )
    assert bridges_9m == ["03hub_cheap", "03hub_mid"]


def test_probe_three_hop_bridges_to_loop_succeeds_on_second_bridge():
    """Verify 3-hop bridge fallback probes bridges sequentially and returns first live liquidity hit."""
    build_ok_1 = {"route": {"total_fees": "27000", "hops": [{"pub_key": "03peer"}, {"pub_key": "03hub1"}, {"pub_key": "02loop"}]}}
    build_ok_2 = {"route": {"total_fees": "39915", "hops": [{"pub_key": "03peer"}, {"pub_key": "03hub2"}, {"pub_key": "02loop"}]}}
    probe_fail = MagicMock(stdout=json.dumps({"failure": {"code": "TEMPORARY_CHANNEL_FAILURE"}}))
    probe_ok = MagicMock(stdout=json.dumps({"failure": {"code": "INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS"}}))

    with patch.object(swap_out_loop, "run_command", side_effect=[(True, build_ok_1, None), (True, build_ok_2, None)]) as mock_run, \
         patch("subprocess.run", side_effect=[probe_fail, probe_ok]):
        ok, fee, hops, err = swap_out_loop.probe_three_hop_bridges_to_loop(
            config={},
            remote_pubkey="03peer",
            dest_pubkey="02loop",
            amt=9_000_000,
            bridge_hubs=["03hub1", "03hub2"],
            timeout=15,
            outgoing_chan_id="1015381396218314752",
        )
        assert ok is True
        assert fee == 39_915
        assert hops == 3
        assert err is None
        cmd2 = mock_run.call_args_list[1][0][0]
        assert cmd2[cmd2.index("--hops") + 1] == "03peer,03hub2,02loop"
        assert cmd2[cmd2.index("--outgoing_chan_id") + 1] == "1015381396218314752"


def test_send_prepay_probe_uses_3hop_bridge_fallback():
    """Verify send_prepay_probe falls back to 3-hop bridge probing when sendpayment and 2-hop fail."""
    fail_out = {"failure_reason": "FAILURE_REASON_TIMEOUT"}
    with patch.object(swap_out_loop, "run_command", return_value=(False, fail_out, "timeout")), \
         patch.object(swap_out_loop, "probe_direct_route_to_loop", return_value=(False, 0, 0, "no direct chan")), \
         patch.object(swap_out_loop, "probe_three_hop_bridges_to_loop", return_value=(True, 13_626, 3, None)) as mock_3hop:
        ok, fee, hops, err = swap_out_loop.send_prepay_probe(
            config={},
            dest_pubkey="02loop",
            amt=4_500_000,
            outgoing_chan_id="1015381396218314752",
            remote_pubkey="03lndnode08",
            timeout=10,
            max_fee_sats=20_250,
            bridge_hubs=["03hub_cheap"],
        )
        assert ok is True
        assert fee == 13_626
        assert hops == 3
        assert err is None
        mock_3hop.assert_called_once()


def test_evaluate_single_candidate_iterative_halving_step_down():
    """Verify iterative halving (18M -> 9M -> 4.5M) caps drainable_surplus and fetches quote at verified amount."""
    candidate = {
        "chan_id": "1015381396218314752",
        "proposed_amt": 18_000_000,
        "drainable_surplus": 20_870_000,
        "alias": "lndnode08",
        "local_fee_rate": 10,
        "local_ratio": 74.6,
        "remote_pubkey": "03lndnode08",
    }
    mock_quote_4_5m = {"service_fee": 4550, "estimated_onchain_fee": 153, "prepay_amt": 30_000}

    probe_calls = []

    def fake_probe(**kwargs):
        probe_calls.append((kwargs["amt"], kwargs["timeout"]))
        if kwargs["amt"] == 4_500_000:
            return True, 13_626, 3, None
        return False, 0, 0, "FAILURE_REASON_TIMEOUT"

    with patch.object(swap_out_loop, "get_loop_quote", return_value=mock_quote_4_5m) as mock_quote, \
         patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 256, 8)), \
         patch.object(swap_out_loop, "send_prepay_probe", side_effect=fake_probe):
        res = swap_out_loop.evaluate_single_candidate(
            c=candidate,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            max_routing_fee_ppm=4500,
            probe_steps=2,
            probe_refine_steps=0,
        )
        assert res is not None
        assert probe_calls == [(18_000_000, 15), (9_000_000, 10), (4_500_000, 8)]
        mock_quote.assert_called_once_with(["litloop"], 4_500_000, conf_target=6, dry_run=False)
        assert res["proposed_amt"] == 4_500_000
        assert res["verified_amt"] == 4_500_000
        assert res["initial_proposed_amt"] == 18_000_000
        assert res["probe_step_down"] is True
        assert res["drainable_surplus"] == 4_500_000
        assert res["routing_fee"] == 13_626
        assert res["routing_ppm"] == 3_028


def test_evaluate_single_candidate_probe_steps_zero_disables_halving():
    """With probe_steps=0, candidate fails after a single attempt at full proposed_amt."""
    candidate = {
        "chan_id": "1015381396218314752",
        "proposed_amt": 18_000_000,
        "drainable_surplus": 20_870_000,
        "alias": "lndnode08",
        "local_fee_rate": 10,
        "remote_pubkey": "03lndnode08",
    }
    with patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 1000, 5)), \
         patch.object(swap_out_loop, "send_prepay_probe", return_value=(False, 0, 0, "FAILURE_REASON_TIMEOUT")) as mock_probe:
        res = swap_out_loop.evaluate_single_candidate(
            c=candidate,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            probe_steps=0,
        )
        assert res is None
        assert mock_probe.call_count == 1


def test_evaluate_single_candidate_halves_when_queryroutes_fails_at_full_amount():
    """If queryroutes fails at 18M (exceeds graph channel cap), halving to 9M still discovers the route."""
    candidate = {
        "chan_id": "1015381396218314752",
        "proposed_amt": 18_000_000,
        "drainable_surplus": 20_870_000,
        "alias": "lndnode08",
        "local_fee_rate": 10,
        "remote_pubkey": "03lndnode08",
    }
    mock_quote = {"service_fee": 9050, "estimated_onchain_fee": 153, "prepay_amt": 30_000}

    def fake_qr(_cfg, _dest, amt, _cid, **_kw):
        if amt == 18_000_000:
            return False, 0, 0
        return True, 2000, 4

    with patch.object(swap_out_loop, "get_loop_quote", return_value=mock_quote), \
         patch.object(swap_out_loop, "query_route_to_loop", side_effect=fake_qr), \
         patch.object(swap_out_loop, "send_prepay_probe", return_value=(True, 27_252, 3, None)):
        res = swap_out_loop.evaluate_single_candidate(
            c=candidate,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            probe_steps=2,
            probe_refine_steps=0,
        )
        assert res is not None
        assert res["proposed_amt"] == 9_000_000
        assert res["drainable_surplus"] == 9_000_000
        assert res["probe_step_down"] is True


def test_print_candidates_table_marks_stepped_down_swap_size(capsys):
    """Candidate table annotates stepped-down verified amounts with '*'."""
    candidates = [
        {
            "alias": "lndnode08",
            "chan_id": "1015381396218314752",
            "local_ratio": 74.6,
            "proposed_amt": 4_500_000,
            "probe_step_down": True,
            "server_fee": 4550,
            "onchain_fee": 153,
            "routing_fee": 13_626,
            "routing_ppm": 3_028,
            "opportunity_cost": 45,
            "total_cost": 18_374,
            "effective_ppm": 4_083,
            "exceeds_fee_cap": False,
        }
    ]
    swap_out_loop.print_candidates_table(candidates)
    out = capsys.readouterr().out
    assert "4,500,000*" in out


def test_parse_arguments_and_main_probe_steps_validation():
    """Verify --probe-steps parsing and fail-fast bounds validation in main()."""
    with patch("sys.argv", ["swap_out-loop.py", "--probe-steps", "2"]):
        args = swap_out_loop.parse_arguments()
        assert args.probe_steps == 2

    with patch("sys.argv", ["swap_out-loop.py"]):
        args_default = swap_out_loop.parse_arguments()
        assert args_default.probe_steps is None

    for bad_steps in (-1, 5):
        mock_args = MagicMock()
        mock_args.history = False
        mock_args.capacity = None
        mock_args.fee_limit = None
        mock_args.min_ratio = None
        mock_args.amt = 5_000_000
        mock_args.conf_target = 6
        mock_args.max_routing_fee = None
        mock_args.fee_leeway_pct = None
        mock_args.dest_addr = None
        mock_args.dry_run = True
        mock_args.auto_approve = False
        mock_args.max_channels = 3
        mock_args.channel = None
        mock_args.workers = 1
        mock_args.probe_timeout = 15
        mock_args.skip_prepay_probe = False
        mock_args.payment_timeout = None
        mock_args.pubkey = False
        mock_args.probe_steps = bad_steps

        with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
             patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
             patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
             patch.object(swap_out_loop, "fetch_channels_lndg") as mock_fetch:
            with pytest.raises(SystemExit) as exc_info:
                swap_out_loop.main()
            assert exc_info.value.code == 1
            mock_fetch.assert_not_called()


def test_find_three_hop_bridges_infers_local_pubkey_from_outgoing_chan_id():
    """When [info] node is unset, outgoing_chan_id infers local_pubkey to block Local->Peer->Local->Loop."""
    local_pk = "02localnode"
    peer_pk = "03peer"
    loop_pk = "02loop"
    loop_peers = {
        local_pk: [{"capacity": 50_000_000, "fee_rate_ppm": 100, "fee_base_msat": 0, "max_htlc_sats": 49_000_000}],
        "03realhub": [{"capacity": 50_000_000, "fee_rate_ppm": 2500, "fee_base_msat": 0, "max_htlc_sats": 49_000_000}],
    }
    peer_channels = [
        {
            "channel_id": "1015381396218314752",
            "capacity": "30000000",
            "node1_pub": local_pk,
            "node2_pub": peer_pk,
            "node2_policy": {"disabled": False, "fee_rate_milli_msat": "10", "fee_base_msat": "0", "max_htlc_msat": "29000000000"},
        },
        {
            "channel_id": "999999",
            "capacity": "30000000",
            "node1_pub": peer_pk,
            "node2_pub": "03realhub",
            "node1_policy": {"disabled": False, "fee_rate_milli_msat": "200", "fee_base_msat": "0", "max_htlc_msat": "29000000000"},
        },
    ]
    bridges = swap_out_loop.find_three_hop_bridges_to_loop(
        peer_channels=peer_channels,
        remote_pubkey=peer_pk,
        dest_pubkey=loop_pk,
        loop_peers=loop_peers,
        amt=9_000_000,
        max_routing_fee_ppm=4500,
        local_pubkey="",
        outgoing_chan_id="1015381396218314752",
    )
    assert bridges == ["03realhub"]
    assert local_pk not in bridges


def test_probe_explicit_route_rejects_over_cap_before_sendtoroute_and_handles_null_failure():
    """Over-cap buildroute is rejected before sendtoroute; null failure/htlcs fields do not raise AttributeError."""
    over_cap_build = {"route": {"total_fees": "50000", "hops": [{"pub_key": "03p"}, {"pub_key": "03h"}, {"pub_key": "02l"}]}}
    within_cap_build = {"route": {"total_fees": "20000", "hops": [{"pub_key": "03p"}, {"pub_key": "03h2"}, {"pub_key": "02l"}]}}
    null_failure_proc = MagicMock(stdout=json.dumps({"failure": None, "htlcs": None}))

    with patch.object(swap_out_loop, "run_command", return_value=(True, over_cap_build, None)), \
         patch("subprocess.run") as mock_sub:
        ok, fee, hops, err = swap_out_loop.probe_explicit_route_to_loop(
            config={},
            hops=["03p", "03h", "02l"],
            amt=9_000_000,
            max_fee_sats=40_500,
        )
        assert ok is False
        assert "exceeds fee limit" in err
        mock_sub.assert_not_called()

    with patch.object(swap_out_loop, "run_command", return_value=(True, within_cap_build, None)), \
         patch("subprocess.run", return_value=null_failure_proc):
        ok, fee, hops, err = swap_out_loop.probe_explicit_route_to_loop(
            config={},
            hops=["03p", "03h2", "02l"],
            amt=9_000_000,
            max_fee_sats=40_500,
        )
        assert ok is False
        assert err == "Explicit route lacked liquidity"


def test_send_prepay_probe_prefers_within_cap_3hop_bridge_over_over_cap_direct():
    """When direct 2-hop exceeds max_fee_sats, try within-cap 3-hop bridges first before falling back."""
    fail_out = {"failure_reason": "FAILURE_REASON_TIMEOUT"}
    with patch.object(swap_out_loop, "run_command", return_value=(False, fail_out, "timeout")), \
         patch.object(swap_out_loop, "probe_direct_route_to_loop", return_value=(True, 54_000, 2, None)), \
         patch.object(swap_out_loop, "probe_three_hop_bridges_to_loop", return_value=(True, 27_000, 3, None)) as mock_3hop:
        ok, fee, hops, err = swap_out_loop.send_prepay_probe(
            config={},
            dest_pubkey="02loop",
            amt=9_000_000,
            outgoing_chan_id="896468114071224320",
            remote_pubkey="03peer",
            timeout=10,
            max_fee_sats=40_500,
            bridge_hubs=["03hub_cheap"],
        )
        assert ok is True
        assert fee == 27_000
        assert hops == 3
        assert err is None
        assert mock_3hop.call_args[1]["max_fee_sats"] == 40_500

    # If 3-hop bridge fails, still falls back to the verified over-cap direct route so operator sees its cost
    with patch.object(swap_out_loop, "run_command", return_value=(False, fail_out, "timeout")), \
         patch.object(swap_out_loop, "probe_direct_route_to_loop", return_value=(True, 54_000, 2, None)), \
         patch.object(swap_out_loop, "probe_three_hop_bridges_to_loop", return_value=(False, 0, 0, "no liq")):
        ok, fee, hops, err = swap_out_loop.send_prepay_probe(
            config={},
            dest_pubkey="02loop",
            amt=9_000_000,
            outgoing_chan_id="896468114071224320",
            remote_pubkey="03peer",
            timeout=10,
            max_fee_sats=40_500,
            bridge_hubs=["03hub_cheap"],
        )
        assert ok is True
        assert fee == 54_000
        assert hops == 2


def test_main_auto_approve_fails_closed_when_single_stepped_down_channel_below_amt():
    """Headless --auto-approve --amt 18M must fail closed if only one stepped-down 4.5M channel survives."""
    stepped_down_candidate = [
        {
            "chan_id": "1015381396218314752",
            "alias": "lndnode08",
            "remote_pubkey": "03lndnode08",
            "capacity": 30_000_000,
            "local_balance": 22_370_237,
            "proposed_amt": 4_500_000,
            "verified_amt": 4_500_000,
            "initial_proposed_amt": 18_000_000,
            "probe_step_down": True,
            "drainable_surplus": 4_500_000,
            "local_ratio": 74.6,
            "server_fee": 4550,
            "onchain_fee": 153,
            "routing_fee": 13_626,
            "routing_ppm": 3_028,
            "prepay_amt": 30_000,
            "opportunity_cost": 45,
            "total_cost": 18_374,
            "effective_ppm": 4_083,
            "exceeds_fee_cap": False,
        }
    ]
    mock_args = MagicMock()
    mock_args.history = False
    mock_args.capacity = None
    mock_args.fee_limit = None
    mock_args.min_ratio = None
    mock_args.amt = 18_000_000
    mock_args.conf_target = 6
    mock_args.max_routing_fee = 4500
    mock_args.fee_leeway_pct = None
    mock_args.dest_addr = None
    mock_args.dry_run = False
    mock_args.auto_approve = True
    mock_args.max_channels = 3
    mock_args.channel = None
    mock_args.workers = 1
    mock_args.probe_timeout = 15
    mock_args.skip_prepay_probe = False
    mock_args.payment_timeout = None
    mock_args.pubkey = False
    mock_args.probe_steps = 2

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 30_000_000, "local_balance": 22_370_237, "local_fee_rate": 10, "chan_id": "1015381396218314752", "alias": "lndnode08"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=stepped_down_candidate), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "execute_loop_out") as mock_exec:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 1
        mock_exec.assert_not_called()


def _sample_three_channel_debian_nuc_set():
    """Real debian-nuc scenario: Garlic (9.39M) + Sunny Sarah (6.56M) + Volarte (1.41M*) = 17.36M."""
    return [
        {
            "chan_id": "1026788829343318018",
            "alias": "Garlic",
            "remote_pubkey": "02garlic",
            "capacity": 10_000_000,
            "local_balance": 9_892_866,
            "proposed_amt": 9_392_866,
            "drainable_surplus": 9_392_866,
            "local_ratio": 98.9,
            "server_fee": 9_435,
            "onchain_fee": 153,
            "routing_fee": 32_856,
            "routing_ppm": 3_498,
            "prepay_amt": 30_000,
            "opportunity_cost": 1_127,
            "total_cost": 43_571,
            "effective_ppm": 4_639,
            "exceeds_fee_cap": False,
        },
        {
            "chan_id": "1055691691402854401",
            "alias": "Sunny Sarah",
            "remote_pubkey": "03sunny",
            "capacity": 10_000_000,
            "local_balance": 7_062_238,
            "proposed_amt": 6_562_238,
            "drainable_surplus": 6_562_238,
            "local_ratio": 70.6,
            "server_fee": 6_605,
            "onchain_fee": 153,
            "routing_fee": 23_624,
            "routing_ppm": 3_600,
            "prepay_amt": 30_000,
            "opportunity_cost": 197,
            "total_cost": 30_579,
            "effective_ppm": 4_660,
            "exceeds_fee_cap": False,
        },
        {
            "chan_id": "1046355738178945025",
            "alias": "Volarte",
            "remote_pubkey": "03volarte",
            "capacity": 3_000_000,
            "local_balance": 2_962_062,
            "proposed_amt": 1_406_031,
            "drainable_surplus": 1_406_031,
            "probe_step_down": True,
            "local_ratio": 98.7,
            "server_fee": 1_449,
            "onchain_fee": 153,
            "routing_fee": 5_767,
            "routing_ppm": 4_102,
            "prepay_amt": 30_000,
            "opportunity_cost": 0,
            "total_cost": 7_369,
            "effective_ppm": 5_241,
            "exceeds_fee_cap": False,
        },
    ]


def test_calculate_safe_max_swap_size_multi_channel_ppm_mode():
    """Verify binary-search safe max swap size is the exact maximum passing severity=='ok' with 20% MPP buffer + sliver exclusion."""
    channels = _sample_three_channel_debian_nuc_set()
    cfg = configparser.ConfigParser()
    safe_max = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config=cfg,
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
    )
    # Volarte (1.41M) < 12.5% shard (~1.65M) -> excluded; Garlic (9.39M) + Sunny Sarah (6.56M) = 15,955,104
    # 15,955,104 / 1.20 ~= 13,295,920 minus 30k prepay and ~4500 ppm fee ~= 13,206,xxx
    assert 13_150_000 <= safe_max <= 13_300_000

    # Verify safe_max passes with severity == "ok" and safe_max + 1 does not
    rf_ok = swap_out_loop.calculate_max_routing_fee_budget(
        swap_out_loop.estimate_multi_channel_routing_fee(channels, safe_max)[0],
        cfg,
        swap_amt=safe_max,
        explicit_max_routing_fee_ppm=4500,
    )
    check_ok = swap_out_loop.validate_multi_channel_liquidity(channels, safe_max, rf_ok, prepay_amt=30_000)
    assert check_ok["ok"] is True
    assert check_ok["severity"] == "ok"

    rf_over = swap_out_loop.calculate_max_routing_fee_budget(
        swap_out_loop.estimate_multi_channel_routing_fee(channels, safe_max + 1)[0],
        cfg,
        swap_amt=safe_max + 1,
        explicit_max_routing_fee_ppm=4500,
    )
    check_over = swap_out_loop.validate_multi_channel_liquidity(channels, safe_max + 1, rf_over, prepay_amt=30_000)
    assert check_over["severity"] != "ok"


def test_calculate_safe_max_swap_size_unbounded_and_leeway_modes():
    """Verify safe max solver handles both unbounded (0) and default 100% leeway fee modes accurately."""
    channels = _sample_three_channel_debian_nuc_set()
    cfg = configparser.ConfigParser()

    max_unbounded = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config=cfg,
        explicit_max_routing_fee_ppm=0,
        prepay_amt=30_000,
    )
    max_leeway = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config=cfg,
        explicit_max_routing_fee_ppm=None,
        prepay_amt=30_000,
    )
    assert max_unbounded > max_leeway > 13_000_000

    # Both must pass validate_multi_channel_liquidity with severity == "ok"
    est_u, _ = swap_out_loop.estimate_multi_channel_routing_fee(channels, max_unbounded)
    assert swap_out_loop.validate_multi_channel_liquidity(channels, max_unbounded, est_u, 30_000)["severity"] == "ok"

    est_l, _ = swap_out_loop.estimate_multi_channel_routing_fee(channels, max_leeway)
    rf_l = swap_out_loop.calculate_max_routing_fee_budget(est_l, cfg, swap_amt=max_leeway)
    assert swap_out_loop.validate_multi_channel_liquidity(channels, max_leeway, rf_l, 30_000)["severity"] == "ok"


def test_calculate_safe_max_swap_size_single_channel_and_below_min():
    """Single channel has no extra MPP buffer; tiny channels unable to meet MIN_LOOP_OUT_SATS return 0."""
    single = [
        {
            "capacity": 10_000_000,
            "local_balance": 9_850_000,
            "proposed_amt": 9_350_000,
            "drainable_surplus": 9_350_000,
            "routing_fee": 28_050,
        }
    ]
    assert swap_out_loop.calculate_safe_max_swap_size(single, {}, explicit_max_routing_fee_ppm=4000) == 9_350_000

    tiny = [
        {
            "capacity": 500_000,
            "local_balance": 200_000,
            "proposed_amt": 100_000,
            "drainable_surplus": 100_000,
            "routing_fee": 500,
        }
    ]
    assert swap_out_loop.calculate_safe_max_swap_size(tiny, {}, explicit_max_routing_fee_ppm=4000) == 0


def test_main_interactive_tty_overwrite_when_insufficient_liquidity():
    """When --amt exceeds combined drainable in TTY mode, offer safe max overwrite and recompute fees."""
    channels = _sample_three_channel_debian_nuc_set()
    expected_safe_max = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config=configparser.ConfigParser(),
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
    )

    def _make_args():
        a = MagicMock()
        a.history = False
        a.capacity = None
        a.fee_limit = 120
        a.min_ratio = None
        a.amt = 18_000_000
        a.conf_target = 6
        a.max_routing_fee = 4500
        a.fee_leeway_pct = None
        a.dest_addr = None
        a.dry_run = False
        a.auto_approve = False
        a.max_channels = 3
        a.channel = None
        a.workers = 1
        a.probe_timeout = 15
        a.skip_prepay_probe = False
        a.payment_timeout = "10m"
        a.pubkey = False
        a.probe_steps = 2
        return a

    # Case 1: User accepts default [Y/n] -> overwrites amt to expected_safe_max and executes cleanly
    with patch.object(swap_out_loop, "parse_arguments", return_value=_make_args()), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_892_866, "local_fee_rate": 10, "chan_id": "1", "alias": "a"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=channels), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "interactive_menu_select", return_value=channels), \
         patch("sys.stdin.isatty", return_value=True), \
         patch("builtins.input", return_value=""), \
         patch.object(swap_out_loop, "probe_prepay_reachability", return_value=(True, 120, 2, None)), \
         patch.object(swap_out_loop, "execute_loop_out", return_value={"success": True, "swap_id": "ok", "dry_run": False}) as mock_exec, \
         patch.object(swap_out_loop, "monitor_loop"):
        swap_out_loop.main()
        mock_exec.assert_called_once()
        assert mock_exec.call_args[1]["amt"] == expected_safe_max
        assert mock_exec.call_args[1]["max_routing_fee"] == swap_out_loop.ppm_to_sats(expected_safe_max, 4500)

    # Case 2: User declines ('n') -> cancels cleanly without executing
    with patch.object(swap_out_loop, "parse_arguments", return_value=_make_args()), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_892_866, "local_fee_rate": 10, "chan_id": "1", "alias": "a"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=channels), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "interactive_menu_select", return_value=channels), \
         patch("sys.stdin.isatty", return_value=True), \
         patch("builtins.input", return_value="n"), \
         patch.object(swap_out_loop, "execute_loop_out") as mock_exec:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 0
        mock_exec.assert_not_called()


def test_main_interactive_tty_tight_headroom_choice_overwrite_or_keep():
    """On tight MPP headroom warning in TTY mode, user can choose [1] safe max, [2] keep original, or [q] cancel."""
    channels = _sample_three_channel_debian_nuc_set()
    expected_safe_max = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config=configparser.ConfigParser(),
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
    )

    def _make_args():
        a = MagicMock()
        a.history = False
        a.capacity = None
        a.fee_limit = 120
        a.min_ratio = None
        a.amt = 17_000_000  # <= 17.36M drainable, but <10% MPP headroom -> warning
        a.conf_target = 6
        a.max_routing_fee = 4500
        a.fee_leeway_pct = None
        a.dest_addr = None
        a.dry_run = False
        a.auto_approve = False
        a.max_channels = 3
        a.channel = None
        a.workers = 1
        a.probe_timeout = 15
        a.skip_prepay_probe = False
        a.payment_timeout = "10m"
        a.pubkey = False
        a.probe_steps = 2
        return a

    # Choice "1": overwrite to safe max
    with patch.object(swap_out_loop, "parse_arguments", return_value=_make_args()), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_892_866, "local_fee_rate": 10, "chan_id": "1", "alias": "a"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=channels), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "interactive_menu_select", return_value=channels), \
         patch("sys.stdin.isatty", return_value=True), \
         patch("builtins.input", return_value="1"), \
         patch.object(swap_out_loop, "probe_prepay_reachability", return_value=(True, 120, 2, None)), \
         patch.object(swap_out_loop, "execute_loop_out", return_value={"success": True, "swap_id": "ok", "dry_run": False}) as mock_exec, \
         patch.object(swap_out_loop, "monitor_loop"):
        swap_out_loop.main()
        assert mock_exec.call_args[1]["amt"] == expected_safe_max

    # Choice "2": keep original 17M anyway
    with patch.object(swap_out_loop, "parse_arguments", return_value=_make_args()), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_892_866, "local_fee_rate": 10, "chan_id": "1", "alias": "a"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=channels), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "interactive_menu_select", return_value=channels), \
         patch("sys.stdin.isatty", return_value=True), \
         patch("builtins.input", return_value="2"), \
         patch.object(swap_out_loop, "probe_prepay_reachability", return_value=(True, 120, 2, None)), \
         patch.object(swap_out_loop, "execute_loop_out", return_value={"success": True, "swap_id": "ok", "dry_run": False}) as mock_exec, \
         patch.object(swap_out_loop, "monitor_loop"):
        swap_out_loop.main()
        assert mock_exec.call_args[1]["amt"] == 17_000_000


def test_main_interactive_overwrite_still_enforces_fee_cap_warning():
    """After overwriting amt to safe max, if probed routing fee still exceeds PPM cap, fee-cap confirmation still fires."""
    channels = _sample_three_channel_debian_nuc_set()
    # Set tight 3000 ppm cap (< 3498-4102 ppm channels)
    a = MagicMock()
    a.history = False
    a.capacity = None
    a.fee_limit = 120
    a.min_ratio = None
    a.amt = 18_000_000
    a.conf_target = 6
    a.max_routing_fee = 3000
    a.fee_leeway_pct = None
    a.dest_addr = None
    a.dry_run = False
    a.auto_approve = False
    a.max_channels = 3
    a.channel = None
    a.workers = 1
    a.probe_timeout = 15
    a.skip_prepay_probe = False
    a.payment_timeout = "10m"
    a.pubkey = False
    a.probe_steps = 2

    # First prompt ("y") accepts safe max overwrite; second prompt ("n") declines proceeding over fee cap
    with patch.object(swap_out_loop, "parse_arguments", return_value=a), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_892_866, "local_fee_rate": 10, "chan_id": "1", "alias": "a"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=channels), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "interactive_menu_select", return_value=channels), \
         patch("sys.stdin.isatty", return_value=True), \
         patch("builtins.input", side_effect=["y", "n"]) as mock_in, \
         patch.object(swap_out_loop, "probe_prepay_reachability", return_value=(True, 120, 2, None)), \
         patch.object(swap_out_loop, "execute_loop_out") as mock_exec:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 0
        assert mock_in.call_count == 2
        mock_exec.assert_not_called()


def test_main_headless_auto_approve_remains_fail_closed_with_safe_max_hint(capsys):
    """Headless --auto-approve stays fail-closed on insufficient liquidity and prints computed safe max hint."""
    channels = _sample_three_channel_debian_nuc_set()
    expected_safe_max = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config=configparser.ConfigParser(),
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
    )
    a = MagicMock()
    a.history = False
    a.capacity = None
    a.fee_limit = 120
    a.min_ratio = None
    a.amt = 18_000_000
    a.conf_target = 6
    a.max_routing_fee = 4500
    a.fee_leeway_pct = None
    a.dest_addr = None
    a.dry_run = False
    a.auto_approve = True
    a.max_channels = 3
    a.channel = None
    a.workers = 1
    a.probe_timeout = 15
    a.skip_prepay_probe = False
    a.payment_timeout = "10m"
    a.pubkey = False
    a.probe_steps = 2

    with patch.object(swap_out_loop, "parse_arguments", return_value=a), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_892_866, "local_fee_rate": 10, "chan_id": "1", "alias": "a"}]), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=channels), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "execute_loop_out") as mock_exec:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 1
        mock_exec.assert_not_called()
        out = capsys.readouterr().out
        assert f"{expected_safe_max:,}" in out


def test_interactive_menu_select_tty_displays_safe_max_footer(capsys):
    """Multi-select TTY footer previews computed Safe Max when target_amt exceeds safe MPP headroom."""
    channels = _sample_three_channel_debian_nuc_set()
    expected_safe_max = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config={},
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
    )
    # Press 'a' to select all 3 channels, then Enter to confirm
    with patch("sys.stdin.isatty", return_value=True), \
         patch.object(swap_out_loop, "read_single_keypress", side_effect=["a", "\r"]):
        selected = swap_out_loop.interactive_menu_select(
            channels,
            target_amt=18_000_000,
            max_channels=3,
            config={},
            explicit_max_routing_fee_ppm=4500,
        )
    assert isinstance(selected, list)
    assert len(selected) == 3
    out = capsys.readouterr().out
    assert f"Safe Max: {expected_safe_max:,} sats" in out


def test_calculate_effective_mpp_liquidity_excludes_sliver_channels():
    """Channels below 12.5% (1/8) of swap_amt are excluded as slivers on multi-channel swaps, never on single-channel."""
    channels = _sample_three_channel_debian_nuc_set()
    # Replace Volarte with exact debian-nuc stepped-down amount 1,237,072
    channels[2]["drainable_surplus"] = 1_237_072
    channels[2]["proposed_amt"] = 1_237_072

    eff, slivers = swap_out_loop.calculate_effective_mpp_liquidity(channels, 15_529_369)
    # 12.5% of 15,529,369 = 1,941,171 > 1,237,072 -> Volarte excluded
    assert eff == 9_392_866 + 6_562_238
    assert [c["alias"] for c in slivers] == ["Volarte"]

    # When 3 full-size channels (Sunny Sarah + Garlic + TACO) are selected for 18M, none are slivers
    three_large = [
        channels[0],
        channels[1],
        {
            "chan_id": "997409878668541953",
            "alias": "TACO",
            "drainable_surplus": 9_240_560,
            "proposed_amt": 9_240_560,
        },
    ]
    eff_large, slivers_large = swap_out_loop.calculate_effective_mpp_liquidity(three_large, 18_000_000)
    assert eff_large == 9_392_866 + 6_562_238 + 9_240_560
    assert slivers_large == []

    # Single-channel swap never excludes the channel
    eff_single, slivers_single = swap_out_loop.calculate_effective_mpp_liquidity([channels[2]], 1_237_072)
    assert eff_single == 1_237_072
    assert slivers_single == []


def test_validate_multi_channel_liquidity_sliver_and_custom_headroom():
    """Default 20% headroom + sliver exclusion warns with sliver alias; custom mpp_headroom_pct works; negative raises."""
    channels = _sample_three_channel_debian_nuc_set()
    channels[2]["drainable_surplus"] = 1_237_072
    channels[2]["proposed_amt"] = 1_237_072

    # 15,529,369 (which previously passed 10% without sliver exclusion) must now warn and name Volarte
    res = swap_out_loop.validate_multi_channel_liquidity(
        selected_channels=channels,
        total_swap_amt=15_529_369,
        max_routing_fee_sats=69_882,
        prepay_amt=30_000,
    )
    assert res["ok"] is True
    assert res["severity"] == "warning"
    assert "Volarte" in res["message"]
    assert res["effective_drainable"] == 9_392_866 + 6_562_238
    assert len(res["sliver_channels"]) == 1

    # Custom 10% headroom on two large channels: 22.76M total vs 20.5M * 1.10 = 22.55M -> ok at 10%, warning at 20%
    two_large = [
        {"alias": "A", "drainable_surplus": 13_380_136, "proposed_amt": 13_380_136},
        {"alias": "B", "drainable_surplus": 9_385_344, "proposed_amt": 9_385_344},
    ]
    res_10 = swap_out_loop.validate_multi_channel_liquidity(two_large, 20_400_000, 80_000, 30_000, mpp_headroom_pct=10.0)
    res_20 = swap_out_loop.validate_multi_channel_liquidity(two_large, 20_400_000, 80_000, 30_000, mpp_headroom_pct=20.0)
    assert res_10["severity"] == "ok"
    assert res_20["severity"] == "warning"

    with pytest.raises(ValueError, match="mpp_headroom_pct"):
        swap_out_loop.validate_multi_channel_liquidity(two_large, 10_000_000, 40_000, 30_000, mpp_headroom_pct=-5.0)


def test_calculate_safe_max_swap_size_debian_nuc_regression_and_three_large_channels():
    """Exact failed debian-nuc set drops to ~13.2M safe max; replacing sliver Volarte with TACO clears full 18M."""
    channels = _sample_three_channel_debian_nuc_set()
    channels[2]["drainable_surplus"] = 1_237_072
    channels[2]["proposed_amt"] = 1_237_072
    cfg = configparser.ConfigParser()

    safe_with_sliver = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config=cfg,
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
    )
    assert 13_150_000 <= safe_with_sliver <= 13_250_000

    # Replace Volarte with TACO (9.24M, 4,471 ppm) -> full 18M easily fits with >=20% MPP headroom
    three_large = [
        channels[0],
        channels[1],
        {
            "chan_id": "997409878668541953",
            "alias": "TACO",
            "remote_pubkey": "03taco",
            "capacity": 10_000_000,
            "local_balance": 9_740_560,
            "proposed_amt": 9_240_560,
            "drainable_surplus": 9_240_560,
            "routing_fee": 41_310,
            "routing_ppm": 4_471,
            "prepay_amt": 30_000,
            "total_cost": 50_746,
            "effective_ppm": 5_492,
        },
    ]
    safe_three_large = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=three_large,
        config=cfg,
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
    )
    assert safe_three_large > 20_000_000
    check_18m = swap_out_loop.validate_multi_channel_liquidity(
        selected_channels=three_large,
        total_swap_amt=18_000_000,
        max_routing_fee_sats=swap_out_loop.ppm_to_sats(18_000_000, 4500),
        prepay_amt=30_000,
    )
    assert check_18m["ok"] is True
    assert check_18m["severity"] == "ok"


def test_calculate_safe_max_swap_size_config_and_sliver_boundary_monotonicity():
    """Config [loop] mpp_headroom_pct, CLI override, and sliver transition boundary preserve exact binary-search parity."""
    channels = _sample_three_channel_debian_nuc_set()
    # Set 3rd channel to 1,700,000 so it is usable up to 13,600,000 (12.5% = 1,700,000) and sliver above it
    channels[2]["drainable_surplus"] = 1_700_000
    channels[2]["proposed_amt"] = 1_700_000

    cfg = configparser.ConfigParser()
    cfg.add_section("loop")
    cfg.set("loop", "mpp_headroom_pct", "20")

    safe_20 = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config=cfg,
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
    )
    # At 13,600,000: 12.5% == 1,700,000 -> all 3 channels usable (17.65M / 1.20 = 14.71M > 13.69M -> ok!)
    # At 13,600,001: 12.5% == 1,700,000 (int truncation -> still usable until 13,600,008!), then drops out
    est_ok, _ = swap_out_loop.estimate_multi_channel_routing_fee(channels, safe_20)
    rf_ok = swap_out_loop.calculate_max_routing_fee_budget(est_ok, cfg, swap_amt=safe_20, explicit_max_routing_fee_ppm=4500)
    assert swap_out_loop.validate_multi_channel_liquidity(channels, safe_20, rf_ok, 30_000, mpp_headroom_pct=20.0)["severity"] == "ok"

    est_over, _ = swap_out_loop.estimate_multi_channel_routing_fee(channels, safe_20 + 1)
    rf_over = swap_out_loop.calculate_max_routing_fee_budget(est_over, cfg, swap_amt=safe_20 + 1, explicit_max_routing_fee_ppm=4500)
    assert swap_out_loop.validate_multi_channel_liquidity(channels, safe_20 + 1, rf_over, 30_000, mpp_headroom_pct=20.0)["severity"] != "ok"

    # Explicit override to 10% allows a higher safe max than config 20%
    safe_10 = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config=cfg,
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
        mpp_headroom_pct=10.0,
    )
    assert safe_10 > safe_20


def test_parse_arguments_and_main_mpp_headroom_pct_validation():
    """Verify --mpp-headroom-pct CLI parsing and fail-fast exit 1 on negative values."""
    with patch("sys.argv", ["swap_out-loop.py", "--mpp-headroom-pct", "15"]):
        args = swap_out_loop.parse_arguments()
        assert args.mpp_headroom_pct == 15.0

    with patch("sys.argv", ["swap_out-loop.py"]):
        args_default = swap_out_loop.parse_arguments()
        assert args_default.mpp_headroom_pct is None

    mock_args = MagicMock()
    mock_args.history = False
    mock_args.capacity = None
    mock_args.fee_limit = None
    mock_args.min_ratio = None
    mock_args.amt = 5_000_000
    mock_args.conf_target = 6
    mock_args.max_routing_fee = None
    mock_args.fee_leeway_pct = None
    mock_args.dest_addr = None
    mock_args.dry_run = True
    mock_args.auto_approve = False
    mock_args.max_channels = 3
    mock_args.channel = None
    mock_args.workers = 1
    mock_args.probe_timeout = 15
    mock_args.skip_prepay_probe = False
    mock_args.payment_timeout = None
    mock_args.pubkey = False
    mock_args.probe_steps = 2
    mock_args.mpp_headroom_pct = -10.0

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "fetch_channels_lndg") as mock_fetch:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 1
        mock_fetch.assert_not_called()


def test_interactive_menu_select_tty_displays_sliver_note_in_safe_max_footer(capsys):
    """Multi-select TTY footer notes excluded sliver channels when Safe Max drops due to <12.5% shard filter."""
    channels = _sample_three_channel_debian_nuc_set()
    channels[2]["drainable_surplus"] = 1_237_072
    channels[2]["proposed_amt"] = 1_237_072
    expected_safe_max = swap_out_loop.calculate_safe_max_swap_size(
        selected_channels=channels,
        config={},
        explicit_max_routing_fee_ppm=4500,
        prepay_amt=30_000,
    )
    with patch("sys.stdin.isatty", return_value=True), \
         patch.object(swap_out_loop, "read_single_keypress", side_effect=["a", "\r"]):
        selected = swap_out_loop.interactive_menu_select(
            channels,
            target_amt=18_000_000,
            max_channels=3,
            config={},
            explicit_max_routing_fee_ppm=4500,
        )
    assert len(selected) == 3
    out = capsys.readouterr().out
    assert f"Safe Max: {expected_safe_max:,} sats" in out
    assert "<12.5%" in out


def test_compute_refine_min_bracket_and_bisection_midpoint():
    """Verify proportional min-bracket floor and strict bisection midpoint bounds."""
    assert swap_out_loop.compute_refine_min_bracket(10_000_000) == 500_000
    assert swap_out_loop.compute_refine_min_bracket(2_800_000) == 250_000  # floored at MIN_LOOP_OUT_SATS
    assert swap_out_loop.compute_refine_min_bracket(18_000_000) == 900_000

    # Normal midpoint
    assert swap_out_loop.compute_bisection_midpoint(2_500_000, 5_000_000, 500_000) == 3_750_000
    # Narrow bracket (< min_bracket_sats) stops early
    assert swap_out_loop.compute_bisection_midpoint(3_000_000, 3_400_000, 500_000) is None
    # Invalid / degenerate brackets never loop
    assert swap_out_loop.compute_bisection_midpoint(5_000_000, 5_000_000, 1) is None
    assert swap_out_loop.compute_bisection_midpoint(5_000_000, 4_000_000, 1) is None
    assert swap_out_loop.compute_bisection_midpoint(100, 101, 1) is None


def test_evaluate_single_candidate_bisection_refinement_up_and_down():
    """After step-down (10M -> 5M fail -> 2.5M pass), 3 bisection steps converge accurately on true liquidity."""
    base_candidate = {
        "chan_id": "111222333",
        "proposed_amt": 10_000_000,
        "drainable_surplus": 10_000_000,
        "alias": "Refined-Peer",
        "local_fee_rate": 10,
        "local_ratio": 85.0,
        "remote_pubkey": "03refined",
    }

    # Case A: True liquidity = 4,500,000 -> step-down hits 2.5M, then bisection probes 3.75M (↑), 4.375M (↑), 4.6875M (↓)
    probed_a = []

    def fake_probe_a(**kwargs):
        amt = kwargs["amt"]
        probed_a.append((amt, kwargs["timeout"]))
        if amt <= 4_500_000:
            return True, round(amt * 0.003), 3, None
        return False, 0, 0, "FAILURE_REASON_TIMEOUT"

    with patch.object(swap_out_loop, "get_loop_quote", return_value={"service_fee": 4400, "estimated_onchain_fee": 153, "prepay_amt": 30_000}) as mock_q, \
         patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 1000, 3)), \
         patch.object(swap_out_loop, "send_prepay_probe", side_effect=fake_probe_a):
        res_a = swap_out_loop.evaluate_single_candidate(
            c=dict(base_candidate),
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            max_routing_fee_ppm=4000,
            probe_steps=2,
            probe_refine_steps=3,
        )
        assert res_a is not None
        assert [amt for amt, _ in probed_a] == [10_000_000, 5_000_000, 2_500_000, 3_750_000, 4_375_000, 4_687_500]
        # Timeouts stay decayed during refinement (15 -> 10 -> 8 -> 6 -> 5 -> 5)
        assert [t for _, t in probed_a] == [15, 10, 8, 6, 5, 5]
        assert res_a["proposed_amt"] == 4_375_000
        assert res_a["verified_amt"] == 4_375_000
        assert res_a["drainable_surplus"] == 4_375_000
        assert res_a["probe_step_down"] is True
        assert res_a["probe_refined"] is True
        assert res_a["probe_refine_bracket"] == (4_375_000, 4_687_500)
        mock_q.assert_called_once_with(["litloop"], 4_375_000, conf_target=6, dry_run=False)

    # Case B: True liquidity = 3,200,000 -> 3.75M (↓), 3.125M (↑), 3.4375M (↓) => 3,125,000
    probed_b = []

    def fake_probe_b(**kwargs):
        amt = kwargs["amt"]
        probed_b.append(amt)
        if amt <= 3_200_000:
            return True, round(amt * 0.003), 3, None
        return False, 0, 0, "FAILURE_REASON_NO_ROUTE"

    with patch.object(swap_out_loop, "get_loop_quote", return_value={"service_fee": 3150, "estimated_onchain_fee": 153, "prepay_amt": 30_000}), \
         patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 1000, 3)), \
         patch.object(swap_out_loop, "send_prepay_probe", side_effect=fake_probe_b):
        res_b = swap_out_loop.evaluate_single_candidate(
            c=dict(base_candidate),
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            max_routing_fee_ppm=4000,
            probe_steps=2,
            probe_refine_steps=3,
        )
        assert res_b is not None
        assert probed_b == [10_000_000, 5_000_000, 2_500_000, 3_750_000, 3_125_000, 3_437_500]
        assert res_b["proposed_amt"] == 3_125_000
        assert res_b["drainable_surplus"] == 3_125_000
        assert res_b["probe_step_down"] is True
        assert res_b["probe_refined"] is True


def test_evaluate_single_candidate_bisection_skips_when_full_amt_passes_and_early_stops_narrow_bracket():
    """No refinement when step 0 passes; early-stops when bracket shrinks below min_bracket_sats."""
    # Step 0 passes -> 0 refinement probes
    full_cand = {
        "chan_id": "222",
        "proposed_amt": 10_000_000,
        "drainable_surplus": 10_000_000,
        "alias": "Full-Pass",
        "local_fee_rate": 5,
        "local_ratio": 90.0,
        "remote_pubkey": "03full",
    }
    with patch.object(swap_out_loop, "get_loop_quote", return_value={"service_fee": 10000, "estimated_onchain_fee": 153, "prepay_amt": 30_000}), \
         patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 1000, 2)), \
         patch.object(swap_out_loop, "send_prepay_probe", return_value=(True, 30_000, 2, None)) as mock_probe:
        res = swap_out_loop.evaluate_single_candidate(
            c=full_cand,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            probe_steps=2,
            probe_refine_steps=3,
        )
        assert res is not None
        assert mock_probe.call_count == 1
        assert res["probe_step_down"] is False
        assert res["probe_refined"] is False

    # Small channel: 600k (fail) -> 300k (pass). Bracket width = 300k >= 250k -> step 1 probes 450k (pass) -> width = 150k < 250k -> early stop!
    small_cand = {
        "chan_id": "333",
        "proposed_amt": 600_000,
        "drainable_surplus": 600_000,
        "alias": "Small-Peer",
        "local_fee_rate": 5,
        "local_ratio": 80.0,
        "remote_pubkey": "03small",
    }
    small_probed = []

    def fake_small_probe(**kwargs):
        amt = kwargs["amt"]
        small_probed.append(amt)
        if amt <= 500_000:
            return True, round(amt * 0.002), 2, None
        return False, 0, 0, "FAILURE_REASON_NO_ROUTE"

    with patch.object(swap_out_loop, "get_loop_quote", return_value={"service_fee": 450, "estimated_onchain_fee": 153, "prepay_amt": 30_000}), \
         patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 500, 2)), \
         patch.object(swap_out_loop, "send_prepay_probe", side_effect=fake_small_probe):
        res_s = swap_out_loop.evaluate_single_candidate(
            c=small_cand,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            probe_steps=2,
            probe_refine_steps=3,
        )
        assert res_s is not None
        assert small_probed == [600_000, 300_000, 450_000]
        assert res_s["proposed_amt"] == 450_000
        assert res_s["probe_refined"] is True


def test_evaluate_single_candidate_bisection_preserves_fee_cap():
    """If lo succeeded within max_routing_fee_ppm, over-cap mid is treated as upper bound hi=mid."""
    cand = {
        "chan_id": "444",
        "proposed_amt": 10_000_000,
        "drainable_surplus": 10_000_000,
        "alias": "FeeCap-Peer",
        "local_fee_rate": 10,
        "local_ratio": 88.0,
        "remote_pubkey": "03feecap",
    }
    probed = []

    def fake_probe(**kwargs):
        amt = kwargs["amt"]
        probed.append(amt)
        if amt >= 5_000_000:
            return False, 0, 0, "FAILURE_REASON_TIMEOUT"
        if amt >= 3_500_000:
            # Succeeds via expensive fallback route (4,800 ppm > 4,000 ppm cap)
            return True, round(amt * 0.0048), 2, None
        # Within-cap route (3,200 ppm <= 4,000 ppm cap)
        return True, round(amt * 0.0032), 3, None

    with patch.object(swap_out_loop, "get_loop_quote", return_value={"service_fee": 3500, "estimated_onchain_fee": 153, "prepay_amt": 30_000}), \
         patch.object(swap_out_loop, "query_route_to_loop", return_value=(True, 1000, 3)), \
         patch.object(swap_out_loop, "send_prepay_probe", side_effect=fake_probe):
        res = swap_out_loop.evaluate_single_candidate(
            c=cand,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            max_routing_fee_ppm=4000,
            probe_steps=2,
            probe_refine_steps=3,
        )
        assert res is not None
        # 10M fail, 5M fail, 2.5M pass (3200 ppm), 3.75M over-cap -> hi=3.75M, 3.125M pass (3200 ppm) -> lo=3.125M, 3.4375M pass (3200 ppm) -> lo=3.4375M
        assert probed == [10_000_000, 5_000_000, 2_500_000, 3_750_000, 3_125_000, 3_437_500]
        assert res["proposed_amt"] == 3_437_500
        assert res["exceeds_fee_cap"] is False
        assert res["routing_ppm"] == 3200


def test_evaluate_single_candidate_bisection_reuses_peer_channels_and_prunes_on_queryroutes_fail():
    """fetch_node_channels runs at most once per candidate; queryroutes fail tightens hi without probing."""
    cand = {
        "chan_id": "555",
        "proposed_amt": 10_000_000,
        "drainable_surplus": 10_000_000,
        "alias": "Bridge-Peer",
        "local_fee_rate": 10,
        "local_ratio": 90.0,
        "remote_pubkey": "03bridgepeer",
    }
    loop_peers = {
        "03hub1": [{"capacity": 20_000_000, "fee_rate_ppm": 2500, "fee_base_msat": 0, "max_htlc_sats": 19_000_000}],
    }
    peer_chans = [
        {
            "channel_id": "999",
            "capacity": "20000000",
            "node1_pub": "03bridgepeer",
            "node2_pub": "03hub1",
            "node1_policy": {"disabled": False, "fee_rate_milli_msat": "100", "fee_base_msat": "0", "max_htlc_msat": "19000000000"},
        }
    ]

    def fake_qr(_cfg, _dest, amt, _cid, **_kw):
        # Graph cannot even carry >= 7M
        if amt >= 7_000_000:
            return False, 0, 0
        return True, 1000, 3

    probe_amts = []

    def fake_probe(**kwargs):
        probe_amts.append(kwargs["amt"])
        if kwargs["amt"] <= 6_500_000:
            return True, round(kwargs["amt"] * 0.0026), 3, None
        return False, 0, 0, "FAILURE_REASON_TIMEOUT"

    with patch.object(swap_out_loop, "fetch_node_channels", return_value=peer_chans) as mock_fetch, \
         patch.object(swap_out_loop, "get_loop_quote", return_value={"service_fee": 6250, "estimated_onchain_fee": 153, "prepay_amt": 30_000}), \
         patch.object(swap_out_loop, "query_route_to_loop", side_effect=fake_qr), \
         patch.object(swap_out_loop, "send_prepay_probe", side_effect=fake_probe):
        res = swap_out_loop.evaluate_single_candidate(
            c=cand,
            config={},
            loop_cmd=["litloop"],
            loop_pubkey="02loop",
            conf_target=6,
            probe_timeout=15,
            skip_prepay_probe=False,
            max_routing_fee_ppm=4000,
            probe_steps=2,
            loop_peers=loop_peers,
            probe_refine_steps=3,
        )
        assert res is not None
        # fetch_node_channels called strictly once for the candidate across step-down + refinement
        mock_fetch.assert_called_once()
        # 10M rejected by queryroutes -> 5M probed & passes -> 7.5M rejected by queryroutes (NO probe!) -> 6.25M probed & passes -> 6.875M probed & fails
        assert probe_amts == [5_000_000, 6_250_000, 6_875_000]
        assert res["proposed_amt"] == 6_250_000


def test_send_prepay_probe_preferred_hops_fast_path_and_dedup():
    """preferred_hops probes the known-good explicit route first without waiting on sendpayment, and deduplicates on failure."""
    # Case 1: preferred_hops succeeds immediately -> sendpayment (run_command) is NOT called!
    recorded = []
    with patch.object(swap_out_loop, "probe_explicit_route_to_loop", return_value=(True, 18_000, 3, None)) as mock_exp, \
         patch.object(swap_out_loop, "run_command") as mock_sendpay:
        ok, fee, hops, err = swap_out_loop.send_prepay_probe(
            config={},
            dest_pubkey="02loop",
            amt=6_750_000,
            outgoing_chan_id="1015381396218314752",
            remote_pubkey="03peer",
            timeout=8,
            max_fee_sats=27_000,
            bridge_hubs=["03hub1", "03hub2"],
            preferred_hops=["03peer", "03hub1", "02loop"],
            verified_route_out=recorded,
        )
        assert ok is True
        assert fee == 18_000
        assert hops == 3
        assert err is None
        assert recorded == ["03peer", "03hub1", "02loop"]
        mock_exp.assert_called_once()
        mock_sendpay.assert_not_called()

    # Case 2: preferred_hops 3-hop bridge fails liquidity -> falls back to sendpayment & skips already-tried 03hub1 in bridge fallback
    fail_out = {"failure_reason": "FAILURE_REASON_TIMEOUT"}
    with patch.object(swap_out_loop, "probe_explicit_route_to_loop", return_value=(False, 0, 0, "TEMPORARY_CHANNEL_FAILURE")), \
         patch.object(swap_out_loop, "run_command", return_value=(False, fail_out, "timeout")), \
         patch.object(swap_out_loop, "probe_direct_route_to_loop", return_value=(False, 0, 0, "no direct")), \
         patch.object(swap_out_loop, "probe_three_hop_bridges_to_loop", return_value=(True, 20_000, 3, None)) as mock_3hop:
        ok, fee, hops, err = swap_out_loop.send_prepay_probe(
            config={},
            dest_pubkey="02loop",
            amt=6_750_000,
            outgoing_chan_id="1015381396218314752",
            remote_pubkey="03peer",
            timeout=8,
            max_fee_sats=27_000,
            bridge_hubs=["03hub1", "03hub2"],
            preferred_hops=["03peer", "03hub1", "02loop"],
        )
        assert ok is True
        assert fee == 20_000
        # 03hub1 was already tried via preferred_hops, so only 03hub2 is passed to bridge fallback
        assert mock_3hop.call_args[1]["bridge_hubs"] == ["03hub2"]


def test_parse_arguments_and_main_probe_refine_steps_validation():
    """Verify --probe-refine-steps CLI parsing, config fallback, and fail-fast bounds validation."""
    with patch("sys.argv", ["swap_out-loop.py", "--probe-refine-steps", "4"]):
        args = swap_out_loop.parse_arguments()
        assert args.probe_refine_steps == 4

    with patch("sys.argv", ["swap_out-loop.py"]):
        args_default = swap_out_loop.parse_arguments()
        assert args_default.probe_refine_steps is None

    for bad_refine in (-1, 6):
        mock_args = MagicMock()
        mock_args.history = False
        mock_args.capacity = None
        mock_args.fee_limit = None
        mock_args.min_ratio = None
        mock_args.amt = 5_000_000
        mock_args.conf_target = 6
        mock_args.max_routing_fee = None
        mock_args.fee_leeway_pct = None
        mock_args.dest_addr = None
        mock_args.dry_run = True
        mock_args.auto_approve = False
        mock_args.max_channels = 3
        mock_args.channel = None
        mock_args.workers = 1
        mock_args.probe_timeout = 15
        mock_args.skip_prepay_probe = False
        mock_args.payment_timeout = None
        mock_args.pubkey = False
        mock_args.probe_steps = 2
        mock_args.probe_refine_steps = bad_refine
        mock_args.mpp_headroom_pct = None

        with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
             patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
             patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
             patch.object(swap_out_loop, "fetch_channels_lndg") as mock_fetch:
            with pytest.raises(SystemExit) as exc_info:
                swap_out_loop.main()
            assert exc_info.value.code == 1
            mock_fetch.assert_not_called()

    # Invalid non-integer config value fails fast with exit 1
    bad_cfg = configparser.ConfigParser()
    bad_cfg.add_section("loop")
    bad_cfg.set("loop", "probe_refine_steps", "not_an_int")
    mock_args_cfg = MagicMock()
    mock_args_cfg.history = False
    mock_args_cfg.capacity = None
    mock_args_cfg.fee_limit = None
    mock_args_cfg.min_ratio = None
    mock_args_cfg.amt = 5_000_000
    mock_args_cfg.conf_target = 6
    mock_args_cfg.max_routing_fee = None
    mock_args_cfg.fee_leeway_pct = None
    mock_args_cfg.dest_addr = None
    mock_args_cfg.dry_run = True
    mock_args_cfg.auto_approve = False
    mock_args_cfg.max_channels = 3
    mock_args_cfg.channel = None
    mock_args_cfg.workers = 1
    mock_args_cfg.probe_timeout = 15
    mock_args_cfg.skip_prepay_probe = False
    mock_args_cfg.payment_timeout = None
    mock_args_cfg.pubkey = False
    mock_args_cfg.probe_steps = 2
    mock_args_cfg.probe_refine_steps = None
    mock_args_cfg.mpp_headroom_pct = None

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args_cfg), \
         patch.object(swap_out_loop, "load_config", return_value=(bad_cfg, "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "fetch_channels_lndg") as mock_fetch:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 1
        mock_fetch.assert_not_called()


def test_calculate_max_prepay_routing_fee():
    """Verify loopd-aligned max prepay routing fee calculation (~2% + 10 sats)."""
    assert swap_out_loop.calculate_max_prepay_routing_fee(30_000) == 610
    assert swap_out_loop.calculate_max_prepay_routing_fee(0) == 0
    assert swap_out_loop.calculate_max_prepay_routing_fee(-100) == 0
    assert swap_out_loop.calculate_max_prepay_routing_fee(100) == 12


def test_probe_prepay_reachability_multi_channel_and_no_explicit_fallback():
    """probe_prepay_reachability passes repeated --outgoing_chan_id flags and NEVER uses buildroute/sendtoroute fallback."""
    success_out = {
        "failure_reason": "FAILURE_REASON_INCORRECT_PAYMENT_DETAILS",
        "htlcs": [
            {
                "failure": {"code": "INCORRECT_OR_UNKNOWN_PAYMENT_DETAILS"},
                "route": {"total_fees": "164", "hops": [{"pub_key": "03p"}, {"pub_key": "03h"}, {"pub_key": "02l"}]},
            }
        ],
    }
    with patch.object(swap_out_loop, "run_command", return_value=(True, success_out, None)) as mock_run:
        ok, fee, hops, err = swap_out_loop.probe_prepay_reachability(
            config={},
            dest_pubkey="02loop",
            prepay_amt=30_000,
            outgoing_chan_ids=["1015381396218314752", "1021407819344183296"],
            timeout=15,
        )
        assert ok is True
        assert fee == 164
        assert hops == 3
        assert err is None
        cmd = mock_run.call_args[0][0]
        assert cmd[cmd.index("--amt") + 1] == "30000"
        assert cmd[cmd.index("--fee_limit") + 1] == "610"
        assert "--force" in cmd
        assert "--json" in cmd
        out_cids = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--outgoing_chan_id"]
        assert out_cids == ["1015381396218314752", "1021407819344183296"]

    # Failure must fail closed with ZERO explicit-route fallbacks
    fail_out = {"failure_reason": "FAILURE_REASON_TIMEOUT"}
    with patch.object(swap_out_loop, "run_command", return_value=(False, fail_out, "timeout")), \
         patch.object(swap_out_loop, "probe_direct_route_to_loop") as mock_dir, \
         patch.object(swap_out_loop, "probe_three_hop_bridges_to_loop") as mock_3h, \
         patch.object(swap_out_loop, "probe_explicit_route_to_loop") as mock_exp:
        ok, fee, hops, err = swap_out_loop.probe_prepay_reachability(
            config={},
            dest_pubkey="02loop",
            prepay_amt=30_000,
            outgoing_chan_ids="1015381396218314752",
            timeout=15,
        )
        assert ok is False
        assert fee == 0
        assert hops == 0
        assert "TIMEOUT" in (err or "")
        mock_dir.assert_not_called()
        mock_3h.assert_not_called()
        mock_exp.assert_not_called()

    # Invalid inputs fail closed
    ok_bad, _, _, err_bad = swap_out_loop.probe_prepay_reachability({}, "02loop", 0, ["111"])
    assert ok_bad is False
    assert err_bad is not None
    ok_empty, _, _, err_empty = swap_out_loop.probe_prepay_reachability({}, "02loop", 30_000, [])
    assert ok_empty is False
    assert err_empty is not None


def test_main_prepay_reachability_fail_closed_auto_approve_and_tty_and_skip_modes():
    """main() aborts headless/auto-approve on prepay failure, prompts on TTY, and skips on dry-run/skip-prepay-probe."""
    healthy_cand = [
        {
            "chan_id": "1015381396218314752",
            "alias": "lndnode08",
            "remote_pubkey": "03lndnode08",
            "capacity": 30_000_000,
            "local_balance": 25_692_046,
            "proposed_amt": 5_250_000,
            "drainable_surplus": 24_000_000,
            "local_ratio": 85.6,
            "server_fee": 5250,
            "onchain_fee": 153,
            "routing_fee": 20_000,
            "routing_ppm": 3_810,
            "prepay_amt": 30_000,
            "opportunity_cost": 50,
            "total_cost": 25_453,
            "effective_ppm": 4_848,
            "exceeds_fee_cap": False,
        }
    ]

    def _make_args(auto_approve=False, dry_run=False, skip_probe=False):
        a = MagicMock()
        a.history = False
        a.capacity = None
        a.fee_limit = 100
        a.min_ratio = None
        a.amt = 5_250_000
        a.conf_target = 6
        a.max_routing_fee = 5500
        a.fee_leeway_pct = None
        a.dest_addr = None
        a.dry_run = dry_run
        a.auto_approve = auto_approve
        a.max_channels = 3
        a.channel = None
        a.workers = 1
        a.probe_timeout = 15
        a.skip_prepay_probe = skip_probe
        a.payment_timeout = "10m"
        a.pubkey = False
        a.probe_steps = 2
        a.probe_refine_steps = 3
        a.mpp_headroom_pct = None
        return a

    # 1. --auto-approve fails closed on prepay probe timeout
    with patch.object(swap_out_loop, "parse_arguments", return_value=_make_args(auto_approve=True)), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 30_000_000, "local_balance": 25_692_046, "local_fee_rate": 10, "chan_id": "1015381396218314752", "alias": "lndnode08"}]), \
         patch.object(swap_out_loop, "fetch_live_channels_lnd", return_value={}), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=healthy_cand), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "probe_prepay_reachability", return_value=(False, 0, 0, "FAILURE_REASON_TIMEOUT")) as mock_prepay, \
         patch.object(swap_out_loop, "execute_loop_out") as mock_exec:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 1
        mock_prepay.assert_called_once()
        mock_exec.assert_not_called()

    # 2. Interactive TTY prompts [y/N] on prepay failure -> 'n' cancels cleanly, 'y' proceeds
    with patch.object(swap_out_loop, "parse_arguments", return_value=_make_args(auto_approve=False)), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 30_000_000, "local_balance": 25_692_046, "local_fee_rate": 10, "chan_id": "1015381396218314752", "alias": "lndnode08"}]), \
         patch.object(swap_out_loop, "fetch_live_channels_lnd", return_value={}), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=healthy_cand), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "interactive_menu_select", return_value=healthy_cand[0]), \
         patch("sys.stdin.isatty", return_value=True), \
         patch("builtins.input", return_value="n") as mock_in, \
         patch.object(swap_out_loop, "probe_prepay_reachability", return_value=(False, 0, 0, "FAILURE_REASON_TIMEOUT")), \
         patch.object(swap_out_loop, "execute_loop_out") as mock_exec:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 0
        mock_in.assert_called_once()
        mock_exec.assert_not_called()

    with patch.object(swap_out_loop, "parse_arguments", return_value=_make_args(auto_approve=False)), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 30_000_000, "local_balance": 25_692_046, "local_fee_rate": 10, "chan_id": "1015381396218314752", "alias": "lndnode08"}]), \
         patch.object(swap_out_loop, "fetch_live_channels_lnd", return_value={}), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=healthy_cand), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "interactive_menu_select", return_value=healthy_cand[0]), \
         patch("sys.stdin.isatty", return_value=True), \
         patch("builtins.input", return_value="y"), \
         patch.object(swap_out_loop, "probe_prepay_reachability", return_value=(False, 0, 0, "FAILURE_REASON_TIMEOUT")), \
         patch.object(swap_out_loop, "execute_loop_out", return_value={"success": True, "swap_id": "ok", "dry_run": False}) as mock_exec, \
         patch.object(swap_out_loop, "monitor_loop"):
        swap_out_loop.main()
        mock_exec.assert_called_once()

    # 2b. Non-TTY live run fails closed with exit 1 on prepay probe failure
    with patch.object(swap_out_loop, "parse_arguments", return_value=_make_args(auto_approve=False)), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 30_000_000, "local_balance": 25_692_046, "local_fee_rate": 10, "chan_id": "1015381396218314752", "alias": "lndnode08"}]), \
         patch.object(swap_out_loop, "fetch_live_channels_lnd", return_value={}), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=healthy_cand), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "interactive_menu_select", return_value=healthy_cand[0]), \
         patch("sys.stdin.isatty", return_value=False), \
         patch.object(swap_out_loop, "probe_prepay_reachability", return_value=(False, 0, 0, "FAILURE_REASON_TIMEOUT")), \
         patch.object(swap_out_loop, "execute_loop_out") as mock_exec:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 1
        mock_exec.assert_not_called()

    # 3. Skipped on --dry-run and on --skip-prepay-probe
    for dry_flag, skip_flag in ((True, False), (False, True)):
        with patch.object(swap_out_loop, "parse_arguments", return_value=_make_args(auto_approve=True, dry_run=dry_flag, skip_probe=skip_flag)), \
             patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
             patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
             patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(True, "ok")), \
             patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 30_000_000, "local_balance": 25_692_046, "local_fee_rate": 10, "chan_id": "1015381396218314752", "alias": "lndnode08"}]), \
             patch.object(swap_out_loop, "fetch_live_channels_lnd", return_value={}), \
             patch.object(swap_out_loop, "filter_and_size_candidates", return_value=healthy_cand), \
             patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
             patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
             patch.object(swap_out_loop, "probe_prepay_reachability") as mock_prepay, \
             patch.object(swap_out_loop, "execute_loop_out", return_value={"success": True, "swap_id": "ok", "dry_run": dry_flag}), \
             patch.object(swap_out_loop, "monitor_loop"):
            swap_out_loop.main()
            mock_prepay.assert_not_called()


def test_fetch_live_channels_lnd_and_reconcile_balances_and_reserves():
    """Reconciles stale LNDg balances against live LND v0.21.8 (scid) and legacy (chan_id) formats + reserves."""
    mock_listchannels = {
        "channels": [
            {
                # LND v0.21.8: hex chan_id + numeric scid
                "chan_id": "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
                "scid": "1015381396218314752",
                "active": True,
                "capacity": "30000000",
                "local_balance": "25692046",
                "remote_balance": "4200000",
                "unsettled_balance": "100000",
                "local_constraints": {"chan_reserve_sat": "2000000"},
            },
            {
                # Legacy LND: numeric chan_id, no scid; channel went offline
                "chan_id": "1021407819344183296",
                "active": False,
                "capacity": "7930000",
                "local_balance": "7843854",
                "remote_balance": "80000",
                "local_chan_reserve_sat": "150000",
            },
        ]
    }
    with patch.object(swap_out_loop, "run_command", return_value=(True, mock_listchannels, None)):
        live_map = swap_out_loop.fetch_live_channels_lnd({})
        assert "1015381396218314752" in live_map
        assert "1021407819344183296" in live_map

    # Best-effort fallback when lncli fails
    with patch.object(swap_out_loop, "run_command", return_value=(False, "", "lncli error")):
        assert swap_out_loop.fetch_live_channels_lnd({}) == {}

    lndg_channels = [
        {
            "chan_id": "1015381396218314752",
            "alias": "lndnode08",
            "remote_pubkey": "03lndnode08",
            "is_active": True,
            "is_open": True,
            "capacity": 30_000_000,
            "local_balance": 18_367_186,  # stale by 7.3M sats
            "remote_balance": 11_600_000,
            "local_fee_rate": 10,
        },
        {
            "chan_id": "1021407819344183296",
            "alias": "TennisNbtc",
            "remote_pubkey": "03tennis",
            "is_active": True,  # stale active flag
            "is_open": True,
            "capacity": 7_930_000,
            "local_balance": 6_991_031,
            "remote_balance": 900_000,
            "local_fee_rate": 10,
        },
    ]
    reconciled, updated_cnt = swap_out_loop.reconcile_channels_with_lnd(lndg_channels, live_map)
    assert updated_cnt == 2
    # Input list not mutated
    assert lndg_channels[0]["local_balance"] == 18_367_186
    # Live balance reconciled WITHOUT double-subtracting unsettled_balance
    assert reconciled[0]["local_balance"] == 25_692_046
    assert reconciled[0]["local_chan_reserve_sat"] == 2_000_000
    assert reconciled[0]["unsettled_balance"] == 100_000
    assert reconciled[1]["is_active"] is False

    # filter_and_size_candidates honors live local_chan_reserve_sat (2M > 5% of 30M = 1.5M) and filters offline peer
    cands = swap_out_loop.filter_and_size_candidates(reconciled, target_amt=24_000_000)
    assert len(cands) == 1
    assert cands[0]["chan_id"] == "1015381396218314752"
    assert cands[0]["drainable_surplus"] == 25_692_046 - 2_000_000
    assert cands[0]["local_chan_reserve_sat"] == 2_000_000

    # validate_multi_channel_liquidity also respects negotiated local_chan_reserve_sat in raw_spendable
    liq = swap_out_loop.validate_multi_channel_liquidity(
        selected_channels=[
            {
                "capacity": 30_000_000,
                "local_balance": 25_692_046,
                "local_chan_reserve_sat": 2_000_000,
                "drainable_surplus": 23_692_046,
                "proposed_amt": 23_692_046,
            }
        ],
        total_swap_amt=23_692_046,
        max_routing_fee_sats=50_000,
        prepay_amt=30_000,
    )
    # raw_spendable = 25,692,046 - 2,000,000 = 23,692,046 < 23,692,046 + 50k + 30k -> fail closed!
    assert liq["ok"] is False
    assert liq["severity"] == "error"


def test_resolve_loop_command_defaults_to_ipv4_loopback_and_honors_config():
    """Fallback litloop -> loop defaults to 127.0.0.1:8443 (IPv4) and honors [loop] rpcserver & tlscertpath."""
    expected_default_tls = os.path.expanduser("~/.lit/tls.cert")

    # 1. litloop missing, loop present, ~/.lit/tls.cert exists, no config overrides -> IPv4 127.0.0.1:8443
    with patch("shutil.which", side_effect=lambda b: "/usr/local/bin/loop" if b == "loop" else None), \
         patch("os.path.exists", return_value=True):
        cmd = swap_out_loop.resolve_loop_command(configparser.ConfigParser())
        assert cmd == ["loop", "--rpcserver=127.0.0.1:8443", f"--tlscertpath={expected_default_tls}"]

    # 2. litloop missing, loop present, explicit [loop] rpcserver & tlscertpath override defaults
    cfg_override = configparser.ConfigParser()
    cfg_override.add_section("loop")
    cfg_override.set("loop", "rpcserver", "127.0.0.1:9443")
    cfg_override.set("loop", "tlscertpath", "~/custom-lit/tls.cert")
    with patch("shutil.which", side_effect=lambda b: "/usr/local/bin/loop" if b == "loop" else None), \
         patch("os.path.exists", return_value=True):
        cmd = swap_out_loop.resolve_loop_command(cfg_override)
        assert cmd == [
            "loop",
            "--rpcserver=127.0.0.1:9443",
            f"--tlscertpath={os.path.expanduser('~/custom-lit/tls.cert')}",
        ]

    # 3. Only [loop] rpcserver set and no ~/.lit/tls.cert -> pass rpcserver only
    cfg_rpc_only = configparser.ConfigParser()
    cfg_rpc_only.add_section("loop")
    cfg_rpc_only.set("loop", "rpcserver", "10.0.0.5:11010")
    with patch("shutil.which", side_effect=lambda b: "/usr/local/bin/loop" if b == "loop" else None), \
         patch("os.path.exists", return_value=False):
        cmd = swap_out_loop.resolve_loop_command(cfg_rpc_only)
        assert cmd == ["loop", "--rpcserver=10.0.0.5:11010"]

    # 4. Only [loop] tlscertpath set and no ~/.lit/tls.cert -> default rpcserver 127.0.0.1:8443 + expanded tlscertpath
    cfg_tls_only = configparser.ConfigParser()
    cfg_tls_only.add_section("loop")
    cfg_tls_only.set("loop", "tlscertpath", "/etc/lit/tls.cert")
    with patch("shutil.which", side_effect=lambda b: "/usr/local/bin/loop" if b == "loop" else None), \
         patch("os.path.exists", return_value=False):
        cmd = swap_out_loop.resolve_loop_command(cfg_tls_only)
        assert cmd == ["loop", "--rpcserver=127.0.0.1:8443", "--tlscertpath=/etc/lit/tls.cert"]

    # 5. No config overrides and no ~/.lit/tls.cert -> plain ["loop"] (standalone loopd)
    with patch("shutil.which", side_effect=lambda b: "/usr/local/bin/loop" if b == "loop" else None), \
         patch("os.path.exists", return_value=False):
        cmd = swap_out_loop.resolve_loop_command(configparser.ConfigParser())
        assert cmd == ["loop"]

    # 6. litloop binary exists in PATH -> ["litloop"]
    with patch("shutil.which", side_effect=lambda b: "/usr/local/bin/litloop" if b == "litloop" else None):
        cmd = swap_out_loop.resolve_loop_command(configparser.ConfigParser())
        assert cmd == ["litloop"]


def test_resolve_loop_command_explicit_loop_and_custom_args_no_duplicates():
    """Honors config when loop_command='loop' and avoids duplicate flags on custom loop_command strings."""
    expected_default_tls = os.path.expanduser("~/.lit/tls.cert")

    # 1. Explicit loop_command = loop with configured rpcserver & tlscertpath
    cfg_loop = configparser.ConfigParser()
    cfg_loop.add_section("loop")
    cfg_loop.set("loop", "loop_command", "loop")
    cfg_loop.set("loop", "rpcserver", "127.0.0.1:8443")
    cfg_loop.set("loop", "tlscertpath", "~/.lit/tls.cert")
    assert swap_out_loop.resolve_loop_command(cfg_loop) == [
        "loop",
        "--rpcserver=127.0.0.1:8443",
        f"--tlscertpath={expected_default_tls}",
    ]

    # 2. Explicit loop_command = loop without rpcserver/tlscertpath when ~/.lit/tls.cert exists
    cfg_loop_default = configparser.ConfigParser()
    cfg_loop_default.add_section("loop")
    cfg_loop_default.set("loop", "loop_command", "loop")
    with patch("os.path.exists", return_value=True):
        assert swap_out_loop.resolve_loop_command(cfg_loop_default) == [
            "loop",
            "--rpcserver=127.0.0.1:8443",
            f"--tlscertpath={expected_default_tls}",
        ]

    # 3. Explicit loop_command = loop without rpcserver/tlscertpath and no ~/.lit/tls.cert -> plain ["loop"]
    with patch("os.path.exists", return_value=False):
        assert swap_out_loop.resolve_loop_command(cfg_loop_default) == ["loop"]

    # 4. Full path to loop binary behaves like bare "loop"
    cfg_loop_path = configparser.ConfigParser()
    cfg_loop_path.add_section("loop")
    cfg_loop_path.set("loop", "loop_command", "/usr/local/bin/loop")
    with patch("os.path.exists", return_value=True):
        assert swap_out_loop.resolve_loop_command(cfg_loop_path) == [
            "/usr/local/bin/loop",
            "--rpcserver=127.0.0.1:8443",
            f"--tlscertpath={expected_default_tls}",
        ]

    # 5. Custom command with --rpcserver=... + config overrides -> no duplicate --rpcserver, appends --tlscertpath
    cfg_custom = configparser.ConfigParser()
    cfg_custom.add_section("loop")
    cfg_custom.set("loop", "loop_command", "loop --rpcserver=custom:8443")
    cfg_custom.set("loop", "rpcserver", "127.0.0.1:8443")
    cfg_custom.set("loop", "tlscertpath", "/etc/lit/tls.cert")
    assert swap_out_loop.resolve_loop_command(cfg_custom) == [
        "loop",
        "--rpcserver=custom:8443",
        "--tlscertpath=/etc/lit/tls.cert",
    ]

    # 6. Custom command with space-separated --rpcserver and --tlscertpath -> neither duplicated
    cfg_custom_both = configparser.ConfigParser()
    cfg_custom_both.add_section("loop")
    cfg_custom_both.set("loop", "loop_command", "loop --rpcserver custom:8443 --tlscertpath /my/tls.cert")
    cfg_custom_both.set("loop", "rpcserver", "127.0.0.1:8443")
    cfg_custom_both.set("loop", "tlscertpath", "/etc/lit/tls.cert")
    assert swap_out_loop.resolve_loop_command(cfg_custom_both) == [
        "loop",
        "--rpcserver",
        "custom:8443",
        "--tlscertpath",
        "/my/tls.cert",
    ]

    # 7. Backward compatibility: custom command with args and NO config overrides doesn't auto-inject ~/.lit/tls.cert
    cfg_custom_plain = configparser.ConfigParser()
    cfg_custom_plain.add_section("loop")
    cfg_custom_plain.set("loop", "loop_command", "loop --rpcserver=custom:8443")
    with patch("os.path.exists", return_value=True):
        assert swap_out_loop.resolve_loop_command(cfg_custom_plain) == [
            "loop",
            "--rpcserver=custom:8443",
        ]


def test_check_loop_daemon_ready_success_failure_and_timeout():
    """check_loop_daemon_ready runs `<loop_cmd> getinfo` and handles success, RPC failure, timeout, and empty cmd."""
    loop_cmd = ["loop", "--rpcserver=127.0.0.1:8443", "--tlscertpath=/home/user/.lit/tls.cert"]

    # 1. Ready
    with patch.object(swap_out_loop, "run_command", return_value=(True, '{"network": "mainnet"}', None)) as mock_run:
        ok, detail = swap_out_loop.check_loop_daemon_ready(loop_cmd, timeout=10)
        assert ok is True
        assert "mainnet" in detail
        mock_run.assert_called_once_with(loop_cmd + ["getinfo"], timeout=10, expect_json=False)

    # 2. Connection refused / IPv6 loopback failure
    err_ipv6 = 'rpc error: code = Unavailable desc = dial tcp [::1]:8443: connect: cannot assign requested address'
    with patch.object(swap_out_loop, "run_command", return_value=(False, "", err_ipv6)):
        ok, detail = swap_out_loop.check_loop_daemon_ready(loop_cmd)
        assert ok is False
        assert "cannot assign requested address" in detail

    # 3. Timeout
    with patch.object(swap_out_loop, "run_command", return_value=(False, None, "Command timed out after 10s: loop getinfo")):
        ok, detail = swap_out_loop.check_loop_daemon_ready(loop_cmd, timeout=10)
        assert ok is False
        assert "timed out" in detail.lower()

    # 4. Empty loop_cmd fails closed
    ok, detail = swap_out_loop.check_loop_daemon_ready([])
    assert ok is False
    assert detail


def test_main_fails_fast_when_loop_daemon_unreachable_live(capsys):
    """On a live run, unreachable Loop daemon aborts with exit 1 BEFORE fetching channels or probing."""
    mock_args = MagicMock()
    mock_args.history = False
    mock_args.capacity = None
    mock_args.fee_limit = None
    mock_args.min_ratio = None
    mock_args.amt = 5_000_000
    mock_args.conf_target = 6
    mock_args.max_routing_fee = 4000
    mock_args.fee_leeway_pct = None
    mock_args.dest_addr = None
    mock_args.dry_run = False
    mock_args.auto_approve = True
    mock_args.max_channels = 3
    mock_args.channel = None
    mock_args.workers = 1
    mock_args.probe_timeout = 15
    mock_args.skip_prepay_probe = False
    mock_args.payment_timeout = None
    mock_args.pubkey = False
    mock_args.probe_steps = 2
    mock_args.probe_refine_steps = 3
    mock_args.mpp_headroom_pct = None

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "resolve_loop_command", return_value=["loop", "--rpcserver=127.0.0.1:8443"]), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(False, "connect: connection refused")) as mock_check, \
         patch.object(swap_out_loop, "fetch_channels_lndg") as mock_fetch, \
         patch.object(swap_out_loop, "evaluate_single_candidate") as mock_eval:
        with pytest.raises(SystemExit) as exc_info:
            swap_out_loop.main()
        assert exc_info.value.code == 1
        mock_check.assert_called_once_with(["loop", "--rpcserver=127.0.0.1:8443"])
        mock_fetch.assert_not_called()
        mock_eval.assert_not_called()

        out = capsys.readouterr().out
        assert "getinfo" in out
        assert "connection refused" in out
        assert "sudo systemctl start litd" in out
        assert "[loop] rpcserver" in out


def test_main_warns_and_continues_when_loop_daemon_unreachable_dry_run(capsys):
    """On --dry-run, unreachable Loop daemon prints a warning and allows simulation to proceed."""
    mock_candidates = [
        {
            "chan_id": "111",
            "alias": "Peer-A",
            "remote_pubkey": "02aaa",
            "proposed_amt": 5_000_000,
            "drainable_surplus": 8_000_000,
            "local_ratio": 90.0,
            "server_fee": 5000,
            "onchain_fee": 200,
            "routing_fee": 12_500,
            "routing_ppm": 2_500,
            "prepay_amt": 30_000,
            "opportunity_cost": 50,
            "total_cost": 17_750,
            "effective_ppm": 3_550,
            "exceeds_fee_cap": False,
        }
    ]
    mock_args = MagicMock()
    mock_args.history = False
    mock_args.capacity = None
    mock_args.fee_limit = None
    mock_args.min_ratio = None
    mock_args.amt = 5_000_000
    mock_args.conf_target = 6
    mock_args.max_routing_fee = 4000
    mock_args.fee_leeway_pct = None
    mock_args.dest_addr = None
    mock_args.dry_run = True
    mock_args.auto_approve = True
    mock_args.max_channels = 3
    mock_args.channel = None
    mock_args.workers = 1
    mock_args.probe_timeout = 15
    mock_args.skip_prepay_probe = False
    mock_args.payment_timeout = None
    mock_args.pubkey = False
    mock_args.probe_steps = 2
    mock_args.probe_refine_steps = 3
    mock_args.mpp_headroom_pct = None

    with patch.object(swap_out_loop, "parse_arguments", return_value=mock_args), \
         patch.object(swap_out_loop, "load_config", return_value=(configparser.ConfigParser(), "/tmp")), \
         patch.object(swap_out_loop, "setup_logger", return_value=MagicMock()), \
         patch.object(swap_out_loop, "resolve_loop_command", return_value=["loop", "--rpcserver=127.0.0.1:8443"]), \
         patch.object(swap_out_loop, "check_loop_daemon_ready", return_value=(False, "connect: connection refused")) as mock_check, \
         patch.object(swap_out_loop, "fetch_channels_lndg", return_value=[{"is_active": True, "is_open": True, "capacity": 10_000_000, "local_balance": 9_000_000, "local_fee_rate": 10, "chan_id": "111", "alias": "Peer-A"}]) as mock_fetch, \
         patch.object(swap_out_loop, "fetch_live_channels_lnd", return_value={}), \
         patch.object(swap_out_loop, "filter_and_size_candidates", return_value=mock_candidates), \
         patch.object(swap_out_loop, "fetch_loop_peer_channels", return_value={}), \
         patch.object(swap_out_loop, "evaluate_single_candidate", side_effect=lambda c, **kwargs: c), \
         patch.object(swap_out_loop, "execute_loop_out", return_value={"success": True, "swap_id": "dry", "dry_run": True}) as mock_exec:
        swap_out_loop.main()
        mock_check.assert_called_once()
        mock_fetch.assert_called_once()
        mock_exec.assert_called_once()

        out = capsys.readouterr().out
        assert "unreachable" in out.lower()
        assert "heuristic" in out.lower()
        assert "--dry-run" in out
