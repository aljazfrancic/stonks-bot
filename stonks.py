"""
Stonks Bot - Cryptocurrency and Stock Price Comparison Tool

This module provides functionality to fetch historical price data from multiple APIs
(Polygon.io and CoinGecko) and create normalized price comparison charts.
"""

import argparse
import asyncio
import datetime
import gc
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import matplotlib
import numpy as np
import urllib3
from dotenv import load_dotenv
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties, fontManager
from matplotlib.lines import Line2D
from matplotlib.textpath import TextPath
from matplotlib.ticker import MaxNLocator
from urllib3.exceptions import HTTPError, MaxRetryError, ProtocolError

logger = logging.getLogger(__name__)

# Configuration
COMMAND_PREFIX = "!stonks"
DEFAULT_TICKERS = ["BTC", "ETH", "XMR", "AVAX"]
DEFAULT_DAYS = 365
MIN_DAYS = 1
MAX_DAYS = 3650
MAX_TICKERS = 10
# How many charts the bot may generate at once
MAX_CONCURRENT_CHARTS = 2
STOCK_PREFIX = "X:"
# Letters, digits and . : _ - (e.g. BTC, avalanche-2, X:BRK.B). Some CoinGecko ids are long, but
# a reply that lists MAX_TICKERS skipped tickers must fit in a Discord message (2000 characters)
MAX_TICKER_LENGTH = 80
TICKER_PATTERN = re.compile(rf"[A-Za-z0-9][A-Za-z0-9.:_-]{{0,{MAX_TICKER_LENGTH - 1}}}")
# Polygon.io symbols are case-sensitive: preferred shares have a lowercase p (e.g. X:BACpB, X:TYp)
# and rights end in a lowercase r (e.g. X:CELGr)
CASE_SENSITIVE_STOCK_PATTERN = re.compile(r"[Xx]:[A-Z]+(?:p[A-Z]?|r)")
# Longest file name that common file systems allow
MAX_FILENAME_LENGTH = 255

# API Configuration
POLYGON_BASE_URL = "https://api.polygon.io/v2/aggs"
COINGECKO_BASE_URL = "https://api.coingecko.com/api/v3"
# CoinGecko's free (public and demo) API only serves the last 365 days
COINGECKO_MAX_DAYS = 365
HTTP_TIMEOUT = urllib3.Timeout(connect=5, read=20)
# Retry connection problems and server errors, but not hung reads or rate limits.
# read=0 also covers dropped connections; DataProvider._request retries those
HTTP_RETRIES = urllib3.Retry(
    total=2,
    read=0,
    backoff_factor=0.5,
    status_forcelist=(500, 502, 503, 504),
    raise_on_status=False,
    # Otherwise urllib3 also retries 429s, sleeping as long as the server asks (CoinGecko: 60 s)
    respect_retry_after_header=False,
)
DAY_MS = 24 * 60 * 60 * 1000
# Polygon.io returns at most 50000 bars and drops the newest ones beyond that. With overnight
# trading a stock has up to 1380 minute bars per trading day, so longer charts use daily bars
POLYGON_MAX_BARS = 50000
MAX_MINUTE_BAR_DAYS = 45
# Fetch stocks from a few days earlier: if the market is closed when the chart starts, changes are
# relative to the last price before that. US markets rarely close for more than 4 days in a row
STOCK_LOOKBACK_DAYS = 5
# Daily bars are stamped at midnight in New York (04:00 or 05:00 UTC), or since 7 Dec 2026 at 21:00 the evening
# before, when overnight trading opens (01:00 or 02:00 UTC). Their price is from 16:00, when the market closes
STOCK_CLOSE_MS = 16 * 60 * 60 * 1000
OVERNIGHT_MS = 3 * 60 * 60 * 1000
# Weekends, holidays and end-of-day plans leave gaps; mention missing data only beyond this
MAX_GAP_DAYS = 10

