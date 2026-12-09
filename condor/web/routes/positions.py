from __future__ import annotations

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from condor.fetchers.market_data import fetch_current_price
from condor.server_data_service import ServerDataType, get_server_data_service
from condor.web.auth import require_server_access
from condor.web.models import WebUser
from condor.web.routes._deeds import record_ui_deed
from condor.web.routes._errors import upstream_error
from config_manager import get_config_manager

logger = logging.getLogger(__name__)

router = APIRouter(tags=["positions"])


def _first_number(*values: object, default: float = 0.0) -> float:
    """The first value that parses as a float.

    Exchange rows send numbers as strings and as Decimals. ``or`` would also
    treat a real zero as missing, so absence is only ``None`` and ``""``.
    """
    for value in values:
        if value is None or value == "":
            continue
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
    return default


def apply_mark_notional(pos: dict, price: float) -> None:
    """Replace entry notional once the mark price is known."""
    pos["current_price"] = price
    pos["notional_value"] = abs(float(pos.get("amount") or 0)) * float(price)


def _optional_number(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _margin_label(value: object) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and str(value).strip().isdigit()
    ):
        number = int(float(value))
        if number == 1:
            return "ISOLATED"
        if number == 2:
            return "CROSS"
        return None
    text = str(value).strip()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    text = text.upper()
    if text in ("ISOLATED", "CROSS"):
        return text
    return None


def _side_label(raw: object) -> str:
    """``LONG`` out of ``LONG``, ``PositionSide.LONG`` or ``TradeType.BUY``."""
    text = str(raw or "").strip()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text.upper()


def _market_pair(raw: object) -> str:
    """Hummingbot spells the pair ``AIOT-USDT``. MEXC's own symbol is ``AIOT_USDT``."""
    return str(raw or "").strip().replace("_", "-")


def _side_key(side: str) -> str:
    """Fold BUY/LONG and SELL/SHORT so a venue row does not double a tracked one."""
    text = _side_label(side)
    if text in ("LONG", "BUY"):
        return "LONG"
    if text in ("SHORT", "SELL"):
        return "SHORT"
    return text


def _position_key(row: dict) -> tuple[str, str, str]:
    return (
        str(row.get("connector_name") or ""),
        _market_pair(row.get("trading_pair")).upper(),
        _side_key(str(row.get("position_side") or "")),
    )


def merge_venue_positions(tracked: list[dict], venue: list[dict]) -> list[dict]:
    """Exchange rows for the trade page.

    The exchange amount is always returned. A tracked row with the same
    connector, pair and side used to hide it, including when the tracked
    amount was a different size. The page shows both when the amounts
    disagree and keeps the exchange row when they match. A zero amount is
    flat and is left out.
    """
    del tracked  # The page decides whether a tracked twin is a duplicate.
    extra: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for raw in venue:
        if not isinstance(raw, dict):
            continue
        amount = _first_number(raw.get("net_amount_base"), raw.get("amount"))
        if amount == 0:
            continue
        row = _normalize_position(raw, "venue", "Exchange")
        key = _position_key(row)
        if key in seen:
            continue
        seen.add(key)
        extra.append(row)
    return extra


def rows_for_pane(tracked: list[dict], venue_rows: list[dict]) -> list[dict]:
    """Exchange row always. A tracked twin only when its amount differs."""
    venue_by_key = {_position_key(row): row for row in venue_rows}
    kept: list[dict] = []
    used: set[tuple[str, str, str]] = set()
    for row in tracked:
        key = _position_key(row)
        venue = venue_by_key.get(key)
        if venue is None:
            kept.append(row)
            continue
        if key not in used:
            kept.append(venue)
            used.add(key)
        if _first_number(row.get("amount")) != _first_number(venue.get("amount")):
            kept.append(row)
    for key, venue in venue_by_key.items():
        if key not in used:
            kept.append(venue)
    return kept


