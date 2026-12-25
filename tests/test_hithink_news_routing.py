# -*- coding: utf-8 -*-
"""Routing tests for the Hithink news channel (search + market review)."""

from __future__ import annotations

from concurrent.futures import CancelledError
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import src.services.hithink_news as hithink_news
from src.core.stock_execution_context import (
    StockCancellationToken,
    set_current_stock_cancellation,
)
from src.market_analyzer import MarketAnalyzer
from src.search_service import SearchResponse, SearchResult, SearchService

CN_TZ = timezone(timedelta(hours=8))


def _today_cn() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d")


def _enabled_config(**overrides):
    values = {"hithink_api_key": "sk-fuyao-test", "hithink_news_enabled": True}
    values.update(overrides)
    return SimpleNamespace(**values)


def _news_item(day, title="新闻", source="媒体A"):
    return {
        "title": title,
        "summary": "摘要",
        "source": source,
        "published_date": day,
        "url": "https://n/1",
    }


class _FakeNewsFetcher:
    def __init__(self, news=None, notices=None, news_error=None, notice_error=None):
        self.news = news or []
        self.notices = notices or []
        self.news_error = news_error
        self.notice_error = notice_error
        self.calls = []

    def get_stock_news_items(self, stock_code, *, max_items=20, window_days=7):
        self.calls.append(("news", stock_code, max_items, window_days))
        if self.news_error:
            raise self.news_error
        return list(self.news)

    def get_stock_notice_items(self, stock_code, *, max_items=10, window_days=30):
        self.calls.append(("notice", stock_code, max_items, window_days))
        if self.notice_error:
            raise self.notice_error
        return list(self.notices)


class TestAvailability:
    def test_requires_key_and_enabled_flag(self):
        assert hithink_news.hithink_news_available(_enabled_config()) is True
        assert (
            hithink_news.hithink_news_available(
                _enabled_config(hithink_news_enabled=False)
            )
            is False
        )
        assert (
            hithink_news.hithink_news_available(_enabled_config(hithink_api_key=None))
            is False
        )
        assert (
            hithink_news.hithink_news_available(_enabled_config(hithink_api_key=""))
            is False
        )

    def test_is_hithink_stock_code_gates_a_share_stocks(self):
        assert hithink_news.is_hithink_stock_code("600519") is True
        assert hithink_news.is_hithink_stock_code("300750") is True
        assert hithink_news.is_hithink_stock_code("920002") is True
        assert hithink_news.is_hithink_stock_code("market") is False
        assert hithink_news.is_hithink_stock_code("AAPL") is False
        assert hithink_news.is_hithink_stock_code("hk00700") is False
        assert hithink_news.is_hithink_stock_code("510300") is False
        assert hithink_news.is_hithink_stock_code("") is False


class TestFetchStockNewsResponse:
    def test_merges_news_then_notices_into_hithink_response(self):
        fetcher = _FakeNewsFetcher(
            news=[_news_item(_today_cn())],
            notices=[
                {
                    "title": "公告",
                    "summary": "",
                    "source": "同花顺公告",
                    "published_date": _today_cn(),
                    "url": "http://n/2",
                }
            ],
        )
        with patch.object(
            hithink_news, "get_hithink_news_fetcher", return_value=fetcher
        ):
            response = hithink_news.fetch_stock_news_response(
                "600519",
                query="q",
                max_items=20,
                notice_limit=5,
                window_days=7,
                config=_enabled_config(),
            )

        assert response is not None
        assert response.provider == "hithink"
        assert [item.title for item in response.results] == ["新闻", "公告"]
        assert response.results[0].source == "媒体A"
        assert response.results[1].source == "同花顺公告"
        assert response.query == "q"

    def test_empty_timeline_source_falls_back_to_provider_label(self):
        fetcher = _FakeNewsFetcher(news=[_news_item(_today_cn(), source="")])
        with patch.object(
            hithink_news, "get_hithink_news_fetcher", return_value=fetcher
        ):
            response = hithink_news.fetch_stock_news_response(
                "600519", query="q", config=_enabled_config()
            )

        assert response.results[0].source == "同花顺资讯"

    def test_notice_failure_degrades_to_timeline_only(self):
        fetcher = _FakeNewsFetcher(
            news=[_news_item(_today_cn())],
            notice_error=RuntimeError("boom"),
        )
        with patch.object(
            hithink_news, "get_hithink_news_fetcher", return_value=fetcher
        ):
            response = hithink_news.fetch_stock_news_response(
                "600519", query="q", config=_enabled_config()
            )

        assert response is not None
        assert [item.title for item in response.results] == ["新闻"]

    def test_all_failures_return_none(self):
        fetcher = _FakeNewsFetcher(news_error=RuntimeError("boom"))
        with patch.object(
            hithink_news, "get_hithink_news_fetcher", return_value=fetcher
        ):
            response = hithink_news.fetch_stock_news_response(
                "600519", query="q", config=_enabled_config()
            )

        assert response is None

    def test_disabled_returns_none_without_fetcher(self):
        response = hithink_news.fetch_stock_news_response(
            "600519",
            query="q",
            config=_enabled_config(hithink_news_enabled=False),
        )
        assert response is None

    def test_unconfigured_returns_none_without_fetcher(self):
        response = hithink_news.fetch_stock_news_response(
            "600519",
            query="q",
            config=_enabled_config(hithink_api_key=None),
        )
        assert response is None


