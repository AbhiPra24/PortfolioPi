"""Offline tests for the NSE India MCP provider and its waterfall tier. No live network calls."""

import json
import sys
from datetime import date
from unittest import mock

import httpx
import pandas as pd

from core.market_data_fallback import MarketDataFallback
from core.providers.nse_mcp import NseMcpProvider


def _tool_result(req_id, payload, is_error=False):
    return httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": is_error},
        },
    )


def _history_row(day, close):
    return {
        "symbol": "RELIANCE",
        "date": day,
        "open": close - 1,
        "high": close + 2,
        "low": close - 3,
        "close": close,
        "volume": 1000,
    }


class FakeNseServer:
    """Routes JSON-RPC calls by tool name and records every request for assertions."""

    def __init__(self, tool_handlers):
        self.tool_handlers = tool_handlers  # name -> callable(arguments) -> httpx.Response
        self.requests = []  # list of (method, tool_name_or_None, headers, arguments)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            self.requests.append((method, None, dict(request.headers), None))
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}},
                headers={"mcp-session-id": "sess-1"},
            )
        if method == "notifications/initialized":
            self.requests.append((method, None, dict(request.headers), None))
            return httpx.Response(202)
        name = body["params"]["name"]
        args = body["params"]["arguments"]
        self.requests.append((method, name, dict(request.headers), args))
        return self.tool_handlers[name](req_id, args)

    def tool_calls(self, name):
        return [r for r in self.requests if r[1] == name]


def _provider(server):
    return NseMcpProvider(transport=httpx.MockTransport(server))


# ===========================================================================
# 1. EOD history parsing, symbol mapping, chunking
# ===========================================================================
def test_history_maps_symbol_and_parses_unadjusted_ohlcv():
    def history(req_id, args):
        data = [_history_row("2026-12-22", 1235.0), _history_row("2026-12-18", 1300.0), _history_row("2026-11-01", 9.0)]
        return _tool_result(req_id, {"symbol": "FEDERALBNK", "data": data, "next_end_date": None})

    server = FakeNseServer({"get_stock_history": history})
    rows = _provider(server).get_historical_ohlcv("FEDBAN", date(2026, 12, 1), date(2026, 12, 23))

    calls = server.tool_calls("get_stock_history")
    assert len(calls) == 1
    assert calls[0][3]["symbol"] == "FEDERALBNK"  # Breeze code normalized to NSE symbol
    assert calls[0][3]["months"] == 3
    assert [r["date"] for r in rows] == ["2026-12-18", "2026-12-22"]  # ascending, out-of-range row dropped
    assert rows[-1] == {
        "date": "2026-12-22",
        "open": 1234.0,
        "high": 1237.0,
        "low": 1232.0,
        "close": 1235.0,
        "volume": 1000.0,
    }


def test_history_chains_chunks_via_next_end_date_and_dedupes():
    def history(req_id, args):
        if args["endDate"] == "2026-12-23":
            return _tool_result(req_id, {"data": [_history_row("2026-12-22", 1235.0)], "next_end_date": "2026-09-22"})
        return _tool_result(
            req_id,
            {"data": [_history_row("2026-12-22", 1235.0), _history_row("2026-10-05", 1100.0)], "next_end_date": None},
        )

    server = FakeNseServer({"get_stock_history": history})
    rows = _provider(server).get_historical_ohlcv("RELIANCE", date(2026, 9, 1), date(2026, 12, 23))

    assert [c[3]["endDate"] for c in server.tool_calls("get_stock_history")] == ["2026-12-23", "2026-09-22"]
    assert [r["date"] for r in rows] == ["2026-10-05", "2026-12-22"]


def test_history_partial_chunk_failure_returns_empty_not_gaps():
    def history(req_id, args):
        if args["endDate"] == "2026-12-23":
            return _tool_result(req_id, {"data": [_history_row("2026-12-22", 1235.0)], "next_end_date": "2026-09-22"})
        return _tool_result(req_id, {"error": "upstream timeout"}, is_error=True)

    server = FakeNseServer({"get_stock_history": history})
    assert _provider(server).get_historical_ohlcv("RELIANCE", date(2026, 9, 1), date(2026, 12, 23)) == []