def _normalize_position(pos: dict, source: str, source_name: str) -> dict:
    """Normalize a position dict to a common shape with source info."""
    from condor.open_positions import one_way_side

    amount = _first_number(pos.get("net_amount_base"), pos.get("amount"))
    raw_side = pos.get("position_side") or pos.get("side")
    side = _side_label(raw_side)
    # BOTH, or no side, is one-way. The sign of the size is the side, and
    # the stored size is absolute. A named hedge side is left as it arrived.
    if side in ("", "BOTH"):
        inferred = one_way_side(raw_side, amount)
        if inferred:
            side = inferred
            amount = abs(amount)
    entry_price = _first_number(pos.get("buy_breakeven_price"), pos.get("entry_price"))
    mark = _optional_number(pos.get("current_price"))
    price_for_notional = mark if mark is not None and mark > 0 else entry_price
    try:
        notional_value = abs(float(amount)) * float(price_for_notional)
    except (ValueError, TypeError):
        notional_value = 0
    # Which executors this row aggregates. The only attribution the API gives a
    # held position: a position has no pool of its own, but an LP executor
    # records the pool it opened in, so the pool workspace can tell a hold that
    # belongs to the pool on screen from one held in another pool of the same
    # pair on the same chain.
    executor_ids = pos.get("executor_ids") or []
    if not isinstance(executor_ids, list):
        executor_ids = []
    return {
        "connector_name": pos.get("connector_name") or pos.get("connector") or "",
        "trading_pair": _market_pair(pos.get("trading_pair") or pos.get("symbol")),
        "position_side": side,
        "amount": amount,
        "entry_price": entry_price,
        "notional_value": notional_value,
        "current_price": mark if mark is not None else 0,
        "unrealized_pnl": _first_number(
            pos.get("unrealized_pnl_quote"), pos.get("unrealized_pnl")
        ),
        # Missing leverage stays null. 1 is a real 1x, not a stand-in.
        "leverage": _optional_number(pos.get("leverage")),
        "margin_mode": _margin_label(
            pos.get("margin_mode")
            if pos.get("margin_mode") not in (None, "")
            else (
                pos.get("open_type")
                if pos.get("open_type") not in (None, "")
                else pos.get("openType")
            )
        ),
        "controller_id": pos.get("controller_id") or "",
        "realized_pnl": pos.get("realized_pnl_quote") or 0,
        "cum_fees": pos.get("cum_fees_quote") or 0,
        "executor_count": pos.get("executor_count") or 0,
        "executor_ids": [str(i) for i in executor_ids],
        "source": source,
        "source_name": source_name,
    }


def canonical_position_mode(value: object) -> str:
    """HEDGE or ONEWAY.

    MEXC ``positionMode`` uses 1 for hedge and 2 for one-way. A name
    (``PositionMode.HEDGE``, ``one-way``) is read from its spelling. Anything
    else is empty, so a hedge account is not shown as one-way.
    """
    if isinstance(value, bool) or value is None or value == "":
        return ""
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and str(value).strip().lstrip("-").isdigit()
    ):
        number = int(float(value))
        if number == 1:
            return "HEDGE"
        if number == 2:
            return "ONEWAY"
        return ""
    text = str(value).strip()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    collapsed = text.replace("-", "").replace("_", "").replace(" ", "").upper()
    if collapsed == "HEDGE":
        return "HEDGE"
    if collapsed == "ONEWAY":
        return "ONEWAY"
    return ""


def _position_mode_raw(result: object) -> object:
    if isinstance(result, dict):
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        for source in (result, data):
            for key in ("position_mode", "positionMode", "mode"):
                value = source.get(key)
                if value not in (None, ""):
                    return value
        return ""
    return result


@router.get("/servers/{name}/trading/position-mode")
async def get_position_mode(
    name: str,
    connector: str = "",
    user: WebUser = Depends(require_server_access),
):
    """ONEWAY or HEDGE, as the connector reports it."""
    del user
    cm = get_config_manager()
    client = await cm.get_client(name)
    trading = getattr(client, "trading", None)
    method = getattr(trading, "get_position_mode", None)
    if method is None:
        raise HTTPException(
            status_code=404, detail="This API does not report position mode."
        )
    try:
        result = await method("master_account", connector)
    except Exception as exc:
        logger.warning("position mode read failed for %s: %s", connector, exc)
        raise HTTPException(
            status_code=502, detail="Cannot read the account position mode."
        ) from exc
    mode = canonical_position_mode(_position_mode_raw(result))
    if not mode:
        raise HTTPException(
            status_code=502, detail="Cannot read the account position mode."
        )
    return {"position_mode": mode}