# Chart appearance. Discord shows charts about 550 pixels wide, so the figure is small and its text large
FIGURE_SIZE = (10, 5.6)  # inches
FIGURE_DPI = 200
MARGIN = 26  # points (1/72 inch), like all sizes below
TITLE_SIZE, SUBTITLE_SIZE, TICK_SIZE, LABEL_SIZE = 19, 11.5, 12, 13
BACKGROUND = "#16181d"
TEXT_COLOR = "#efefef"
MUTED_TEXT_COLOR = "#a3a6ad"
GRID_COLOR = "#2b2e35"
ZERO_LINE_COLOR = "#6b6f78"
# In this order, neighboring colors stay distinguishable with color blindness. Further lines
# reuse the colors, but dashed
LINE_COLORS = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263")
MAX_LABEL_LENGTH = 20
# Show at least this many percentage points, so that the noise of a stablecoin doesn't fill the chart
MIN_CHANGE_RANGE = 2
MAX_TIME_TICKS = 8
MINUTE_TICK_STEPS = (5, 15, 30, 60, 120, 180, 240, 360, 720, *(days * 24 * 60 for days in (1, 2, 4, 7, 14)))
MONTH_TICK_STEPS = (1, 2, 3, 6, 12, 24)

# Servers don't have Inter installed, so it ships with the bot
for font_file in ("Inter-Regular.ttf", "Inter-Bold.ttf"):
    fontManager.addfont(Path(__file__).parent / "fonts" / font_file)
matplotlib.rcParams.update({"font.family": "Inter", "figure.facecolor": BACKGROUND, "axes.facecolor": BACKGROUND})

# CoinGecko coin ids for common tickers; other symbols are looked up via the API
COINGECKO_IDS = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "XMR": "monero",
    "AVAX": "avalanche-2",
    "ADA": "cardano",
    "DOT": "polkadot",
    "LINK": "chainlink",
    "LTC": "litecoin",
    "BCH": "bitcoin-cash",
    "XRP": "ripple",
    "SOL": "solana",
    "DOGE": "dogecoin",
    "UNI": "uniswap",
    "ATOM": "cosmos",
    "BNB": "binancecoin",
    "TRX": "tron",
    "SHIB": "shiba-inu",
    "XLM": "stellar",
}
# Their ids work as tickers too. Some are also symbols of memecoins (e.g. BITCOIN), so never look them up
KNOWN_COIN_IDS = frozenset(COINGECKO_IDS.values())


class StonksError(Exception):
    """Custom exception for Stonks bot errors."""


@dataclass
class Series:
    """Price history of one ticker."""

    label: str
    timestamps: np.ndarray  # milliseconds since the epoch (UTC)
    prices: np.ndarray


class DataProvider:
    """Base class for data providers."""

    name = "API"

    def __init__(self, api_key: str | None = None):
        # A pasted key may end in a line break, which isn't allowed in headers
        self.api_key = api_key.strip() if api_key else None
        # Other stray characters (e.g. curly quotes) can't be sent either, see _get_json
        self._api_key_valid = not self.api_key or (self.api_key.isascii() and self.api_key.isprintable())
        # API keys travel in headers, never in URLs, so they can't leak into error messages or logs
        # Keep a connection for every chart that may be generated at once; urllib3 warns about any extra ones
        self.http = urllib3.PoolManager(
            maxsize=MAX_CONCURRENT_CHARTS, timeout=HTTP_TIMEOUT, retries=HTTP_RETRIES, headers=self._auth_headers()
        )

    def _auth_headers(self) -> dict[str, str]:
        """Headers that authenticate requests to this provider."""
        return {}

    def _request(self, url: str, fields: dict[str, object] | None = None) -> urllib3.BaseHTTPResponse:
        """GET a URL, trying once more if the server drops the connection."""
        try:
            return self.http.request("GET", url, fields=fields)
        except MaxRetryError as e:
            if not isinstance(e.reason, ProtocolError):
                raise
            logger.info("%s dropped the connection, trying again", self.name)
        return self.http.request("GET", url, fields=fields)

    def _get_json(self, url: str, fields: dict[str, object] | None = None):
        """GET a JSON document, turning every failure into a StonksError."""
        if not self._api_key_valid:
            raise StonksError(f"the {self.name} API key contains invalid characters")
        try:
            response = self._request(url, fields)
        except HTTPError as e:
            logger.warning("%s request failed: %s", self.name, e)
            raise StonksError(f"could not reach {self.name}") from e

        if response.status == 429:
            raise StonksError(f"{self.name} rate limit hit, try again in a minute")
        if response.status in (401, 403):
            raise StonksError(f"{self.name} refused the request (check the API key and plan)")
        if response.status == 404:
            raise StonksError(f"not found on {self.name}")
        if response.status != 200:
            raise StonksError(f"{self.name} returned HTTP {response.status}")

        try:
            return json.loads(response.data)
        except ValueError as e:
            raise StonksError(f"invalid response from {self.name}") from e