def test_history_stops_on_non_advancing_cursor():
    def history(req_id, args):
        return _tool_result(req_id, {"data": [], "next_end_date": args["endDate"]})

    server = FakeNseServer({"get_stock_history": history})
    assert _provider(server).get_historical_ohlcv("RELIANCE", date(2026, 9, 1), date(2026, 12, 23)) == []
    assert len(server.tool_calls("get_stock_history")) == 1


def test_index_names_make_no_request():
    server = FakeNseServer({})
    provider = _provider(server)
    assert provider.get_historical_ohlcv("_NIFTY50", date(2026, 1, 1), date(2026, 12, 23)) == []
    assert provider.get_quote("_NIFTY50") is None
    assert server.requests == []


# ===========================================================================
# 2. Live quote parsing
# ===========================================================================
def test_quote_parses_last_traded_price_and_change():
    def quote(req_id, args):
        return _tool_result(req_id, {"stock": {"symbol": "RELIANCE", "lastTradedPrice": 1226.4, "change": -8.7}})

    server = FakeNseServer({"cm_get_stock_quote": quote})
    res = _provider(server).get_quote("RELIANCE")

    assert res == {"ltp": 1226.4, "change": -8.7}
    assert server.tool_calls("cm_get_stock_quote")[0][3] == {"symbol": "RELIANCE"}


def test_quote_zero_price_returns_none():
    def quote(req_id, args):
        return _tool_result(req_id, {"stock": {"symbol": "RELIANCE", "lastTradedPrice": 0, "change": 0}})

    assert _provider(FakeNseServer({"cm_get_stock_quote": quote})).get_quote("RELIANCE") is None


# ===========================================================================
# 3. Failure modes never raise
# ===========================================================================
def test_http_500_returns_none_and_empty():
    def boom(request):
        return httpx.Response(500, text="down")

    provider = NseMcpProvider(transport=httpx.MockTransport(boom))
    assert provider.get_quote("RELIANCE") is None
    assert provider.get_historical_ohlcv("RELIANCE", date(2026, 1, 1), date(2026, 12, 23)) == []


def test_connection_error_returns_none_and_empty():
    def unreachable(request):
        raise httpx.ConnectError("no route", request=request)

    provider = NseMcpProvider(transport=httpx.MockTransport(unreachable))
    assert provider.get_quote("RELIANCE") is None
    assert provider.get_historical_ohlcv("RELIANCE", date(2026, 1, 1), date(2026, 12, 23)) == []


def test_jsonrpc_error_on_tool_call_returns_none():
    def rpc_error(req_id, args):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "bad"}})

    assert _provider(FakeNseServer({"cm_get_stock_quote": rpc_error})).get_quote("RELIANCE") is None


def test_malformed_body_returns_none():
    def not_json(req_id, args):
        return httpx.Response(200, content=b"<html>blocked</html>", headers={"content-type": "text/html"})

    assert _provider(FakeNseServer({"cm_get_stock_quote": not_json})).get_quote("RELIANCE") is None


# ===========================================================================
# 4. Protocol handshake and SSE framing
# ===========================================================================
def test_handshake_precedes_tool_call_and_carries_session_id():
    def quote(req_id, args):
        return _tool_result(req_id, {"stock": {"lastTradedPrice": 10.0, "change": 0.0}})

    server = FakeNseServer({"cm_get_stock_quote": quote})
    _provider(server).get_quote("RELIANCE")

    methods = [r[0] for r in server.requests]
    assert methods == ["initialize", "notifications/initialized", "tools/call"]
    assert server.requests[2][2].get("mcp-session-id") == "sess-1"


def test_sse_framed_response_is_parsed():
    def sse(req_id, args):
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps({"stock": {"lastTradedPrice": 55.5, "change": 1.5}})}],
                "isError": False,
            },
        }
        body = f"event: message\ndata: {json.dumps(payload)}\n\n"
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

    assert _provider(FakeNseServer({"cm_get_stock_quote": sse})).get_quote("RELIANCE") == {"ltp": 55.5, "change": 1.5}