@router.get("/servers/{name}/positions")
async def get_consolidated_positions(
    name: str,
    user: WebUser = Depends(require_server_access),
):
    cm = get_config_manager()

    # Fetch executor positions and bot data in parallel
    async def fetch_executor_positions():
        try:
            client = await cm.get_client(name)
            result = await client.executors.get_positions_summary()
            if isinstance(result, dict):
                positions = result.get("positions", [])
                if not isinstance(positions, list):
                    positions = [positions] if positions else []
            elif isinstance(result, list):
                positions = result
            else:
                positions = []
            return positions
        except Exception as e:
            logger.warning("Failed to fetch executor positions from '%s': %s", name, e)
            return []

    async def fetch_bot_positions():
        try:
            result = await get_server_data_service().get_or_fetch(
                name, ServerDataType.BOTS_STATUS
            )
            if result is None:
                return []

            positions = []
            bots_list = []
            if isinstance(result, dict):
                data = result.get("data", {})
                if isinstance(data, dict):
                    bots_list = [
                        {"bot_name": k, **v}
                        for k, v in data.items()
                        if isinstance(v, dict)
                    ]
                elif isinstance(data, list):
                    bots_list = [b for b in data if isinstance(b, dict)]
            elif isinstance(result, list):
                bots_list = [b for b in result if isinstance(b, dict)]

            for bot_data in bots_list:
                bot_name = bot_data.get("bot_name", "")
                performance = bot_data.get("performance", {})
                if not isinstance(performance, dict):
                    continue
                for ctrl_name, ctrl_info in performance.items():
                    if not isinstance(ctrl_info, dict):
                        continue
                    ctrl_perf = ctrl_info.get("performance", {})
                    if not isinstance(ctrl_perf, dict):
                        continue
                    pos_summary = ctrl_perf.get("positions_summary", [])
                    if not isinstance(pos_summary, list):
                        continue
                    for pos in pos_summary:
                        if isinstance(pos, dict):
                            positions.append((pos, f"{bot_name}/{ctrl_name}"))
            return positions
        except Exception as e:
            logger.warning("Failed to fetch bot positions from '%s': %s", name, e)
            return []

    async def fetch_venue_positions():
        # The exchange book, not the executor ledger. A position MEXC already
        # holds is invisible to get_positions_summary until an executor adopts
        # it, and the trade page was reporting the account flat.
        try:
            from condor.fetchers.positions import fetch_positions

            client = await cm.get_client(name)
            return await fetch_positions(client, strict=True)
        except Exception as e:
            logger.warning("Failed to fetch venue positions from '%s': %s", name, e)
            return []

    exec_raw, bot_raw, venue_raw = await asyncio.gather(
        fetch_executor_positions(),
        fetch_bot_positions(),
        fetch_venue_positions(),
    )

    executor_positions = [
        _normalize_position(pos, "executor", "Executor")
        for pos in exec_raw
        if isinstance(pos, dict)
    ]

    bot_positions = [
        _normalize_position(pos, "bot", source_name) for pos, source_name in bot_raw
    ]
    venue_positions = merge_venue_positions(
        executor_positions + bot_positions, venue_raw
    )

    # Enrich positions missing current_price (the positions_summary endpoint doesn't provide it)
    all_positions = executor_positions + bot_positions + venue_positions
    pairs_needing_price = {}
    for pos in all_positions:
        if pos["current_price"] == 0 and pos["connector_name"] and pos["trading_pair"]:
            key = (pos["connector_name"], pos["trading_pair"])
            pairs_needing_price[key] = None

    if pairs_needing_price:
        try:
            client = await cm.get_client(name)
            price_tasks = [
                fetch_current_price(client, conn, pair)
                for conn, pair in pairs_needing_price
            ]
            results = await asyncio.gather(*price_tasks, return_exceptions=True)
            for (conn, pair), price in zip(pairs_needing_price, results):
                if isinstance(price, (int, float)) and price:
                    pairs_needing_price[(conn, pair)] = float(price)

            for pos in all_positions:
                if pos["current_price"] == 0:
                    key = (pos["connector_name"], pos["trading_pair"])
                    price = pairs_needing_price.get(key)
                    if price:
                        apply_mark_notional(pos, float(price))
        except Exception as e:
            logger.warning("Failed to enrich positions with current prices: %s", e)

    return {
        "executor_positions": executor_positions,
        "bot_positions": bot_positions,
        "venue_positions": venue_positions,
    }


