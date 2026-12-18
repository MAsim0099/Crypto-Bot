"""Minimal, dependency-light MEXC spot REST client (API v3).

Docs: https://mexcdevelop.github.io/apidocs/spot_v3_en/

Only the endpoints the bot needs are implemented.  Every private call is
HMAC-SHA256 signed exactly the way MEXC expects:

    query      = urlencode(sorted(params))
    signature  = hex(hmac_sha256(secret, query))
    header     = X-MEXC-APIKEY: <key>

Nothing in this module decides *what* to trade.  It only talks to the exchange.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal
from typing import Any, Optional
from urllib.parse import urlencode

import requests

log = logging.getLogger("mexc")


# Common MEXC spot error codes -> plain English hint.
_ERROR_HINTS = {
    602: "signature verification failed - check MEXC_API_SECRET",
    10072: "invalid access key - check MEXC_API_KEY",
    10073: "invalid request time - clock skew (auto-resynced)",
    10096: "amount decimal places too long",
    10101: "insufficient balance",
    30002: "order below the exchange minimum",
    30004: "insufficient position",
    30005: "oversold - not enough base asset available",
    30018: "market orders are disabled for this symbol",
    30019: "API market orders are disabled for this symbol",
    30027: "buying is suspended for this symbol",
    30028: "selling is suspended for this symbol",
    700002: "invalid API signature - check MEXC_API_SECRET",
    700003: "timestamp outside recvWindow - clock skew (auto-resynced)",
    700004: "orderId or origClientOrderId required",
    700005: "recvWindow must be < 60000",
    700006: "IP not allowed for this API key (check the key's IP whitelist)",
    700007: "API key lacks permission for this action (enable Spot Trading)",
}


def _hint(code: Any, msg: str) -> str:
    try:
        key = int(code)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return msg
    extra = _ERROR_HINTS.get(key)
    return f"{msg} ({extra})" if extra else msg


class MexcError(RuntimeError):
    def __init__(
        self,
        message: str,
        code: Optional[int] = None,
        status: Optional[int] = None,
        ambiguous: bool = False,
    ):
        super().__init__(message)
        self.code = code
        self.status = status
        # True when an order request may or may not have reached the matching
        # engine (network timeout, 5xx).  Callers must look the order up, never
        # blindly resend it.
        self.ambiguous = ambiguous

    def __str__(self) -> str:  # pragma: no cover - formatting only
        bits = [super().__str__()]
        if self.code is not None:
            bits.append(f"code={self.code}")
        if self.status is not None:
            bits.append(f"http={self.status}")
        return " | ".join(bits)


class _RateLimiter:
    """Simple token bucket. MEXC spot allows ~500 requests / 10s per IP."""

    def __init__(self, per_second: int = 8):
        self.capacity = max(1, per_second)
        self.tokens = float(self.capacity)
        self.refill = float(self.capacity)
        self.last = time.monotonic()

    def acquire(self) -> None:
        now = time.monotonic()
        elapsed = now - self.last
        self.last = now
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill)
        if self.tokens < 1.0:
            wait = (1.0 - self.tokens) / self.refill
            time.sleep(wait)
            self.tokens = 1.0
        self.tokens -= 1.0


def _fmt(
    value: float | str | Decimal,
    decimals: int | None = None,
    rounding: str = ROUND_HALF_EVEN,
) -> str:
    """Format a number for the API without scientific notation.

    ``rounding=ROUND_DOWN`` is used for quantities and spend amounts so the bot
    never asks for more than it has or more than a step size allows.
    """
    d = Decimal(str(value))
    if decimals is not None:
        quant = Decimal(1).scaleb(-decimals)
        d = d.quantize(quant, rounding=rounding)
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def floor_to(value: float, decimals: int) -> float:
    """Round *value* down to *decimals* places (never up)."""
    d = Decimal(str(value)).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN)
    return float(d)


# MEXC only accepts these interval strings.
_INTERVALS = {"1m", "5m", "15m", "30m", "60m", "4h", "1d", "1W", "1M"}
_INTERVAL_ALIASES = {"1h": "60m", "1w": "1W", "1mo": "1M"}


def normalize_interval(interval: str) -> str:
    """Accept friendly aliases ('1h') and return what MEXC expects ('60m')."""
    raw = str(interval).strip()
    if raw in _INTERVALS:
        return raw
    mapped = _INTERVAL_ALIASES.get(raw.lower())
    if mapped:
        return mapped
    raise MexcError(f"unsupported interval '{interval}' (use one of {sorted(_INTERVALS)})")


class MexcClient:
    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        base_url: str = "https://api.mexc.com",
        timeout: int = 15,
        recv_window: int = 5000,
        rate_limit_per_sec: int = 8,
    ):
        self.api_key = api_key or ""
        self.api_secret = api_secret or ""
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.recv_window = recv_window
        self.limiter = _RateLimiter(rate_limit_per_sec)
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "mexc-crypto-bot/1.0"})
        self._symbol_info: dict[str, dict[str, Any]] = {}
        self._time_offset_ms = 0

    # ------------------------------------------------------------------ core
    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def _sign(self, params: dict[str, Any]) -> str:
        query = urlencode(sorted(params.items()))
        return hmac.new(
            self.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        signed: bool = False,
        retries: int = 2,
        order_request: bool = False,
    ) -> Any:
        """Send one API request.

        ``order_request`` marks a state-changing order call.  MEXC's own docs
        warn that an HTTP 5xx means "execution status is UNKNOWN"; a network
        timeout is the same.  Such calls are never retried blindly and the
        error is tagged ``ambiguous=True`` so the caller can look the order up
        by client order id instead of sending a duplicate.
        """
        base_params = dict(params or {})
        if signed and not self.has_credentials:
            raise MexcError("private endpoint called without API credentials")

        url = f"{self.base_url}{path}"
        headers = {"X-MEXC-APIKEY": self.api_key} if signed else {}

        last_error: Exception | None = None
        for attempt in range(retries + 1):
            params = dict(base_params)
            if signed:
                # Re-sign on every attempt: a retry after a clock resync must
                # carry a fresh timestamp and signature.
                params["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
                params["recvWindow"] = self.recv_window
                params["signature"] = self._sign(params)

            self.limiter.acquire()
            try:
                resp = self.session.request(
                    method, url, params=params, headers=headers, timeout=self.timeout
                )
            except requests.RequestException as exc:
                last_error = exc
                if order_request:
                    raise MexcError(
                        f"network error during order request: {exc}", ambiguous=True
                    ) from exc
                if attempt < retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise MexcError(f"network error: {exc}") from exc

            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    return resp.text

            # try to surface the exchange error message
            code = None
            msg = resp.text[:300]
            try:
                body = resp.json()
                code = body.get("code")
                msg = body.get("msg", msg)
            except (ValueError, AttributeError):
                pass
            msg = _hint(code, str(msg))

            # clock skew -> resync and retry with a fresh signature
            if code in (700003, 10073) or "timestamp" in str(msg).lower():
                try:
                    self.sync_time()
                except MexcError as exc:
                    log.warning("time resync failed: %s", exc)
                last_error = MexcError(msg, code=code, status=resp.status_code)
                if attempt < retries:
                    continue
                raise last_error

            if resp.status_code == 429 or resp.status_code >= 500:
                ambiguous = order_request
                last_error = MexcError(
                    msg, code=code, status=resp.status_code, ambiguous=ambiguous
                )
                if ambiguous:
                    raise last_error
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise last_error

            raise MexcError(msg, code=code, status=resp.status_code)

        raise MexcError(f"request failed: {last_error}")

    # ---------------------------------------------------------------- public
    def sync_time(self) -> int:
        data = self._request("GET", "/api/v3/time")
        server = int(data["serverTime"])
        self._time_offset_ms = server - int(time.time() * 1000)
        return server

    def ping(self) -> bool:
        try:
            self._request("GET", "/api/v3/ping")
            return True
        except MexcError:
            return False

    def klines(
        self,
        symbol: str,
        interval: str = "1m",
        limit: int = 300,
        end_time: int | None = None,
        start_time: int | None = None,
    ) -> list[list]:
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "interval": normalize_interval(interval),
            "limit": min(int(limit), 1000),
        }
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        return self._request("GET", "/api/v3/klines", params) or []

    def ticker_24h(self, symbol: str | None = None) -> Any:
        params = {"symbol": symbol.upper()} if symbol else {}
        return self._request("GET", "/api/v3/ticker/24hr", params)

    def depth(self, symbol: str, limit: int = 20) -> dict[str, Any]:
        return self._request(
            "GET", "/api/v3/depth", {"symbol": symbol.upper(), "limit": limit}
        )

    def exchange_info(self, symbol: str | None = None) -> dict[str, Any]:
        params = {"symbol": symbol.upper()} if symbol else {}
        return self._request("GET", "/api/v3/exchangeInfo", params)

    def price(self, symbol: str) -> float:
        data = self._request("GET", "/api/v3/ticker/price", {"symbol": symbol.upper()})
        return float(data["price"])

    # --------------------------------------------------------------- private
    def account(self) -> dict[str, Any]:
        return self._request("GET", "/api/v3/account", signed=True)

    def balances(self) -> dict[str, float]:
        acct = self.account()
        out: dict[str, float] = {}
        for item in acct.get("balances", []):
            asset = item.get("asset")
            free = float(item.get("free", 0) or 0)
            if asset and free > 0:
                out[asset] = free
        return out

    def open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol.upper()} if symbol else {}
        return self._request("GET", "/api/v3/openOrders", params, signed=True) or []

    def my_trades(self, symbol: str, limit: int = 50) -> list[dict[str, Any]]:
        return (
            self._request(
                "GET",
                "/api/v3/myTrades",
                {"symbol": symbol.upper(), "limit": limit},
                signed=True,
            )
            or []
        )

    def place_order(
        self,
        symbol: str,
        side: str,
        order_type: str = "MARKET",
        quantity: float | None = None,
        quote_quantity: float | None = None,
        price: float | None = None,
        client_order_id: str | None = None,
        base_decimals: int | None = None,
        quote_decimals: int | None = None,
    ) -> dict[str, Any]:
        side = side.upper()
        order_type = order_type.upper()
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": side,
            "type": order_type,
        }
        if order_type == "MARKET" and side == "BUY" and quote_quantity is not None:
            # market buy by quote amount: simplest way to spend an exact USDT size
            params["quoteOrderQty"] = _fmt(quote_quantity, quote_decimals, ROUND_DOWN)
        elif quantity is not None:
            params["quantity"] = _fmt(quantity, base_decimals, ROUND_DOWN)
        elif order_type == "MARKET":
            raise ValueError("MARKET order requires quantity or quoteOrderQty")
        if order_type == "LIMIT":
            if price is None:
                raise ValueError("LIMIT order requires a price")
            params["price"] = _fmt(price, quote_decimals)
            params["timeInForce"] = "GTC"
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        # One attempt only, except a clock-skew resync.  Network errors and
        # 5xx come back tagged ambiguous=True and are resolved by order lookup.
        return self._request(
            "POST", "/api/v3/order", params, signed=True, retries=1, order_request=True
        )

    def cancel_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if order_id:
            params["orderId"] = order_id
        elif client_order_id:
            params["origClientOrderId"] = client_order_id
        return self._request(
            "DELETE", "/api/v3/order", params, signed=True, retries=1, order_request=True
        )

    def query_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """Look an order up by exchange id or by our own client order id."""
        if not order_id and not client_order_id:
            raise ValueError("query_order needs order_id or client_order_id")
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if order_id:
            params["orderId"] = order_id
        else:
            params["origClientOrderId"] = client_order_id
        return self._request("GET", "/api/v3/order", params, signed=True)

    def order_status(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        return self.query_order(symbol, order_id=order_id, client_order_id=client_order_id)

    # ------------------------------------------------------- symbol metadata
    def symbol_info(self, symbol: str) -> dict[str, Any]:
        symbol = symbol.upper()
        if symbol in self._symbol_info:
            return self._symbol_info[symbol]
        try:
            data = self.exchange_info(symbol)
            items = data.get("symbols", []) if isinstance(data, dict) else []
            if isinstance(data, dict) and data.get("symbol") == symbol:
                items = [data]
            for item in items:
                if item.get("symbol") == symbol:
                    self._symbol_info[symbol] = item
                    return item
        except MexcError as exc:
            log.warning("exchangeInfo(%s) failed: %s", symbol, exc)
        # do not cache a failure; the next call retries
        return {}

    def base_asset(self, symbol: str) -> str:
        info = self.symbol_info(symbol)
        base = info.get("baseAsset") if isinstance(info, dict) else None
        if base:
            return str(base)
        sym = symbol.upper()
        if sym.endswith("USDT"):
            return sym[:-4]
        raise MexcError(f"cannot determine base asset for {symbol}")

    def is_tradable(self, symbol: str) -> tuple[bool, str]:
        """Check the exchange's own symbol metadata before sending an order."""
        info = self.symbol_info(symbol)
        if not info:
            return False, "symbol not found in MEXC exchangeInfo"
        status = str(info.get("status", ""))
        if status not in ("1", "ENABLED"):
            return False, f"symbol status is {status or 'unknown'} (not online)"
        if info.get("isSpotTradingAllowed") is False:
            return False, "spot trading is not allowed for this symbol"
        permissions = info.get("permissions")
        if permissions and "SPOT" not in permissions:
            return False, f"SPOT permission missing ({permissions})"
        if info.get("quoteOrderQtyMarketAllowed") is False:
            return False, "market buys by quote amount are not allowed for this symbol"
        return True, ""

    def min_notional(self, symbol: str, fallback: float = 1.0) -> float:
        """Minimum order size in quote asset, straight from MEXC exchangeInfo.

        In MEXC's schema ``quoteAmountPrecisionMarket`` and
        ``quoteAmountPrecision`` are *minimum order amounts* (e.g. "1" = 1
        USDT), not decimal counts - despite the misleading field names.
        """
        info = self.symbol_info(symbol)
        if isinstance(info, dict) and info:
            for key in ("quoteAmountPrecisionMarket", "quoteAmountPrecision"):
                raw = info.get(key)
                if raw in (None, ""):
                    continue
                try:
                    parsed = float(raw)
                except (TypeError, ValueError):
                    continue
                if parsed > 0:
                    return parsed
        return fallback

    def qty_decimals(self, symbol: str) -> int:
        """Decimal places allowed for the base asset quantity.

        MEXC's ``baseSizePrecision`` is a *step size* (SOL: '0.01', DOGE: '1')
        and is sometimes '0' (meaning unset), so derive the decimals from its
        exponent and fall back to ``baseAssetPrecision`` when it is zero.
        """
        info = self.symbol_info(symbol)
        raw = info.get("baseSizePrecision") if isinstance(info, dict) else None
        if raw not in (None, ""):
            try:
                step = Decimal(str(raw))
                if step > 0:
                    normalized = step.normalize()
                    return max(0, -normalized.as_tuple().exponent)
            except (ArithmeticError, ValueError):
                pass
        try:
            return max(0, min(18, int(info.get("baseAssetPrecision", 6))))
        except (TypeError, ValueError):
            return 6

    def quote_decimals(self, symbol: str) -> int:
        """Decimal places allowed for quote amounts (e.g. 2 for USDT pairs)."""
        info = self.symbol_info(symbol)
        if isinstance(info, dict):
            for key in ("quotePrecision", "quoteAssetPrecision"):
                raw = info.get(key)
                if raw not in (None, ""):
                    try:
                        return max(0, min(12, int(raw)))
                    except (TypeError, ValueError):
                        continue
        return 2
