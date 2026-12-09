"""Open positions on the exchange, and the checks a close has to pass.

Perpetual rows come from ``trading.get_positions``. Spot rows are the
non-quote holdings on spot connectors: the coins a spot account is actually
in, which that endpoint does not list. A close is still a normal order. The
route posts it through ``place_guarded_order``, and only after the checks
here have passed.
"""

from __future__ import annotations

import math

from condor.fetchers.portfolio import balance_value
from condor.venue_capabilities import is_perpetual_connector, trading_profile

# Stables a spot balance is denominated in. A holding of one of these is cash,
# not a position. BTC is not in this set: a spot BTC balance is a position.
QUOTE_TOKENS = frozenset(
    {
        "USDT",
        "USDC",
        "USD",
        "BUSD",
        "FDUSD",
        "TUSD",
        "DAI",
        "EUR",
        "USDE",
        "USDP",
        "PYUSD",
        "USD1",
        "RLUSD",
    }
)

# Prefer a quote the connector is already holding, in this order.
_QUOTE_PREFERENCE = (
    "USDT",
    "USDC",
    "USD",
    "BUSD",
    "FDUSD",
    "TUSD",
    "DAI",
    "EUR",
    "USDE",
    "USDP",
    "PYUSD",
    "USD1",
    "RLUSD",
)

_AVG_KEYS = (
    "avg_price",
    "average_price",
    "average_cost",
    "avg_cost",
    "entry_price",
)

# Dust the portfolio table already hides. An unpriced balance (value 0, units
# above 0) stays, because a missing price is not an empty wallet.
_DUST_USD = 0.01


def _num(value: object) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _text_num(value: float) -> str:
    text = f"{value:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def market_pair(raw: object) -> str:
    return str(raw or "").strip().replace("_", "-")


def side_label(raw: object) -> str:
    text = str(raw or "").strip()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    text = text.upper()
    if text in ("LONG", "BUY"):
        return "LONG"
    if text in ("SHORT", "SELL"):
        return "SHORT"
    return ""


def one_way_side(raw: object, amount: float) -> str:
    """LONG or SHORT from a signed one-way size. Empty otherwise.

    A hedge row already names LONG or SHORT, and that label wins. One-way
    mode reports BOTH, or no side, and Binance signs the amount: positive
    is long, negative is short.
    """
    if side_label(raw):
        return ""
    text = str(raw or "").strip()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    if text and text.upper() != "BOTH":
        return ""
    if amount > 0:
        return "LONG"
    if amount < 0:
        return "SHORT"
    return ""


def on_increment(amount: float, step: float) -> bool:
    """True when ``amount`` is a whole number of ``step`` units.

    A missing step (0) is not a rule, so it does not refuse the order. The
    tolerance matches the resume check on child order sizes.
    """
    if step <= 0:
        return True
    steps = amount / step
    return abs(steps - round(steps)) <= 1e-6


def floor_to_step(amount: float, step: float) -> float:
    """The greatest multiple of ``step`` that does not exceed ``amount``."""
    if step <= 0 or amount <= 0:
        return amount if amount > 0 else 0.0
    steps = math.floor(amount / step + 1e-9)
    return steps * step


def _positive(value: object) -> float | None:
    number = _num(value)
    if number is None or number <= 0:
        return None
    return number


def _order_types(rule: dict | None) -> list[str]:
    if not isinstance(rule, dict):
        return []
    raw = rule.get("supported_order_types") or []
    if not isinstance(raw, list):
        return []
    from condor.web.routes.market import canonical_order_type

    names: list[str] = []
    for item in raw:
        named = canonical_order_type(item)
        if named and named not in names:
            names.append(named)
    return names


def rule_for_pair(rules: object, trading_pair: str) -> dict | None:
    """The rule dict for this pair, under either spelling of the symbol."""
    if not isinstance(rules, dict):
        return None
    pair = market_pair(trading_pair)
    for key in (pair, pair.replace("-", "_"), trading_pair):
        row = rules.get(key)
        if isinstance(row, dict):
            return row
    if len(rules) == 1:
        only = next(iter(rules.values()))
        if isinstance(only, dict):
            return only
    return None


def market_supported(connector: str, rule: dict | None) -> bool:
    """Whether a market close is something this venue is known to accept.

    A rule that lists order types wins. Otherwise a recorded profile does.
    An unknown spot connector stays limit-only: a market button is only
    offered when the API has said market works.
    """
    types = _order_types(rule)
    if types:
        return "MARKET" in types
    profile = trading_profile(connector)
    if profile is None:
        return False
    return "MARKET" in profile.order_types


