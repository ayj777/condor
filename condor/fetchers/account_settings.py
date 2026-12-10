"""Account leverage and margin before an executor is created.

A MEXC order does not carry leverage or margin mode by itself. The account
already has both, and the open position uses them. Range iceberg then calls
``confirm_leverage_and_margin`` with whatever this config still contains, so a
default of 1x or ISOLATED left in the config is a change to that position.

Create never calls ``set_leverage``. That call is ``confirm_leverage``, and
only after the user applies a value that is at least 1 and differs from the
open position. Margin mode is omitted when that side already has a position
and the user did not edit it. A side with no position sends the displayed
mode, and Isolated when the payload left it out, because MEXC needs an
open type to open the side. If the open book cannot be read, the create is
aborted.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from condor.fetchers.executors import describe_executor_error
from condor.venue_capabilities import trading_profile

logger = logging.getLogger(__name__)


class AccountSettingsError(Exception):
    """The create or the leverage change must not be sent."""


async def apply_venue_account_settings(
    client: Any, account: str, config: dict
) -> Optional[bool]:
    """Prepare leverage and margin for a venue that confirms them on the account.

    Returns ``None`` when this venue does not confirm account settings.
    ``True`` when nothing still needs a margin write, or the write landed.
    ``False`` when the user asked for a margin change on an open position and
    this API has no margin-mode route. The field is removed in that case so
    the executor cannot apply it to the open position. A new side keeps the
    mode in the config even when that route is missing. A leverage below 1,
    or a book that cannot be
    read, raises :class:`AccountSettingsError` and the caller does not create.
    """
    connector = str(config.get("connector_name") or "")
    profile = trading_profile(connector)
    if profile is None or not profile.confirms_account_settings:
        return None

    trading = getattr(client, "trading", None)
    if trading is None:
        raise AccountSettingsError(
            "Cannot read open positions, so the order was not sent."
        )

    pair = str(config.get("trading_pair") or "")
    _reject_bad_leverage(config.get("leverage"))
    rows = await _open_rows(client, connector)
    matched = _match_row(rows, pair, config.get("side"))

    if matched is not None:
        current = _optional_float(matched.get("leverage"))
        if current is None or current < 1:
            # Range iceberg confirms whatever number is left in the config.
            # An unread leverage cannot be told apart from the form default.
            raise AccountSettingsError(
                "Cannot read the leverage on the open "
                f"{pair or connector} position, so the order was not sent."
            )
        config["leverage"] = int(current)

    if not profile.margin_modes:
        config.pop("margin_mode", None)
        return True

    return await _apply_margin(trading, account, connector, pair, config, matched, rows)


async def confirm_leverage(
    client: Any,
    account: str,
    connector: str,
    pair: str,
    leverage: int,
    side: object = None,
) -> None:
    """Set leverage only when the user confirmed a value that differs.

    This is not part of placing an order. A value below 1 is rejected before
    any account call. The same value the position already has is not sent.
    """
    if leverage < 1:
        raise AccountSettingsError("Leverage must be at least 1.")
    if _requested_side(side) is None:
        raise AccountSettingsError(
            "The position side was not read, so leverage was not changed."
        )
    profile = trading_profile(connector)
    if profile is None or not profile.confirms_account_settings or not profile.leverage:
        raise AccountSettingsError(f"{connector} does not confirm leverage here.")
    trading = getattr(client, "trading", None)
    if trading is None or not hasattr(trading, "set_leverage"):
        raise AccountSettingsError("This API cannot set leverage.")
    rows = await _open_rows(client, connector)
    matched = _match_row(rows, pair, side)
    current = _optional_float(matched.get("leverage")) if matched else None
    if matched is not None and (current is None or current < 1):
        raise AccountSettingsError(
            "Cannot read the leverage on the open position, so it was not changed."
        )
    if current is not None and int(current) == int(leverage):
        return
    await _set_leverage(trading, account, connector, pair, int(leverage), side)


def _requested_side(side: object) -> Optional[str]:
    """LONG or SHORT from the request. Anything else is not a side."""
    named = _side_key(side)
    return named if named in ("LONG", "SHORT") else None


async def _set_leverage(
    trading: Any,
    account: str,
    connector: str,
    pair: str,
    leverage: int,
    requested: object,
) -> None:
    """Call set_leverage with the side the user requested.

    The open row is not a substitute. The stock client method has no side
    argument, so the body is posted directly and the side is not dropped.
    """
    import inspect

    position_side = _requested_side(requested)
    if position_side is None:
        raise AccountSettingsError(
            "The position side was not read, so leverage was not changed."
        )
    setter = getattr(trading, "set_leverage", None)
    accepts_side = False
    if setter is not None:
        try:
            signature = inspect.signature(setter)
        except (TypeError, ValueError):
            signature = None
        if signature is not None:
            accepts_side = "position_side" in signature.parameters or any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in signature.parameters.values()
            )
    if setter is not None and accepts_side:
        await setter(
            account, connector, pair, int(leverage), position_side=position_side
        )
        return
    body = {"trading_pair": pair, "leverage": int(leverage)}
    if position_side:
        body["position_side"] = position_side
    post = getattr(trading, "_post", None)
    if post is None:
        await trading.set_leverage(account, connector, pair, int(leverage))
        return
    await post(f"/trading/{account}/{connector}/leverage", json=body)


def strip_order_only_fields(executor_type: str, config: dict) -> None:
    """Drop flags the executor config model does not declare.

    ``margin_mode`` stays on a range iceberg, order, or position when the
    account step kept it. A new side needs that open type. Every other
    executor rejects the extra key.
    """
    config.pop("leverage_explicit", None)
    config.pop("leverage_confirmed", None)
    config.pop("margin_explicit", None)
    if executor_type in (
        "range_iceberg_executor",
        "order_executor",
        "position_executor",
    ) and config.get("margin_mode"):
        return
    config.pop("margin_mode", None)


def _reject_bad_leverage(value: object) -> None:
    if value is None or value == "":
        return
    number = _optional_float(value)
    if number is None or number < 1:
        raise AccountSettingsError("Leverage must be at least 1.")


def _is_opening(config: dict) -> bool:
    """Close and reduce-only leave an existing book alone."""
    if config.get("reduce_only") is True:
        return False
    action = str(config.get("position_action") or "OPEN")
    if "." in action:
        action = action.rsplit(".", 1)[-1]
    return action.strip().upper() != "CLOSE"


def _rows_on_pair(rows: list[dict], pair: str) -> bool:
    want = _pair(pair)
    for row in rows:
        row_pair = _pair(row.get("trading_pair") or row.get("symbol"))
        if want and row_pair != want:
            continue
        amount = _optional_float(row.get("amount"))
        if amount is None:
            amount = _optional_float(row.get("net_amount_base"))
        if amount:
            return True
    return False


async def _apply_margin(
    trading: Any,
    account: str,
    connector: str,
    pair: str,
    config: dict,
    matched: Optional[dict],
    rows: list[dict],
) -> bool:
    explicit = bool(config.get("margin_explicit"))
    requested = _margin_name(config.get("margin_mode"))
    # No row on this side. MEXC needs openType, so the displayed mode stays
    # on the config. Isolated is the form default when the payload left it out.
    if matched is None and _is_opening(config):
        if _requested_side(config.get("side")) is None and _rows_on_pair(rows, pair):
            raise AccountSettingsError(
                "Choose a margin mode: no open position on this side"
            )
        mode = requested or "ISOLATED"
        config["margin_mode"] = mode
        # The stock margin route has no side. Skip it when the other side is
        # open, and leave this side's mode on the executor config.
        if not _rows_on_pair(rows, pair):
            await _set_margin_mode(trading, account, connector, pair, mode)
        config["margin_mode"] = mode
        return True
    # The documented MEXC row has leverage and no margin field. An order that
    # does not ask to change margin must not be refused for that absence.
    if not explicit or requested is None:
        config.pop("margin_mode", None)
        return True
    if matched is not None:
        current = _margin_name(
            matched.get("margin_mode")
            if matched.get("margin_mode") not in (None, "")
            else (
                matched.get("marginMode")
                if matched.get("marginMode") not in (None, "")
                else (
                    matched.get("open_type")
                    if matched.get("open_type") not in (None, "")
                    else matched.get("openType")
                )
            )
        )
        if current is None:
            raise AccountSettingsError(
                "Cannot read the margin mode on the open "
                f"{pair or connector} position, so the order was not sent."
            )
        if requested == current:
            config.pop("margin_mode", None)
            return True

    applied = await _set_margin_mode(trading, account, connector, pair, requested or "")
    if not applied:
        # A 404 must not leave the mode in the config for range iceberg to apply.
        config.pop("margin_mode", None)
        return False
    config["margin_mode"] = requested
    return True


async def _set_margin_mode(
    trading: Any, account: str, connector: str, pair: str, mode: str
) -> bool:
    method = getattr(trading, "set_margin_mode", None)
    if method is not None:
        await method(account, connector, pair, mode)
        return True
    try:
        await trading._post(
            f"/trading/{account}/{connector}/margin-mode",
            json={"trading_pair": pair, "margin_mode": mode},
        )
    except Exception as exc:
        status, _message = describe_executor_error(exc)
        if status == 404:
            logger.info(
                "margin-mode route is not on this API; %s keeps its current mode",
                connector,
            )
            return False
        raise
    return True


async def _open_rows(client: Any, connector: str) -> list[dict]:
    """Every open position on this connector, walking the cursor.

    A missing method and a failed read are the same failure: the book is
    unknown, and a create that guessed would be free to change it.
    """
    trading = getattr(client, "trading", None)
    if trading is None or not hasattr(trading, "get_positions"):
        raise AccountSettingsError(
            "Cannot read open positions, so the order was not sent."
        )
    try:
        from condor.fetchers.positions import PositionBookError, fetch_positions

        rows = await fetch_positions(client, connector_name=connector, strict=True)
    except PositionBookError as exc:
        raise AccountSettingsError(str(exc)) from exc
    except AccountSettingsError:
        raise
    except Exception as exc:
        logger.warning("Could not read positions for %s: %s", connector, exc)
        raise AccountSettingsError(
            "Cannot read open positions, so the order was not sent."
        ) from exc
    return [row for row in rows if isinstance(row, dict)]


def _match_row(rows: list[dict], pair: str, side: object) -> Optional[dict]:
    """The open row on the side the user requested.

    A lone long is not a short. When the request does not name LONG or
    SHORT, no row is used. A one-way BOTH row takes its side from the
    sign of the size.
    """
    from condor.open_positions import one_way_side

    want = _pair(pair)
    want_side = _requested_side(side)
    if want_side is None:
        return None
    sided = []
    for row in rows:
        row_pair = _pair(row.get("trading_pair") or row.get("symbol"))
        if want and row_pair != want:
            continue
        amount = _optional_float(row.get("amount"))
        if amount is None:
            amount = _optional_float(row.get("net_amount_base"))
        if not amount:
            continue
        raw_side = row.get("position_side") or row.get("side")
        row_side = _side_key(raw_side)
        if row_side not in ("LONG", "SHORT"):
            row_side = one_way_side(raw_side, amount)
        if row_side != want_side:
            continue
        sided.append(row)
    if sided:
        return sided[0]
    return None


def _pair(raw: object) -> str:
    return str(raw or "").strip().replace("_", "-").upper()


def _side_key(raw: object) -> str:
    text = str(raw or "").strip()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    text = text.upper()
    if text in ("LONG", "BUY", "1"):
        return "LONG"
    if text in ("SHORT", "SELL", "2"):
        return "SHORT"
    return text


def _optional_float(value: object) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _margin_name(value: object) -> Optional[str]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and value.strip().isdigit()
    ):
        number = int(float(value))
        # MEXC openType: 1 isolated, 2 cross.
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