class ClosePositionBody(BaseModel):
    """A close of one open position. Size is in base units."""

    kind: Literal["perpetual", "spot"]
    account: str
    connector: str
    trading_pair: str
    side: str = ""
    amount: float
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    price: float | None = None


def _order_id(result: object) -> str:
    if not isinstance(result, dict):
        return ""
    for key in ("order_id", "client_order_id", "exchange_order_id"):
        value = result.get(key)
        if value:
            return str(value)
    return ""


def _client_error(exc: Exception) -> str:
    """A ValueError's message, without a URL a client exception might carry."""
    text = str(exc).strip() or "The order was not sent."
    if "://" in text or "http" in text.lower():
        return "The order was not sent."
    return text


async def _mark_prices(client, rows: list[dict]) -> None:
    """Fill a missing mark from the venue. A miss leaves the row as it was."""
    from condor.fetchers.market_data import fetch_current_price

    needed = []
    for row in rows:
        if row.get("mark_price"):
            continue
        connector = row.get("connector") or ""
        pair = row.get("trading_pair") or ""
        if connector and pair:
            needed.append((connector, pair))
    if not needed:
        return
    unique = list(dict.fromkeys(needed))
    prices = await asyncio.gather(
        *(fetch_current_price(client, conn, pair) for conn, pair in unique),
        return_exceptions=True,
    )
    found = {}
    for key, price in zip(unique, prices):
        if isinstance(price, (int, float)) and price and float(price) > 0:
            found[key] = float(price)
    for row in rows:
        price = found.get((row.get("connector") or "", row.get("trading_pair") or ""))
        if not price or row.get("mark_price"):
            continue
        row["mark_price"] = price
        if not row.get("value"):
            row["value"] = float(row.get("amount") or 0) * price
        entry = row.get("entry_price")
        if row.get("kind") == "spot" and entry and row.get("unrealized_pnl") is None:
            row["unrealized_pnl"] = (price - float(entry)) * float(row["amount"])


async def _rules_map(name: str, connectors: set[str]) -> dict[str, object]:
    """Trading rules per connector. A failure leaves that connector unknown."""
    from condor.fetchers._identifiers import validate_identifier

    async def one(connector: str):
        try:
            validate_identifier(connector, "connector name")
            result = await get_server_data_service().get_or_fetch(
                name, ServerDataType.TRADING_RULES, connector_name=connector
            )
        except Exception as exc:
            logger.warning("Trading rules unavailable for %s: %s", connector, exc)
            return connector, None
        return connector, result if isinstance(result, dict) else None

    pairs = await asyncio.gather(*(one(name_) for name_ in connectors))
    return dict(pairs)


async def _balances_for_positions(
    client, state, perps, refresh: bool, errors: list[str]
):
    """Fill a missing connector book without dropping the ones that loaded.

    One venue can reject its balance read (a bad futures key) while another
    is fine. The failed venue is named and the rest of the page stays.
    """
    from condor.open_positions import connector_balances

    seen: set[tuple[str, str]] = set()
    for row in perps:
        key = (str(row.get("account") or ""), str(row.get("connector") or ""))
        if not key[0] or not key[1] or key in seen:
            continue
        seen.add(key)
        if connector_balances(state, *key) is not None:
            continue
        portfolio = getattr(client, "portfolio", None)
        method = getattr(portfolio, "get_state", None)
        if method is None:
            errors.append(f"{key[1]} balances could not be read.")
            continue
        try:
            fresh = await method(
                account_names=[key[0]],
                connector_names=[key[1]],
                skip_gateway=True,
                refresh=refresh,
            )
        except Exception as exc:
            logger.warning("Balances failed for %s: %s", key[1], exc)
            errors.append(f"{key[1]} balances could not be read.")
            continue
        found = connector_balances(fresh, *key)
        if found is None:
            continue
        base = dict(state) if isinstance(state, dict) else {}
        account_data = base.get(key[0])
        copied = dict(account_data) if isinstance(account_data, dict) else {}
        copied[key[1]] = found
        base[key[0]] = copied
        state = base
    return state