def rule_limits(rule: dict | None) -> dict[str, float]:
    """Min size, min notional, amount step and price step. 0 means unstated."""
    if not isinstance(rule, dict):
        return {
            "min_order_size": 0.0,
            "min_notional": 0.0,
            "amount_step": 0.0,
            "price_step": 0.0,
        }
    return {
        "min_order_size": _positive(rule.get("min_order_size")) or 0.0,
        "min_notional": _positive(
            rule.get("min_notional_size")
            if rule.get("min_notional_size") not in (None, "")
            else rule.get("min_notional")
        )
        or 0.0,
        "amount_step": _positive(rule.get("min_base_amount_increment")) or 0.0,
        "price_step": _positive(
            rule.get("min_price_increment")
            if rule.get("min_price_increment") not in (None, "")
            else rule.get("price_increment")
        )
        or 0.0,
    }


def _quote_for(tokens: set[str]) -> str:
    for name in _QUOTE_PREFERENCE:
        if name in tokens:
            return name
    return "USDT"


def _avg_cost(item: dict) -> float | None:
    for key in _AVG_KEYS:
        cost = _positive(item.get(key))
        if cost is not None:
            return cost
    return None


def spot_rows(state: object) -> list[dict]:
    """Non-quote spot holdings, one row per account, connector and token.

    Perpetual connectors are skipped. Their coin balance is margin, and the
    position itself comes from the positions book.
    """
    if not isinstance(state, dict):
        return []
    rows: list[dict] = []
    for account, account_data in state.items():
        if not isinstance(account_data, dict):
            continue
        account_name = str(account or "") or "master_account"
        for connector, balances in account_data.items():
            connector_name = str(connector or "")
            if not connector_name or is_perpetual_connector(connector_name):
                continue
            if not isinstance(balances, list):
                continue
            held: dict[str, dict] = {}
            for item in balances:
                if not isinstance(item, dict):
                    continue
                token = str(item.get("token") or item.get("asset") or "").upper()
                units = _num(item.get("units", item.get("total_balance")))
                if not token or units is None or units <= 0:
                    continue
                held[token] = item
            quote = _quote_for(set(held))
            for token, item in held.items():
                if token in QUOTE_TOKENS:
                    continue
                units = _num(item.get("units", item.get("total_balance"))) or 0.0
                available = _num(
                    item.get("available_units", item.get("available_balance"))
                )
                value = balance_value(item)
                if 0 < value < _DUST_USD:
                    continue
                mark = (
                    value / units
                    if value > 0 and units > 0
                    else _positive(item.get("price"))
                )
                avg = _avg_cost(item)
                pnl = None
                if avg is not None and mark is not None:
                    pnl = (mark - avg) * units
                closable = units
                if available is not None:
                    closable = min(units, max(available, 0.0))
                rows.append(
                    {
                        "kind": "spot",
                        "account": account_name,
                        "connector": connector_name,
                        "trading_pair": f"{token}-{quote}",
                        "side": "HOLD",
                        "amount": units,
                        "closable": closable,
                        "entry_price": avg,
                        "mark_price": mark,
                        "unrealized_pnl": pnl,
                        "leverage": None,
                        "value": value if value > 0 else None,
                        "quote": quote,
                    }
                )
    return rows


