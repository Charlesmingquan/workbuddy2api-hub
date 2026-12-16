"""Integration check using an actual local bridge binary, no upstream calls."""
import os
from pathlib import Path
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/"backend"))
import wb_upstream_pool as pool


class Recovery(unittest.TestCase):
    def test_exit_then_recover(self):
        binary = os.environ.get("WB_TEST_BRIDGE_BIN")
        binaries = [binary] if binary else pool._bridge_binary_candidates()
        if not binaries:
            self.skipTest("build wb-tls-bridge first")
        def route(_):
            return pool._resolve_tls_route("https", "example.test")["route"]

        with patch.dict(os.environ, WB_TLS_FINGERPRINT="auto", WB_BRIDGE_RECOVERY="1",
                        WB_TLS_BRIDGE="", WB_CA_BUNDLE="", WB_UPSTREAM_KEEPALIVE="1"), \
                patch.object(pool, "_bridge_binary_candidates", return_value=binaries):
            pool._shutdown_tls_bridge()
            try:
                self.assertEqual(route(0), "bridge")
                first = pool._TLS_BRIDGE_PROCESS
                generation = pool.tls_status()["bridge_generation"]
                first.stdin.close()  # parent-watch EOF makes our child exit
                first.wait(timeout=6)
                self.assertEqual(route(0), "python")
                self.assertEqual(pool.tls_status()["last_fallback_reason"], "runtime_exited")
                self.assertEqual(route(0), "python")
                time.sleep(5.15)
                with ThreadPoolExecutor(8) as executor:
                    routes = list(executor.map(route, range(8)))
                self.assertIn("bridge", routes)
                self.assertEqual(route(0), "bridge")
                self.assertNotEqual(first.pid, pool._TLS_BRIDGE_PROCESS.pid)
                self.assertEqual(pool.tls_status()["recovery_attempts"], 1)
                self.assertGreater(pool.tls_status()["bridge_generation"], generation)
                # Lose the child after route selection but before CONNECT.
                args = ("https", "example.test", None)
                stale = pool._resolve_tls_route(*args)
                second = pool._TLS_BRIDGE_PROCESS
                second.stdin.close()
                second.wait(timeout=6)
                error = pool.TlsBridgeConnectError()
                fallback = pool._fallback_after_bridge_connect(stale, error, *args)
                self.assertEqual(fallback["route"], "python")
                self.assertGreater(pool.tls_status()["retry_in_seconds"], 0)
                with pool._TLS_BRIDGE_LOCK:
                    pool._recovery["at"] = time.monotonic()-1
                self.assertEqual(route(0), "bridge")
                replacement = pool._TLS_BRIDGE_PROCESS
                self.assertIsNot(second, replacement)
                # Another request to the old generation fails late.
                pool._fallback_after_bridge_connect(stale, error, *args)
                self.assertIs(pool._TLS_BRIDGE_PROCESS, replacement)
                self.assertIsNone(replacement.poll())
                self.assertEqual(pool.tls_status()["bridge_state"], "ready")
            finally:
                pool._shutdown_tls_bridge()


if __name__ == "__main__":
    unittest.main()