@router.get("/servers/{name}/open-positions")
async def get_open_positions(
    name: str,
    refresh: bool = Query(False),
    user: WebUser = Depends(require_server_access),
):
    """Perpetual positions and spot holdings on this server.

    A perpetual row is the exchange book (``trading.get_positions``). A spot
    row is a non-quote balance. Each perpetual account also reports its net
    balance (quote wallet plus unrealized PnL) and that unrealized PnL.
    ``refresh`` bypasses the portfolio cache.
    """
    del user
    from condor.fetchers.portfolio import dedupe_unified_accounts
    from condor.fetchers.positions import fetch_positions
    from condor.open_positions import (
        account_summaries,
        attach_rules,
        blank_rules,
        perp_rows,
        spot_rows,
    )

    cm = get_config_manager()
    try:
        client = await cm.get_client(name)
    except Exception as exc:
        logger.exception("No API client for open positions on %s", name)
        raise upstream_error("Failed to reach the trading API", exc) from exc

    errors: list[str] = []

    async def load_perps():
        try:
            return perp_rows(await fetch_positions(client, strict=True))
        except Exception as exc:
            logger.warning("Perpetual positions failed on %s: %s", name, exc)
            errors.append("Perpetual positions could not be read.")
            return []

    async def load_portfolio():
        try:
            if refresh:
                from condor.fetchers.portfolio import fetch_portfolio_refreshed

                state = await fetch_portfolio_refreshed(client)
                get_server_data_service().put(name, ServerDataType.PORTFOLIO, state)
            else:
                state = await get_server_data_service().get_or_fetch(
                    name, ServerDataType.PORTFOLIO
                )
        except Exception as exc:
            logger.warning("Spot holdings failed on %s: %s", name, exc)
            errors.append("Spot holdings could not be read.")
            return None
        if state is None:
            errors.append("Spot holdings could not be read.")
            return None
        state, _unified = dedupe_unified_accounts(state)
        return state

    portfolio, perps = await asyncio.gather(load_portfolio(), load_perps())
    spots = spot_rows(portfolio) if portfolio is not None else []
    portfolio = await _balances_for_positions(client, portfolio, perps, refresh, errors)
    summaries = account_summaries(portfolio, perps)
    rows = perps + spots
    rules = await _rules_map(name, {str(row["connector"]) for row in rows})
    for row in rows:
        book = rules.get(str(row["connector"]))
        if isinstance(book, dict):
            attach_rules(row, book)
        else:
            blank_rules(row)
    try:
        await _mark_prices(client, rows)
    except Exception as exc:
        logger.warning("Mark prices failed on %s: %s", name, exc)
    return {"positions": rows, "summaries": summaries, "errors": errors}