def perp_rows(raw_rows: object) -> list[dict]:
    """Open perpetual positions. A flat row (zero size) is left out.

    A one-way row is side BOTH, or has no side. Its amount is signed, so
    the row is shown as LONG or SHORT with the absolute size.
    """
    if not isinstance(raw_rows, list):
        return []
    rows: list[dict] = []
    seen: set[tuple[str, str, str, str]] = set()
    for raw in raw_rows:
        if not isinstance(raw, dict):
            continue
        amount = _num(raw.get("net_amount_base"))
        if amount is None:
            amount = _num(raw.get("amount"))
        if amount is None or amount == 0:
            continue
        raw_side = raw.get("position_side") or raw.get("side")
        side = side_label(raw_side) or one_way_side(raw_side, amount)
        if side not in ("LONG", "SHORT"):
            continue
        amount = abs(amount)
        connector = str(raw.get("connector_name") or raw.get("connector") or "")
        pair = market_pair(raw.get("trading_pair") or raw.get("symbol"))
        account = str(raw.get("account_name") or raw.get("account") or "")
        account = account or "master_account"
        if not connector or not pair:
            continue
        key = (account, connector.lower(), pair.upper(), side)
        if key in seen:
            continue
        seen.add(key)
        entry = _num(raw.get("buy_breakeven_price"))
        if entry is None:
            entry = _num(raw.get("entry_price"))
        mark = _positive(raw.get("current_price"))
        if mark is None:
            mark = _positive(raw.get("mark_price"))
        pnl = _num(raw.get("unrealized_pnl_quote"))
        if pnl is None:
            pnl = _num(raw.get("unrealized_pnl"))
        leverage = _positive(raw.get("leverage"))
        quote = pair.split("-")[1] if "-" in pair else ""
        value = amount * mark if mark is not None else None
        rows.append(
            {
                "kind": "perpetual",
                "account": account,
                "connector": connector,
                "trading_pair": pair,
                "side": side,
                "amount": amount,
                "closable": amount,
                "entry_price": entry if entry is not None and entry > 0 else None,
                "mark_price": mark,
                "unrealized_pnl": pnl,
                "leverage": leverage,
                "value": value,
                "quote": quote,
            }
        )
    return rows


# Portfolio state stores the wallet as ``units`` (Binance walletBalance).
# ``value`` is that wallet marked in USD, so it does not include unrealized
# PnL. An explicit equity field, when a connector sends one, already does.
_WALLET_KEYS = ("units", "total_balance", "wallet_balance", "walletBalance")
_EQUITY_KEYS = ("equity", "margin_balance", "marginBalance", "net_balance")
_PNL_KEYS = (
    "unrealized_pnl",
    "unrealized_pnl_quote",
    "unrealizedProfit",
    "total_unrealized_pnl",
)


def connector_balances(state: object, account: str, connector: str) -> list | None:
    """Balance rows for one connector, or None when that book was not read."""
    if not isinstance(state, dict):
        return None
    account_data = state.get(account)
    if not isinstance(account_data, dict):
        return None
    rows = account_data.get(connector)
    if not isinstance(rows, list):
        return None
    return rows


def _field(row: dict, keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if key not in row:
            continue
        number = _num(row.get(key))
        if number is not None:
            return number
    return None


def _quote_token(row: dict) -> str:
    quote = str(row.get("quote") or "")
    if not quote:
        pair = str(row.get("trading_pair") or "")
        quote = pair.split("-", 1)[1] if "-" in pair else ""
    return quote.upper()


def account_summaries(state: object, rows: object) -> list[dict]:
    """Net balance and unrealized PnL for each open perpetual account.

    Net balance is equity. A balance row that names equity is used as-is.
    Otherwise it is the quote wallet plus unrealized PnL. Unrealized PnL is
    the balance field when the row has one, otherwise the sum of the open
    rows. A missing balance leaves net balance empty and still reports the
    PnL from the positions.
    """
    if not isinstance(rows, list):
        return []
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") != "perpetual":
            continue
        account = str(row.get("account") or "")
        connector = str(row.get("connector") or "")
        quote = _quote_token(row)
        if not account or not connector:
            continue
        groups.setdefault((account, connector, quote), []).append(row)
    summaries = []
    for (account, connector, quote), group in groups.items():
        balances = connector_balances(state, account, connector)
        token = None
        if balances is not None and quote:
            for item in balances:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("token") or item.get("asset") or "").upper()
                if name == quote:
                    token = item
                    break
        explicit_pnl = _field(token, _PNL_KEYS) if token else None
        equity = _field(token, _EQUITY_KEYS) if token else None
        wallet = _field(token, _WALLET_KEYS) if token else None
        if explicit_pnl is None:
            parts = []
            for row in group:
                number = _num(row.get("unrealized_pnl"))
                if number is not None:
                    parts.append(number)
            upnl = sum(parts) if parts else None
        else:
            upnl = explicit_pnl
        if equity is None and wallet is not None and upnl is not None:
            equity = wallet + upnl
        summaries.append(
            {
                "account": account,
                "connector": connector,
                "quote": quote,
                "net_balance": equity,
                "unrealized_pnl": upnl,
            }
        )
    return summaries