# ===========================================================================
# 5. Waterfall wiring and ordering (network stubbed)
# ===========================================================================
def test_waterfall_uses_nse_mcp_after_yfinance_and_before_nsepython_and_bhavcopy():
    md = MarketDataFallback(breeze_client=None)
    empty = pd.DataFrame()
    with (
        mock.patch("core.market_data_fallback.fetch_yfinance_history", return_value=empty),
        mock.patch.dict(sys.modules, {"nsepython": None}),  # import fails -> tier skipped
        mock.patch.object(NseMcpProvider, "get_price", return_value=1234.5) as price,
        mock.patch.object(MarketDataFallback, "_get_price_from_latest_bhavcopy", return_value=99.0) as bhav,
    ):
        assert md.get_price("FEDBAN") == (1234.5, "NSE_MCP")
    price.assert_called_once_with("FEDBAN")
    bhav.assert_not_called()


def test_waterfall_falls_through_to_bhavcopy_when_nse_mcp_fails():
    md = MarketDataFallback(breeze_client=None)
    with (
        mock.patch("core.market_data_fallback.fetch_yfinance_history", return_value=pd.DataFrame()),
        mock.patch.dict(sys.modules, {"nsepython": None}),
        mock.patch.object(NseMcpProvider, "get_price", return_value=None),
        mock.patch.object(MarketDataFallback, "_get_price_from_latest_bhavcopy", return_value=99.0),
    ):
        assert md.get_price("FEDBAN") == (99.0, "BHAVCOPY")


def test_waterfall_yfinance_takes_precedence_over_nse_mcp():
    md = MarketDataFallback(breeze_client=None)
    yf_df = pd.DataFrame({"Close": [500.0]})
    with (
        mock.patch("core.market_data_fallback.fetch_yfinance_history", return_value=yf_df),
        mock.patch.object(NseMcpProvider, "get_quote", return_value={"ltp": 1.0, "change": None}) as quote,
    ):
        assert md.get_price("FEDBAN") == (500.0, "YFINANCE")
    quote.assert_not_called()

def test_waterfall_nse_mcp_takes_precedence_over_nsepython():
    md = MarketDataFallback(breeze_client=None)
    fake_nsepython = mock.MagicMock()
    fake_nsepython.nse_quote_ltp.return_value = 777.0
    with (
        mock.patch("core.market_data_fallback.fetch_yfinance_history", return_value=pd.DataFrame()),
        mock.patch.dict(sys.modules, {"nsepython": fake_nsepython}),
        mock.patch.object(NseMcpProvider, "get_price", return_value=1.0) as price,
    ):
        assert md.get_price("FEDBAN") == (1.0, "NSE_MCP")
    price.assert_called_once()
    fake_nsepython.nse_quote_ltp.assert_not_called()


def test_waterfall_nsepython_is_backup_when_nse_mcp_fails():
    md = MarketDataFallback(breeze_client=None)
    fake_nsepython = mock.MagicMock()
    fake_nsepython.nse_quote_ltp.return_value = 777.0
    with (
        mock.patch("core.market_data_fallback.fetch_yfinance_history", return_value=pd.DataFrame()),
        mock.patch.dict(sys.modules, {"nsepython": fake_nsepython}),
        mock.patch.object(NseMcpProvider, "get_price", return_value=None),
    ):
        assert md.get_price("FEDBAN") == (777.0, "NSEPYTHON")


# ===========================================================================
# 4. Market-hours aware price routing
# ===========================================================================
from datetime import datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def _price_server():
    return FakeNseServer(
        {
            "cm_get_stock_quote": lambda rid, args: _tool_result(
                rid, {"stock": {"lastTradedPrice": 1226.1, "change": -8.5}}
            ),
            "get_ltp_by_date": lambda rid, args: _tool_result(rid, 1235.0),
        }
    )


def test_price_in_market_hours_uses_live_quote():
    server = _price_server()
    price = _provider(server).get_price("RELIANCE", now=datetime(2026, 12, 23, 10, 0, tzinfo=IST))
    assert price == 1226.1
    assert server.tool_calls("cm_get_stock_quote") and not server.tool_calls("get_ltp_by_date")


