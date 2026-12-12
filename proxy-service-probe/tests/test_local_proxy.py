# -*- coding: utf-8 -*-
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from core import gist as gist_mod
from core.local_proxy import (
    COMMON_LOCAL_PROXY_PORTS,
    clear_proxy_cache,
    normalize_proxy_url,
    resolve_local_proxy,
)


class TestLocalProxyResolution(unittest.TestCase):

    def setUp(self):
        clear_proxy_cache()

    def test_direct_keywords_disable_proxy(self):
        for val in ("direct", "NONE", "off", "false", "  Direct  "):
            with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7897"}, clear=True):
                with patch("urllib.request.getproxies", return_value={"http": "http://127.0.0.1:7897"}):
                    self.assertIsNone(
                        resolve_local_proxy(val, probe_fn=lambda h, p: True),
                        f"expected None for {val!r}",
                    )

    def test_explicit_reachable_loopback_proxy_is_kept(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch("urllib.request.getproxies", return_value={}):
                res = resolve_local_proxy(
                    "http://127.0.0.1:8888",
                    probe_fn=lambda h, p: (h, p) == ("127.0.0.1", 8888),
                )
                self.assertEqual(res, "http://127.0.0.1:8888")

    def test_explicit_unreachable_loopback_falls_back_to_system_or_common(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch("urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7897"}):
                res = resolve_local_proxy(
                    "http://127.0.0.1:3067",
                    probe_fn=lambda h, p: p == 7897,
                )
                self.assertEqual(res, "http://127.0.0.1:7897")

    def test_remote_non_loopback_proxy_used_without_local_probe(self):
        probe_calls = []

        def fake_probe(h, p):
            probe_calls.append((h, p))
            return False

        res = resolve_local_proxy("http://proxy.internal:8080", probe_fn=fake_probe)
        self.assertEqual(res, "http://proxy.internal:8080")
        self.assertEqual(probe_calls, [])

    def test_auto_priority_env_over_system_over_common(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "127.0.0.1:10809"}, clear=True):
            with patch("urllib.request.getproxies", return_value={"http": "http://127.0.0.1:7897"}):
                res = resolve_local_proxy("auto", probe_fn=lambda h, p: p in (10809, 7897, 7890))
                self.assertEqual(res, "http://127.0.0.1:10809")

        with patch.dict(os.environ, {}, clear=True):
            with patch("urllib.request.getproxies", return_value={"http": "http://127.0.0.1:7897"}):
                res = resolve_local_proxy("auto", probe_fn=lambda h, p: p in (7897, 7890))
                self.assertEqual(res, "http://127.0.0.1:7897")

        with patch.dict(os.environ, {}, clear=True):
            with patch("urllib.request.getproxies", return_value={}):
                res = resolve_local_proxy("", probe_fn=lambda h, p: p == 7890)
                self.assertEqual(res, "http://127.0.0.1:7890")

    def test_auto_returns_none_when_no_ports_open(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch("urllib.request.getproxies", return_value={}):
                self.assertIsNone(resolve_local_proxy("auto", probe_fn=lambda h, p: False))
        self.assertIn(7897, COMMON_LOCAL_PROXY_PORTS)
        self.assertEqual(normalize_proxy_url("127.0.0.1:7897"), "http://127.0.0.1:7897")


class TestGistHttpProxyFallback(unittest.TestCase):

    @patch("core.gist.resolve_local_proxy", return_value="http://127.0.0.1:7897")
    @patch("core.gist.requests.Session")
    @patch("core.gist.requests.get", side_effect=OSError("proxy broken"))
    def test_gist_make_http_request_falls_back_to_direct(self, mock_get, mock_session_cls, mock_resolve):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp
        mock_session_cls.return_value = mock_session

        resp = gist_mod._make_http_request("https://gist.github.com/search?q=test", proxy_url="auto", timeout=5)
        self.assertIs(resp, mock_resp)
        mock_resolve.assert_called_once_with("auto")
        mock_get.assert_called_once()
        mock_session.get.assert_called_once()
        self.assertFalse(mock_session.trust_env)


if __name__ == "__main__":
    unittest.main()
