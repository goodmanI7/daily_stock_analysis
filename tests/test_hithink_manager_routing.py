# -*- coding: utf-8 -*-
"""Manager-level routing tests for the Hithink integration."""

from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from data_provider.base import DataFetcherManager
from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote


class _FakeHithinkFetcher:
    name = "HithinkFetcher"
    priority = 6

    def __init__(self):
        self.quote_calls = []

    def _is_available(self):
        return True

    def get_realtime_quote(self, stock_code):
        self.quote_calls.append(stock_code)
        return UnifiedRealtimeQuote(
            code="600519",
            name="",
            price=1524.42,
            change_pct=-0.74,
            source=RealtimeSource.HITHINK,
        )


class TestHithinkManagerRouting(unittest.TestCase):
    def test_hithink_in_daily_market_support_for_cn_only(self):
        self.assertEqual(
            DataFetcherManager._DAILY_MARKET_FETCHER_SUPPORT.get("HithinkFetcher"),
            {"cn"},
        )

    def test_daily_routing_keeps_hithink_for_cn_and_drops_other_markets(self):
        from data_provider.hithink_fetcher import HithinkFetcher

        fetcher = HithinkFetcher(api_key="test-key")
        cn_kept = DataFetcherManager._filter_daily_fetchers_for_market([fetcher], "cn")
        us_kept = DataFetcherManager._filter_daily_fetchers_for_market([fetcher], "us")
        hk_kept = DataFetcherManager._filter_daily_fetchers_for_market([fetcher], "hk")

        self.assertEqual([f.name for f in cn_kept], ["HithinkFetcher"])
        self.assertEqual(us_kept, [])
        self.assertEqual(hk_kept, [])

    def test_realtime_priority_hithink_routes_to_hithink_fetcher(self):
        fetcher = _FakeHithinkFetcher()
        manager = DataFetcherManager(fetchers=[fetcher])
        config = SimpleNamespace(
            enable_realtime_quote=True,
            realtime_source_priority="tencent,hithink",
            realtime_cache_ttl=600,
        )

        with patch("src.config.get_config", return_value=config):
            quote = manager.get_realtime_quote("600519")

        self.assertEqual(quote.source, RealtimeSource.HITHINK)
        self.assertEqual(fetcher.quote_calls, ["600519"])

    def test_realtime_chain_without_hithink_never_calls_it(self):
        fetcher = _FakeHithinkFetcher()
        manager = DataFetcherManager(fetchers=[fetcher])
        config = SimpleNamespace(
            enable_realtime_quote=True,
            realtime_source_priority="tencent,akshare_sina,efinance,akshare_em",
            realtime_cache_ttl=600,
        )

        with patch("src.config.get_config", return_value=config):
            quote = manager.get_realtime_quote("600519")

        self.assertIsNone(quote)
        self.assertEqual(fetcher.quote_calls, [])

    def test_hithink_registered_in_notification_and_capability_sources(self):
        from src.services.data_capability_service import _CN_REALTIME_SOURCES

        self.assertIn("hithink", _CN_REALTIME_SOURCES)

        from src.notification import NotificationService

        self.assertIn("hithink", NotificationService._SOURCE_DISPLAY_NAMES)


if __name__ == "__main__":
    unittest.main()
