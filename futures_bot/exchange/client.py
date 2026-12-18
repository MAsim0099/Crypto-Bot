"""MEXC USDT-M futures REST client (contract API v1).

Docs: https://mexcdevelop.github.io/apidocs/contract_v1_en/

Authentication (verified against the current docs):
  headers   ApiKey, Request-Time (ms), Signature, Content-Type: application/json,
            optional Recv-Window
  payload   accessKey + requestTime + requestParamString
  GET       requestParamString = sorted ``key=urlencoded(value)`` joined by ``&``
  POST      requestParamString = the exact JSON body string
  signature HMAC-SHA256(secret, payload), lowercase hex

Order safety: MEXC says an HTTP 5xx means the execution status is UNKNOWN.
Order calls are therefore never retried blindly; they raise
``MexcFuturesError(ambiguous=True)`` and the caller resolves the order through
``order_by_external`` / ``order`` using the idempotency key we generated.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Optional
from urllib.parse import quote, urlencode

import requests

from ..models import (
    Candle,
    FundingInfo,
    OrderBook,
    now_ms,
)

log = logging.getLogger("futures.exchange")

# Private endpoints that change state.  These are never blindly retried.
ORDER_PATHS = {
    "/api/v1/private/order/submit",
    "/api/v1/private/order/cancel",
    "/api/v1/private/order/cancel_with_external",
    "/api/v1/private/order/cancel_all",
    "/api/v1/private/position/change_leverage",
    "/api/v1/private/position/change_margin",
    "/api/v1/private/position/change_position_mode",
}

# Errors that mean "we do not know whether the exchange accepted it".
_AMBIGUOUS_CODES = {500, 501, 510, 603}

_ERROR_HINTS = {
    401: "unauthorized",
    402: "API key expired",
    406: "IP is not in the API key whitelist",
    510: "rate limit exceeded - back off",
    511: "endpoint inaccessible (possibly maintenance)",
    513: "request time outside the 10s window - clock skew",
    600: "parameter error",
    601: "data decoding error",
    602: "signature verification failed - check MEXC_API_SECRET",
    603: "repeated request - the order may already exist",
    701: "account read permission required",
    702: "account modify permission required",
    703: "trade read permission required",
    704: "trade modify permission required",
    1000: "account does not exist",
    1001: "contract does not exist",
    1002: "contract not activated",
    1003: "risk limit level error",
    1004: "amount error",
    2001: "wrong order direction",
    2002: "wrong opening type",
    2003: "overpriced to pay",
    2004: "price too low to sell",
    2005: "insufficient balance",
    2006: "leverage ratio error",
    2007: "order price error",
    2008: "insufficient quantity",
    2009: "position does not exist or is closed",
    2011: "order quantity error",
    2015: "price or quantity precision error",
    2018: "maximum available margin exceeded",
    2021: "leverage does not match the existing position",
    2022: "wrong position type",
    2027: "only one cross or isolated position is allowed per direction",
    2028: "maximum order quantity exceeded",
    2029: "unsupported order type",
    2030: "external order id too long (max 32)",
    2032: "order price below the long liquidation price",
    2033: "order price above the short liquidation price",
    6001: "trading forbidden",
    6002: "opening forbidden",
    6005: "contract not available",
}


class MexcFuturesError(RuntimeError):
    def __init__(
        self,
        message: str,
        code: Optional[int] = None,
        status: Optional[int] = None,
        ambiguous: bool = False,
        endpoint: str = "",
    ):
        super().__init__(message)
        self.code = code
        self.status = status
        self.ambiguous = ambiguous
        self.endpoint = endpoint

    def __str__(self) -> str:
        bits = [super().__str__()]
        if self.code is not None:
            bits.append(f"code={self.code}")
        if self.status is not None:
            bits.append(f"http={self.status}")
        if self.ambiguous:
            bits.append("OUTCOME_UNKNOWN")
        return " | ".join(bits)


class _RateLimiter:
    """Token bucket. MEXC futures allows ~20 requests / 2s per endpoint."""

    def __init__(self, per_second: float = 8.0):
        self.capacity = max(1.0, float(per_second))
        self.tokens = self.capacity
        self.refill = self.capacity
        self.last = time.monotonic()

    def acquire(self) -> None:
        while True:
            now = time.monotonic()
            elapsed = now - self.last
            self.last = now
            self.tokens = min(self.capacity, self.tokens + elapsed * self.refill)
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return
            time.sleep((1.0 - self.tokens) / self.refill)


class MexcFuturesClient:
    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        base_url: str = "https://contract.mexc.com",
        timeout: int = 15,
        recv_window: int = 5000,
        rate_limit_per_sec: float = 8.0,
        max_retries: int = 2,
        session: requests.Session | None = None,
    ):
        self.api_key = (api_key or "").strip()
        self.api_secret = (api_secret or "").strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = int(timeout)
        self.recv_window = int(recv_window)
        self.max_retries = int(max_retries)
        self.limiter = _RateLimiter(rate_limit_per_sec)
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": "mexc-futures-bot/1.0"})
        self._time_offset_ms = 0
        self._server_time_checked = 0
        # caches that are safe to keep for the life of the process
        self._contract_cache: list[dict[str, Any]] = []
        self._contract_cache_ts = 0

    # ------------------------------------------------------------------ core
    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def _sign(self, req_time: str, param_string: str) -> str:
        payload = f"{self.api_key}{req_time}{param_string}"
        return hmac.new(
            self.api_secret.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def sync_time(self) -> int:
        data = self._request("GET", "/api/v1/contract/ping", signed=False, retries=1)
        server = int(data)
        self._time_offset_ms = server - now_ms()
        self._server_time_checked = now_ms()
        return server

    def ping(self) -> bool:
        try:
            self._request("GET", "/api/v1/contract/ping", signed=False, retries=0)
            return True
        except MexcFuturesError:
            return False

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        signed: bool = False,
        order_request: bool = False,
        retries: int | None = None,
    ) -> Any:
        method = method.upper()
        retries = self.max_retries if retries is None else max(0, int(retries))
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if order_request or path in ORDER_PATHS:
            order_request = True

        if signed and not self.has_credentials:
            raise MexcFuturesError(
                "private endpoint called without MEXC_API_KEY / MEXC_API_SECRET",
                endpoint=path,
            )

        url = f"{self.base_url}{path}"
        body_text = ""
        query = ""
        if method in {"POST", "PUT", "DELETE"} and body is not None:
            body_text = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        elif method == "GET" and params:
            query = urlencode(
                sorted(params.items()), quote_via=quote, safe=""
            )
            url = f"{url}?{query}"
            params = None

        last_error: Exception | None = None
        for attempt in range(retries + 1):
            req_time = str(now_ms() + self._time_offset_ms)
            if method == "GET":
                # sign exactly the query string that is sent
                param_string = query
            else:
                param_string = body_text

            headers: dict[str, str] = {}
            if signed:
                headers = {
                    "ApiKey": self.api_key,
                    "Request-Time": req_time,
                    "Signature": self._sign(req_time, param_string),
                    "Content-Type": "application/json",
                    "Recv-Window": str(self.recv_window),
                }

            self.limiter.acquire()
            try:
                resp = self.session.request(
                    method,
                    url,
                    params=params,
                    data=body_text.encode("utf-8") if body_text else None,
                    headers=headers,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                last_error = exc
                if order_request:
                    raise MexcFuturesError(
                        f"network error during order request: {exc}",
                        ambiguous=True,
                        endpoint=path,
                    ) from exc
                if attempt < retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise MexcFuturesError(f"network error: {exc}", endpoint=path) from exc

            status = resp.status_code
            code: Optional[int] = None
            message = resp.text[:400]
            data: Any = None
            try:
                payload = resp.json()
                if isinstance(payload, dict):
                    code = payload.get("code")
                    try:
                        code = int(code) if code is not None else None
                    except (TypeError, ValueError):
                        pass
                    message = str(payload.get("message") or payload.get("msg") or message)
                    data = payload.get("data")
                    success = bool(payload.get("success", status == 200))
                else:
                    success = status == 200
                    data = payload
            except ValueError:
                success = status == 200
                data = resp.text

            if status == 200 and success:
                return data

            hint = _ERROR_HINTS.get(code or -1)
            if hint:
                message = f"{message} ({hint})"

            # clock skew -> resync and retry with a fresh signature
            if code == 513 or "time" in message.lower() and "window" in message.lower():
                try:
                    self.sync_time()
                except MexcFuturesError as exc:
                    log.warning("time resync failed: %s", exc)
                last_error = MexcFuturesError(
                    message, code=code, status=status, endpoint=path
                )
                if attempt < retries:
                    continue
                raise last_error

            # market-data rate limit (HTTP 200 with code 510 on MEXC): back off
            if not order_request and (
                code == 510 or status == 429 or "rate limit" in message.lower()
            ):
                last_error = MexcFuturesError(
                    message, code=code, status=status, endpoint=path
                )
                if attempt < retries:
                    time.sleep(1.5 * (2 ** attempt))
                    continue
                raise last_error

            ambiguous = order_request and (
                status >= 500 or status == 429 or code in _AMBIGUOUS_CODES
            )
            if ambiguous or status >= 500 or status == 429:
                last_error = MexcFuturesError(
                    message, code=code, status=status, ambiguous=ambiguous, endpoint=path
                )
                if ambiguous:
                    raise last_error
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise last_error

            raise MexcFuturesError(
                message, code=code, status=status, ambiguous=False, endpoint=path
            )

        raise MexcFuturesError(f"request failed: {last_error}", endpoint=path)

    # ---------------------------------------------------------------- public
    def contract_details(self, symbol: str | None = None, refresh: bool = False) -> list[dict[str, Any]]:
        ttl = 300_000
        if (
            not refresh
            and self._contract_cache
            and now_ms() - self._contract_cache_ts < ttl
            and symbol is None
        ):
            return self._contract_cache
        params = {"symbol": symbol.upper()} if symbol else None
        data = self._request("GET", "/api/v1/contract/detail", params=params)
        items = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
        if symbol is None:
            self._contract_cache = items
            self._contract_cache_ts = now_ms()
        return items

    def tickers(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol.upper()} if symbol else None
        data = self._request("GET", "/api/v1/contract/ticker", params=params)
        if isinstance(data, list):
            return data
        return [data] if isinstance(data, dict) and data else []

    def klines(
        self,
        symbol: str,
        interval: str = "Min5",
        limit: int = 400,
        start: int | None = None,
        end: int | None = None,
    ) -> list[Candle]:
        """Klines for the futures contract.

        The API takes seconds and returns parallel arrays.  When no window is
        given we ask for the most recent ``limit`` bars.
        """
        if start is None and end is None:
            end = int(time.time())
            start = end - int(limit * _interval_seconds(interval))
        elif end is None:
            end = int(time.time())
        params = {
            "interval": interval,
            "start": int(start) if start else None,
            "end": int(end) if end else None,
        }
        data = self._request("GET", f"/api/v1/contract/kline/{symbol.upper()}", params=params)
        if not isinstance(data, dict) or not data.get("time"):
            return []
        n = len(data["time"])
        candles = [Candle.from_mexc(data, i) for i in range(n)]
        candles.sort(key=lambda c: c.ts)
        return candles[-int(limit):]

    def depth(self, symbol: str, limit: int = 20) -> OrderBook:
        data = self._request(
            "GET", f"/api/v1/contract/depth/{symbol.upper()}", params={"limit": int(limit)}
        )
        bids = [(float(p), float(v)) for p, v, *_ in (data or {}).get("bids", [])]
        asks = [(float(p), float(v)) for p, v, *_ in (data or {}).get("asks", [])]
        bids.sort(key=lambda x: x[0], reverse=True)
        asks.sort(key=lambda x: x[0])
        return OrderBook(symbol=symbol.upper(), bids=bids, asks=asks, ts=int((data or {}).get("timestamp", now_ms()) or now_ms()))

    def funding_rate(self, symbol: str) -> FundingInfo:
        data = self._request("GET", f"/api/v1/contract/funding_rate/{symbol.upper()}")
        return FundingInfo.from_mexc(symbol.upper(), data or {})

    def funding_history(self, symbol: str, page: int = 1, page_size: int = 20) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/api/v1/contract/funding_rate/history",
            params={
                "symbol": symbol.upper(),
                "page_num": page,
                "page_size": min(100, page_size),
            },
        )
        return (data or {}).get("resultList", []) if isinstance(data, dict) else []

    def deals(self, symbol: str, limit: int = 100) -> list[dict[str, Any]]:
        data = self._request(
            "GET", f"/api/v1/contract/deals/{symbol.upper()}", params={"limit": min(100, limit)}
        )
        return data if isinstance(data, list) else []

    def index_price(self, symbol: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/contract/index_price/{symbol.upper()}") or {}

    def fair_price(self, symbol: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/contract/fair_price/{symbol.upper()}") or {}

    # --------------------------------------------------------------- private
    def assets(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/api/v1/private/account/assets", signed=True)
        return data if isinstance(data, list) else []

    def asset(self, currency: str = "USDT") -> dict[str, Any]:
        return self._request(
            "GET", f"/api/v1/private/account/asset/{currency.upper()}", signed=True
        ) or {}

    def transfer_records(self, page: int = 1, page_size: int = 100) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/api/v1/private/account/transfer_record",
            params={"page_num": page, "page_size": page_size},
            signed=True,
        )
        return (data or {}).get("resultList", []) if isinstance(data, dict) else []

    def open_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol.upper()} if symbol else None
        data = self._request(
            "GET", "/api/v1/private/position/open_positions", params=params, signed=True
        )
        if isinstance(data, list):
            return data
        return [data] if isinstance(data, dict) and data else []

    def history_positions(self, page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/api/v1/private/position/list/history_positions",
            params={"page_num": page, "page_size": page_size},
            signed=True,
        )
        return (data or {}).get("resultList", []) if isinstance(data, dict) else []

    def open_orders(self, symbol: str) -> list[dict[str, Any]]:
        data = self._request(
            "GET", f"/api/v1/private/order/list/open_orders/{symbol.upper()}", signed=True
        )
        if isinstance(data, list):
            return data
        return [data] if isinstance(data, dict) and data else []

    def order(self, order_id: str | int) -> dict[str, Any]:
        return self._request(
            "GET", f"/api/v1/private/order/get/{order_id}", signed=True
        ) or {}

    def order_by_external(self, symbol: str, external_oid: str) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/private/order/external/{symbol.upper()}/{external_oid}",
            signed=True,
        ) or {}

    def history_orders(self, page: int = 1, page_size: int = 100) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/api/v1/private/order/list/history_orders",
            params={"page_num": page, "page_size": page_size},
            signed=True,
        )
        if isinstance(data, list):
            return data
        return (data or {}).get("resultList", []) if isinstance(data, dict) else []

    def place_order(self, payload: dict[str, Any]) -> str:
        data = self._request(
            "POST",
            "/api/v1/private/order/submit",
            body=payload,
            signed=True,
            retries=1,
            order_request=True,
        )
        return str(data) if data is not None else ""

    def cancel_orders(self, order_ids: list[str | int]) -> list[dict[str, Any]]:
        if not order_ids:
            return []
        data = self._request(
            "POST",
            "/api/v1/private/order/cancel",
            body=[str(i) for i in order_ids],
            signed=True,
            retries=1,
            order_request=True,
        )
        return data if isinstance(data, list) else []

    def change_leverage(
        self,
        symbol: str,
        leverage: int,
        position_type: int = 1,
        open_type: int = 1,
        position_id: int | None = None,
    ) -> Any:
        payload: dict[str, Any] = {"leverage": int(leverage)}
        if position_id:
            payload["positionId"] = position_id
        else:
            payload.update(
                {
                    "symbol": symbol.upper(),
                    "openType": int(open_type),
                    "positionType": int(position_type),
                }
            )
        return self._request(
            "POST",
            "/api/v1/private/position/change_leverage",
            body=payload,
            signed=True,
            retries=1,
            order_request=True,
        )

    def get_leverage(self, symbol: str) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/api/v1/private/position/leverage",
            params={"symbol": symbol.upper()},
            signed=True,
        )
        return data if isinstance(data, list) else [data] if isinstance(data, dict) else []

    def change_margin(self, position_id: int, amount: float, action: str = "ADD") -> Any:
        return self._request(
            "POST",
            "/api/v1/private/position/change_margin",
            body={"positionId": int(position_id), "amount": float(amount), "type": action.upper()},
            signed=True,
            retries=1,
            order_request=True,
        )

    def position_mode(self) -> int:
        data = self._request("GET", "/api/v1/private/position/position_mode", signed=True)
        if isinstance(data, dict):
            return int(data.get("positionMode", 1) or 1)
        return int(data or 1)

    def set_position_mode(self, mode: int) -> Any:
        return self._request(
            "POST",
            "/api/v1/private/position/change_position_mode",
            body={"positionMode": int(mode)},
            signed=True,
            retries=1,
            order_request=True,
        )

    def risk_limits(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol.upper()} if symbol else None
        data = self._request(
            "GET", "/api/v1/private/account/risk_limit", params=params, signed=True
        )
        return data if isinstance(data, list) else [data] if isinstance(data, dict) else []

    def fee_rate(self, symbol: str) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/private/account/tiered_fee_rate",
            params={"symbol": symbol.upper()},
            signed=True,
        ) or {}

    def account_snapshot(self, currency: str = "USDT"):
        """Return the account row for *currency* as a plain dict."""
        for row in self.assets():
            if str(row.get("currency", "")).upper() == currency.upper():
                return row
        return {
            "currency": currency.upper(),
            "equity": 0.0,
            "availableBalance": 0.0,
            "positionMargin": 0.0,
            "frozenBalance": 0.0,
            "unrealized": 0.0,
            "cashBalance": 0.0,
        }


def _interval_seconds(interval: str) -> int:
    return {
        "Min1": 60, "Min5": 300, "Min15": 900, "Min30": 1800, "Min60": 3600,
        "Hour4": 14_400, "Hour8": 28_800, "Day1": 86_400,
        "Week1": 604_800, "Month1": 2_592_000,
    }.get(str(interval), 60)
