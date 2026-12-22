import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

import build_burn_data as b


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "burn" / "data.json"
COMPARE_KEYS = ("block", "ts", "date", "from", "amount", "tx", "method", "kind", "sender_label")


class BurnRowTests(unittest.TestCase):
    def test_amount_rounding_matches_dashboard_precision(self):
        self.assertEqual(b.amount_from_wei(5), 0.0)
        self.assertEqual(b.amount_from_wei(322000000000000), 0.000322)
        self.assertEqual(b.amount_from_wei(45528831024400000000000000), 45528831.0244)

    def test_timestamp_format_matches_blockscout(self):
        self.assertEqual(b.format_ts(1711589483), "2024-03-28T01:31:23.000000Z")
        self.assertEqual(b.format_ts(1796257535), "2026-12-03T00:25:35.000000Z")

    def test_method_selectors(self):
        self.assertEqual(b.method_from_input("0xa9059cbb0000"), "transfer")
        self.assertEqual(b.method_from_input("0x23b872dd0000"), "transferFrom")
        self.assertEqual(b.method_from_input("0x6a7612020000"), "execTransaction")
        self.assertEqual(b.method_from_input("0x4f0cb5f30000"), "completeWithdrawal")

    def test_same_block_order_matches_existing_dashboard(self):
        rows = [
            b.burn_row(26546009, "2026-12-03T00:25:35.000000Z", b.SLOWER_WALLET, 41388253.0,
                       "0xa15e968b4f9767499d1b7667e879ab44b91952f2ff415a87efcec6c9ea21b9b8",
                       "completeWithdrawal", 222),
            b.burn_row(26546009, "2026-12-03T00:25:35.000000Z", b.SLOWER_WALLET, 45528831.0244,
                       "0x1d2d2291dd3a33ee20ff4f7a70713f753b080770ff4527eca3a4d0f1f76ba34e",
                       "completeWithdrawal", 224),
        ]
        ordered = b.sort_burn_rows(rows)
        self.assertEqual(
            [r["tx"] for r in ordered],
            [
                "0x1d2d2291dd3a33ee20ff4f7a70713f753b080770ff4527eca3a4d0f1f76ba34e",
                "0xa15e968b4f9767499d1b7667e879ab44b91952f2ff415a87efcec6c9ea21b9b8",
            ],
        )
        self.assertNotIn("_log_index", ordered[0])

    def test_classify_known_senders(self):
        rows = b.classify([
            {"from": b.SLOWER_WALLET.lower()},
            {"from": b.BURN_EXECUTOR.lower()},
            {"from": b.TREASURY_SAFE.lower()},
            {"from": "0x76e94c8cfe411e652369a7983222334f481b81c9"},
        ])
        self.assertEqual([r["kind"] for r in rows], ["treasury", "protocol", "protocol", "other"])

    def test_alchemy_url_is_preferred_when_set(self):
        with mock.patch.dict(os.environ, {"ALCHEMY_ETH_RPC_URL": "https://eth-mainnet.g.alchemy.com/v2/example"}, clear=False):
            urls = b.rpc_urls()
        self.assertEqual(urls[0], "https://eth-mainnet.g.alchemy.com/v2/example")
        self.assertEqual(b.rpc_label(urls[0]), "ALCHEMY_ETH_RPC_URL")

    def test_range_limit_parsing(self):
        self.assertEqual(b.parse_range_limit("Max range: 800"), 800)
        self.assertEqual(b.parse_range_limit("You can make eth_getLogs requests with up to a 10 block range."), 10)
        self.assertEqual(b.parse_range_limit("ranges over 100 blocks are not supported on free plan"), 99)


class FallbackTests(unittest.TestCase):
    def test_blockscout_403_falls_back_to_rpc_rows(self):
        rpc_rows = [{"tx": "0xabc", "from": "0x1", "amount": 1.0, "block": 1, "ts": "2026-01-01T00:00:00.000000Z", "date": "2026-01-01", "method": "transfer"}]
        with mock.patch.object(b, "fetch_burn_transfers_rpc", return_value=rpc_rows), \
             mock.patch.object(b, "fetch_burn_transfers_blockscout", side_effect=RuntimeError("HTTP Error 403: Forbidden")):
            self.assertEqual(b.fetch_burn_transfers(), rpc_rows)

    def test_rpc_failure_uses_blockscout(self):
        scout_rows = [{"tx": "0xdef"}]
        with mock.patch.object(b, "fetch_burn_transfers_rpc", side_effect=RuntimeError("rpc down")), \
             mock.patch.object(b, "fetch_burn_transfers_blockscout", return_value=scout_rows):
            self.assertEqual(b.fetch_burn_transfers(), scout_rows)

    def test_total_failure_preserves_existing_data_json(self):
        original = DATA.read_text()
        with mock.patch.object(b, "fetch_burn_transfers", side_effect=RuntimeError("all sources failed")), \
             mock.patch.object(sys, "argv", ["build_burn_data.py"]), \
             mock.patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                b.main()
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(DATA.read_text(), original)


def fetch_logs_in_range(url, start, end, chunk=2000):
    logs = []
    cursor = start
    while cursor <= end:
        stop = min(cursor + chunk - 1, end)
        try:
            logs.extend(b.fetch_getlogs_chunk(url, cursor, stop))
            cursor = stop + 1
        except Exception:
            if chunk > 1:
                chunk = max(chunk // 2, 1)
                continue
            raise
    return logs


@unittest.skipUnless(os.environ.get("LIVE_BURN_RPC", "1") == "1", "live RPC verification disabled")
class LiveRpcTests(unittest.TestCase):
    def test_rpc_path_reproduces_historical_burns(self):
        expected = json.loads(DATA.read_text())["burns"]
        last_error = None
        actual = None
        for url in b.rpc_urls():
            try:
                logs = []
                for block in sorted({row["block"] for row in expected}):
                    logs.extend(b.fetch_getlogs_chunk(url, block, block))
                latest = int(b.rpc_call(url, "eth_blockNumber", [], tries=2, timeout=20), 16)
                last_known = max(row["block"] for row in expected)
                if latest > last_known:
                    logs.extend(fetch_logs_in_range(url, last_known + 1, latest))
                actual = b.classify(b.rows_from_logs(url, logs))
                break
            except Exception as e:
                last_error = e
        if actual is None:
            raise RuntimeError(f"live RPC verification failed: {last_error}")
        self.assertGreaterEqual(len(actual), len(expected))

        by_tx = {row["tx"]: row for row in actual}
        for exp in expected:
            got = by_tx.get(exp["tx"])
            self.assertIsNotNone(got, f"missing historical burn {exp['tx']}")
            for key in COMPARE_KEYS:
                self.assertEqual(got.get(key), exp.get(key), f"{exp['tx']} field {key}")

        historical = [row["tx"] for row in actual if row["tx"] in {e["tx"] for e in expected}]
        self.assertEqual(historical, [e["tx"] for e in expected])

        newer = [row for row in actual if row["tx"] not in {e["tx"] for e in expected}]
        for row in newer:
            self.assertGreaterEqual(row["date"], "2026-12-19")
            for key in ("block", "ts", "date", "from", "amount", "tx", "method", "kind", "sender_label"):
                self.assertIn(key, row)


if __name__ == "__main__":
    unittest.main()