def find_open(
    kind: str,
    source: object,
    *,
    account: str,
    connector: str,
    trading_pair: str,
    side: str,
) -> dict | None:
    """The live row this close is aimed at, or None when it is not open.

    Account, connector, pair and side all have to match. A book that omitted
    the account was stored as ``master_account``, which is the account the
    rest of Condor sends when the API does not name one.
    """
    if kind == "perpetual":
        rows = perp_rows(source if isinstance(source, list) else [])
        want_side = side_label(side)
    elif kind == "spot":
        rows = spot_rows(source)
        want_side = "HOLD"
    else:
        return None
    want_pair = market_pair(trading_pair).upper()
    want_conn = connector.strip().lower()
    want_account = str(account or "")
    for row in rows:
        if str(row.get("account") or "") != want_account:
            continue
        if str(row.get("connector") or "").lower() != want_conn:
            continue
        if market_pair(row.get("trading_pair")).upper() != want_pair:
            continue
        if str(row.get("side") or "") != want_side:
            continue
        return row
    return None


def attach_rules(row: dict, rules: object) -> dict:
    """Copy venue limits onto a row. Missing rules stay zeros."""
    rule = rule_for_pair(rules, str(row.get("trading_pair") or ""))
    limits = rule_limits(rule)
    row.update(limits)
    row["market_ok"] = market_supported(str(row.get("connector") or ""), rule)
    return row


def blank_rules(row: dict) -> dict:
    row.update(rule_limits(None))
    row["market_ok"] = market_supported(str(row.get("connector") or ""), None)
    return row


def close_trade(kind: str, side: str) -> str:
    """The order side that reduces this position.

    A long and a spot holding are closed by selling. A short is closed by
    buying. Anything else is refused by the caller.
    """
    if kind == "spot":
        return "SELL"
    if side == "LONG":
        return "SELL"
    if side == "SHORT":
        return "BUY"
    return ""


def _within_position(amount: float, closable: float) -> bool:
    slack = max(1e-8, abs(closable) * 1e-9)
    return amount <= closable + slack


def validate_close(
    *,
    kind: str,
    side: str,
    amount: float,
    order_type: str,
    price: float | None,
    closable: float,
    quote: str,
    rule: dict | None,
    mark: float | None,
    market_ok: bool,
) -> str | None:
    """Why this close must not be sent, or None when it may.

    Size, price and the venue's stated limits. A limit the venue did not
    state is not invented. The live book is checked by the caller before
    this, and again by ``place_guarded_order`` for a perpetual.
    """
    if kind not in ("perpetual", "spot"):
        return "This position cannot be closed from here."
    if kind == "spot" and side not in ("HOLD", ""):
        return "A spot holding is closed with a sell."
    if kind == "perpetual" and side not in ("LONG", "SHORT"):
        return "The position side is missing, so the order was not sent."
    if not math.isfinite(amount) or amount <= 0:
        return "Size must be greater than 0."
    if closable <= 0:
        return "None of this position is available to close."
    if not _within_position(amount, closable):
        return "Size is larger than the open position."
    amount = min(amount, closable)

    order_type = str(order_type or "").upper()
    if order_type not in ("LIMIT", "MARKET"):
        return "Order type must be limit or market."
    if order_type == "MARKET" and not market_ok:
        return "This connector does not accept a market close. Use a limit price."
    limits = rule_limits(rule)
    if order_type == "LIMIT":
        if price is None or not math.isfinite(price) or price <= 0:
            return "Price must be greater than 0."
        if not on_increment(price, limits["price_step"]):
            return f"Price must be a multiple of {_text_num(limits['price_step'])}."
        notional_price = price
    else:
        if mark is None or mark <= 0:
            if limits["min_notional"] > 0:
                return "Cannot estimate the notional, so a market close was not sent."
        notional_price = mark if mark is not None and mark > 0 else 0.0

    if not on_increment(amount, limits["amount_step"]):
        return f"Size must be a multiple of {_text_num(limits['amount_step'])}."
    if limits["min_order_size"] > 0 and amount < limits["min_order_size"]:
        return (
            f"Order size {_text_num(amount)} is below the minimum of "
            f"{_text_num(limits['min_order_size'])}."
        )
    if limits["min_notional"] > 0 and notional_price > 0:
        notional = amount * notional_price
        if notional < limits["min_notional"]:
            unit = quote or "quote"
            return (
                f"Order notional {_text_num(notional)} {unit} is below the "
                f"minimum of {_text_num(limits['min_notional'])} {unit}."
            )
    return None


def capped_amount(amount: float, closable: float) -> float:
    """``amount``, but never more than the open size."""
    if closable < 0:
        return amount
    return min(amount, closable)