def test_price_after_close_uses_eod_close_for_that_date():
    server = _price_server()
    price = _provider(server).get_price("RELIANCE", now=datetime(2026, 12, 23, 16, 0, tzinfo=IST))
    assert price == 1235.0
    assert server.tool_calls("get_ltp_by_date")[0][3] == {"symbol": "RELIANCE", "date": "2026-12-23"}
    assert not server.tool_calls("cm_get_stock_quote")


def test_price_on_weekend_uses_eod_close_not_live_quote():
    server = _price_server()
    price = _provider(server).get_price("RELIANCE", now=datetime(2026, 12, 26, 11, 0, tzinfo=IST))  # Saturday
    assert price == 1235.0
    assert not server.tool_calls("cm_get_stock_quote")


def test_price_before_open_boundary_is_eod():
    server = _price_server()
    price = _provider(server).get_price("RELIANCE", now=datetime(2026, 12, 23, 9, 14, tzinfo=IST))
    assert price == 1235.0


def test_price_index_name_makes_no_request():
    server = _price_server()
    assert _provider(server).get_price("_NIFTY50", now=datetime(2026, 12, 23, 10, 0, tzinfo=IST)) is None
    assert server.requests == []


# ===========================================================================
# 5. ChainedProvider ordering
# ===========================================================================
from core.providers import ChainedProvider  # noqa: E402


class _Stub:
    def __init__(self, name, rows=None, raises=False):
        self.name = name
        self.rows = rows or []
        self.raises = raises
        self.calls = 0

    def get_historical_ohlcv(self, ticker, from_date, to_date):
        self.calls += 1
        if self.raises:
            raise RuntimeError("boom")
        return self.rows

    def get_quote(self, ticker):
        self.calls += 1
        if self.raises:
            raise RuntimeError("boom")
        return {"ltp": 1.0, "change": None} if self.rows else None


_ROW = {"date": "2026-12-22", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}


def test_chain_primary_success_skips_fallback():
    primary, fallback = _Stub("yfinance", [_ROW]), _Stub("nse_mcp", [_ROW])
    chain = ChainedProvider(primary, fallback)
    assert chain.get_historical_ohlcv("X", None, None) == [_ROW]
    assert chain.last_source == "yfinance"
    assert fallback.calls == 0


def test_chain_empty_primary_falls_back():
    primary, fallback = _Stub("yfinance", []), _Stub("nse_mcp", [_ROW])
    chain = ChainedProvider(primary, fallback)
    assert chain.get_historical_ohlcv("X", None, None) == [_ROW]
    assert chain.last_source == "nse_mcp"


def test_chain_raising_primary_falls_back():
    primary, fallback = _Stub("breeze", raises=True), _Stub("nse_mcp", [_ROW])
    chain = ChainedProvider(primary, fallback)
    assert chain.get_historical_ohlcv("X", None, None) == [_ROW]


def test_chain_all_empty_returns_empty_and_no_source():
    chain = ChainedProvider(_Stub("a"), _Stub("b"))
    assert chain.get_historical_ohlcv("X", None, None) == []
    assert chain.last_source is None
    assert chain.get_quote("X") is None


def test_chain_quote_falls_through_to_nse():
    chain = ChainedProvider(_Stub("yfinance"), _Stub("nse_mcp", [_ROW]))
    assert chain.get_quote("X") == {"ltp": 1.0, "change": None}
    assert chain.last_source == "nse_mcp"


def test_chain_warns_when_history_served_by_unadjusted_nse(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="core.providers.chain")
    chain = ChainedProvider(_Stub("yfinance", []), _Stub("nse_mcp", [_ROW]))
    chain.get_historical_ohlcv("FEDBAN", date(2026, 1, 1), date(2026, 12, 23))
    assert any("UNADJUSTED" in r.message and "FEDBAN" in r.message for r in caplog.records)


def test_chain_no_warning_when_primary_serves_history(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="core.providers.chain")
    chain = ChainedProvider(_Stub("yfinance", [_ROW]), _Stub("nse_mcp", [_ROW]))
    chain.get_historical_ohlcv("FEDBAN", date(2026, 1, 1), date(2026, 12, 23))
    assert not [r for r in caplog.records if "UNADJUSTED" in r.message]
