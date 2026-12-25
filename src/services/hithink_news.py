# -*- coding: utf-8 -*-
"""Hithink (同花顺) Financial-API news adapter.

Converts the structured Hithink information endpoints (per-stock news
timeline, per-stock notices, A-share flash news) into the repo-generic
SearchResponse / SearchResult shapes so existing news consumers can use
them without any schema change.

Gating: no API key or HITHINK_NEWS_ENABLED=false disables everything.
Fail-open: upstream errors are logged and surfaced as empty data so
callers fall back to the web-search engine chain.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Optional

from src.config import get_config

logger = logging.getLogger(__name__)

_HITHINK_NEWS_SOURCE_FALLBACK = "同花顺资讯"
_NOTICE_SOURCE = "同花顺公告"
_FLASH_SOURCE = "同花顺快讯"

_fetcher_lock = threading.Lock()
# Module-level singleton keyed by api_key: [HithinkFetcher or None, api_key]
_fetcher_cache: List[Any] = [None, ""]


def hithink_news_available(config: Optional[Any] = None) -> bool:
    """True when the Hithink news channel is configured and enabled."""
    cfg = config or get_config()
    if not bool(getattr(cfg, "hithink_news_enabled", True)):
        return False
    return bool(getattr(cfg, "hithink_api_key", None))


def is_hithink_stock_code(stock_code: str) -> bool:
    """True for A-share stock codes the news endpoints can serve."""
    from data_provider.hithink_fetcher import _to_thscode

    return _to_thscode(stock_code or "") is not None


def get_hithink_news_fetcher(config: Optional[Any] = None) -> Optional[Any]:
    """Return a cached HithinkFetcher for news calls, or None when disabled."""
    cfg = config or get_config()
    if not hithink_news_available(cfg):
        return None
    api_key = (getattr(cfg, "hithink_api_key", "") or "").strip()
    with _fetcher_lock:
        if _fetcher_cache[0] is not None and _fetcher_cache[1] == api_key:
            return _fetcher_cache[0]
        from data_provider.hithink_fetcher import HithinkFetcher

        fetcher = HithinkFetcher(api_key=api_key)
        _fetcher_cache[0] = fetcher
        _fetcher_cache[1] = api_key
        return fetcher


def _timeline_item_to_result(item: Dict[str, Any]) -> Any:
    from src.search_service import SearchResult

    source = str(item.get("source") or "").strip() or _HITHINK_NEWS_SOURCE_FALLBACK
    return SearchResult(
        title=str(item.get("title") or "").strip(),
        snippet=str(item.get("summary") or "").strip(),
        url=str(item.get("url") or ""),
        source=source,
        published_date=item.get("published_date"),
    )


def _notice_item_to_result(item: Dict[str, Any]) -> Any:
    from src.search_service import SearchResult

    return SearchResult(
        title=str(item.get("title") or "").strip(),
        snippet=str(item.get("summary") or "").strip(),
        url=str(item.get("url") or ""),
        source=_NOTICE_SOURCE,
        published_date=item.get("published_date"),
    )


def fetch_stock_news_response(
    stock_code: str,
    *,
    query: str,
    max_items: int = 20,
    notice_limit: int = 5,
    window_days: int = 7,
    config: Optional[Any] = None,
) -> Optional[Any]:
    """Fetch Hithink per-stock news + notices as a SearchResponse.

    Returns None when the channel is unavailable or nothing usable came
    back. Per-endpoint failures degrade to partial results (timeline only
    when notices fail, and vice versa).
    """
    from src.search_service import SearchResponse

    fetcher = get_hithink_news_fetcher(config)
    if fetcher is None:
        return None

    news_items: List[Dict[str, Any]] = []
    try:
        news_items = fetcher.get_stock_news_items(
            stock_code, max_items=max(1, int(max_items)), window_days=window_days
        )
    except Exception as exc:  # noqa: BLE001 - fail-open per endpoint.
        logger.warning(
            "Hithink stock news timeline failed for %s: %s", stock_code, exc
        )

    notice_items: List[Dict[str, Any]] = []
    if int(notice_limit) > 0:
        try:
            notice_items = fetcher.get_stock_notice_items(
                stock_code, max_items=int(notice_limit), window_days=window_days
            )
        except Exception as exc:  # noqa: BLE001 - fail-open per endpoint.
            logger.warning(
                "Hithink notice list failed for %s: %s", stock_code, exc
            )

    if not news_items and not notice_items:
        return None

    results = [_timeline_item_to_result(item) for item in news_items]
    results.extend(_notice_item_to_result(item) for item in notice_items)
    return SearchResponse(query=query, results=results, provider="hithink")


def fetch_flash_news_results(
    *,
    max_items: int = 20,
    window_hours: int = 24,
    config: Optional[Any] = None,
) -> List[Any]:
    """Fetch the latest A-share flash news as SearchResult items.

    Returns [] when unavailable or failed; never raises so market review
    keeps its existing web-search news flow.
    """
    from src.search_service import SearchResult

    fetcher = get_hithink_news_fetcher(config)
    if fetcher is None:
        return []
    try:
        items = fetcher.get_flash_news_items(
            max_items=max(1, int(max_items)), window_hours=window_hours
        )
    except Exception as exc:  # noqa: BLE001 - fail-open for market review.
        logger.warning("Hithink flash news failed: %s", exc)
        return []
    return [
        SearchResult(
            title=str(item.get("title") or "").strip(),
            snippet=str(item.get("summary") or "").strip(),
            url=str(item.get("url") or ""),
            source=_FLASH_SOURCE,
            published_date=item.get("published_date"),
        )
        for item in items
    ]
