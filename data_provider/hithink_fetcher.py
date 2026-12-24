# -*- coding: utf-8 -*-
"""
Hithink (同花顺) Financial-API data source adapter.

Backed by the official Hithink Financial-API REST service
(https://github.com/Hithink-Tech-Org/Financial-API). Optional and fail-open:
the fetcher is only instantiated when HITHINK_FINANCE_API_KEY is configured.
Only A-share stocks are served (SH/SZ/BJ); ETF and offshore codes are
rejected so the manager can fall over to other providers.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any, Dict, List, Optional

import pandas as pd
import requests

from .base import (
    BaseFetcher,
    DataFetchError,
    RateLimitError,
    STANDARD_COLUMNS,
    normalize_stock_code,
)
from .realtime_types import RealtimeSource, UnifiedRealtimeQuote, safe_float, safe_int

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://fuyao.aicubes.cn"
_SUPPORTED_KLINE_ADJUSTS = ("none", "forward", "backward")
_DEFAULT_KLINE_ADJUST = "forward"
_DEFAULT_PRIORITY = 6
_HTTP_TIMEOUT_SECONDS = 30.0
_TRANSIENT_RETRY_ATTEMPTS = 2
_TRANSIENT_BACKOFF_BASE_SECONDS = 1.0
_TICKERS_PAGE_SIZE = 10000
_NAME_CACHE_TTL_SECONDS = 24 * 3600.0
_NAME_CACHE_FAILURE_THROTTLE_SECONDS = 300.0
_CN_TZ = timezone(timedelta(hours=8))
_NEWS_PAGE_SIZE = 50
_NEWS_MAX_PAGES = 3
_NOTICE_PAGE_LIMIT = 30
_FLASH_TAG_ID_A_SHARE = 21103


def _to_thscode(stock_code: str) -> Optional[str]:
    """Map a project stock code to a Hithink thscode (A-share stocks only).

    ETF codes (5xxxxx / 15xxxx) are intentionally rejected: the a-share
    price endpoints silently drop non-stock thscodes (verified live).
    """
    code = normalize_stock_code(stock_code or "")
    if not code.isdigit() or len(code) != 6:
        return None
    if code.startswith("6"):
        return f"{code}.SH"
    if code.startswith(("0", "3")):
        return f"{code}.SZ"
    if code.startswith(("4", "8")) or code.startswith("92"):
        return f"{code}.BJ"
    return None


def _ms_to_date_string(value: Any) -> Optional[str]:
    """Convert a Hithink date_ms (UTC+8 midnight) to YYYY-MM-DD."""
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return None
    if numeric <= 0:
        return None
    return datetime.fromtimestamp(numeric / 1000.0, tz=_CN_TZ).strftime("%Y-%m-%d")


def _date_string_to_ms(date_str: str, *, end_of_day: bool = False) -> int:
    """Convert a YYYY-MM-DD string to a millisecond timestamp in UTC+8."""
    dt = datetime.strptime(str(date_str), "%Y-%m-%d")
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return int(dt.replace(tzinfo=_CN_TZ).timestamp() * 1000)


def _ms_to_iso_utc(value: Any) -> Optional[str]:
    """Convert a millisecond provider timestamp to an ISO 8601 UTC string."""
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric <= 0:
        return None
    return datetime.fromtimestamp(numeric / 1000.0, tz=timezone.utc).isoformat()


def _summarize_body(response: Any) -> str:
    """Extract a short error hint from a non-200 response body."""
    try:
        payload = response.json()
        return str(payload.get("message") or payload.get("code") or "")[:200]
    except Exception:
        return str(getattr(response, "text", "") or "")[:200]


class _HithinkHttpClient:
    """Lightweight Hithink Financial-API client over direct HTTP GETs.

    Business success requires HTTP 200 plus envelope code == 0. The API key
    travels only in the X-api-key header and is never logged.
    """

    def __init__(
        self,
        api_key: str,
        timeout: float = _HTTP_TIMEOUT_SECONDS,
        base_url: str = _DEFAULT_BASE_URL,
    ) -> None:
        self._api_key = api_key
        self._timeout = timeout
        self._base_url = base_url.rstrip("/")

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Issue a GET request and return the parsed ``data`` envelope."""
        url = f"{self._base_url}{path}"
        response = None
        for attempt in range(_TRANSIENT_RETRY_ATTEMPTS + 1):
            try:
                response = requests.get(
                    url,
                    params=params,
                    headers={"X-api-key": self._api_key},
                    timeout=self._timeout,
                )
                break
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt >= _TRANSIENT_RETRY_ATTEMPTS:
                    raise DataFetchError(f"Hithink request failed: {exc}") from exc
                time.sleep(_TRANSIENT_BACKOFF_BASE_SECONDS * (2 ** attempt))

        if response is None:
            raise DataFetchError("Hithink request produced no response")

        if response.status_code == 429:
            raise RateLimitError("Hithink API rate limit exceeded (HTTP 429)")
        if response.status_code != 200:
            raise DataFetchError(
                f"Hithink API HTTP {response.status_code}: {_summarize_body(response)}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise DataFetchError(f"Hithink API returned non-JSON payload: {exc}") from exc

        code = payload.get("code")
        if code != 0:
            message = str(payload.get("message") or f"unknown error code {code}")
            request_id = payload.get("request_id") or ""
            raise DataFetchError(
                f"Hithink API error (code={code}): {message} request_id={request_id}"
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise DataFetchError("Hithink API response missing data envelope")
        return data


class HithinkFetcher(BaseFetcher):
    """
    同花顺 Financial-API 数据源实现（可选，opt-in）。

    Priority defaults to 6: the A-share daily K-line chain's last-resort
    position behind TencentFetcher(5). Free crawlers ahead of it absorb
    normal traffic; this official API is only hit when they all fail,
    conserving quota.

    Key behaviors:
    - Instantiated only when HITHINK_FINANCE_API_KEY is configured.
    - Business success = HTTP 200 + envelope code == 0.
    - HTTP 429 raises RateLimitError; manager health tracking handles cooldown.
    - A-share stocks only (SH/SZ/BJ); ETF and offshore codes are rejected.
    - Full A-share code table cached (24h TTL) backs stock name lookups.
    """

    name = "HithinkFetcher"

    def __init__(
        self,
        api_key: Optional[str],
        priority: Optional[int] = None,
        kline_adjust: Optional[str] = None,
        timeout: float = _HTTP_TIMEOUT_SECONDS,
    ):
        self.api_key = (api_key or "").strip()
        self.priority = self._normalize_priority(priority)
        self.kline_adjust = self._normalize_adjust(kline_adjust)
        self.timeout = timeout
        self._client: Optional[_HithinkHttpClient] = None
        self._client_lock = RLock()
        self._name_cache: Dict[str, str] = {}
        self._name_cache_loaded_at = 0.0
        self._name_cache_failure_until = 0.0
        self._name_cache_lock = RLock()

    # ---------------------------------------------------------------
    # Availability & client
    # ---------------------------------------------------------------
    def _is_available(self) -> bool:
        """Availability probe used by DataFetcherManager routing."""
        return bool(self.api_key)

    def _get_client(self) -> Optional[_HithinkHttpClient]:
        if not self.api_key:
            return None
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    self._client = _HithinkHttpClient(
                        api_key=self.api_key,
                        timeout=self.timeout,
                    )
        return self._client

    @staticmethod
    def _normalize_priority(value: Optional[int]) -> int:
        if value is None:
            return _DEFAULT_PRIORITY
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            logger.warning(
                "Invalid Hithink priority=%r; falling back to %s",
                value,
                _DEFAULT_PRIORITY,
            )
            return _DEFAULT_PRIORITY

    @staticmethod
    def _normalize_adjust(value: Optional[str]) -> str:
        normalized = (value or _DEFAULT_KLINE_ADJUST).strip().lower()
        if normalized in _SUPPORTED_KLINE_ADJUSTS:
            return normalized
        logger.warning(
            "Invalid HITHINK_KLINE_ADJUST=%r; falling back to %s",
            value,
            _DEFAULT_KLINE_ADJUST,
        )
        return _DEFAULT_KLINE_ADJUST

    # ---------------------------------------------------------------
    # Daily K-lines
    # ---------------------------------------------------------------
    def _fetch_raw_data(
        self, stock_code: str, start_date: str, end_date: str
    ) -> pd.DataFrame:
        thscode = _to_thscode(stock_code)
        if not thscode:
            raise DataFetchError(
                f"HithinkFetcher supports A-share stocks only, got: {stock_code}"
            )
        client = self._get_client()
        if client is None:
            raise DataFetchError("Hithink API key is not configured")

        params = {
            "thscode": thscode,
            "interval": "1d",
            "start": _date_string_to_ms(start_date),
            "end": _date_string_to_ms(end_date, end_of_day=True),
            "adjust": self.kline_adjust,
        }
        data = client.get("/api/a-share/prices/historical", params)
        items = data.get("item") or []
        if not isinstance(items, list):
            raise DataFetchError(
                f"Hithink historical response has invalid item payload for {thscode}"
            )

        rows = []
        for item in items:
            if not isinstance(item, dict):
                continue
            date = _ms_to_date_string(item.get("date_ms"))
            if not date:
                continue
            rows.append(
                {
                    "date": date,
                    "open": item.get("open_price"),
                    "high": item.get("high_price"),
                    "low": item.get("low_price"),
                    "close": item.get("close_price"),
                    "volume": item.get("volume"),
                    "amount": item.get("turnover"),
                }
            )
        return pd.DataFrame(rows)

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame(columns=["code", *STANDARD_COLUMNS])

        normalized = pd.DataFrame()
        if "date" not in df.columns:
            return pd.DataFrame(columns=["code", *STANDARD_COLUMNS])
        normalized["date"] = df["date"]
        normalized["code"] = normalize_stock_code(stock_code)
        # Canonical shape only: columns produced by _fetch_raw_data.
        for column in ("open", "high", "low", "close", "volume", "amount"):
            if column in df.columns:
                source = df[column]
            else:
                source = pd.Series(float("nan"), index=df.index)
            normalized[column] = pd.to_numeric(source, errors="coerce")

        normalized = normalized.dropna(subset=["date", "close"])
        normalized = normalized.sort_values("date", ascending=True).reset_index(drop=True)
        # Hithink K-lines carry no pct_chg; compute from close like PytdxFetcher.
        # Must run after sorting so a descending input cannot invert pct_chg.
        normalized["pct_chg"] = (
            normalized["close"].pct_change().fillna(0.0) * 100.0
        ).round(2)
        result = normalized[["code", *STANDARD_COLUMNS]]
        result.attrs["price_adjustment"] = (
            "unadjusted" if self.kline_adjust == "none" else self.kline_adjust
        )
        return result

    # ---------------------------------------------------------------
    # Realtime snapshot quotes
    # ---------------------------------------------------------------
    def get_realtime_quote(self, stock_code: str) -> Optional[UnifiedRealtimeQuote]:
        thscode = _to_thscode(stock_code)
        if not thscode:
            return None
        client = self._get_client()
        if client is None:
            return None
        try:
            data = client.get("/api/a-share/prices/snapshot", {"thscodes": thscode})
        except Exception as exc:
            logger.warning(
                "[HithinkFetcher] realtime snapshot failed for %s: %s", thscode, exc
            )
            return None
        items = data.get("item") or []
        if not isinstance(items, list) or not items:
            return None
        if not isinstance(items[0], dict):
            return None
        return self._item_to_unified_quote(stock_code, items[0], data.get("timestamp"))

    def _item_to_unified_quote(
        self,
        stock_code: str,
        item: Dict[str, Any],
        timestamp_ms: Any,
    ) -> Optional[UnifiedRealtimeQuote]:
        price = safe_float(item.get("last_price"))
        if price is None:
            return None
        return UnifiedRealtimeQuote(
            code=normalize_stock_code(stock_code),
            name="",
            source=RealtimeSource.HITHINK,
            price=price,
            change_pct=safe_float(item.get("price_change_ratio_pct")),
            change_amount=safe_float(item.get("price_change")),
            volume=safe_int(item.get("volume")),
            amount=safe_float(item.get("turnover")),
            open_price=safe_float(item.get("open_price")),
            high=safe_float(item.get("high_price")),
            low=safe_float(item.get("low_price")),
            pre_close=safe_float(item.get("prev_price")),
            provider_timestamp=_ms_to_iso_utc(timestamp_ms),
        )

    # ---------------------------------------------------------------
    # Stock names / code table
    # ---------------------------------------------------------------
    def get_stock_name(self, stock_code: str) -> Optional[str]:
        code = normalize_stock_code(stock_code or "")
        if not code:
            return None
        names = self._get_name_map()
        if not names:
            return None
        return names.get(code) or None

    def get_stock_list(self) -> pd.DataFrame:
        columns = ["code", "name", "industry", "area", "market"]
        names = self._get_name_map()
        if not names:
            return pd.DataFrame(columns=columns)
        rows = [
            {"code": code, "name": name, "industry": "", "area": "", "market": ""}
            for code, name in sorted(names.items())
        ]
        return pd.DataFrame(rows, columns=columns)

    def _get_name_map(self) -> Optional[Dict[str, str]]:
        """Return the cached {code: name} A-share map, refreshing when stale.

        One full pull covers the market with 1-2 API calls (page size 10000).
        On failure the previous cache (if any) is kept, and further lookups are
        throttled for 5 minutes before retrying the pull.
        """
        with self._name_cache_lock:
            now = time.monotonic()
            if self._name_cache and now - self._name_cache_loaded_at < _NAME_CACHE_TTL_SECONDS:
                return self._name_cache
            if now < self._name_cache_failure_until:
                return self._name_cache or None

            client = self._get_client()
            if client is None:
                return None

            names: Dict[str, str] = {}
            offset = 0
            while True:
                try:
                    data = client.get(
                        "/api/meta/tickers/list",
                        {
                            "asset_type": "a-share",
                            "limit": _TICKERS_PAGE_SIZE,
                            "offset": offset,
                        },
                    )
                except Exception as exc:
                    logger.warning(
                        "[HithinkFetcher] tickers list fetch failed at offset=%s: %s",
                        offset,
                        exc,
                    )
                    self._name_cache_failure_until = (
                        now + _NAME_CACHE_FAILURE_THROTTLE_SECONDS
                    )
                    return self._name_cache or None

                items = data.get("item") or []
                if not isinstance(items, list):
                    break
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    ticker = normalize_stock_code(
                        str(entry.get("ticker") or entry.get("thscode") or "")
                    )
                    name = str(entry.get("name") or "").strip()
                    if ticker and name:
                        names[ticker] = name
                if len(items) < _TICKERS_PAGE_SIZE:
                    break
                offset += len(items)

            if names:
                self._name_cache = names
                self._name_cache_loaded_at = now
                self._name_cache_failure_until = 0.0
            return self._name_cache or None

    # ---------------------------------------------------------------
    # News / notices / flash news (information endpoints)
    # ---------------------------------------------------------------
    @staticmethod
    def _window_start_date(window_days: Any) -> str:
        """Return the inclusive YYYY-MM-DD lower bound (UTC+8) for a window.

        Uses today minus window_days, over-including by one day on purpose:
        callers run the authoritative date-window filter afterwards.
        """
        try:
            days = max(1, int(window_days))
        except (TypeError, ValueError):
            days = 7
        today_cn = datetime.now(_CN_TZ).date()
        return (today_cn - timedelta(days=days)).strftime("%Y-%m-%d")

    @staticmethod
    def _window_start_ms(window_hours: Any) -> int:
        try:
            hours = max(1, int(window_hours))
        except (TypeError, ValueError):
            hours = 24
        return int(time.time() * 1000) - hours * 3600 * 1000

    def _require_news_client(self, stock_code: str) -> Any:
        thscode = _to_thscode(stock_code)
        if not thscode:
            raise DataFetchError(
                f"HithinkFetcher news supports A-share stocks only, got: {stock_code}"
            )
        client = self._get_client()
        if client is None:
            raise DataFetchError("Hithink API key is not configured")
        return thscode, client

    def get_stock_news_items(
        self, stock_code: str, *, max_items: int = 20, window_days: int = 7
    ) -> List[Dict[str, Any]]:
        """Fetch the per-stock news timeline, newest first, within a window.

        Cursor-paginates from offset=first until the oldest item predates
        the window or _NEWS_MAX_PAGES is reached; items dedupe by id across
        pages per the official contract.
        """
        thscode, client = self._require_news_client(stock_code)
        limit = max(1, int(max_items))
        window_start = self._window_start_date(window_days)

        collected: Dict[str, Dict[str, Any]] = {}
        offset = "first"
        for _page in range(_NEWS_MAX_PAGES):
            data = client.get(
                "/api/news/stock/timeline-list",
                {"thscode": thscode, "offset": offset, "size": _NEWS_PAGE_SIZE},
            )
            items = data.get("items") or []
            if not isinstance(items, list) or not items:
                break
            oldest_ms: Optional[int] = None
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                item_id = str(raw.get("id") or "")
                published = _ms_to_date_string(raw.get("publish_time_ms"))
                if not item_id or not published or item_id in collected:
                    continue
                collected[item_id] = {
                    "title": str(raw.get("title") or "").strip(),
                    "summary": str(raw.get("summary") or "").strip(),
                    "source": str(raw.get("source") or "").strip(),
                    "published_date": published,
                    "url": str(raw.get("jump_url") or ""),
                }
                try:
                    published_ms = int(raw.get("publish_time_ms"))
                except (TypeError, ValueError):
                    published_ms = 0
                if published_ms and (oldest_ms is None or published_ms < oldest_ms):
                    oldest_ms = published_ms
            has_more = bool(data.get("has_more"))
            next_offset = data.get("offset")
            if not has_more or not next_offset:
                break
            if oldest_ms is not None and oldest_ms <= _date_string_to_ms(window_start):
                break
            offset = str(next_offset)

        results = [
            item
            for item in collected.values()
            if item["published_date"] >= window_start
        ]
        return results[:limit]

    def get_stock_notice_items(
        self, stock_code: str, *, max_items: int = 10, window_days: int = 30
    ) -> List[Dict[str, Any]]:
        """Fetch the per-stock announcement list, newest first, within a window.

        Single page (limit=_NOTICE_PAGE_LIMIT): notices are sparse and one
        page usually spans months, so pagination is not worth extra quota.
        """
        thscode, client = self._require_news_client(stock_code)
        limit = max(1, int(max_items))
        window_start = self._window_start_date(window_days)

        data = client.get(
            "/api/news/notice/list",
            {
                "thscode": thscode,
                "ctime": "0",
                "limit": _NOTICE_PAGE_LIMIT,
                "classify": "all",
            },
        )
        items = data.get("items") or []
        if not isinstance(items, list):
            raise DataFetchError(
                f"Hithink notice response has invalid items payload for {thscode}"
            )
        results: List[Dict[str, Any]] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            title = str(raw.get("title") or "").strip()
            if not title:
                continue
            published = str(raw.get("date") or "").strip()
            if window_start and published and published < window_start:
                continue
            results.append(
                {
                    "title": title,
                    "summary": "",
                    "source": "同花顺公告",
                    "published_date": published or None,
                    "url": str(raw.get("pc_url") or ""),
                }
            )
        return results[:limit]

    def get_flash_news_items(
        self, *, max_items: int = 20, window_hours: int = 24
    ) -> List[Dict[str, Any]]:
        """Fetch the latest A-share flash news (7x24 stream), newest first."""
        client = self._get_client()
        if client is None:
            raise DataFetchError("Hithink API key is not configured")
        limit = max(1, int(max_items))
        window_start_ms = self._window_start_ms(window_hours)

        data = client.get(
            "/api/news/flash/list",
            {"tag_id": _FLASH_TAG_ID_A_SHARE, "seq": "0"},
        )
        items = data.get("items") or []
        if not isinstance(items, list):
            raise DataFetchError("Hithink flash response has invalid items payload")
        results: List[Dict[str, Any]] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            title = str(raw.get("title") or "").strip()
            if not title:
                continue
            try:
                created_ms = int(raw.get("create_time_ms"))
            except (TypeError, ValueError):
                created_ms = 0
            if created_ms and created_ms < window_start_ms:
                continue
            results.append(
                {
                    "title": title,
                    "summary": str(raw.get("summary") or "").strip(),
                    "source": "同花顺快讯",
                    "published_date": _ms_to_date_string(raw.get("create_time_ms")),
                    "url": str(raw.get("encoded_url") or ""),
                }
            )
        return results[:limit]
