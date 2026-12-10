"""Open positions and the close that sells or buys them back.

Nothing here talks to an exchange. The client is a fake, and a refused close
must leave it with no order call at all.
"""

import asyncio

import pytest
from fastapi import HTTPException

from condor.open_positions import (
    account_summaries,
    find_open,
    floor_to_step,
    perp_rows,
    spot_rows,
    validate_close,
)
from condor.server_data_service import ServerDataType
from condor.web.models import WebUser
from condor.web.routes.positions import (
    ClosePositionBody,
    close_position,
    get_open_positions,
)
from mcp_servers.hummingbot_api.hummingbot_client import trading_rules_cache

_USER = WebUser(id=1, role="admin")


def _spot_state():
    return {
        "master_account": {
            "mexc": [
                {"token": "USDT", "units": 500, "value": 500},
                {
                    "token": "SOL",
                    "units": 2.5,
                    "available_units": 2,
                    "value": 350,
                    "avg_price": 120,
                },
                {"token": "DUST", "units": 1, "value": 0.001},
            ],
            "mexc_perpetual": [
                {"token": "USDT", "units": 100, "value": 100},
                {"token": "SOL", "units": 9, "value": 1000},
            ],
        },
        "second": {
            "mexc": [
                {"token": "USDC", "units": 10, "value": 10},
                {"token": "BTC", "units": 0.01, "value": 900, "price": 90000},
            ],
        },
    }


def test_spot_holdings_skip_quotes_dust_and_perp_margin():
    rows = spot_rows(_spot_state())
    keys = {(row["account"], row["connector"], row["trading_pair"]) for row in rows}
    assert keys == {
        ("master_account", "mexc", "SOL-USDT"),
        ("second", "mexc", "BTC-USDC"),
    }
    sol = next(row for row in rows if row["trading_pair"] == "SOL-USDT")
    assert sol["kind"] == "spot"
    assert sol["side"] == "HOLD"
    assert sol["amount"] == 2.5
    assert sol["closable"] == 2
    assert sol["entry_price"] == 120
    assert sol["mark_price"] == 140
    assert sol["unrealized_pnl"] == pytest.approx(50)
    assert sol["leverage"] is None
    btc = next(row for row in rows if row["trading_pair"] == "BTC-USDC")
    assert btc["entry_price"] is None
    assert btc["mark_price"] == 90000