def _service() -> SearchService:
    return SearchService(
        bocha_keys=[],
        tavily_keys=[],
        anspire_keys=[],
        brave_keys=[],
        serpapi_keys=[],
        minimax_keys=[],
    )


class TestSearchStockNewsHithinkBranch:
    def test_a_share_hit_returns_hithink_and_skips_engines(self, monkeypatch):
        service = _service()
        response = SearchResponse(
            query="q",
            provider="hithink",
            results=[
                SearchResult(
                    title="新闻",
                    snippet="s",
                    url="u",
                    source="媒体A",
                    published_date=_today_cn(),
                )
            ],
        )
        engine_calls = []

        def fake_engine_search(*args, **kwargs):
            engine_calls.append(1)
            return SearchResponse(query="q", results=[], provider="FakeEngine")

        engine = SimpleNamespace(
            name="FakeEngine", is_available=True, search=fake_engine_search
        )
        service._providers = [engine]
        monkeypatch.setattr(
            hithink_news, "hithink_news_available", lambda config=None: True
        )
        monkeypatch.setattr(
            hithink_news,
            "fetch_stock_news_response",
            lambda code, *, query, max_items, notice_limit, window_days, config=None: response,
        )

        result = service.search_stock_news("600519", "贵州茅台", max_results=5)

        assert result.provider == "hithink"
        assert result.results[0].title == "新闻"
        assert engine_calls == []  # web engines never invoked

    def test_hithink_error_falls_through_to_engine_chain(self, monkeypatch):
        service = _service()
        service._providers = []

        def boom(code, *, query, max_items, notice_limit, window_days, config=None):
            raise RuntimeError("hithink down")

        monkeypatch.setattr(
            hithink_news, "hithink_news_available", lambda config=None: True
        )
        monkeypatch.setattr(hithink_news, "fetch_stock_news_response", boom)

        result = service.search_stock_news("600519", "贵州茅台", max_results=5)

        assert result.provider == "None"  # engine chain ran to its own end
        assert result.success is False

    def test_empty_hithink_result_falls_through(self, monkeypatch):
        service = _service()
        service._providers = []
        monkeypatch.setattr(
            hithink_news, "hithink_news_available", lambda config=None: True
        )
        monkeypatch.setattr(
            hithink_news,
            "fetch_stock_news_response",
            lambda code, *, query, max_items, notice_limit, window_days, config=None: None,
        )

        result = service.search_stock_news("600519", "贵州茅台", max_results=5)

        assert result.provider == "None"

    def test_non_a_share_skips_hithink_entirely(self, monkeypatch):
        service = _service()
        calls = []
        monkeypatch.setattr(
            hithink_news, "hithink_news_available", lambda config=None: True
        )
        monkeypatch.setattr(
            hithink_news,
            "fetch_stock_news_response",
            lambda code, *, query, max_items, notice_limit, window_days, config=None:
                calls.append(code) or None,
        )

        service.search_stock_news("AAPL", "Apple", max_results=5)
        service.search_stock_news("market", "大盘", max_results=3)
        service.search_stock_news("", "上证50", max_results=3)

        assert calls == []  # real is_hithink_stock_code gates all three out

    def test_disabled_news_skips_branch(self, monkeypatch):
        service = _service()
        calls = []
        monkeypatch.setattr(
            hithink_news, "hithink_news_available", lambda config=None: False
        )
        monkeypatch.setattr(
            hithink_news,
            "fetch_stock_news_response",
            lambda code, *, query, max_items, notice_limit, window_days, config=None:
                calls.append(code) or None,
        )

        service.search_stock_news("600519", "贵州茅台", max_results=5)

        assert calls == []

    def test_window_filtered_out_falls_through(self, monkeypatch):
        service = _service()
        service._providers = []
        stale_response = SearchResponse(
            query="q",
            provider="hithink",
            results=[
                SearchResult(
                    title="stale",
                    snippet="s",
                    url="u",
                    source="媒体A",
                    published_date="2020-01-01",
                )
            ],
        )
        monkeypatch.setattr(
            hithink_news, "hithink_news_available", lambda config=None: True
        )
        monkeypatch.setattr(
            hithink_news,
            "fetch_stock_news_response",
            lambda code, *, query, max_items, notice_limit, window_days, config=None: stale_response,
        )

        result = service.search_stock_news("600519", "贵州茅台", max_results=5)

        assert result.provider == "None"  # date window dropped the stale item

    def test_hithink_hit_is_cached(self, monkeypatch):
        service = _service()
        response = SearchResponse(
            query="q",
            provider="hithink",
            results=[
                SearchResult(
                    title="新闻",
                    snippet="s",
                    url="u",
                    source="媒体A",
                    published_date=_today_cn(),
                )
            ],
        )
        monkeypatch.setattr(
            hithink_news, "hithink_news_available", lambda config=None: True
        )
        fetch_calls = []

        def fake_fetch(code, *, query, max_items, notice_limit, window_days, config=None):
            fetch_calls.append(code)
            return response

        monkeypatch.setattr(hithink_news, "fetch_stock_news_response", fake_fetch)

        first = service.search_stock_news("600519", "贵州茅台", max_results=5)
        second = service.search_stock_news("600519", "贵州茅台", max_results=5)

        assert first.provider == "hithink"
        assert second.provider == "hithink"  # served from cache
        assert fetch_calls == ["600519"]  # adapter called only once

    def test_hithink_hit_releases_cache_fill_reservation(self, monkeypatch):
        service = _service()
        response = SearchResponse(
            query="q",
            provider="hithink",
            results=[
                SearchResult(
                    title="新闻",
                    snippet="s",
                    url="u",
                    source="媒体A",
                    published_date=_today_cn(),
                )
            ],
        )
        monkeypatch.setattr(
            hithink_news, "hithink_news_available", lambda config=None: True
        )
        monkeypatch.setattr(
            hithink_news,
            "fetch_stock_news_response",
            lambda code, *, query, max_items, notice_limit, window_days, config=None: response,
        )

        service.search_stock_news("600519", "贵州茅台", max_results=5)

        # Reservation holder must release its inflight event on the early
        # return, otherwise later calls wait on a dead event forever.
        inflight = getattr(service, "_cache_inflight", None)
        assert inflight is not None, "reservation map not found"
        assert not any(key for key in inflight if "600519" in str(key))

    def test_cancellation_during_hithink_branch_releases_reservation(self, monkeypatch):
        service = _service()
        token = StockCancellationToken()
        previous = set_current_stock_cancellation(token)
        try:
            def gate_then_cancel(config=None):
                token.request_cancel()
                return True

            def unexpected_fetch(*args, **kwargs):
                raise AssertionError("fetch must not be reached when cancelled")

            monkeypatch.setattr(hithink_news, "hithink_news_available", gate_then_cancel)
            monkeypatch.setattr(hithink_news, "fetch_stock_news_response", unexpected_fetch)

            with pytest.raises(CancelledError):
                service.search_stock_news("600519", "贵州茅台", max_results=5)

            inflight = getattr(service, "_cache_inflight", None)
            assert inflight is not None
            assert not any("600519" in str(key) for key in inflight)
        finally:
            set_current_stock_cancellation(previous)

    def test_post_fetch_chain_error_falls_through(self, monkeypatch):
        service = _service()
        service._providers = []
        response = SearchResponse(
            query="q",
            provider="hithink",
            results=[
                SearchResult(
                    title="新闻",
                    snippet="s",
                    url="u",
                    source="媒体A",
                    published_date=_today_cn(),
                )
            ],
        )
        monkeypatch.setattr(
            hithink_news, "hithink_news_available", lambda config=None: True
        )
        monkeypatch.setattr(
            hithink_news,
            "fetch_stock_news_response",
            lambda code, *, query, max_items, notice_limit, window_days, config=None: response,
        )

        def boom(*args, **kwargs):
            raise RuntimeError("filter crash")

        monkeypatch.setattr(
            SearchService, "_filter_news_response", boom, raising=False
        )

        result = service.search_stock_news("600519", "贵州茅台", max_results=5)

        assert result.provider == "None"  # branch degraded, engine chain ran to its end
        inflight = getattr(service, "_cache_inflight", None)
        if inflight is not None:
            assert not any(key for key in inflight if "600519" in str(key))


