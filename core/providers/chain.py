"""Ordered provider chain: the primary source first, then fallbacks when it returns nothing or raises."""

import logging

from .base import MarketDataProvider

logger = logging.getLogger(__name__)
NSE_MCP_SOURCE = "nse_mcp"


class ChainedProvider(MarketDataProvider):
    """Tries each provider in order. Empty results and exceptions move to the next one."""

    name = "chain"

    def __init__(self, *providers: MarketDataProvider):
        if not providers:
            raise ValueError("ChainedProvider needs at least one provider")
        self.providers = list(providers)
        self.last_source: str | None = None  # name of the provider that served the last call

    def get_historical_ohlcv(self, ticker, from_date, to_date):
        for provider in self.providers:
            try:
                rows = provider.get_historical_ohlcv(ticker, from_date, to_date)
            except Exception as e:
                logger.warning(f"{provider.name} OHLCV failed for {ticker}: {e}")
                continue
            if rows:
                self.last_source = provider.name
                if provider.name == NSE_MCP_SOURCE:
                    # NSE bars are unadjusted; mixing them into an adjusted series distorts SMAs after a split/bonus.
                    logger.warning(
                        f"OHLCV for {ticker} served by {provider.name} (UNADJUSTED) "
                        f"for {from_date}..{to_date}; check for splits/bonuses in this window"
                    )
                return rows
        self.last_source = None
        return []

    def get_quote(self, ticker):
        for provider in self.providers:
            try:
                quote = provider.get_quote(ticker)
            except Exception as e:
                logger.warning(f"{provider.name} quote failed for {ticker}: {e}")
                continue
            if quote and quote.get("ltp"):
                self.last_source = provider.name
                return quote
        self.last_source = None
        return None