def test_perp_rows_keep_side_size_entry_mark_pnl_and_leverage():
    rows = perp_rows(
        [
            {
                "account_name": "master_account",
                "connector_name": "mexc_perpetual",
                "trading_pair": "AIOT_USDT",
                "side": "PositionSide.LONG",
                "amount": "30",
                "entry_price": "0.08",
                "unrealized_pnl": "1.5",
                "leverage": "2",
                "current_price": "0.09",
            },
            {
                "connector_name": "mexc_perpetual",
                "trading_pair": "BTC-USDT",
                "side": "SHORT",
                "amount": 0,
            },
            {"connector_name": "mexc_perpetual", "amount": 1},
        ]
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "perpetual"
    assert row["trading_pair"] == "AIOT-USDT"
    assert row["side"] == "LONG"
    assert row["amount"] == 30
    assert row["entry_price"] == 0.08
    assert row["mark_price"] == 0.09
    assert row["unrealized_pnl"] == 1.5
    assert row["leverage"] == 2
    assert row["account"] == "master_account"


def test_one_way_rows_take_side_from_the_signed_amount():
    raw = [
        {
            "account_name": "master_account",
            "connector_name": "binance_perpetual",
            "trading_pair": "APE-USDT",
            "side": "BOTH",
            "amount": 165460.0,
            "entry_price": 0.0604338631692,
            "unrealized_pnl": -2934.79,
            "leverage": 5.0,
        },
        {
            "account_name": "master_account",
            "connector_name": "binance_perpetual",
            "trading_pair": "BTC-USDT",
            "side": "PositionSide.BOTH",
            "amount": -0.4,
            "entry_price": 90000,
        },
        {
            "connector_name": "binance_perpetual",
            "trading_pair": "ETH-USDT",
            "amount": 1.5,
        },
        {
            "connector_name": "binance_perpetual",
            "trading_pair": "SOL-USDT",
            "position_side": "BOTH",
            "net_amount_base": -3,
        },
        {
            "connector_name": "binance_perpetual",
            "trading_pair": "XRP-USDT",
            "side": "BOTH",
            "amount": 0,
        },
        {
            "connector_name": "binance_perpetual",
            "trading_pair": "DOGE-USDT",
            "side": "FLAT",
            "amount": 8,
        },
        {
            "account_name": "master_account",
            "connector_name": "mexc_perpetual",
            "trading_pair": "AIOT-USDT",
            "side": "LONG",
            "amount": 30,
        },
        {
            "account_name": "master_account",
            "connector_name": "mexc_perpetual",
            "trading_pair": "WIF-USDT",
            "side": "SHORT",
            "amount": -12,
        },
    ]
    rows = perp_rows(raw)
    by_pair = {row["trading_pair"]: row for row in rows}
    assert set(by_pair) == {
        "APE-USDT",
        "BTC-USDT",
        "ETH-USDT",
        "SOL-USDT",
        "AIOT-USDT",
        "WIF-USDT",
    }
    ape = by_pair["APE-USDT"]
    assert ape["side"] == "LONG"
    assert ape["amount"] == 165460.0
    assert ape["closable"] == 165460.0
    assert ape["entry_price"] == pytest.approx(0.0604338631692)
    assert ape["unrealized_pnl"] == pytest.approx(-2934.79)
    assert ape["leverage"] == 5
    assert by_pair["BTC-USDT"]["side"] == "SHORT"
    assert by_pair["BTC-USDT"]["amount"] == 0.4
    assert by_pair["ETH-USDT"]["side"] == "LONG"
    assert by_pair["ETH-USDT"]["amount"] == 1.5
    assert by_pair["SOL-USDT"]["side"] == "SHORT"
    assert by_pair["SOL-USDT"]["amount"] == 3
    assert by_pair["AIOT-USDT"]["side"] == "LONG"
    assert by_pair["AIOT-USDT"]["amount"] == 30
    assert by_pair["WIF-USDT"]["side"] == "SHORT"
    assert by_pair["WIF-USDT"]["amount"] == 12

    found = find_open(
        "perpetual",
        raw,
        account="master_account",
        connector="binance_perpetual",
        trading_pair="APE-USDT",
        side="LONG",
    )
    assert found is not None and found["amount"] == 165460.0
    assert (
        find_open(
            "perpetual",
            raw,
            account="master_account",
            connector="binance_perpetual",
            trading_pair="APE-USDT",
            side="SHORT",
        )
        is None
    )
    short = find_open(
        "perpetual",
        raw,
        account="master_account",
        connector="binance_perpetual",
        trading_pair="BTC-USDT",
        side="SHORT",
    )
    assert short is not None and short["amount"] == 0.4


def test_consolidated_one_way_rows_use_the_signed_amount():
    from condor.web.routes.positions import merge_venue_positions

    rows = merge_venue_positions(
        [],
        [
            {
                "connector_name": "binance_perpetual",
                "trading_pair": "APE-USDT",
                "side": "BOTH",
                "amount": 10,
            },
            {
                "connector_name": "binance_perpetual",
                "trading_pair": "BTC-USDT",
                "side": "BOTH",
                "amount": -2,
            },
            {
                "connector_name": "binance_perpetual",
                "trading_pair": "ETH-USDT",
                "amount": -1.25,
            },
            {
                "connector_name": "mexc_perpetual",
                "trading_pair": "AIOT-USDT",
                "side": "SHORT",
                "amount": 4,
            },
            {
                "connector_name": "mexc_perpetual",
                "trading_pair": "WIF-USDT",
                "side": "LONG",
                "amount": -5,
            },
        ],
    )
    by_pair = {row["trading_pair"]: row for row in rows}
    assert by_pair["APE-USDT"]["position_side"] == "LONG"
    assert by_pair["APE-USDT"]["amount"] == 10
    assert by_pair["BTC-USDT"]["position_side"] == "SHORT"
    assert by_pair["BTC-USDT"]["amount"] == 2
    assert by_pair["ETH-USDT"]["position_side"] == "SHORT"
    assert by_pair["ETH-USDT"]["amount"] == 1.25
    assert by_pair["AIOT-USDT"]["position_side"] == "SHORT"
    assert by_pair["AIOT-USDT"]["amount"] == 4
    assert by_pair["WIF-USDT"]["position_side"] == "LONG"
    assert by_pair["WIF-USDT"]["amount"] == -5


def test_a_one_way_row_matches_leverage_on_its_signed_side():
    from condor.fetchers.account_settings import _match_row

    rows = [
        {
            "connector_name": "binance_perpetual",
            "trading_pair": "APE-USDT",
            "side": "BOTH",
            "amount": 165460.0,
            "leverage": 5,
        },
        {
            "connector_name": "binance_perpetual",
            "trading_pair": "BTC-USDT",
            "side": "BOTH",
            "amount": -0.4,
            "leverage": 3,
        },
        {
            "connector_name": "mexc_perpetual",
            "trading_pair": "AIOT-USDT",
            "side": "LONG",
            "amount": 30,
            "leverage": 2,
        },
    ]
    long = _match_row(rows, "APE-USDT", "LONG")
    assert long is not None and long["leverage"] == 5
    assert _match_row(rows, "APE-USDT", "SHORT") is None
    short = _match_row(rows, "BTC-USDT", "SHORT")
    assert short is not None and short["leverage"] == 3
    hedge = _match_row(rows, "AIOT-USDT", "LONG")
    assert hedge is not None and hedge["amount"] == 30
    assert _match_row(rows, "AIOT-USDT", "SHORT") is None


def test_find_open_does_not_cross_accounts_or_sides():
    raw = [
        {
            "account_name": "master_account",
            "connector_name": "mexc_perpetual",
            "trading_pair": "BTC-USDT",
            "side": "LONG",
            "amount": 1,
        },
        {
            "account_name": "second",
            "connector_name": "mexc_perpetual",
            "trading_pair": "BTC-USDT",
            "side": "SHORT",
            "amount": 2,
        },
    ]
    long = find_open(
        "perpetual",
        raw,
        account="master_account",
        connector="mexc_perpetual",
        trading_pair="BTC-USDT",
        side="LONG",
    )
    assert long is not None and long["amount"] == 1
    assert (
        find_open(
            "perpetual",
            raw,
            account="master_account",
            connector="mexc_perpetual",
            trading_pair="BTC-USDT",
            side="SHORT",
        )
        is None
    )
    assert (
        find_open(
            "spot",
            _spot_state(),
            account="second",
            connector="mexc",
            trading_pair="BTC-USDC",
            side="HOLD",
        )
        is not None
    )


def test_validate_close_rejects_size_price_step_and_notional():
    rule = {
        "min_order_size": 0.01,
        "min_notional_size": 5,
        "min_base_amount_increment": 0.1,
        "min_price_increment": 0.01,
    }
    common = dict(
        kind="spot",
        side="HOLD",
        closable=2,
        quote="USDT",
        rule=rule,
        mark=140,
        market_ok=False,
    )
    assert validate_close(amount=0, order_type="LIMIT", price=140, **common)
    assert "larger" in validate_close(amount=3, order_type="LIMIT", price=140, **common)
    assert "Price" in validate_close(amount=1, order_type="LIMIT", price=0, **common)
    assert "multiple" in validate_close(
        amount=0.15, order_type="LIMIT", price=140, **common
    )
    assert (
        "notional"
        in validate_close(amount=0.1, order_type="LIMIT", price=1, **common).lower()
    )
    assert validate_close(amount=1, order_type="LIMIT", price=140, **common) is None
    assert (
        "market"
        in validate_close(amount=1, order_type="MARKET", price=None, **common).lower()
    )
    assert floor_to_step(2.55, 0.1) == pytest.approx(2.5)


class _Trading:
    def __init__(self, rows, mode="HEDGE"):
        self.rows = rows
        self.mode = mode
        self.orders = []
        self.posts = []

    async def get_positions(self, **_kwargs):
        return {"data": self.rows}

    async def get_position_mode(self, account_name, connector_name):
        del account_name, connector_name
        if isinstance(self.mode, Exception):
            raise self.mode
        return {"position_mode": self.mode}

    async def place_order(
        self,
        account_name,
        connector_name,
        trading_pair,
        trade_type,
        amount,
        order_type,
        price,
        position_action,
    ):
        self.orders.append(
            {
                "account_name": account_name,
                "connector_name": connector_name,
                "trading_pair": trading_pair,
                "trade_type": trade_type,
                "amount": amount,
                "order_type": order_type,
                "price": price,
                "position_action": position_action,
            }
        )
        return {"order_id": "oid-spot"}

    async def _post(self, path, json):
        self.posts.append({"path": path, "json": json})
        return {"order_id": "oid-perp"}


class _Connectors:
    def __init__(self, rules):
        self.rules = rules

    async def get_trading_rules(self, connector_name="", trading_pairs=None):
        del connector_name
        if trading_pairs:
            return {trading_pairs[0]: self.rules}
        return {"BTC-USDT": self.rules}


class _Portfolio:
    def __init__(self, state, fail=()):
        self.state = state
        self.fail = set(fail)

    async def get_state(
        self,
        refresh=False,
        account_names=None,
        connector_names=None,
        **_kwargs,
    ):
        del refresh, account_names, _kwargs
        name = (connector_names or [None])[0]
        if name in self.fail:
            raise RuntimeError("602")
        return self.state


class _Client:
    def __init__(self, trading, rules=None, portfolio=None):
        self.trading = trading
        self.connectors = _Connectors(rules or {})
        self.portfolio = portfolio or _Portfolio({})


class _CM:
    def __init__(self, client):
        self.client = client

    async def get_client(self, name):
        assert name == "srv"
        return self.client


def _body(**over):
    base = dict(
        kind="perpetual",
        account="master_account",
        connector="mexc_perpetual",
        trading_pair="BTC-USDT",
        side="LONG",
        amount=0.5,
        order_type="LIMIT",
        price=100,
    )
    base.update(over)
    return ClosePositionBody(**base)


def _run_close(monkeypatch, client, body):
    trading_rules_cache.clear()
    monkeypatch.setattr(
        "condor.web.routes.positions.get_config_manager", lambda: _CM(client)
    )
    return asyncio.run(close_position("srv", body, _USER))


def _long_book():
    return [
        {
            "account_name": "master_account",
            "connector_name": "mexc_perpetual",
            "trading_pair": "BTC-USDT",
            "side": "LONG",
            "amount": 1,
            "current_price": 100,
            "leverage": 5,
        }
    ]


def test_a_long_close_sells_reduce_only_and_a_short_close_buys(monkeypatch):
    trading = _Trading(_long_book())
    sent = _run_close(monkeypatch, _Client(trading), _body())
    assert sent["trade_type"] == "SELL"
    assert sent["order_id"] == "oid-perp"
    assert trading.orders == []
    assert len(trading.posts) == 1
    body = trading.posts[0]["json"]
    assert body["trade_type"] == "SELL"
    assert body["position_action"] == "CLOSE"
    assert body["position_side"] == "LONG"
    assert body["reduce_only"] is True
    assert body["amount"] == 0.5
    assert body["price"] == 100
    assert body["order_type"] == "LIMIT"

    short = [
        {
            "account_name": "master_account",
            "connector_name": "mexc_perpetual",
            "trading_pair": "BTC-USDT",
            "side": "SHORT",
            "amount": 1,
            "current_price": 100,
        }
    ]
    trading = _Trading(short)
    _run_close(monkeypatch, _Client(trading), _body(side="SHORT", amount=0.25))
    assert trading.posts[-1]["json"]["trade_type"] == "BUY"
    assert trading.posts[-1]["json"]["position_side"] == "SHORT"
    assert trading.posts[-1]["json"]["position_action"] == "CLOSE"


def test_a_one_way_close_sells_a_long_and_buys_a_short(monkeypatch):
    long_book = [
        {
            "account_name": "master_account",
            "connector_name": "binance_perpetual",
            "trading_pair": "APE-USDT",
            "side": "BOTH",
            "amount": 165460.0,
            "current_price": 0.05,
            "leverage": 5,
        }
    ]
    trading = _Trading(long_book, mode="ONEWAY")
    sent = _run_close(
        monkeypatch,
        _Client(trading),
        _body(
            connector="binance_perpetual",
            trading_pair="APE-USDT",
            side="LONG",
            amount=10,
            price=0.05,
        ),
    )
    assert sent["trade_type"] == "SELL"
    body = trading.posts[0]["json"]
    assert body["trade_type"] == "SELL"
    assert body["position_action"] == "CLOSE"
    assert body["position_side"] == "LONG"
    assert body["reduce_only"] is True
    assert body["amount"] == 10

    short_book = [
        {
            "account_name": "master_account",
            "connector_name": "binance_perpetual",
            "trading_pair": "BTC-USDT",
            "side": "BOTH",
            "amount": -0.4,
            "current_price": 90000,
        }
    ]
    trading = _Trading(short_book, mode="ONEWAY")
    _run_close(
        monkeypatch,
        _Client(trading),
        _body(
            connector="binance_perpetual",
            trading_pair="BTC-USDT",
            side="SHORT",
            amount=0.1,
            price=90000,
        ),
    )
    closed = trading.posts[-1]["json"]
    assert closed["trade_type"] == "BUY"
    assert closed["position_side"] == "SHORT"
    assert closed["position_action"] == "CLOSE"
    assert closed["reduce_only"] is True
    assert closed["amount"] == 0.1

    missing = [
        {
            "account_name": "master_account",
            "connector_name": "binance_perpetual",
            "trading_pair": "ETH-USDT",
            "amount": -2,
            "current_price": 3000,
        }
    ]
    trading = _Trading(missing, mode="ONEWAY")
    _run_close(
        monkeypatch,
        _Client(trading),
        _body(
            connector="binance_perpetual",
            trading_pair="ETH-USDT",
            side="SHORT",
            amount=1,
            price=3000,
        ),
    )
    assert trading.posts[-1]["json"]["trade_type"] == "BUY"
    assert trading.posts[-1]["json"]["position_side"] == "SHORT"
    assert trading.posts[-1]["json"]["reduce_only"] is True


def test_a_spot_close_sells_and_does_not_use_position_close(monkeypatch):
    trading = _Trading([])
    client = _Client(trading, portfolio=_Portfolio(_spot_state()))
    sent = _run_close(
        monkeypatch,
        client,
        _body(
            kind="spot",
            connector="mexc",
            trading_pair="SOL-USDT",
            side="HOLD",
            amount=1,
            price=140,
        ),
    )
    assert sent["trade_type"] == "SELL"
    assert sent["order_id"] == "oid-spot"
    assert trading.posts == []
    assert trading.orders[0]["trade_type"] == "SELL"
    assert trading.orders[0]["position_action"] == "OPEN"
    assert trading.orders[0]["amount"] == 1
    assert trading.orders[0]["price"] == 140


def test_refused_closes_do_not_place(monkeypatch):
    trading = _Trading(_long_book())
    client = _Client(
        trading,
        rules={
            "min_order_size": 0.01,
            "min_notional_size": 5,
            "min_base_amount_increment": 0.01,
            "min_price_increment": 0.1,
        },
    )

    def attempt(**over):
        with pytest.raises(HTTPException) as caught:
            _run_close(monkeypatch, client, _body(**over))
        assert caught.value.status_code == 400
        return caught.value.detail

    assert "greater than 0" in attempt(amount=0)
    assert "larger" in attempt(amount=5)
    assert "Price" in attempt(price=0)
    assert "multiple" in attempt(price=100.05)
    assert "notional" in attempt(amount=0.01, price=100).lower()
    trading.mode = {}
    assert "position mode" in attempt(amount=0.5, price=100)
    trading.mode = "HEDGE"
    trading.rows = []
    assert "No open position" in attempt(amount=0.5, price=100)

    async def boom(**_kwargs):
        raise RuntimeError("down")

    trading.get_positions = boom
    trading.rows = _long_book()
    assert "not sent" in attempt(amount=0.5, price=100)
    assert trading.orders == []
    assert trading.posts == []


def test_market_close_is_only_sent_when_the_venue_accepts_it(monkeypatch):
    trading = _Trading(_long_book())
    sent = _run_close(
        monkeypatch,
        _Client(trading),
        _body(order_type="MARKET", price=None),
    )
    assert trading.posts[0]["json"]["order_type"] == "MARKET"
    assert "price" not in trading.posts[0]["json"]
    assert sent["order_type"] == "MARKET"

    spot = _Trading([])
    client = _Client(spot, portfolio=_Portfolio(_spot_state()))
    with pytest.raises(HTTPException) as caught:
        _run_close(
            monkeypatch,
            client,
            _body(
                kind="spot",
                connector="mexc",
                trading_pair="SOL-USDT",
                side="HOLD",
                amount=1,
                order_type="MARKET",
                price=None,
            ),
        )
    assert caught.value.status_code == 400
    assert "market" in caught.value.detail.lower()
    assert spot.orders == []
    assert spot.posts == []


class _SDS:
    def __init__(self, portfolio):
        self.portfolio = portfolio

    async def get_or_fetch(self, name, dtype, **kwargs):
        del name, kwargs
        if dtype == ServerDataType.PORTFOLIO:
            return self.portfolio
        if dtype == ServerDataType.TRADING_RULES:
            return {}
        return None

    def put(self, *args, **kwargs):
        del args, kwargs

    def invalidate(self, *args, **kwargs):
        del args, kwargs


def test_net_balance_is_wallet_plus_unrealized_pnl():
    rows = perp_rows(
        [
            {
                "account_name": "master_account",
                "connector_name": "binance_perpetual",
                "trading_pair": "APE-USDT",
                "side": "BOTH",
                "amount": 165460.0,
                "unrealized_pnl": -2934.79,
            },
            {
                "account_name": "master_account",
                "connector_name": "binance_perpetual",
                "trading_pair": "BTC-USDT",
                "side": "BOTH",
                "amount": -0.4,
                "unrealized_pnl": -3307.84,
            },
            {
                "account_name": "master_account",
                "connector_name": "mexc_perpetual",
                "trading_pair": "AIOT-USDT",
                "side": "LONG",
                "amount": 30,
                "unrealized_pnl": 12.5,
            },
            {
                "account_name": "master_account",
                "connector_name": "mexc_perpetual",
                "trading_pair": "ETH-USDT",
                "side": "SHORT",
                "amount": 1,
                "unrealized_pnl": -2.5,
            },
        ]
    )
    state = {
        "master_account": {
            "binance_perpetual": [
                {
                    "token": "USDT",
                    "units": 21282.29,
                    "available_units": 3925.51,
                    "value": 21282.29,
                }
            ],
            "mexc_perpetual": "602",
        }
    }
    summaries = {row["connector"]: row for row in account_summaries(state, rows)}
    binance = summaries["binance_perpetual"]
    assert binance["quote"] == "USDT"
    assert binance["unrealized_pnl"] == pytest.approx(-6242.63)
    assert binance["net_balance"] == pytest.approx(21282.29 - 6242.63)
    mexc = summaries["mexc_perpetual"]
    assert mexc["unrealized_pnl"] == pytest.approx(10)
    assert mexc["net_balance"] is None


def test_an_explicit_equity_is_the_net_balance():
    rows = [
        {
            "kind": "perpetual",
            "account": "master_account",
            "connector": "binance_perpetual",
            "trading_pair": "BTC-USDT",
            "quote": "USDT",
            "unrealized_pnl": -15,
        }
    ]
    state = {
        "master_account": {
            "binance_perpetual": [
                {
                    "token": "USDT",
                    "units": 100,
                    "value": 100,
                    "equity": 90,
                    "unrealized_pnl": -20,
                }
            ]
        }
    }
    summary = account_summaries(state, rows)[0]
    assert summary["unrealized_pnl"] == -20
    assert summary["net_balance"] == 90


def test_the_list_returns_perp_and_spot_together(monkeypatch):
    trading = _Trading(
        [
            {
                "account_name": "master_account",
                "connector_name": "mexc_perpetual",
                "trading_pair": "BTC-USDT",
                "side": "LONG",
                "amount": 0.2,
                "entry_price": 90000,
                "current_price": 91000,
                "unrealized_pnl": 200,
                "leverage": 3,
            }
        ]
    )
    client = _Client(trading)
    monkeypatch.setattr(
        "condor.web.routes.positions.get_config_manager", lambda: _CM(client)
    )
    monkeypatch.setattr(
        "condor.web.routes.positions.get_server_data_service",
        lambda: _SDS(_spot_state()),
    )
    result = asyncio.run(get_open_positions("srv", False, _USER))
    assert result["errors"] == []
    by_kind = {}
    for row in result["positions"]:
        by_kind.setdefault(row["kind"], []).append(row)
    assert len(by_kind["perpetual"]) == 1
    assert by_kind["perpetual"][0]["leverage"] == 3
    assert by_kind["perpetual"][0]["side"] == "LONG"
    pairs = {row["trading_pair"] for row in by_kind["spot"]}
    assert pairs == {"SOL-USDT", "BTC-USDC"}
    assert by_kind["perpetual"][0]["market_ok"] is True
    sol = next(row for row in by_kind["spot"] if row["trading_pair"] == "SOL-USDT")
    assert sol["market_ok"] is False
    assert sol["entry_price"] == 120
    assert result["summaries"][0]["connector"] == "mexc_perpetual"
    assert result["summaries"][0]["unrealized_pnl"] == 200
    assert result["summaries"][0]["net_balance"] == 300


def test_a_failed_venue_balance_does_not_drop_the_other(monkeypatch):
    trading = _Trading(
        [
            {
                "account_name": "master_account",
                "connector_name": "binance_perpetual",
                "trading_pair": "APE-USDT",
                "side": "BOTH",
                "amount": 10,
                "unrealized_pnl": -6242.63,
            },
            {
                "account_name": "master_account",
                "connector_name": "mexc_perpetual",
                "trading_pair": "AIOT-USDT",
                "side": "LONG",
                "amount": 30,
                "unrealized_pnl": 12.5,
            },
        ]
    )
    state = {
        "master_account": {
            "binance_perpetual": [
                {"token": "USDT", "units": 21282.29, "value": 21282.29}
            ]
        }
    }
    client = _Client(trading, portfolio=_Portfolio(state, fail={"mexc_perpetual"}))
    monkeypatch.setattr(
        "condor.web.routes.positions.get_config_manager", lambda: _CM(client)
    )
    monkeypatch.setattr(
        "condor.web.routes.positions.get_server_data_service",
        lambda: _SDS(state),
    )
    result = asyncio.run(get_open_positions("srv", False, _USER))
    assert len(result["positions"]) == 2
    by_connector = {row["connector"]: row for row in result["summaries"]}
    assert by_connector["binance_perpetual"]["net_balance"] == pytest.approx(
        21282.29 - 6242.63
    )
    assert by_connector["binance_perpetual"]["unrealized_pnl"] == pytest.approx(
        -6242.63
    )
    assert by_connector["mexc_perpetual"]["unrealized_pnl"] == 12.5
    assert by_connector["mexc_perpetual"]["net_balance"] is None
    assert result["errors"] == ["mexc_perpetual balances could not be read."]