@router.post("/servers/{name}/positions/close")
async def close_position(
    name: str,
    body: ClosePositionBody,
    user: WebUser = Depends(require_server_access),
):
    """Close part or all of one position with a limit or market order.

    The size is checked against a fresh read of the book, then the order goes
    out through the same guarded place path the trade screen uses. A long or
    a spot holding is a sell. A short is a buy, reduce-only, position action
    CLOSE.
    """
    from condor.fetchers._identifiers import IdentifierError, validate_identifier
    from condor.fetchers.portfolio import dedupe_unified_accounts
    from condor.fetchers.positions import fetch_positions
    from condor.open_positions import (
        capped_amount,
        close_trade,
        find_open,
        market_supported,
        validate_close,
    )
    from handlers.cex.trade import parsed_position_mode, place_guarded_order
    from mcp_servers.hummingbot_api.hummingbot_client import trading_rules_cache
    from mcp_servers.hummingbot_api.tools.executor_create import (
        trading_rule_violation,
    )

    for value, kind in (
        (body.account, "account name"),
        (body.connector, "connector name"),
        (body.trading_pair, "trading pair"),
    ):
        try:
            validate_identifier(value, kind)
        except IdentifierError as exc:
            raise HTTPException(status_code=400, detail=_client_error(exc)) from exc

    cm = get_config_manager()
    try:
        client = await cm.get_client(name)
    except Exception as exc:
        logger.exception("No API client for close on %s", name)
        raise upstream_error("Failed to reach the trading API", exc) from exc

    try:
        if body.kind == "perpetual":
            raw = await fetch_positions(
                client, connector_name=body.connector, strict=True
            )
            live = find_open(
                "perpetual",
                raw,
                account=body.account,
                connector=body.connector,
                trading_pair=body.trading_pair,
                side=body.side,
            )
        else:
            from condor.fetchers.portfolio import fetch_portfolio_refreshed

            state = await fetch_portfolio_refreshed(client)
            state, _unified = dedupe_unified_accounts(state)
            live = find_open(
                "spot",
                state,
                account=body.account,
                connector=body.connector,
                trading_pair=body.trading_pair,
                side="HOLD",
            )
    except Exception as exc:
        logger.warning("Close refused, book unread on %s: %s", name, exc)
        raise HTTPException(
            status_code=400,
            detail="Cannot read the open position, so the order was not sent.",
        ) from exc

    if live is None:
        raise HTTPException(status_code=400, detail="No open position to close.")

    side = str(live["side"])
    rule = await trading_rules_cache.get(client, body.connector, body.trading_pair)
    market_ok = market_supported(body.connector, rule)
    problem = validate_close(
        kind=body.kind,
        side=side,
        amount=body.amount,
        order_type=body.order_type,
        price=body.price,
        closable=float(live["closable"]),
        quote=str(live.get("quote") or ""),
        rule=rule,
        mark=live.get("mark_price"),
        market_ok=market_ok,
    )
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    amount = capped_amount(body.amount, float(live["closable"]))
    limit_price = body.price if body.order_type == "LIMIT" else None
    check_price = limit_price if limit_price is not None else live.get("mark_price")
    violation = await trading_rule_violation(
        client,
        "order_executor",
        {
            "connector_name": body.connector,
            "trading_pair": body.trading_pair,
            "amount": amount,
            "price": check_price,
        },
    )
    if violation:
        raise HTTPException(status_code=400, detail=violation)

    mode = ""
    if body.kind == "perpetual":
        try:
            mode_result = await client.trading.get_position_mode(
                account_name=body.account, connector_name=body.connector
            )
            mode = parsed_position_mode(mode_result)
        except Exception as exc:
            logger.warning("Position mode unread on %s: %s", body.connector, exc)
            mode = ""
        if mode not in ("HEDGE", "ONEWAY"):
            raise HTTPException(
                status_code=400,
                detail="Cannot read the account position mode, so the order was not sent.",
            )

    trade = close_trade(body.kind, side)
    if trade not in ("BUY", "SELL"):
        raise HTTPException(
            status_code=400,
            detail="The close side could not be decided, so the order was not sent.",
        )

    try:
        result = await place_guarded_order(
            client,
            body.account,
            body.connector,
            body.trading_pair,
            side if body.kind == "perpetual" else trade,
            amount,
            body.order_type,
            limit_price,
            "CLOSE" if body.kind == "perpetual" else "OPEN",
            mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_client_error(exc)) from exc
    except Exception as exc:
        logger.exception("Close order failed on %s", name)
        raise upstream_error("Failed to place the close order", exc) from exc

    if isinstance(result, dict) and str(result.get("status") or "").lower() in (
        "error",
        "failed",
    ):
        raise HTTPException(
            status_code=400,
            detail=_client_error(Exception(str(result.get("message") or "rejected"))),
        )

    record_ui_deed(
        user,
        verb="close_position",
        summary=(
            f"Close {body.trading_pair} on {body.connector} " f"{trade} {amount:g}"
        ),
    )
    get_server_data_service().invalidate(
        name,
        ServerDataType.PORTFOLIO,
        ServerDataType.POSITIONS,
        ServerDataType.ACTIVE_ORDERS,
    )
    return {
        "status": "ok",
        "order_id": _order_id(result),
        "trade_type": trade,
        "amount": amount,
        "price": limit_price,
        "order_type": body.order_type,
        "trading_pair": body.trading_pair,
        "connector": body.connector,
        "account": body.account,
    }
