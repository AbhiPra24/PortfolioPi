"""Read-only NSE India official MCP servers as a market data provider (no auth).

Two Streamable-HTTP JSON-RPC endpoints are used, only through the read tools below:
- BHAVCOPY_MCP_URL: end-of-day OHLCV via get_stock_history. Raw NSE bhavcopy prices with NO
  corporate-action adjustment, which keeps the unadjusted-close invariant of market_data_fallback.
- CMMKT_MCP_URL: live cash-market quote via cm_get_stock_quote.

Failures never raise. Callers get None or [] and the caller's waterfall continues.
"""

import json
import logging
from datetime import date, datetime
from typing import Any, Optional, Union
from zoneinfo import ZoneInfo

import httpx

from .base import MarketDataProvider

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = (9, 15)  # 09:15 IST, Mon-Fri cash session
MARKET_CLOSE = (15, 30)  # 15:30 IST
BHAVCOPY_MCP_URL = "https://mcp.nseindia.in/bhavcopy/cm/mcp"
CMMKT_MCP_URL = "https://mcp.nseindia.in/cmmkt/mcp"
PROTOCOL_VERSION = "2025-03-26"
CHUNK_MONTHS = 3  # server cap per get_stock_history call
MAX_CHUNKS = 40  # ~10 years of 3-month chunks; guards against a non-advancing cursor
DEFAULT_TIMEOUT = 10.0
_CLIENT_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _nse_symbol(ticker: str) -> Optional[str]:
    """Map any ticker form to an NSE equity symbol, or None for indices and unusable input."""
    # Lazy import: market_data_fallback imports this module, so a top-level import would be circular.
    from core.market_data_fallback import normalize_to_nse

    sym = normalize_to_nse(ticker)
    if not sym or not all(c.isalnum() or c in "&-" for c in sym):
        return None  # e.g. "NIFTY 50" index names contain a space
    return sym


def _as_date(value: Union[date, datetime, str]) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _is_market_open(now: datetime) -> bool:
    """True during the NSE cash session (Mon-Fri 09:15-15:30 IST). Exchange holidays are not modelled."""
    local = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    if local.weekday() >= 5:
        return False
    hm = (local.hour, local.minute)
    return MARKET_OPEN <= hm < MARKET_CLOSE


def _rpc_message(resp: httpx.Response, req_id: Optional[int]) -> Optional[dict]:
    """Extract the JSON-RPC message from a JSON or SSE response body."""
    if "text/event-stream" in resp.headers.get("content-type", ""):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                msg = json.loads(line[5:].strip())
                if req_id is None or msg.get("id") == req_id:
                    return msg
        return None
    if not resp.content:
        return None
    return resp.json()