class PolygonProvider(DataProvider):
    """Polygon.io data provider for stocks."""

    name = "Polygon.io"

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def get_historical_data(self, symbol: str, days: int) -> tuple[np.ndarray, np.ndarray]:
        """Get (timestamps, close prices) for a stock symbol such as AAPL.

        The first price is the one at the start of the period, unless the stock is newer than that.
        """
        if not self.api_key:
            raise StonksError("POLYGON API key not set")
        if not symbol:
            raise StonksError(f"missing stock symbol after {STOCK_PREFIX}")

        end_time = int(time.time() * 1000)
        start_time = end_time - days * DAY_MS
        interval = "day" if days > MAX_MINUTE_BAR_DAYS else "minute"
        fetch_from = start_time - STOCK_LOOKBACK_DAYS * DAY_MS
        url = f"{POLYGON_BASE_URL}/ticker/{quote(symbol, safe='')}/range/1/{interval}/{fetch_from}/{end_time}"
        no_data = "no data for this period (unknown symbol, market closed, or too recent for the API plan?)"

        data = self._get_json(url, {"limit": POLYGON_MAX_BARS})
        results = data.get("results") if isinstance(data, dict) else None
        if not results:
            logger.debug("Polygon.io response for %s: %s", symbol, data)
            raise StonksError(no_data)
        if data.get("next_url"):
            logger.warning("Polygon.io returned only the first %d bars for %s", len(results), symbol)

        try:
            timestamps = np.array([result["t"] for result in results], dtype=float)
            prices = np.array([result["c"] for result in results], dtype=float)
        except (KeyError, TypeError, ValueError) as e:
            raise StonksError(f"unexpected response from {self.name}") from e

        if interval == "day":
            overnight = np.where(timestamps % DAY_MS < OVERNIGHT_MS, OVERNIGHT_MS, 0)
            timestamps = np.minimum(timestamps + overnight + STOCK_CLOSE_MS, end_time)
        earlier = int(np.searchsorted(timestamps, start_time, side="right"))
        if earlier == len(timestamps):
            raise StonksError(no_data)
        if earlier:
            # The last earlier price still applies when the period starts
            timestamps, prices = timestamps[earlier - 1:], prices[earlier - 1:]
            timestamps[0] = start_time
        return timestamps, prices