class TestFetchFlashNewsResults:
    def test_converts_flash_items_to_search_results(self):
        fetcher = SimpleNamespace(
            get_flash_news_items=lambda **kw: [
                {
                    "title": "快讯A",
                    "summary": "s",
                    "source": "同花顺快讯",
                    "published_date": _today_cn(),
                    "url": "https://f/1",
                }
            ]
        )
        with patch.object(
            hithink_news, "get_hithink_news_fetcher", return_value=fetcher
        ):
            results = hithink_news.fetch_flash_news_results(
                max_items=20, window_hours=24, config=_enabled_config()
            )

        assert len(results) == 1
        assert results[0].title == "快讯A"
        assert results[0].source == "同花顺快讯"

    def test_failure_returns_empty_list(self):
        def boom(**kwargs):
            raise RuntimeError("flash down")

        fetcher = SimpleNamespace(get_flash_news_items=boom)
        with patch.object(
            hithink_news, "get_hithink_news_fetcher", return_value=fetcher
        ):
            assert (
                hithink_news.fetch_flash_news_results(config=_enabled_config()) == []
            )

    def test_disabled_returns_empty_list(self):
        assert (
            hithink_news.fetch_flash_news_results(
                config=_enabled_config(hithink_news_enabled=False)
            )
            == []
        )


