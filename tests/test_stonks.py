"""Tests for stonks.py. No network access: providers and HTTP responses are faked."""

import asyncio
import datetime
import json
import logging
import socket
import threading
import time
import weakref

import matplotlib.pyplot as plt
import numpy as np
import pytest
import urllib3
from matplotlib.backends.backend_agg import FigureCanvasAgg

import stonks
from stonks import StonksChart, StonksError

HOUR_MS = 3_600_000
START_MS = 1_760_000_000_000
DEFAULT_TICKERS = ["BTC", "ETH", "XMR", "AVAX"]


def make_series(n=100, start=START_MS, first=1.0, last=2.0):
    """Hourly (timestamps, prices) moving linearly from `first` to `last`."""
    return np.arange(n, dtype=float) * HOUR_MS + start, np.linspace(first, last, n)


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status = status
        self.data = json.dumps(payload).encode()


class FakeHTTP:
    """Stands in for urllib3.PoolManager: records requests, replies with canned responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def request(self, method, url, fields=None):
        self.requests.append((method, url, fields))
        return self.responses.pop(0)


def provider_with(provider_class, *responses, api_key=None):
    provider = provider_class(api_key)
    provider.http = FakeHTTP(*responses)
    return provider


def polygon_with_bars(*bars, api_key="key"):
    """Polygon.io provider that answers one request with (timestamp, price) bars."""
    results = [{"t": timestamp, "c": price} for timestamp, price in bars]
    return provider_with(stonks.PolygonProvider, FakeResponse(200, {"results": results}), api_key=api_key)


def utc_ms(time):
    """Milliseconds since the epoch for a UTC time like 2026-12-18T23:00."""
    return datetime.datetime.fromisoformat(time + "+00:00").timestamp() * 1000


@pytest.fixture
def chart():
    """Chart with fake data: BTC rises, ETH falls, X: stocks rise, anything else is unknown."""
    chart = StonksChart()
    data = {"bitcoin": make_series(first=1, last=2), "ethereum": make_series(first=2, last=1)}

    def coingecko_history(coin_id, days):
        if coin_id not in data:
            raise StonksError("not found on CoinGecko")
        return data[coin_id]

    chart.coingecko_provider.get_historical_data = coingecko_history
    chart.coingecko_provider._lookup_coins = lambda tickers: {}
    chart.polygon_provider.get_historical_data = lambda symbol, days: make_series(n=50, first=3, last=4)
    return chart


@pytest.fixture
def closed_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


# --- argument parsing ---------------------------------------------------------------------------

def test_parse_request_defaults():
    assert stonks.parse_request([]) == (365, DEFAULT_TICKERS)
    assert stonks.parse_request(["7"]) == (7, DEFAULT_TICKERS)


def test_parse_request_normalizes_tickers():
    assert stonks.parse_request(["30", "btc", "x:aapl", "BTC"]) == (30, ["BTC", "X:AAPL"])


def test_parse_request_keeps_the_lowercase_letters_of_preferred_shares_and_rights():
    # Polygon.io symbols are case-sensitive: BACPB, TYP and CELGR don't exist
    assert stonks.parse_request(["30", "X:BACpB", "x:BACpB", "x:shop", "Pepe"]) == (30, ["X:BACpB", "X:SHOP", "PEPE"])
    assert stonks.parse_request(["30", "x:TYp", "X:CELGr", "x:uber"]) == (30, ["X:TYp", "X:CELGr", "X:UBER"])


@pytest.mark.parametrize("days", ["abc", "0", "-5", "3651", "1.5", "@everyone"])
def test_parse_request_rejects_bad_days(days):
    with pytest.raises(StonksError, match="Days must be a whole number"):
        stonks.parse_request([days])


@pytest.mark.parametrize("ticker", ["@everyone", "<@123>", "a/b", "../x", "x?y", "#x", "a" * 81])
def test_parse_request_rejects_bad_tickers(ticker):
    with pytest.raises(StonksError, match="Tickers may only contain .* at most 80 characters"):
        stonks.parse_request(["30", ticker])


def test_parse_request_accepts_long_coin_ids():
    coin_id = "blackrock-usd-institutional-digital-liquidity-fund"
    assert stonks.parse_request(["30", coin_id]) == (30, [coin_id.upper()])


def test_parse_request_limits_ticker_count():
    with pytest.raises(StonksError, match="At most 10 tickers"):
        stonks.parse_request(["30"] + [f"T{i}" for i in range(11)])


@pytest.mark.parametrize("args", [["@everyone"], ["30", "@everyone"]])
def test_parse_errors_do_not_echo_input(args):
    with pytest.raises(StonksError) as excinfo:
        stonks.parse_request(args)
    assert "@" not in str(excinfo.value)


# --- chart creation -----------------------------------------------------------------------------

def end_labels(fig):
    """{name: change} as written at the ends of the lines."""
    texts = [text.get_text() for text in fig.axes[0].texts]
    return dict(zip(texts[::2], texts[1::2]))


def subtitle(fig):
    return fig.texts[-1].get_text()


def assert_texts_fit(fig):
    """No text is cut off at the edges of the image, and no two labels at the line ends overlap."""
    canvas = FigureCanvasAgg(fig)
    canvas.draw()
    ax = fig.axes[0]
    for text in [*fig.texts, *ax.texts, *ax.get_xticklabels(), *ax.get_yticklabels()]:
        box = text.get_window_extent(canvas.get_renderer())
        assert box.x0 >= 0 and box.y0 >= 0, text
        assert box.x1 <= fig.bbox.width and box.y1 <= fig.bbox.height, text
    boxes = [text.get_window_extent(canvas.get_renderer()) for text in ax.texts]
    assert not any(a.overlaps(b) for i, a in enumerate(boxes) for b in boxes[i + 1:])


def test_skipped_ticker_does_not_shift_labels(chart):
    fig, failures = chart.create(30, ["BTC", "FOO", "ETH"])
    ax = fig.axes[0]
    lines = {line.get_label(): line.get_ydata() for line in ax.get_lines()}
    assert list(lines) == ["BTC", "ETH"]
    assert lines["BTC"][-1] > lines["BTC"][0]  # rising data is labeled BTC
    assert lines["ETH"][-1] < lines["ETH"][0]  # falling data is labeled ETH
    assert end_labels(fig) == {"BTC": "+100.0%", "ETH": "\N{MINUS SIGN}50.0%"}
    assert failures == {"FOO": "not found on CoinGecko"}


def test_all_tickers_failing_raises_with_reasons(chart):
    with pytest.raises(StonksError, match=r"FOO \(not found on CoinGecko\)"):
        chart.create(30, ["FOO"])


def test_longest_failure_message_fits_in_a_discord_message(chart):
    responses = [FakeResponse(200, {})] * stonks.MAX_TICKERS
    chart.polygon_provider = provider_with(stonks.PolygonProvider, *responses, api_key="key")
    _, tickers = stonks.parse_request(["30", *(f"X:{i}".ljust(80, "A") for i in range(stonks.MAX_TICKERS))])
    with pytest.raises(StonksError, match="no data for this period") as excinfo:
        chart.create(30, tickers)
    assert len(f"Error generating chart: {excinfo.value}") <= 2000


def test_x_axis_covers_every_series(chart):
    stock = make_series(n=5 * 24)  # starts first, ends two days early
    crypto = make_series(n=7 * 24, start=START_MS + 5 * 60_000)
    chart.polygon_provider.get_historical_data = lambda symbol, days: stock
    chart.coingecko_provider.get_historical_data = lambda coin_id, days: crypto
    fig, _ = chart.create(7, ["X:AAPL", "BTC"])
    xmin, xmax = fig.axes[0].get_xlim()
    assert xmin <= stock[0][0]
    assert xmax >= crypto[0][-1]


def test_series_with_a_single_point_is_visible(chart):
    chart.polygon_provider.get_historical_data = lambda symbol, days: make_series(n=1)
    fig, _ = chart.create(365, ["BTC", "X:NEW"])
    line = fig.axes[0].get_lines()[1]
    assert (line.get_label(), line.get_marker(), list(line.get_ydata())) == ("X:NEW", "o", [0])
    assert end_labels(fig)["NEW"] == "0.0%"


def test_changes_are_relative_to_the_first_nonzero_price(chart):
    timestamps, _ = make_series(n=4)
    chart.coingecko_provider.get_historical_data = lambda coin_id, days: (timestamps, np.array([0, 2, 0, 3.0]))
    fig, _ = chart.create(1, ["BTC"])
    line = fig.axes[0].get_lines()[0]
    assert list(line.get_xdata()) == list(timestamps[1:])
    assert list(line.get_ydata()) == pytest.approx([0, -100, 50])


@pytest.mark.parametrize("days", [1, 3, 14, 30, 365, 3650])
def test_texts_fit_with_the_most_and_longest_tickers(chart, days):
    # All lines end at about the same price, and one starts much later than the others
    def history(symbol, days):
        n = 20 if symbol.startswith("9") else 100
        return np.linspace(START_MS - days * stonks.DAY_MS * n / 100, START_MS, n), np.linspace(1, 150, n)

    chart.polygon_provider.get_historical_data = history
    _, tickers = stonks.parse_request([str(days), *(f"X:{i}".ljust(80, "W") for i in range(stonks.MAX_TICKERS))])
    fig, _ = chart.create(days, tickers)
    assert_texts_fit(fig)
    styles = {(line.get_color(), line.get_linestyle()) for line in fig.axes[0].get_lines()}
    assert len(styles) == stonks.MAX_TICKERS


def test_stocks_keep_their_prefix_only_next_to_a_coin_of_the_same_name():
    assert stonks.display_names(["X:AAPL", "X:ETH", "BTC", "X:BTC"]) == ["AAPL", "ETH", "BTC", "X:BTC"]


@pytest.mark.parametrize(
    "positions, expected",
    [
        ([0.5], [0.5]),
        ([0.9, 0.1, 0.5], [0.9, 0.1, 0.5]),  # far enough apart
        ([0.5, 0.52], [0.46, 0.56]),
        ([0.0, 0.0, 0.8], [0.0, 0.1, 0.8]),  # not below the bottom
        ([1.0, 0.99, 0.98], [1.0, 0.9, 0.8]),  # not above the top
    ],
)
def test_spread_labels(positions, expected):
    assert stonks.spread_labels(positions, 0.1, 1) == pytest.approx(expected)


@pytest.mark.parametrize(
    "start, days, expected",
    [
        ("2026-12-18T23:00", 3, ["19 Dec", "12:00", "20 Dec", "12:00", "21 Dec", "12:00"]),
        ("2026-12-25T12:00", 14, ["27 Dec", "29 Dec", "31 Dec", "2 Jan", "4 Jan", "6 Jan", "8 Jan"]),
        ("2025-12-22T00:00", 365, ["Jan\n2026", "Mar", "May", "Jul", "Sep", "Nov"]),
        ("2025-06-15T00:00", 365, ["Jul\n2025", "Sep", "Nov", "Jan\n2026", "Mar", "May"]),
        ("2016-12-24T00:00", 3650, ["2018", "2020", "2022", "2024", "2026"]),
    ],
)
def test_time_ticks_are_round_dates(start, days, expected):
    start = datetime.datetime.fromisoformat(start + "+00:00").timestamp() * 1000
    ticks, labels = stonks.time_ticks(start, start + days * stonks.DAY_MS)
    assert labels == expected
    assert start <= ticks[0] and ticks[-1] <= start + days * stonks.DAY_MS


def test_time_ticks_are_neither_missing_nor_crowded():
    for days in range(stonks.MIN_DAYS, stonks.MAX_DAYS + 1):
        ticks, labels = stonks.time_ticks(START_MS, START_MS + days * stonks.DAY_MS)
        assert 4 <= len(ticks) == len(labels) <= stonks.MAX_TIME_TICKS, days


def test_missing_polygon_key_only_skips_stocks(chart):
    chart.polygon_provider = stonks.PolygonProvider(None)
    _, failures = chart.create(30, ["BTC", "X:AAPL"])
    assert failures == {"X:AAPL": "POLYGON API key not set"}


def test_malformed_polygon_key_only_skips_stocks(chart):
    chart.polygon_provider = stonks.PolygonProvider("\u201cSECRET\u201d")
    _, failures = chart.create(30, ["BTC", "X:AAPL"])
    assert failures == {"X:AAPL": "the Polygon.io API key contains invalid characters"}


def test_failed_coin_lookup_only_skips_looked_up_tickers(chart):
    def failing_lookup(tickers):
        raise StonksError("CoinGecko rate limit hit")

    chart.coingecko_provider._lookup_coins = failing_lookup
    series, failures = chart.fetch(30, ["BTC", "HYPE", "X:AAPL"])
    assert [s.label for s in series] == ["BTC", "X:AAPL"]
    assert failures == {"HYPE": "CoinGecko rate limit hit"}


@pytest.mark.parametrize(
    "days, covered, title, missing",
    [
        (3650, 725, "Price change over 3650 days", "data covers 725 of 3650 days"),
        (365, 0, "Price change over 365 days", "data covers 1 of 365 days"),
        (365, 358, "Price change over 365 days", None),  # weekends and holidays at the edges
        (3, 0.6, "Price change over 3 days", None),
        (1, 1, "Price change over the last day", None),
    ],
)
def test_title_mentions_missing_data(chart, days, covered, title, missing):
    data = np.array([0, covered]) * stonks.DAY_MS + START_MS, np.array([1.0, 2.0])
    chart.polygon_provider.get_historical_data = lambda symbol, days: data
    fig, _ = chart.create(days, ["X:AAPL"])
    assert fig.get_suptitle() == title
    assert subtitle(fig).partition("(UTC)")[2].strip(" \N{MIDDLE DOT}") == (missing or "")


def test_subtitle_mentions_lines_that_start_later(chart):
    late = make_series(n=5 * 24, start=START_MS + 25 * stonks.DAY_MS)
    chart.coingecko_provider.get_historical_data = lambda coin_id, days: make_series(n=30 * 24)
    chart.polygon_provider.get_historical_data = lambda symbol, days: late
    assert subtitle(chart.create(30, ["BTC", "X:NEW"])[0]).endswith("NEW only from 3 Nov 2025")
    assert subtitle(chart.create(30, ["BTC", "X:NEW", "X:NEWER"])[0]).endswith("2 lines start later")


def test_subtitle_mentions_lines_that_end_earlier(chart):
    # Otherwise a delisted stock looks like its price hasn't changed since
    ended = make_series(n=5 * 24)
    chart.coingecko_provider.get_historical_data = lambda coin_id, days: make_series(n=30 * 24)
    chart.polygon_provider.get_historical_data = lambda symbol, days: ended
    assert subtitle(chart.create(30, ["BTC", "X:OLD"])[0]).endswith("OLD only until 14 Oct 2025")
    assert subtitle(chart.create(30, ["BTC", "X:OLD", "X:OLDER"])[0]).endswith("2 lines end earlier")


def test_longest_subtitle_fits(chart):
    # The data is too short, several lines start late and several end early
    def history(symbol, days):
        start, end = {"L": (700, 730), "E": (0, 30)}.get(symbol[0], (0, 730))
        return np.linspace(start, end, 50) * stonks.DAY_MS + START_MS, np.linspace(1, 2, 50)

    chart.polygon_provider.get_historical_data = history
    tickers = ["X:ALL", *(f"X:L{i}" for i in range(4)), *(f"X:E{i}" for i in range(5))]
    fig, _ = chart.create(3650, tickers)
    assert_texts_fit(fig)
    for note in ("data covers 730 of 3650 days", "4 lines start later", "5 lines end earlier"):
        assert note in subtitle(fig)


def test_create_png_frees_the_figure(chart):
    figures = []
    create_chart = chart._create_matplotlib_chart

    def tracking_create_chart(*args):
        fig = create_chart(*args)
        figures.append(weakref.ref(fig))
        return fig

    chart._create_matplotlib_chart = tracking_create_chart
    png, failures = chart.create_png(30, ["BTC", "ETH"])
    assert png.startswith(b"\x89PNG")
    assert failures == {}
    assert plt.get_fignums() == []
    assert figures[0]() is None  # freed right away, not whenever the garbage collector next runs


@pytest.mark.parametrize(
    "change, decimals, expected",
    [
        (4.42, 1, "+4.4%"), (-49.27, 1, "\N{MINUS SIGN}49.3%"), (12626.4, 1, "+12,626.4%"),
        (-0.04, 1, "0.0%"), (20, 0, "+20%"), (0, 0, "0%"),
    ],
)
def test_format_change(change, decimals, expected):
    assert stonks.format_change(change, decimals) == expected


@pytest.mark.parametrize(
    "value, expected",
    [(None, logging.INFO), ("debug", logging.DEBUG), ("WARNING", logging.WARNING), ("nonsense", logging.INFO)],
)
def test_log_level_from_env(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("LOG_LEVEL", raising=False)
    else:
        monkeypatch.setenv("LOG_LEVEL", value)
    assert stonks.log_level_from_env() == expected


def test_get_chart_png_does_not_block_the_event_loop(monkeypatch):
    class SlowChart:
        def create_png(self, days, tickers):
            time.sleep(1)  # stands in for slow API calls and rendering
            return b"png", {}

    monkeypatch.setattr(stonks, "_chart_instance", SlowChart())

    async def scenario():
        loop = asyncio.get_running_loop()
        started = loop.time()
        timer = loop.create_future()
        loop.call_later(0.1, lambda: timer.set_result(loop.time() - started))
        result = await stonks.get_chart_png(30, ["BTC"])
        return result, timer.result()

    result, timer_delay = asyncio.run(scenario())
    assert result == (b"png", {})
    assert timer_delay < 0.5


# --- HTTP and providers -------------------------------------------------------------------------

@pytest.mark.parametrize(
    "status, message",
    [(429, "rate limit"), (401, "check the API key"), (404, "not found on CoinGecko"), (502, "HTTP 502")],
)
def test_http_errors_become_clear_messages(status, message):
    provider = provider_with(stonks.CoinGeckoProvider, FakeResponse(status))
    with pytest.raises(StonksError, match=message) as excinfo:
        provider._get_json("https://api.example/x")
    assert "Unexpected" not in str(excinfo.value)


def test_api_keys_are_sent_in_headers_not_urls():
    assert stonks.PolygonProvider("SECRET").http.headers == {"Authorization": "Bearer SECRET"}
    assert stonks.CoinGeckoProvider("SECRET").http.headers == {"x-cg-demo-api-key": "SECRET"}

    polygon = polygon_with_bars((time.time() * 1000, 2), api_key="SECRET")
    coingecko = provider_with(stonks.CoinGeckoProvider, FakeResponse(200, {"prices": [[1, 2]]}), api_key="SECRET")
    polygon.get_historical_data("AAPL", 30)
    coingecko.get_historical_data("bitcoin", 30)
    for provider in (polygon, coingecko):
        _, url, fields = provider.http.requests[0]
        assert "SECRET" not in url + json.dumps(fields)


def test_line_breaks_around_api_keys_are_removed():
    # http.client rejects them with an error message that contains the key
    assert stonks.PolygonProvider("SECRET\n").http.headers == {"Authorization": "Bearer SECRET"}
    assert stonks.CoinGeckoProvider(" SECRET\r\n").http.headers == {"x-cg-demo-api-key": "SECRET"}


@pytest.mark.parametrize("key", ["\u201cSECRET\u201d", "SECRET\u200b", "SEC\nRET", "SEC\x00RET"])
@pytest.mark.parametrize("provider_class", [stonks.PolygonProvider, stonks.CoinGeckoProvider])
def test_malformed_api_keys_are_reported_without_being_sent_or_logged(provider_class, key, caplog):
    provider = provider_with(provider_class, api_key=key)
    with pytest.raises(StonksError, match="API key contains invalid characters") as excinfo:
        provider._get_json("https://api.example/x")
    assert provider.http.requests == []
    assert "SEC" not in str(excinfo.value) + caplog.text


@pytest.mark.parametrize("days, interval", [(1, "minute"), (45, "minute"), (46, "day"), (365, "day")])
def test_long_stock_charts_use_daily_bars(days, interval):
    provider = polygon_with_bars((time.time() * 1000, 2))
    provider.get_historical_data("AAPL", days)
    _, url, _ = provider.http.requests[0]
    assert f"/range/1/{interval}/" in url


def test_minute_bars_fit_in_one_response():
    # Beyond the limit Polygon.io drops the newest bars; US stocks trade up to 23 hours a day
    weeks, extra_days = divmod(stonks.MAX_MINUTE_BAR_DAYS + stonks.STOCK_LOOKBACK_DAYS, 7)
    trading_days = weeks * 5 + min(extra_days, 5)
    assert trading_days * 23 * 60 <= stonks.POLYGON_MAX_BARS


@pytest.fixture
def tuesday(monkeypatch):
    """Set the time to Tuesday, 22 Dec 2026, 05:00 UTC (midnight in New York)."""
    now = utc_ms("2026-12-22T05:00")
    monkeypatch.setattr(stonks.time, "time", lambda: now / 1000)
    return now


def test_stock_changes_include_the_gap_after_a_weekend(tuesday):
    # The chart starts on Saturday, when the market is closed: the price is still Friday's
    monday = [(utc_ms("2026-12-21T02:00"), 90), (utc_ms("2026-12-21T21:00"), 99)]
    provider = polygon_with_bars((utc_ms("2026-12-18T21:00"), 80), (utc_ms("2026-12-19T00:59"), 100), *monday)
    timestamps, prices = provider.get_historical_data("AAPL", 3)
    assert list(prices) == [100, 90, 99]
    assert list(timestamps) == [tuesday - 3 * stonks.DAY_MS, *(t for t, _ in monday)]
    fetched_from = int(provider.http.requests[0][1].split("/")[-2])
    assert fetched_from == tuesday - (3 + stonks.STOCK_LOOKBACK_DAYS) * stonks.DAY_MS


@pytest.mark.parametrize("stamp", ["05:00", "02:00"])
@pytest.mark.parametrize("now, expected", [("15:00", [100, 110, 120]), ("19:00", [100, 110, 120]), ("22:00", [110, 120])])
def test_daily_bars_count_from_when_the_market_closes(monkeypatch, now, expected, stamp):
    # Bars are stamped at midnight in New York (05:00 UTC) or at 21:00 the evening before (02:00 UTC),
    # but their price is from 21:00 UTC
    now = utc_ms(f"2026-12-22T{now}")
    monkeypatch.setattr(stonks.time, "time", lambda: now / 1000)
    start = now - 60 * stonks.DAY_MS  # Friday, 23 Oct
    days = ("2026-10-22", 100), ("2026-10-23", 110), ("2026-12-22", 120)
    bars = [(utc_ms(f"{day}T{stamp}"), price) for day, price in days]
    timestamps, prices = polygon_with_bars(*bars).get_historical_data("AAPL", 60)
    assert list(prices) == expected
    assert timestamps[0] == start
    assert timestamps[-1] == min(now, utc_ms("2026-12-22T21:00"))  # never in the future
    assert all(np.diff(timestamps) > 0)


def test_new_stocks_start_at_their_first_price(tuesday):
    bars = [(utc_ms("2026-12-21T15:00"), 50), (utc_ms("2026-12-21T16:00"), 60)]
    timestamps, prices = polygon_with_bars(*bars).get_historical_data("NEW", 3)
    assert list(zip(timestamps, prices)) == bars


def test_stocks_without_trades_in_the_period_have_no_data(tuesday):
    provider = polygon_with_bars((utc_ms("2026-12-18T21:00"), 80))
    with pytest.raises(StonksError, match="no data for this period"):
        provider.get_historical_data("OLD", 3)


def test_network_errors_do_not_leak_api_keys(monkeypatch, closed_port, caplog):
    monkeypatch.setattr(stonks, "POLYGON_BASE_URL", f"http://127.0.0.1:{closed_port}")
    provider = stonks.PolygonProvider("SECRET")
    with pytest.raises(StonksError, match="could not reach Polygon.io") as excinfo:
        provider.get_historical_data("AAPL", 30)
    assert "SECRET" not in str(excinfo.value)
    assert "SECRET" not in caplog.text


@pytest.fixture
def dropping_server():
    """Start a server that drops the first `drops` connections and answers the others with {}."""
    servers = []

    def start(drops):
        server = socket.create_server(("127.0.0.1", 0))
        servers.append(server)
        connections = []

        def serve():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return  # closed at the end of the test
                with conn:
                    connections.append(conn)
                    conn.recv(65536)
                    if len(connections) > drops:
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")

        threading.Thread(target=serve, daemon=True).start()
        return f"http://127.0.0.1:{server.getsockname()[1]}/x", connections

    yield start
    for server in servers:
        server.close()


def test_dropped_connections_are_retried_once(dropping_server):
    url, connections = dropping_server(drops=1)
    assert stonks.CoinGeckoProvider()._get_json(url) == {}
    assert len(connections) == 2

    url, connections = dropping_server(drops=5)
    with pytest.raises(StonksError, match="could not reach CoinGecko"):
        stonks.CoinGeckoProvider()._get_json(url)
    assert len(connections) == 2


def test_simultaneous_charts_reuse_their_connections(caplog):
    # Both requests are answered only once both have arrived, so they need two connections
    both_arrived = threading.Barrier(stonks.MAX_CONCURRENT_CHARTS, timeout=5)

    def serve(conn):
        with conn:
            conn.recv(65536)
            both_arrived.wait()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            conn.recv(65536)  # keep the connection open until the client closes it

    def accept():
        for _ in range(stonks.MAX_CONCURRENT_CHARTS):
            threading.Thread(target=serve, args=server.accept()[:1], daemon=True).start()

    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(target=accept, daemon=True).start()
        provider = stonks.CoinGeckoProvider()
        url = f"http://127.0.0.1:{server.getsockname()[1]}/x"
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(provider._get_json(url)), daemon=True)
            for _ in range(stonks.MAX_CONCURRENT_CHARTS)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        provider.http.clear()
    assert results == [{}] * stonks.MAX_CONCURRENT_CHARTS
    assert "Connection pool is full" not in caplog.text


def test_requests_time_out(monkeypatch):
    # A server that accepts connections but never answers
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    monkeypatch.setattr(stonks, "HTTP_TIMEOUT", urllib3.Timeout(connect=1, read=0.5))
    provider = stonks.CoinGeckoProvider()
    result = {}

    def call():
        try:
            provider._get_json(f"http://127.0.0.1:{server.getsockname()[1]}/hang")
        except StonksError as e:
            result["error"] = str(e)

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(timeout=10)
    server.close()
    assert not thread.is_alive()
    assert result == {"error": "could not reach CoinGecko"}


def test_rate_limits_are_not_retried():
    # urllib3 would otherwise sleep for as long as Retry-After says, then try again
    assert not stonks.HTTP_RETRIES.is_retry("GET", 429, has_retry_after=True)
    assert stonks.HTTP_RETRIES.is_retry("GET", 503)


def test_known_coin_symbols_need_no_lookup():
    provider = provider_with(stonks.CoinGeckoProvider)  # any request would fail: no canned responses
    assert provider.resolve_coin_ids(["BTC", "sol", "DOGE", "UNI"]) == ({
        "BTC": "bitcoin", "sol": "solana", "DOGE": "dogecoin", "UNI": "uniswap",
    }, {})


def test_known_coin_ids_are_not_mistaken_for_memecoin_symbols():
    # CoinGecko lists memecoins with symbols like BITCOIN and ETHEREUM
    provider = provider_with(stonks.CoinGeckoProvider)  # any request would fail: no canned responses
    assert provider.resolve_coin_ids(["BITCOIN", "ethereum", "AVALANCHE-2"]) == ({
        "BITCOIN": "bitcoin", "ethereum": "ethereum", "AVALANCHE-2": "avalanche-2",
    }, {})


def test_unknown_tickers_resolve_to_largest_coin_and_are_cached():
    by_symbol = [
        {"symbol": "pepe", "id": "pepe", "market_cap": 3_000},
        {"symbol": "wif", "id": "dogwifcoin", "market_cap": 2_000},
        {"symbol": "wif", "id": "smaller-wif", "market_cap": 1_000},
        {"symbol": "wif", "id": "unranked-wif", "market_cap": None},
    ]
    by_id = [
        {"symbol": "pepe", "id": "pepe", "market_cap": 3_000},
        {"symbol": "pol", "id": "matic-network", "market_cap": None},
    ]
    provider = provider_with(stonks.CoinGeckoProvider, FakeResponse(200, by_symbol), FakeResponse(200, by_id))
    assert provider.resolve_coin_ids(["PEPE", "WIF", "MATIC-NETWORK", "UNLISTED"]) == ({
        "PEPE": "pepe", "WIF": "dogwifcoin", "MATIC-NETWORK": "matic-network", "UNLISTED": "unlisted",
    }, {})
    assert all(url.endswith("/coins/markets") for _, url, _ in provider.http.requests)
    symbol_fields, id_fields = (fields for _, _, fields in provider.http.requests)
    assert symbol_fields["symbols"] == id_fields["ids"] == "pepe,wif,matic-network,unlisted"
    assert "ids" not in symbol_fields  # CoinGecko would ignore the symbols

    assert provider.resolve_coin_ids(["WIF", "MATIC-NETWORK"]) == ({
        "WIF": "dogwifcoin", "MATIC-NETWORK": "matic-network",
    }, {})
    assert len(provider.http.requests) == 2


@pytest.mark.parametrize(
    "symbol_market_cap, id_market_cap, coin_id",
    [(2_388, 1_289_585_560, "just"), (None, 5, "just"), (5, None, "justcoin"), (5, 3, "justcoin")],
)
def test_coin_ids_are_not_mistaken_for_symbols_of_smaller_coins(symbol_market_cap, id_market_cap, coin_id):
    # JUST is the id of a large coin (symbol JST) and the symbol of a tiny one
    provider = provider_with(
        stonks.CoinGeckoProvider,
        FakeResponse(200, [{"symbol": "just", "id": "justcoin", "market_cap": symbol_market_cap}]),
        FakeResponse(200, [{"symbol": "jst", "id": "just", "market_cap": id_market_cap}]),
    )
    assert provider.resolve_coin_ids(["JUST"]) == ({"JUST": coin_id}, {})


@pytest.mark.parametrize(
    "responses, reason",
    [
        ([FakeResponse(429)], "rate limit"),
        ([FakeResponse(200, {"error": "nonsense"})], "unexpected response"),
        ([FakeResponse(200, [{"symbol": "lit", "id": "tiny-lit"}]), FakeResponse(429)], "rate limit"),
    ],
)
def test_failed_coin_lookup_is_reported_instead_of_guessing(responses, reason):
    provider = provider_with(stonks.CoinGeckoProvider, *responses)
    coin_ids, failures = provider.resolve_coin_ids(["BTC", "LIT"])
    assert coin_ids == {"BTC": "bitcoin"}
    assert list(failures) == ["LIT"]
    assert reason in failures["LIT"]


def test_coingecko_rejects_more_than_365_days():
    provider = provider_with(stonks.CoinGeckoProvider)
    with pytest.raises(StonksError, match="365 days"):
        provider.get_historical_data("bitcoin", 366)


def test_user_input_is_escaped_in_urls():
    provider = provider_with(stonks.CoinGeckoProvider, FakeResponse(404))
    with pytest.raises(StonksError, match="not found"):
        provider.get_historical_data("../../evil?x=1#", 30)
    _, url, _ = provider.http.requests[0]
    assert url.endswith("/coins/..%2F..%2Fevil%3Fx%3D1%23/market_chart")


def test_malformed_responses_become_stonks_errors():
    polygon = provider_with(stonks.PolygonProvider, FakeResponse(200, {"results": [{"t": 1}]}), api_key="key")
    coingecko = provider_with(stonks.CoinGeckoProvider, FakeResponse(200, {"prices": "nonsense"}))
    with pytest.raises(StonksError, match="unexpected response"):
        polygon.get_historical_data("AAPL", 30)
    with pytest.raises(StonksError, match="unexpected response"):
        coingecko.get_historical_data("bitcoin", 30)


# --- command line -------------------------------------------------------------------------------

@pytest.fixture
def cli(chart, monkeypatch):
    monkeypatch.setattr(stonks, "_chart_instance", chart)
    monkeypatch.setattr(stonks, "load_dotenv", lambda: None)
    return stonks.main


def test_cli_saves_charts_named_after_the_command(cli, tmp_path):
    assert cli(["--save", "--format", "svg", "--out-dir", str(tmp_path), "365", "BTC", "X:GOOG"]) == 0
    assert cli(["--save", "--out-dir", str(tmp_path)]) == 0
    assert sorted(path.name for path in tmp_path.iterdir()) == ["!stonks.png", "!stonks_365_BTC_X-GOOG.svg"]


def test_cli_shortens_long_file_names(cli, tmp_path):
    # File systems allow at most 255 characters; the names must still differ
    for last in "AB":
        tickers = [f"X:{i}".ljust(80, last) for i in range(stonks.MAX_TICKERS)]
        assert cli(["--save", "--out-dir", str(tmp_path), "30", *tickers]) == 0
    names = [path.name for path in tmp_path.iterdir()]
    assert len(names) == 2
    assert all(name.startswith("!stonks_30_X-0") and name.endswith(".png") and len(name) == 255 for name in names)


def test_cli_strict_refuses_incomplete_charts(cli, tmp_path):
    assert cli(["--save", "--strict", "--out-dir", str(tmp_path), "30", "BTC", "FOO"]) == 1
    assert list(tmp_path.iterdir()) == []


def test_cli_rejects_invalid_input(cli, tmp_path):
    assert cli(["--save", "--out-dir", str(tmp_path), "abc"]) == 1
    assert list(tmp_path.iterdir()) == []
