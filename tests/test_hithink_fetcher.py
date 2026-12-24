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
