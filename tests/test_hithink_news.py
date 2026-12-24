# -*- coding: utf-8 -*-
"""Offline tests for HithinkFetcher news/notices/flash endpoints."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

from data_provider.base import DataFetchError, RateLimitError
from data_provider.hithink_fetcher import HithinkFetcher

CN_TZ = timezone(timedelta(hours=8))


def _cn_ms(day: str, *, hour: int = 12) -> int:
    dt = datetime.strptime(day, "%Y-%m-%d").replace(hour=hour)
    return int(dt.replace(tzinfo=CN_TZ).timestamp() * 1000)


def _today_cn() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d")


def _days_ago_cn(days: int) -> str:
    return (datetime.now(CN_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")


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


def _fetcher():
    return HithinkFetcher(api_key="test-key")


class TestGetStockNewsItems:
    def test_first_page_items_normalized_newest_first(self, monkeypatch):
        today = _today_cn()
        yesterday = _days_ago_cn(1)
        recorder = _RequestRecorder([
            _FakeResponse(_ok({
                "items": [
                    {"id": "1", "type": 1, "title": " News A ", "author": "",
                     "source": " 媒体A ", "summary": " 摘要 ",
                     "publish_time_ms": _cn_ms(today), "jump_url": "https://n/1",
                     "pic_url": ""},
                    {"id": "2", "type": 1, "title": "News B", "author": None,
                     "source": None, "summary": None,
                     "publish_time_ms": _cn_ms(yesterday), "jump_url": "https://n/2",
                     "pic_url": None},
                ],
                "has_more": False, "offset": "cur",
            })),
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        items = _fetcher().get_stock_news_items("600519", max_items=10, window_days=7)

        assert [item["title"] for item in items] == ["News A", "News B"]
        assert items[0]["published_date"] == today
        assert items[0]["source"] == "媒体A"
        assert items[0]["url"] == "https://n/1"
        assert items[1]["published_date"] == yesterday
        call = recorder.calls[0]
        assert call["url"] == "https://fuyao.aicubes.cn/api/news/stock/timeline-list"
        assert call["params"]["thscode"] == "600519.SH"
        assert call["params"]["offset"] == "first"
        assert call["params"]["size"] == 50

    def test_paginates_with_echoed_cursor_and_dedupes_across_pages(self, monkeypatch):
        today_ms = _cn_ms(_today_cn())
        old_ms = _cn_ms(_days_ago_cn(30))
        recorder = _RequestRecorder([
            _FakeResponse(_ok({
                "items": [
                    {"id": "1", "title": "recent", "source": "S",
                     "publish_time_ms": today_ms, "jump_url": "u"},
                ],
                "has_more": True, "offset": "cur-1",
            })),
            _FakeResponse(_ok({
                "items": [
                    {"id": "1", "title": "recent", "source": "S",
                     "publish_time_ms": today_ms, "jump_url": "u"},
                    {"id": "2", "title": "old", "source": "S",
                     "publish_time_ms": old_ms, "jump_url": "u2"},
                ],
                "has_more": True, "offset": "cur-2",
            })),
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        items = _fetcher().get_stock_news_items("600519", max_items=10, window_days=7)

        # id=1 deduped across pages; id=2 predates the window and is filtered
        assert [item["title"] for item in items] == ["recent"]
        # cursor echoed verbatim from the previous response
        assert recorder.calls[1]["params"]["offset"] == "cur-1"
        # old item already predates the window -> pagination stops after page 2
        assert len(recorder.calls) == 2

    def test_page_cap_stops_at_three_pages(self, monkeypatch):
        def page(n):
            return _FakeResponse(_ok({
                "items": [
                    {"id": f"p{n}", "title": f"news-{n}", "source": "S",
                     "publish_time_ms": _cn_ms(_today_cn()), "jump_url": "u"},
                ],
                "has_more": True, "offset": f"cur-{n}",
            }))

        recorder = _RequestRecorder([page(1), page(2), page(3)])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        items = _fetcher().get_stock_news_items("600519", max_items=10, window_days=30)

        assert len(recorder.calls) == 3
        assert [item["title"] for item in items] == ["news-1", "news-2", "news-3"]

    @pytest.mark.parametrize("code", ["510300", "AAPL", "market", ""])
    def test_unsupported_code_raises_data_fetch_error(self, code):
        with pytest.raises(DataFetchError, match="A-share stocks only"):
            _fetcher().get_stock_news_items(code)

    def test_missing_key_raises_data_fetch_error(self):
        with pytest.raises(DataFetchError, match="not configured"):
            HithinkFetcher(api_key=None).get_stock_news_items("600519")

    def test_http_429_raises_rate_limit_error(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_err(0, "rate limited"), status_code=429)
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        with pytest.raises(RateLimitError):
            _fetcher().get_stock_news_items("600519")

    def test_business_error_raises_data_fetch_error_with_request_id(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_err(1002, "Unknown thscode: 510300.SH"))
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        with pytest.raises(DataFetchError, match="request_id=req-err"):
            _fetcher().get_stock_news_items("600519")

    def test_empty_items_returns_empty_list(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_ok({"items": [], "has_more": False}))
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        assert _fetcher().get_stock_news_items("600519") == []

    def test_window_filter_drops_stale_items(self, monkeypatch):
        recorder = _RequestRecorder([
            _FakeResponse(_ok({
                "items": [
                    {"id": "1", "title": "stale", "source": "S",
                     "publish_time_ms": _cn_ms(_days_ago_cn(20)), "jump_url": "u"},
                ],
                "has_more": False, "offset": "cur",
            })),
        ])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        assert _fetcher().get_stock_news_items("600519", window_days=7) == []


class TestGetStockNoticeItems:
    def _page(self, items):
        return _FakeResponse(_ok({
            "items": items,
            "total": len(items),
            "is_classify": True,
            "types": [
                {"name": "全部公告", "value": "all", "stat": "qbgg"},
                {"name": "业绩公告", "value": "eq-f1001", "stat": "yjgg"},
            ],
            "next_ctime": "1.788797014689449E9",
        }))

    def test_items_normalized_and_window_filtered(self, monkeypatch):
        recent_day = _days_ago_cn(3)
        old_day = _days_ago_cn(40)
        items = [
            {"seq": "1", "guid": "g1", "title": " 贵州茅台：三季度报告 ",
             "time": "1.79E9", "date": recent_day, "pc_url": "http://n/1",
             "type": None, "note_type": "001001001002001"},
            {"seq": "2", "guid": "g2", "title": "旧公告",
             "time": "1.6E9", "date": old_day, "pc_url": "http://n/2",
             "type": None, "note_type": "001"},
        ]
        recorder = _RequestRecorder([self._page(items)])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        results = _fetcher().get_stock_notice_items(
            "600519", max_items=10, window_days=30
        )

        assert len(results) == 1
        assert results[0]["title"] == "贵州茅台：三季度报告"
        assert results[0]["source"] == "同花顺公告"
        assert results[0]["summary"] == ""
        assert results[0]["published_date"] == recent_day
        assert results[0]["url"] == "http://n/1"
        call = recorder.calls[0]
        assert call["url"] == "https://fuyao.aicubes.cn/api/news/notice/list"
        assert call["params"] == {
            "thscode": "600519.SH", "ctime": "0", "limit": 30, "classify": "all",
        }

    def test_single_page_only_even_when_next_ctime_present(self, monkeypatch):
        recorder = _RequestRecorder([self._page([
            {"seq": "1", "guid": "g", "title": "公告", "time": "1.7E9",
             "date": _today_cn(), "pc_url": "http://n/1", "type": None,
             "note_type": "001"},
        ])])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        _fetcher().get_stock_notice_items("600519", max_items=10, window_days=30)

        assert len(recorder.calls) == 1  # single page by design

    def test_max_items_caps_results(self, monkeypatch):
        items = [
            {"seq": str(i), "title": f"公告{i}", "time": "1.7E9",
             "date": _days_ago_cn(i), "pc_url": f"http://n/{i}", "type": None,
             "note_type": "001"}
            for i in range(1, 4)
        ]
        recorder = _RequestRecorder([self._page(items)])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        results = _fetcher().get_stock_notice_items(
            "600519", max_items=2, window_days=30
        )

        assert [item["title"] for item in results] == ["公告1", "公告2"]

    @pytest.mark.parametrize("code", ["510300", "market", ""])
    def test_unsupported_code_raises_data_fetch_error(self, code):
        with pytest.raises(DataFetchError, match="A-share stocks only"):
            _fetcher().get_stock_notice_items(code)

    def test_missing_key_raises_data_fetch_error(self):
        with pytest.raises(DataFetchError, match="not configured"):
            HithinkFetcher(api_key=None).get_stock_notice_items("600519")

    def test_empty_items_returns_empty_list(self, monkeypatch):
        recorder = _RequestRecorder([self._page([])])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        assert _fetcher().get_stock_notice_items("600519") == []


class TestGetFlashNewsItems:
    def test_recent_items_normalized_and_window_filtered(self, monkeypatch):
        now_ms = int(time.time() * 1000)
        old_ms = now_ms - 48 * 3600 * 1000
        items = [
            {"id": "1", "seq": "11", "title": "快讯A",
             "encoded_url": "https://f/1", "summary": "内容A",
             "tags": [{"id": 21103, "name": "A股"}], "type": 0,
             "create_time_ms": now_ms - 3600 * 1000,
             "update_time_ms": now_ms, "pic_url": None},
            {"id": "2", "seq": "12", "title": "旧快讯",
             "encoded_url": "https://f/2", "summary": None,
             "tags": [], "type": 0,
             "create_time_ms": old_ms, "update_time_ms": old_ms,
             "pic_url": None},
        ]
        recorder = _RequestRecorder([_FakeResponse(_ok({"items": items}))])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        results = _fetcher().get_flash_news_items(max_items=20, window_hours=24)

        assert len(results) == 1
        assert results[0]["title"] == "快讯A"
        assert results[0]["summary"] == "内容A"
        assert results[0]["source"] == "同花顺快讯"
        assert results[0]["url"] == "https://f/1"
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", results[0]["published_date"])
        call = recorder.calls[0]
        assert call["url"] == "https://fuyao.aicubes.cn/api/news/flash/list"
        assert call["params"] == {"tag_id": 21103, "seq": "0"}

    def test_max_items_caps_results(self, monkeypatch):
        now_ms = int(time.time() * 1000)
        items = [
            {"id": str(i), "seq": str(i), "title": f"快讯{i}",
             "encoded_url": f"https://f/{i}", "summary": "", "tags": [],
             "type": 0, "create_time_ms": now_ms - i * 1000,
             "update_time_ms": now_ms, "pic_url": None}
            for i in range(1, 4)
        ]
        recorder = _RequestRecorder([_FakeResponse(_ok({"items": items}))])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        results = _fetcher().get_flash_news_items(max_items=2, window_hours=24)

        assert [item["title"] for item in results] == ["快讯1", "快讯2"]

    def test_missing_key_raises_data_fetch_error(self):
        with pytest.raises(DataFetchError, match="not configured"):
            HithinkFetcher(api_key=None).get_flash_news_items()

    def test_business_error_propagates_as_data_fetch_error(self, monkeypatch):
        recorder = _RequestRecorder([_FakeResponse(_err(1001, "param missing"))])
        monkeypatch.setattr("data_provider.hithink_fetcher.requests.get", recorder)

        with pytest.raises(DataFetchError, match="code=1001"):
            _fetcher().get_flash_news_items()


if __name__ == "__main__":
    import unittest

    unittest.main()