class CoinGeckoProvider(DataProvider):
    """CoinGecko data provider for cryptocurrencies."""

    name = "CoinGecko"

    def __init__(self, api_key: str | None = None):
        super().__init__(api_key)
        self._looked_up: dict[str, str] = {}

    def _auth_headers(self) -> dict[str, str]:
        return {"x-cg-demo-api-key": self.api_key} if self.api_key else {}

    def resolve_coin_ids(self, tickers: Sequence[str]) -> tuple[dict[str, str], dict[str, str]]:
        """Map tickers (symbols like DOGE, or CoinGecko ids like avalanche-2) to coin ids.

        Returns {ticker: coin id} and {ticker: reason} for tickers that couldn't be looked up.
        """
        coin_ids = {}
        unknown = []
        for ticker in tickers:
            coin_id = COINGECKO_IDS.get(ticker.upper()) or self._looked_up.get(ticker.upper())
            if ticker.lower() in KNOWN_COIN_IDS:
                coin_ids[ticker] = ticker.lower()
            elif coin_id:
                coin_ids[ticker] = coin_id
            else:
                unknown.append(ticker)

        if unknown:
            try:
                found = self._lookup_coins(unknown)
            except StonksError as e:
                # Don't guess that the ticker is a coin id: it may be the id of a different coin
                logger.warning("CoinGecko coin lookup failed: %s", e)
                return coin_ids, dict.fromkeys(unknown, str(e))
            for ticker in unknown:
                coin_id = found.get(ticker.lower())
                if coin_id:
                    self._looked_up[ticker.upper()] = coin_id
                # Neither a known symbol nor a listed id: CoinGecko may still have its price history
                coin_ids[ticker] = coin_id or ticker.lower()
        return coin_ids, {}

    def _lookup_coins(self, tickers: Sequence[str]) -> dict[str, str]:
        """Find the coin with the largest market cap that has each ticker as its symbol or id."""
        names = ",".join(ticker.lower() for ticker in tickers)
        found: dict[str, tuple[float, str]] = {}
        # Tiny coins use the ids of large ones as symbols (e.g. JUST), so always check both.
        # CoinGecko ignores symbols in a request that has ids, so this takes two requests
        for key, filters in (("symbol", {"symbols": names, "include_tokens": "top"}), ("id", {"ids": names})):
            coins = self._get_json(f"{COINGECKO_BASE_URL}/coins/markets", {"vs_currency": "usd", **filters})
            if not isinstance(coins, list):
                raise StonksError(f"unexpected response from {self.name}")
            for coin in coins:
                if isinstance(coin, dict) and coin.get(key) and coin.get("id"):
                    name = str(coin[key]).lower()
                    market_cap = coin.get("market_cap") or 0  # null if unknown
                    if name not in found or market_cap > found[name][0]:
                        found[name] = market_cap, str(coin["id"])
        return {name: coin_id for name, (_, coin_id) in found.items()}

    def get_historical_data(self, coin_id: str, days: int) -> tuple[np.ndarray, np.ndarray]:
        """Get (timestamps, prices) in USD for a CoinGecko coin id."""
        if days > COINGECKO_MAX_DAYS:
            raise StonksError(f"CoinGecko's free API only covers the last {COINGECKO_MAX_DAYS} days")

        url = f"{COINGECKO_BASE_URL}/coins/{quote(coin_id, safe='')}/market_chart"
        data = self._get_json(url, {"vs_currency": "usd", "days": days})

        try:
            points = [point for point in data.get("prices") or [] if point[1] is not None]
            if not points:
                raise StonksError("no data for this period")
            timestamps, prices = np.array(points, dtype=float).T
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as e:
            raise StonksError(f"unexpected response from {self.name}") from e
        return timestamps, prices


def is_stock(ticker: str) -> bool:
    """Stocks are written as X:SYMBOL and fetched from Polygon.io; everything else is crypto."""
    return ticker.upper().startswith(STOCK_PREFIX)


def parse_days(value: str) -> int:
    """Parse and validate the number of days."""
    try:
        days = int(value)
    except ValueError:
        days = None
    if days is None or not MIN_DAYS <= days <= MAX_DAYS:
        raise StonksError(f"Days must be a whole number between {MIN_DAYS} and {MAX_DAYS}.")
    return days


def parse_tickers(values: Sequence[str]) -> list[str]:
    """Validate tickers, normalize them to upper case (except preferred shares and rights) and drop duplicates."""
    tickers: list[str] = []
    for value in values:
        if not TICKER_PATTERN.fullmatch(value):
            raise StonksError(
                "Tickers may only contain letters, digits and . : _ - (e.g. BTC or X:AAPL), "
                f"and at most {MAX_TICKER_LENGTH} characters."
            )
        if CASE_SENSITIVE_STOCK_PATTERN.fullmatch(value):
            ticker = STOCK_PREFIX + value[len(STOCK_PREFIX):]
        else:
            ticker = value.upper()
        if ticker not in tickers:
            tickers.append(ticker)
    if len(tickers) > MAX_TICKERS:
        raise StonksError(f"At most {MAX_TICKERS} tickers per chart.")
    return tickers


def parse_request(args: Sequence[str]) -> tuple[int, list[str]]:
    """Parse `[days] [ticker ...]` command arguments."""
    if not args:
        return DEFAULT_DAYS, list(DEFAULT_TICKERS)
    return parse_days(args[0]), parse_tickers(args[1:]) or list(DEFAULT_TICKERS)