class _McpHttpClient:
    """Minimal Streamable-HTTP MCP client: initialize handshake, then tools/call."""

    def __init__(self, url: str, timeout: float, transport: Optional[httpx.BaseTransport] = None):
        self.url = url
        self._http = httpx.Client(timeout=timeout, headers=_CLIENT_HEADERS, transport=transport)
        self._session_id: Optional[str] = None
        self._initialized = False
        self._next_id = 0

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _post(self, body: dict) -> httpx.Response:
        headers = {"Mcp-Session-Id": self._session_id} if self._session_id else {}
        resp = self._http.post(self.url, json=body, headers=headers)
        resp.raise_for_status()
        return resp

    def _initialize(self) -> None:
        req_id = self._id()
        resp = self._post(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "portfoliopi", "version": "1.0"},
                },
            }
        )
        msg = _rpc_message(resp, req_id)
        if not msg or "error" in msg:
            raise RuntimeError(f"MCP initialize failed: {msg}")
        self._session_id = resp.headers.get("mcp-session-id")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})  # notification, no id
        self._initialized = True

    def call_tool(self, name: str, arguments: dict) -> Optional[Any]:
        """Return the JSON payload of a tool's first text content, or None if the tool reported an error."""
        try:
            if not self._initialized:
                self._initialize()
            req_id = self._id()
            resp = self._post(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
            )
            msg = _rpc_message(resp, req_id)
        except Exception:
            self._initialized = False  # force a fresh handshake on the next call
            raise

        if not msg or "error" in msg:
            logger.debug(f"NSE MCP {name} returned JSON-RPC error: {msg and msg.get('error')}")
            return None
        result = msg.get("result") or {}
        if result.get("isError"):
            logger.debug(f"NSE MCP {name} reported tool error")
            return None
        texts = [c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text"]
        if not texts:
            return None
        return json.loads(texts[0])


class NseMcpProvider(MarketDataProvider):
    name = "nse_mcp"

    def __init__(self, timeout: float = DEFAULT_TIMEOUT, transport: Optional[httpx.BaseTransport] = None):
        self._bhavcopy = _McpHttpClient(BHAVCOPY_MCP_URL, timeout, transport)
        self._cmmkt = _McpHttpClient(CMMKT_MCP_URL, timeout, transport)

    def get_historical_ohlcv(self, ticker, from_date, to_date):
        """Unadjusted EOD OHLCV, ascending by date. Returns [] on any failure or partial fetch."""
        sym = _nse_symbol(ticker)
        if sym is None:
            return []
        start, end = _as_date(from_date), _as_date(to_date)
        rows: dict[str, dict] = {}
        cursor = end
        try:
            for _ in range(MAX_CHUNKS):
                payload = self._bhavcopy.call_tool(
                    "get_stock_history", {"symbol": sym, "months": CHUNK_MONTHS, "endDate": cursor.isoformat()}
                )
                if not payload:
                    return []  # a missing chunk would leave a silent gap, so fail the whole range
                for r in payload.get("data") or []:
                    d = str(r.get("date", ""))[:10]
                    if not d or r.get("close") is None or not (start.isoformat() <= d <= end.isoformat()):
                        continue
                    rows[d] = {
                        "date": d,
                        "open": float(r["open"]),
                        "high": float(r["high"]),
                        "low": float(r["low"]),
                        "close": float(r["close"]),
                        "volume": float(r.get("volume") or 0),
                    }
                nxt = payload.get("next_end_date")
                if not nxt:
                    break
                nxt_date = _as_date(nxt)
                if nxt_date >= cursor or nxt_date < start:
                    break
                cursor = nxt_date
        except Exception as e:
            logger.warning(f"NSE MCP history failed for {ticker} ({sym}): {e}")
            return []
        return [rows[d] for d in sorted(rows)]

    def get_price(self, ticker, now: Optional[datetime] = None) -> Optional[float]:
        """Market-hours aware LTP. During the session: live quote. Otherwise: the official EOD close for
        the latest trading day (server resolves weekends/holidays), so off-hours callers never get stale intraday."""
        sym = _nse_symbol(ticker)
        if sym is None:
            return None
        now = now or datetime.now(IST)
        try:
            if _is_market_open(now):
                quote = self.get_quote(ticker)
                return quote["ltp"] if quote else None
            value = self._bhavcopy.call_tool("get_ltp_by_date", {"symbol": sym, "date": now.date().isoformat()})
            price = float(value) if isinstance(value, (int, float, str)) else 0.0
            return price if price > 0 else None
        except Exception as e:
            logger.warning(f"NSE MCP price failed for {ticker} ({sym}): {e}")
            return None

    def get_quote(self, ticker):
        """Live CM quote: {'ltp': float, 'change': float | None}, or None if unavailable."""
        sym = _nse_symbol(ticker)
        if sym is None:
            return None
        try:
            payload = self._cmmkt.call_tool("cm_get_stock_quote", {"symbol": sym})
            stock = (payload or {}).get("stock") or {}
            ltp = float(stock.get("lastTradedPrice") or 0)
            if ltp <= 0:
                return None
            change = stock.get("change")
            return {"ltp": ltp, "change": float(change) if change is not None else None}
        except Exception as e:
            logger.warning(f"NSE MCP quote failed for {ticker} ({sym}): {e}")
            return None