def _market_stub(result_titles=("web market news",)):
    web_results = [
        SearchResult(title=title, snippet="s", url="u", source="web")
        for title in result_titles
    ]

    class _Stub:
        is_available = True

        def search_stock_news(self, *args, **kwargs):
            return SearchResponse(query="q", results=web_results, provider="FakeEngine")

    return _Stub()


class TestMarketReviewFlashPrepend:
    def test_cn_market_review_prepends_flash_news(self, monkeypatch):
        analyzer = MarketAnalyzer(
            search_service=_market_stub(),
            analyzer=None,
            region="cn",
            config=_enabled_config(),
        )
        flash = SearchResult(
            title="快讯A", snippet="s", url="u", source="同花顺快讯"
        )
        monkeypatch.setattr(
            hithink_news, "fetch_flash_news_results", lambda **kwargs: [flash]
        )

        news = analyzer.search_market_news()

        assert news[0].title == "快讯A"  # flash first
        assert news[1].title == "web market news"

    def test_non_cn_region_skips_flash(self, monkeypatch):
        analyzer = MarketAnalyzer(
            search_service=_market_stub(),
            analyzer=None,
            region="us",
            config=_enabled_config(),
        )

        # Leak-detecting stub: returns a flash item instead of raising, so the
        # production `except Exception` cannot neutralize this check. If the
        # `if self.region == "cn":` gate is removed, the flash item leaks into
        # the returned news and the assertion below fails.
        flash = SearchResult(
            title="快讯A",
            snippet="s",
            url="https://f/1",
            source="同花顺快讯",
            published_date=_today_cn(),
        )
        monkeypatch.setattr(
            hithink_news, "fetch_flash_news_results", lambda **kwargs: [flash]
        )

        news = analyzer.search_market_news()

        # Flash news must not leak into non-cn regions; only web results remain.
        # (cn/us profiles carry 3 news queries, so expect one result each.)
        assert not any(
            item.source == "同花顺快讯" for item in news
        ), "flash leaked into non-cn region"
        assert [item.title for item in news] == ["web market news"] * 3

    def test_flash_failure_keeps_web_news(self, monkeypatch):
        analyzer = MarketAnalyzer(
            search_service=_market_stub(),
            analyzer=None,
            region="cn",
            config=_enabled_config(),
        )
        monkeypatch.setattr(
            hithink_news, "fetch_flash_news_results", lambda **kwargs: []
        )

        news = analyzer.search_market_news()

        # Empty flash keeps the web results only (3 queries -> 3 results).
        assert [item.title for item in news] == ["web market news"] * 3

    def test_no_search_service_returns_empty_without_flash(self, monkeypatch):
        analyzer = MarketAnalyzer(
            search_service=None,
            analyzer=None,
            region="cn",
            config=_enabled_config(),
        )
        monkeypatch.setattr(
            hithink_news, "fetch_flash_news_results", lambda **kwargs: []
        )

        assert analyzer.search_market_news() == []


if __name__ == "__main__":
    import unittest

    unittest.main()