def describe_failures(failures: dict[str, str]) -> str:
    """Summarize skipped tickers, e.g. `FOO (not found on CoinGecko)`."""
    return ", ".join(f"{ticker} ({reason})" for ticker, reason in failures.items())


def format_change(change: float, decimals: int = 1) -> str:
    """Signed percentage, e.g. `+4.4%`."""
    if round(change, decimals) == 0:
        return f"{0:.{decimals}f}%"
    return f"{change:+,.{decimals}f}%".replace("-", "\N{MINUS SIGN}")


def utc_datetime(timestamp: float) -> datetime.datetime:
    """Convert a millisecond timestamp to a UTC datetime."""
    return datetime.datetime.fromtimestamp(timestamp / 1000, datetime.UTC)


def format_date(timestamp: float) -> str:
    """Format a millisecond timestamp as a UTC date, e.g. `9 Dec 2026`."""
    date = utc_datetime(timestamp)
    return f"{date.day} {date:%b %Y}"


def display_names(tickers: Sequence[str]) -> list[str]:
    """Names for the chart: without the stock prefix (unless a coin has the same name) and not too long."""
    names = []
    for ticker in tickers:
        name = ticker[len(STOCK_PREFIX):] if is_stock(ticker) else ticker
        if name != ticker and name in tickers:
            name = ticker
        if len(name) > MAX_LABEL_LENGTH:
            # Long coin ids often differ only at the end
            name = name[:MAX_LABEL_LENGTH - 9] + "\N{HORIZONTAL ELLIPSIS}" + name[-8:]
        names.append(name)
    return names


