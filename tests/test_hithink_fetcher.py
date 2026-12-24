# -*- coding: utf-8 -*-
"""Offline tests for the Hithink (同花顺) Financial-API data provider."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from data_provider.base import DataFetchError, RateLimitError
from data_provider.hithink_fetcher import (
    _HithinkHttpClient,
    _to_thscode,
    HithinkFetcher,
)

CN_TZ = timezone(timedelta(hours=8))


def _cn_ms(day: str, *, end_of_day: bool = False) -> int:
    dt = datetime.strptime(day, "%Y-%m-%d")
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return int(dt.replace(tzinfo=CN_TZ).timestamp() * 1000)


def _ok(data):
    return {"code": 0, "message": "success", "data": data, "request_id": "req-1"}


def _err(code, message, request_id="req-err"):
    return {"code": code, "message": message, "data": None, "request_id": request_id}


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _RequestRecorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.calls.append(
            {"url": url, "params": params, "headers": headers, "timeout": timeout}
        )
        if not self.responses:
            raise AssertionError("unexpected extra HTTP call")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class TestThscodeMapping:
    @pytest.mark.parametrize("code,expected", [
        ("600519", "600519.SH"),
        ("sh600519", "600519.SH"),
        ("000001", "000001.SZ"),
        ("300750", "300750.SZ"),
        ("430047", "430047.BJ"),
        ("835185", "835185.BJ"),
        ("920002", "920002.BJ"),
    ])
    def test_stocks_map_to_exchange_suffixes(self, code, expected):
        assert _to_thscode(code) == expected

    @pytest.mark.parametrize("code", [
        "510300",    # SH ETF — a-share endpoints drop ETF thscodes silently
        "159915",    # SZ ETF
        "AAPL",      # US
        "hk00700",   # HK
        "00700",     # HK bare
        "jp7203",    # JP
        "",          # empty
        "60051",     # not 6 digits
    ])
    def test_unsupported_codes_are_rejected(self, code):
        assert _to_thscode(code) is None


class TestHithinkHttpClient:
    def _client(self):
        return _HithinkHttpClient(api_key="test-key")

    def test_get_returns_data_envelope_and_sends_api_key_header(self, monkeypatch):
        recorder = _RequestRecorder([_FakeResponse(_ok({"total": 0, "item": []}))])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        data = self._client().get("/api/a-share/prices/snapshot", {"thscodes": "600519.SH"})

        assert data == {"total": 0, "item": []}
        call = recorder.calls[0]
        assert call["url"] == "https://fuyao.aicubes.cn/api/a-share/prices/snapshot"
        assert call["headers"] == {"X-api-key": "test-key"}
        assert call["params"] == {"thscodes": "600519.SH"}
        assert call["timeout"] == 30.0

    def test_http_429_raises_rate_limit_error(self, monkeypatch):
        recorder = _RequestRecorder([_FakeResponse(_err(0, "rate limited"), status_code=429)])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        with pytest.raises(RateLimitError):
            self._client().get("/api/a-share/prices/snapshot")

    def test_http_500_raises_data_fetch_error(self, monkeypatch):
        recorder = _RequestRecorder([_FakeResponse({"message": "boom"}, status_code=500)])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        with pytest.raises(DataFetchError, match="HTTP 500"):
            self._client().get("/api/a-share/prices/snapshot")

    def test_envelope_code_nonzero_raises_with_request_id(self, monkeypatch):
        recorder = _RequestRecorder([_FakeResponse(_err(1003, "thscode invalid"))])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        with pytest.raises(DataFetchError, match="code=1003.*thscode invalid.*req-err"):
            self._client().get("/api/a-share/prices/historical")

    def test_missing_data_envelope_raises(self, monkeypatch):
        recorder = _RequestRecorder([_FakeResponse({"code": 0, "message": "success", "data": None})])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        with pytest.raises(DataFetchError, match="data envelope"):
            self._client().get("/api/meta/tickers/list")

    def test_connection_errors_retry_then_succeed(self, monkeypatch):
        import requests as _requests

        recorder = _RequestRecorder([
            _requests.ConnectionError("boom-1"),
            _requests.ConnectionError("boom-2"),
            _FakeResponse(_ok({"item": []})),
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)
        monkeypatch.setattr("time.sleep", lambda seconds: None)

        assert self._client().get("/api/a-share/prices/snapshot") == {"item": []}
        assert len(recorder.calls) == 3

    def test_connection_errors_exhausted_raise_data_fetch_error(self, monkeypatch):
        import requests as _requests

        recorder = _RequestRecorder([
            _requests.ConnectionError("boom-1"),
            _requests.ConnectionError("boom-2"),
            _requests.ConnectionError("boom-3"),
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)
        monkeypatch.setattr("time.sleep", lambda seconds: None)

        with pytest.raises(DataFetchError, match="boom-3"):
            self._client().get("/api/a-share/prices/snapshot")
        assert len(recorder.calls) == 3


class TestFetcherBasics:
    def test_missing_api_key_marks_fetcher_unavailable(self):
        assert HithinkFetcher(api_key="")._is_available() is False
        assert HithinkFetcher(api_key=None)._get_client() is None

    def test_default_priority_is_last_resort_fallback_position(self):
        assert HithinkFetcher(api_key="test-key").priority == 6

    def test_priority_and_adjust_normalization(self):
        fetcher = HithinkFetcher(api_key="test-key", priority=3, kline_adjust="none")
        assert fetcher.priority == 3
        assert fetcher.kline_adjust == "none"

    @pytest.mark.parametrize("invalid", [None, "bogus", ""])
    def test_invalid_adjust_falls_back_to_forward(self, invalid):
        assert HithinkFetcher(api_key="test-key", kline_adjust=invalid).kline_adjust == "forward"

    def test_invalid_priority_falls_back_to_default(self):
        assert HithinkFetcher(api_key="test-key", priority="not-a-number").priority == 6


def _kline_item(day: str, close: float, **overrides):
    item = {
        "date_ms": _cn_ms(day),
        "open_price": close - 1.0,
        "high_price": close + 2.0,
        "low_price": close - 2.0,
        "close_price": close,
        "volume": 1_000_000.0,
        "turnover": 1_500_000_000.0,
    }
    item.update(overrides)
    return item


def _kline_row(day: str, close: float, **overrides):
    """Canonical mapped row, matching what ``_fetch_raw_data`` produces."""
    row = {
        "date": day,
        "open": close - 1.0,
        "high": close + 2.0,
        "low": close - 2.0,
        "close": close,
        "volume": 1_000_000.0,
        "amount": 1_500_000_000.0,
    }
    row.update(overrides)
    return row


def _historical_payload(items):
    return {"timestamp": _cn_ms("2026-12-23"), "item": items}


class TestDailyKline:
    def _fetcher(self):
        return HithinkFetcher(api_key="test-key")

    def test_fetch_raw_data_sends_contract_params(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_ok(_historical_payload([
                _kline_item("2026-12-21", 1520.0),
                _kline_item("2026-12-22", 1530.0),
            ])))
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        raw = self._fetcher()._fetch_raw_data("600519", "2026-11-01", "2026-12-22")

        call = recorder.calls[0]
        assert call["url"] == "https://fuyao.aicubes.cn/api/a-share/prices/historical"
        assert call["params"] == {
            "thscode": "600519.SH",
            "interval": "1d",
            "start": _cn_ms("2026-11-01"),
            "end": _cn_ms("2026-12-22", end_of_day=True),
            "adjust": "forward",
        }
        assert list(raw.columns) == ["date", "open", "high", "low", "close", "volume", "amount"]
        assert raw.loc[0, "date"] == "2026-12-21"
        assert raw.loc[0, "close"] == 1520.0

    def test_fetch_raw_data_rejects_unsupported_codes(self):
        with pytest.raises(DataFetchError, match="A-share stocks only"):
            self._fetcher()._fetch_raw_data("510300", "2026-11-01", "2026-12-22")

    def test_fetch_raw_data_without_key_raises(self):
        with pytest.raises(DataFetchError, match="API key is not configured"):
            HithinkFetcher(api_key="")._fetch_raw_data("600519", "2026-11-01", "2026-12-22")

    def test_fetch_raw_data_skips_invalid_rows(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_ok(_historical_payload([
                {"date_ms": None, "close_price": 1.0},
                _kline_item("2026-12-22", 1530.0),
            ])))
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        raw = self._fetcher()._fetch_raw_data("600519", "2026-11-01", "2026-12-22")

        assert len(raw) == 1
        assert raw.loc[0, "date"] == "2026-12-22"

    def test_normalize_data_produces_standard_columns_and_attrs(self):
        raw = pd.DataFrame([
            _kline_row("2026-12-21", 1520.0),
            _kline_row("2026-12-22", 1530.0),
        ])

        df = self._fetcher()._normalize_data(raw, "600519")

        assert list(df.columns) == ["code", "date", "open", "high", "low", "close",
                                    "volume", "amount", "pct_chg"]
        assert df.loc[0, "code"] == "600519"
        assert df.loc[0, "pct_chg"] == 0.0
        assert round(df.loc[1, "pct_chg"], 2) == round((1530.0 / 1520.0 - 1) * 100, 2)
        assert df.attrs["price_adjustment"] == "forward"

    def test_normalize_data_marks_unadjusted_when_configured(self):
        raw = pd.DataFrame([_kline_row("2026-12-21", 1520.0)])
        fetcher = HithinkFetcher(api_key="test-key", kline_adjust="none")

        df = fetcher._normalize_data(raw, "600519")

        assert df.attrs["price_adjustment"] == "unadjusted"

    def test_fetch_then_normalize_round_trip(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_ok(_historical_payload([
                _kline_item("2026-12-21", 1520.0),
                _kline_item("2026-12-22", 1530.0),
            ])))
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        fetcher = self._fetcher()
        raw = fetcher._fetch_raw_data("600519", "2026-11-01", "2026-12-22")
        df = fetcher._normalize_data(raw, "600519")

        assert list(df.columns) == ["code", "date", "open", "high", "low", "close",
                                    "volume", "amount", "pct_chg"]
        assert df.loc[0, "pct_chg"] == 0.0
        assert df.loc[1, "pct_chg"] == round((1530.0 / 1520.0 - 1) * 100, 2)
        assert df.loc[0, "volume"] == 1_000_000.0
        assert df.loc[0, "amount"] == 1_500_000_000.0
        assert df.attrs["price_adjustment"] == "forward"

    def test_normalize_data_empty_input(self):
        df = self._fetcher()._normalize_data(pd.DataFrame(), "600519")

        assert df.empty
        assert "code" in df.columns and "pct_chg" in df.columns


def _snapshot_item(thscode="600519.SH", **overrides):
    item = {
        "thscode": thscode,
        "ticker": thscode.split(".")[0],
        "last_price": 1524.42,
        "price_change": -11.42,
        "price_change_ratio_pct": -0.743567,
        "open_price": 1529.57,
        "high_price": 1538.0,
        "low_price": 1519.0,
        "prev_price": 1535.84,
        "volume": 1120060,
        "turnover": 1713112700,
    }
    item.update(overrides)
    return item


def _snapshot_payload(items, timestamp_ms=1798085180000, total=None):
    return {
        "timestamp": timestamp_ms,
        "total": len(items) if total is None else total,
        "item": items,
    }


class TestRealtimeQuote:
    def _fetcher(self):
        return HithinkFetcher(api_key="test-key")

    def test_snapshot_maps_all_unified_quote_fields(self, monkeypatch):
        from data_provider.realtime_types import RealtimeSource

        recorder = _RequestRecorder([
            _FakeResponse(_ok(_snapshot_payload([_snapshot_item()])))
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        quote = self._fetcher().get_realtime_quote("600519")

        call = recorder.calls[0]
        assert call["url"] == "https://fuyao.aicubes.cn/api/a-share/prices/snapshot"
        assert call["params"] == {"thscodes": "600519.SH"}
        assert quote is not None
        assert quote.code == "600519"
        assert quote.source == RealtimeSource.HITHINK
        assert RealtimeSource.HITHINK.value == "hithink"
        assert quote.price == 1524.42
        assert quote.change_pct == -0.743567
        assert quote.change_amount == -11.42
        assert quote.open_price == 1529.57
        assert quote.high == 1538.0
        assert quote.low == 1519.0
        assert quote.pre_close == 1535.84
        assert quote.volume == 1120060
        assert quote.amount == 1713112700
        assert quote.provider_timestamp == (
            datetime.fromtimestamp(1798085180.0, tz=timezone.utc).isoformat()
        )
        # Snapshot payload carries no name/turnover-rate fields; they stay empty.
        assert quote.name == ""
        assert quote.turnover_rate is None

    def test_unsupported_code_returns_none_without_request(self, monkeypatch):
        recorder = _RequestRecorder([])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        assert self._fetcher().get_realtime_quote("510300") is None
        assert self._fetcher().get_realtime_quote("AAPL") is None
        assert recorder.calls == []

    def test_empty_item_returns_none(self, monkeypatch):
        # Upstream silently drops non-stock thscodes (verified live for ETFs).
        recorder = _RequestRecorder([
            _FakeResponse(_ok(_snapshot_payload([], total=0)))
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        assert self._fetcher().get_realtime_quote("600519") is None

    def test_api_failure_returns_none(self, monkeypatch):
        recorder = _RequestRecorder([_FakeResponse(_err(3001, "no data"))])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        assert self._fetcher().get_realtime_quote("600519") is None

    def test_missing_last_price_returns_none(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_ok(_snapshot_payload([_snapshot_item(last_price=None)])))
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        assert self._fetcher().get_realtime_quote("600519") is None

    def test_malformed_item_fails_open(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_ok(_snapshot_payload(["not-a-dict"])))
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        assert self._fetcher().get_realtime_quote("600519") is None


def _ticker_page(entries):
    return {"timestamp": 1798081228188, "item": entries}


def _ticker_entry(thscode, name):
    return {
        "thscode": thscode,
        "ticker": thscode.split(".")[0],
        "name": name,
        "exchange": thscode.split(".")[1],
        "asset_type": "a-share",
        "currency": "CNY",
        "list_date": None,
        "end_date": None,
        "last_trade_date": None,
        "last_delivery_date": None,
    }


class TestStockNames:
    def _pages(self, monkeypatch, pages, page_size):
        import data_provider.hithink_fetcher as hf

        responses = [_FakeResponse(_ok(_ticker_page(entries))) for entries in pages]
        recorder = _RequestRecorder(responses)
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)
        monkeypatch.setattr(hf, "_TICKERS_PAGE_SIZE", page_size)
        return recorder

    def test_get_stock_name_paginates_until_short_page(self, monkeypatch):
        pages = [
            [_ticker_entry("600000.SH", "浦发银行"), _ticker_entry("600519.SH", "贵州茅台")],
            [_ticker_entry("920002.BJ", "万泰股份")],
        ]
        recorder = self._pages(monkeypatch, pages, page_size=2)
        fetcher = HithinkFetcher(api_key="test-key")

        assert fetcher.get_stock_name("600519") == "贵州茅台"
        assert fetcher.get_stock_name("sh600000") == "浦发银行"
        assert fetcher.get_stock_name("920002") == "万泰股份"

        assert len(recorder.calls) == 2
        first, second = recorder.calls
        assert first["params"] == {"asset_type": "a-share", "limit": 2, "offset": 0}
        assert second["params"] == {"asset_type": "a-share", "limit": 2, "offset": 2}

    def test_name_map_is_cached_within_ttl(self, monkeypatch):
        pages = [[_ticker_entry("600519.SH", "贵州茅台")]]
        recorder = self._pages(monkeypatch, pages, page_size=10)
        fetcher = HithinkFetcher(api_key="test-key")

        assert fetcher.get_stock_name("600519") == "贵州茅台"
        assert fetcher.get_stock_name("600519") == "贵州茅台"
        assert len(recorder.calls) == 1  # second lookup served from cache

    def test_unknown_code_returns_none(self, monkeypatch):
        pages = [[_ticker_entry("600519.SH", "贵州茅台")]]
        self._pages(monkeypatch, pages, page_size=10)
        fetcher = HithinkFetcher(api_key="test-key")

        assert fetcher.get_stock_name("300999") is None

    def test_fetch_failure_keeps_previous_cache_and_returns_none_when_empty(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_err(1003, "bad asset type")),
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)
        fetcher = HithinkFetcher(api_key="test-key")

        assert fetcher.get_stock_name("600519") is None

    def test_fetch_failure_keeps_previous_cache(self, monkeypatch):
        pages = [[_ticker_entry("600519.SH", "贵州茅台")]]
        recorder = self._pages(monkeypatch, pages, page_size=10)
        fetcher = HithinkFetcher(api_key="test-key")
        assert fetcher.get_stock_name("600519") == "贵州茅台"

        # Force TTL expiry so the next lookup attempts a full re-pull.
        fetcher._name_cache_loaded_at = 0.0
        recorder.responses.append(_FakeResponse(_err(1003, "bad asset type")))

        assert fetcher.get_stock_name("600519") == "贵州茅台"
        assert len(recorder.calls) == 2  # exactly one additional (failed) call

    def test_failure_throttle_prevents_refetch_storm(self, monkeypatch):
        pages = [[_ticker_entry("600519.SH", "贵州茅台")]]
        recorder = self._pages(monkeypatch, pages, page_size=10)
        fetcher = HithinkFetcher(api_key="test-key")
        assert fetcher.get_stock_name("600519") == "贵州茅台"

        # Force TTL expiry; the re-pull fails and starts the throttle window.
        fetcher._name_cache_loaded_at = 0.0
        recorder.responses.append(_FakeResponse(_err(1003, "bad asset type")))
        assert fetcher.get_stock_name("600519") == "贵州茅台"

        # Within the throttle window no HTTP call may happen: the recorder has
        # no responses left, so any extra call raises "unexpected extra HTTP call".
        assert fetcher.get_stock_name("600519") == "贵州茅台"
        assert fetcher.get_stock_name("920002") is None
        assert len(recorder.calls) == 2

    def test_ticker_key_normalized(self, monkeypatch):
        entry = _ticker_entry("600519.SH", "贵州茅台")
        entry["ticker"] = "600519.SH"  # upstream ticker arrives suffixed
        self._pages(monkeypatch, [[entry]], page_size=10)
        fetcher = HithinkFetcher(api_key="test-key")

        assert fetcher.get_stock_name("600519") == "贵州茅台"
        assert fetcher.get_stock_name("sh600519") == "贵州茅台"

    def test_get_stock_list_returns_code_name_frame(self, monkeypatch):
        pages = [
            [
                _ticker_entry("600000.SH", "浦发银行"),
                _ticker_entry("600519.SH", "贵州茅台"),
            ]
        ]
        self._pages(monkeypatch, pages, page_size=10)
        fetcher = HithinkFetcher(api_key="test-key")

        df = fetcher.get_stock_list()

        assert list(df.columns) == ["code", "name", "industry", "area", "market"]
        assert len(df) == 2
        assert df.loc[0, "code"] == "600000"
        assert df.loc[0, "name"] == "浦发银行"

    def test_get_stock_list_failure_returns_empty_frame(self, monkeypatch):
        recorder = _RequestRecorder([_FakeResponse(_err(3001, "no data"))])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)
        fetcher = HithinkFetcher(api_key="test-key")

        df = fetcher.get_stock_list()

        assert df.empty
        assert list(df.columns) == ["code", "name", "industry", "area", "market"]
