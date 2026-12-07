"""Open positions and the close that sells or buys them back.

Nothing here talks to an exchange. The client is a fake, and a refused close
must leave it with no order call at all.
"""

import asyncio

import pytest
from fastapi import HTTPException

from condor.open_positions import (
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
    def __init__(self, state):
        self.state = state

    async def get_state(self, refresh=False):
        del refresh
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