def time_ticks(start: float, end: float) -> tuple[list[float], list[str]]:
    """Positions and labels for the time axis, at round UTC times, days or months."""
    for minutes in MINUTE_TICK_STEPS:
        step = minutes * 60_000
        steps = range(math.ceil(start / step), math.floor(end / step) + 1)
        if len(steps) <= MAX_TIME_TICKS:
            ticks = [float(i * step) for i in steps]
            dates = [utc_datetime(tick) for tick in ticks]
            # Only midnight shows the date
            return ticks, [f"{date.day} {date:%b}" if date.hour == date.minute == 0 else f"{date:%H:%M}" for date in dates]

    first, last = utc_datetime(start), utc_datetime(end)
    months = range(first.year * 12 + first.month, last.year * 12 + last.month)  # month starts within the chart
    step = next((step for step in MONTH_TICK_STEPS if len(months) / step <= MAX_TIME_TICKS), MONTH_TICK_STEPS[-1])
    dates = [datetime.datetime(m // 12, m % 12 + 1, 1, tzinfo=datetime.UTC) for m in months if m % step == 0]
    if step >= 12:
        labels = [f"{date:%Y}" for date in dates]
    else:
        # The first label and every January show the year
        labels = [f"{date:%b\n%Y}" if i == 0 or date.month == 1 else f"{date:%b}" for i, date in enumerate(dates)]
    return [date.timestamp() * 1000 for date in dates], labels


def spread_labels(positions: Sequence[float], gap: float, top: float) -> np.ndarray:
    """Move labels as little as possible so that they are `gap` apart and between 0 and `top`."""
    order = np.argsort(positions, kind="stable")
    offsets = np.arange(len(order)) * gap
    # Without the gaps, the labels only have to be in order: average neighbors that aren't
    groups: list[tuple[float, int]] = []
    for position in np.asarray(positions, dtype=float)[order] - offsets:
        size = 1
        while groups and groups[-1][0] > position:
            other, other_size = groups.pop()
            position = (position * size + other * other_size) / (size + other_size)
            size += other_size
        groups.append((position, size))
    spread = np.empty(len(order))
    spread[order] = np.repeat(*zip(*groups)).clip(0, top - offsets[-1]) + offsets
    return spread


def text_width(text: str, size: float, weight: str = "normal") -> float:
    """Width of a text in points."""
    return TextPath((0, 0), text, size=size, prop=FontProperties(weight=weight)).get_extents().width


def chart_filename(args: Sequence[str], format: str) -> str:
    """File name matching the command, e.g. `!stonks_365_BTC_X-GOOG.svg`."""
    name = COMMAND_PREFIX + "".join("_" + arg.replace(":", "-") for arg in args)
    max_length = MAX_FILENAME_LENGTH - len(f".{format}")
    if len(name) > max_length:
        # The hash keeps the names of different commands different
        suffix = "_" + hashlib.sha256(name.encode()).hexdigest()[:8]
        name = name[:max_length - len(suffix)] + suffix
    return f"{name}.{format}"


def log_level_from_env() -> int:
    """Logging level from the LOG_LEVEL environment variable (default INFO)."""
    return logging.getLevelNamesMapping().get(os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)


class StonksChart:
    """Main class for creating stonks charts."""

    def __init__(self):
        self.polygon_provider = PolygonProvider(os.getenv("POLYGON"))
        # Accept both COIN_GECKO and COINGECKO environment variables
        coingecko_api_key = os.getenv("COIN_GECKO") or os.getenv("COINGECKO")
        self.coingecko_provider = CoinGeckoProvider(coingecko_api_key)
        # Matplotlib isn't thread-safe; charts may be requested from several worker threads
        self._render_lock = threading.Lock()

    def fetch(self, days: int, tickers: Sequence[str]) -> tuple[list[Series], dict[str, str]]:
        """Fetch price history for each ticker; returns the series and {ticker: reason} for failures."""
        coins = [ticker for ticker in tickers if not is_stock(ticker)]
        coin_ids, lookup_failures = self.coingecko_provider.resolve_coin_ids(coins)

        series: list[Series] = []
        failures: dict[str, str] = {}
        for ticker in tickers:
            try:
                if is_stock(ticker):
                    logger.info("Fetching %s from Polygon.io", ticker)
                    timestamps, prices = self.polygon_provider.get_historical_data(
                        ticker[len(STOCK_PREFIX):], days
                    )
                elif ticker in lookup_failures:
                    raise StonksError(lookup_failures[ticker])
                else:
                    logger.info("Fetching %s (%s) from CoinGecko", ticker, coin_ids[ticker])
                    timestamps, prices = self.coingecko_provider.get_historical_data(coin_ids[ticker], days)
                if not prices.max() > 0:
                    raise StonksError("no valid prices")
                # Changes are relative to the first price, so it can't be 0
                first = int(np.argmax(prices > 0))
                timestamps, prices = timestamps[first:], prices[first:]
            except StonksError as e:
                logger.warning("Skipping %s: %s", ticker, e)
                failures[ticker] = str(e)
                continue
            logger.info("Fetched %d data points for %s", len(prices), ticker)
            series.append(Series(ticker, timestamps, prices))

        if not series:
            raise StonksError(f"No data could be fetched for any ticker: {describe_failures(failures)}")
        return series, failures

    def create(
        self, days: int, tickers: Sequence[str], figure_factory: Callable[..., Figure] = Figure
    ) -> tuple[Figure, dict[str, str]]:
        """Create a chart; returns the figure and {ticker: reason} for skipped tickers."""
        series, failures = self.fetch(days, tickers)
        with self._render_lock:
            return self._create_matplotlib_chart(days, series, figure_factory), failures

    def create_png(self, days: int, tickers: Sequence[str]) -> tuple[bytes, dict[str, str]]:
        """Create a chart as PNG bytes; returns the image and {ticker: reason} for skipped tickers."""
        series, failures = self.fetch(days, tickers)
        buf = io.BytesIO()
        with self._render_lock:
            fig = self._create_matplotlib_chart(days, series, Figure)
            fig.savefig(buf, format="png", dpi=FIGURE_DPI)
            # The figure keeps its ~9 MB render alive inside reference cycles that Python
            # only frees on a full collection; free it now so a long-running bot stays small
            del fig
            gc.collect()
        return buf.getvalue(), failures

    def _create_matplotlib_chart(
        self, days: int, series: Sequence[Series], figure_factory: Callable[..., Figure]
    ) -> Figure:
        """Create the matplotlib chart: the price change of each series since its first price."""
        fig = figure_factory(figsize=FIGURE_SIZE)
        width, height = (inches * 72 for inches in FIGURE_SIZE)
        names = display_names([s.label for s in series])
        changes = [(s.prices / s.prices[0] - 1) * 100 for s in series]

        # Limits: show every series in full, and always 0%
        start, end = min(s.timestamps[0] for s in series), max(s.timestamps[-1] for s in series)
        if start == end:
            start, end = start - DAY_MS / 2, end + DAY_MS / 2
        low, high = min(0, *(c.min() for c in changes)), max(0, *(c.max() for c in changes))
        center, spread = (low + high) / 2, max(high - low, MIN_CHANGE_RANGE)
        low, high = center - spread * 0.55, center + spread * 0.55
        ticks = [t for t in MaxNLocator(7, steps=[1, 2, 5, 10]).tick_values(low, high) if low <= t <= high]
        tick_labels = [format_change(t, 0 if ticks[1] - ticks[0] >= 1 else 1) for t in ticks]

        # Leave room for the texts around the plot
        end_labels = [format_change(c[-1]) for c in changes]
        name_x = 22
        change_x = name_x + max(text_width(name, LABEL_SIZE, "bold") for name in names) + 10
        left = MARGIN + max(text_width(label, TICK_SIZE) for label in tick_labels) + 8
        right = width - MARGIN - max(text_width(label, LABEL_SIZE) for label in end_labels) - change_x
        bottom, top = 48, height - 72
        ax = fig.add_axes((left / width, bottom / height, (right - left) / width, (top - bottom) / height))

        self._add_title(fig, days, series, names)
        ax.set_xlim(start, end)
        ax.set_ylim(low, high)
        ax.set_xticks(*time_ticks(start, end))
        ax.set_yticks(ticks, tick_labels)
        ax.tick_params(length=0, pad=8, labelsize=TICK_SIZE, labelcolor=MUTED_TEXT_COLOR)
        ax.spines[:].set_visible(False)
        ax.set_axisbelow(True)
        ax.grid(axis="y", color=GRID_COLOR, linewidth=1)
        ax.get_ygridlines()[int(np.argmin(np.abs(ticks)))].set(color=ZERO_LINE_COLOR, linewidth=1.4)

        # Label each line where it ends; lines that end close together get their labels moved apart
        label_ys = spread_labels([(c[-1] - low) / (high - low) for c in changes], 1.7 * LABEL_SIZE / (top - bottom), 1)
        to_axes = 1 / (right - left)
        for i, (s, name, change, label, label_y) in enumerate(zip(series, names, changes, end_labels, label_ys)):
            color = LINE_COLORS[i % len(LINE_COLORS)]
            linestyle = "-" if i < len(LINE_COLORS) else (0, (3, 1.5))
            ax.plot(
                s.timestamps, change, label=s.label, color=color, linestyle=linestyle, linewidth=2.2,
                marker="o", markevery=[-1], markersize=8, markeredgecolor=BACKGROUND, markeredgewidth=1.2,
                clip_on=False,
            )
            end_x, end_y = (s.timestamps[-1] - start) / (end - start), (change[-1] - low) / (high - low)
            fig.add_artist(Line2D(
                [end_x, 1, 1 + 10 * to_axes, 1 + 17 * to_axes], [end_y, end_y, label_y, label_y],
                transform=ax.transAxes, color=color, linestyle=linestyle, linewidth=1.1, alpha=0.75,
            ))
            style = {"transform": ax.transAxes, "color": TEXT_COLOR, "size": LABEL_SIZE, "va": "center_baseline"}
            ax.text(1 + name_x * to_axes, label_y, name, weight="bold", **style)
            ax.text(1 + change_x * to_axes, label_y, label, **style)
        return fig

    def _add_title(self, fig: Figure, days: int, series: Sequence[Series], names: Sequence[str]) -> None:
        """Add a title, and a subtitle with the dates and what is missing."""
        width, height = (inches * 72 for inches in FIGURE_SIZE)
        fig.suptitle(
            f"Price change over {'the last day' if days == 1 else f'{days} days'}",
            x=MARGIN / width, y=1 - 32 / height, ha="left", va="center", size=TITLE_SIZE, weight="bold", color=TEXT_COLOR,
        )

        start, end = min(s.timestamps[0] for s in series), max(s.timestamps[-1] for s in series)
        dates = list(dict.fromkeys([format_date(start), format_date(end)]))  # just one if they are the same
        notes = [" to ".join(dates) + " (UTC)"]
        zero_note = "every line starts at 0%"
        if len(series) > 1:
            notes.append(zero_note)
        covered = (end - start) / DAY_MS
        if days - covered > MAX_GAP_DAYS:
            # E.g. a recently listed stock, or an API plan with a short history
            notes.append(f"data covers {max(1, round(covered))} of {days} days")

        # Lines that start late (e.g. a new stock) or end early (e.g. a delisted one)
        max_gap = MAX_GAP_DAYS * DAY_MS
        late = [
            f"{name} only from {format_date(s.timestamps[0])}"
            for name, s in zip(names, series) if s.timestamps[0] - start > max_gap
        ]
        early = [
            f"{name} only until {format_date(s.timestamps[-1])}"
            for name, s in zip(names, series) if end - s.timestamps[-1] > max_gap
        ]
        counted, named = [], []  # e.g. "1 line starts later" and "ABC only from 9 Dec 2026"
        for lines, one, several in (
            (late, "line starts later", "lines start later"), (early, "line ends earlier", "lines end earlier")
        ):
            if lines:
                counted.append(f"{len(lines)} {one if len(lines) == 1 else several}")
                named.append(lines[0] if len(lines) == 1 else counted[-1])

        # Use the most detailed subtitle that fits; the axis shows 0% too, so that note can go
        separator = "  \N{MIDDLE DOT}  "
        subtitles = [
            separator.join(parts)
            for parts in ([*notes, *named], [*notes, *counted], [n for n in notes if n != zero_note] + counted)
        ]
        max_width = width - 2 * MARGIN
        subtitle = next((s for s in subtitles if text_width(s, SUBTITLE_SIZE) <= max_width), subtitles[-1])
        fig.text(
            MARGIN / width, 1 - 54 / height, subtitle, va="center", size=SUBTITLE_SIZE, color=MUTED_TEXT_COLOR
        )


# Global chart instance
_chart_instance: StonksChart | None = None


def get_chart_instance() -> StonksChart:
    """Get or create the global chart instance."""
    global _chart_instance
    if _chart_instance is None:
        _chart_instance = StonksChart()
    return _chart_instance


async def get_chart_png(days: int, tickers: Sequence[str]) -> tuple[bytes, dict[str, str]]:
    """Create a PNG chart in a worker thread so the event loop keeps running."""
    chart = get_chart_instance()
    return await asyncio.to_thread(chart.create_png, days, tickers)


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point: show a chart in a window, or save it with --save."""
    parser = argparse.ArgumentParser(description="Normalized price comparison charts for crypto and stocks.")
    parser.add_argument("args", nargs="*", metavar="ARG", help="[days] [ticker ...], e.g. 30 BTC ETH X:AAPL")
    parser.add_argument("--save", action="store_true", help="save the chart to --out-dir instead of showing it")
    parser.add_argument("--format", choices=("png", "svg"), default="png", help="image format for --save")
    parser.add_argument("--out-dir", default="pics", help="directory for --save (default: pics)")
    parser.add_argument("--strict", action="store_true", help="fail instead of skipping tickers without data")
    options = parser.parse_args(argv)

    load_dotenv()
    logging.basicConfig(level=log_level_from_env(), format="%(levelname)s %(name)s: %(message)s")

    figure_factory: Callable[..., Figure] = Figure
    if not options.save:
        import matplotlib.pyplot as plt  # only needed for the interactive window
        figure_factory = plt.figure

    try:
        days, tickers = parse_request(options.args)
        fig, failures = get_chart_instance().create(days, tickers, figure_factory)
    except StonksError as e:
        logger.error("%s", e)
        return 1

    if failures and options.strict:
        logger.error("Not saving an incomplete chart, skipped %s", describe_failures(failures))
        return 1

    if options.save:
        os.makedirs(options.out_dir, exist_ok=True)
        filename = os.path.join(options.out_dir, chart_filename(options.args, options.format))
        fig.savefig(filename, format=options.format, dpi=FIGURE_DPI)
        logger.info("Chart saved as %s", filename)
    else:
        plt.show()
    return 0


if __name__ == "__main__":
    sys.exit(main())
