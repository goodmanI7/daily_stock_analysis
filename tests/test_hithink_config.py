# -*- coding: utf-8 -*-
"""Config-layer tests for the Hithink Financial-API provider."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from src.config import Config


class TestHithinkConfig(unittest.TestCase):
    def tearDown(self):
        Config.reset_instance()

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    @patch.object(Config, "_parse_stock_email_groups", return_value=[])
    def test_env_parsing_defaults(
        self, _mock_parse_stock_email_groups, _mock_parse_litellm_yaml, _mock_setup_env
    ):
        with patch.dict(os.environ, {}, clear=True):
            config = Config._load_from_env()

        self.assertIsNone(config.hithink_api_key)
        self.assertEqual(config.hithink_priority, 6)
        self.assertEqual(config.hithink_kline_adjust, "forward")
        self.assertTrue(config.hithink_news_enabled)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    @patch.object(Config, "_parse_stock_email_groups", return_value=[])
    def test_env_parsing_explicit_values(
        self, _mock_parse_stock_email_groups, _mock_parse_litellm_yaml, _mock_setup_env
    ):
        env = {
            "HITHINK_FINANCE_API_KEY": "sk-fuyao-test",
            "HITHINK_PRIORITY": "1",
            "HITHINK_KLINE_ADJUST": "none",
            "HITHINK_NEWS_ENABLED": "false",
        }
        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.hithink_api_key, "sk-fuyao-test")
        self.assertEqual(config.hithink_priority, 1)
        self.assertEqual(config.hithink_kline_adjust, "none")
        self.assertFalse(config.hithink_news_enabled)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    @patch.object(Config, "_parse_stock_email_groups", return_value=[])
    def test_news_enabled_bool_parsing(
        self, _mock_parse_stock_email_groups, _mock_parse_litellm_yaml, _mock_setup_env
    ):
        env = {"HITHINK_NEWS_ENABLED": "0"}
        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()
        self.assertFalse(config.hithink_news_enabled)

        env = {"HITHINK_NEWS_ENABLED": "bogus"}
        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()
        self.assertTrue(config.hithink_news_enabled)

    def test_invalid_adjust_falls_back_to_forward(self):
        from src.config import normalize_hithink_kline_adjust

        self.assertEqual(normalize_hithink_kline_adjust("bogus"), "forward")
        self.assertEqual(normalize_hithink_kline_adjust(None), "forward")
        self.assertEqual(normalize_hithink_kline_adjust("BACKWARD"), "backward")

    def test_hithink_key_appends_realtime_fallback_position(self):
        from src.config import Config

        env = {"HITHINK_FINANCE_API_KEY": "sk-fuyao-test"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                Config._resolve_realtime_source_priority(),
                "tencent,akshare_sina,efinance,akshare_em,hithink",
            )

    def test_hithink_appends_after_existing_paid_injections(self):
        from src.config import Config

        env = {
            "HITHINK_FINANCE_API_KEY": "sk-fuyao-test",
            "TICKPLUS_API_KEY": "tp-test",
            "TUSHARE_TOKEN": "ts-test",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                Config._resolve_realtime_source_priority(),
                "tickplus,tushare,tencent,akshare_sina,efinance,akshare_em,hithink",
            )

    def test_explicit_priority_overrides_auto_injection(self):
        from src.config import Config

        env = {
            "HITHINK_FINANCE_API_KEY": "sk-fuyao-test",
            "REALTIME_SOURCE_PRIORITY": "tencent,akshare_sina",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                Config._resolve_realtime_source_priority(),
                "tencent,akshare_sina",
            )

    def test_no_key_leaves_default_priority_unchanged(self):
        from src.config import Config

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                Config._resolve_realtime_source_priority(),
                "tencent,akshare_sina,efinance,akshare_em",
            )

    def test_explicit_hithink_not_duplicated(self):
        from src.config import Config

        env = {
            "HITHINK_FINANCE_API_KEY": "sk-fuyao-test",
            "REALTIME_SOURCE_PRIORITY": "hithink,tencent",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                Config._resolve_realtime_source_priority(),
                "hithink,tencent",
            )


if __name__ == "__main__":
    unittest.main()
