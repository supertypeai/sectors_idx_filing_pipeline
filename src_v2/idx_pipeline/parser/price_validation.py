from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import logging

from idx_pipeline.parser.utils.helper import normalize_holder_name
from idx_pipeline.utils.helper import get_db


LOGGER = logging.getLogger(__name__)

LOT_SIZE = 100
MAX_PRICE_OVER_MARKET = 3
SIGN_BY_TYPE = {"buy": 1, "sell": -1}

# The form says "Unit" for holdings but some filers type lots. A holding in lots is
# 1/100 of the share count its reported percentage implies. The band is wide because
# the percentage has 2 decimals and the listed shares come from market cap / close
LOTS_RATIO_RANGE = (Decimal("0.0075"), Decimal("0.0135"))
MIN_UNIT_CHECK_PERCENTAGE = 0.05


def get_daily_data(
    symbol: str,
    earliest_date: str,
    latest_date: str,
) -> list[dict]:
    return get_db(
        table="idx_daily_data",
        columns="date, low, high, close",
        query_modifier=lambda query: (
            query
            .eq("symbol", symbol)
            .gte("date", earliest_date)
            .lte("date", latest_date)
            .order("date")
        ),
    )


def get_listed_shares(symbol: str, on_date: str) -> Decimal | None:
    records = get_db(
        table="idx_daily_data",
        columns="market_cap, close",
        query_modifier=lambda query: (
            query
            .eq("symbol", symbol)
            .lte("date", on_date)
            .gt("market_cap", 0)
            .gt("close", 0)
            .order("date", desc=True)
            .limit(1)
        ),
    )

    if not records:
        return None

    return parse_decimal(records[0]["market_cap"]) / parse_decimal(records[0]["close"])


def get_date_window(
    transaction_date: str,
    market_window_days: int,
) -> tuple[str, str]:
    parsed_date = date.fromisoformat(transaction_date)
    window_start = parsed_date - timedelta(days=market_window_days)
    window_end = parsed_date + timedelta(days=market_window_days)

    return str(window_start), str(window_end)


def parse_decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None

    try:
        return Decimal(str(value))

    except (InvalidOperation, ValueError):
        return None


def get_market_price_range(
    daily_data: list[dict],
    transaction_date: str,
    market_window_days: int = 5,
) -> tuple[Decimal, Decimal] | None:
    lowest_prices = []
    highest_prices = []

    window_start, window_end = get_date_window(
        transaction_date=transaction_date,
        market_window_days=market_window_days,
    )

    for daily_record in daily_data:
        market_date = daily_record.get("date")

        if market_date is None or not window_start <= market_date <= window_end:
            continue

        low_price = parse_decimal(daily_record.get("low"))
        high_price = parse_decimal(daily_record.get("high"))

        if low_price is None or high_price is None:
            continue

        # A zero or inverted OHLC row is invalid market data. It must not widen
        # the range and make an unrelated filed price look valid.
        if low_price <= 0 or high_price <= 0 or low_price > high_price:
            continue

        lowest_prices.append(low_price)
        highest_prices.append(high_price)

    if not lowest_prices or not highest_prices:
        return None

    return min(lowest_prices), max(highest_prices)


def normalize_price(price: Decimal) -> int | float:
    if price == price.to_integral_value():
        return int(price)

    return float(price)


def is_price_in_market_range(
    price: Decimal,
    market_price_range: tuple[Decimal, Decimal],
) -> bool:
    lowest_price, highest_price = market_price_range
    return lowest_price <= price <= highest_price


def get_unit_price_candidate(
    reported_price: Decimal,
    amount_transacted: object,
) -> Decimal | None:
    amount = parse_decimal(amount_transacted)

    if amount is None or amount <= 0:
        return None

    candidate_price = reported_price / amount

    return candidate_price


def get_holdings_change(
    holding_before: object,
    holding_after: object,
) -> Decimal | None:
    before = parse_decimal(holding_before)
    after = parse_decimal(holding_after)

    if before is None or after is None or before == after:
        return None

    return abs(after - before)


def looks_like_lots(
    holding: object,
    percentage: object,
    listed_shares: Decimal,
) -> bool:
    ratio = parse_decimal(holding) / (listed_shares * parse_decimal(percentage) / 100)

    return LOTS_RATIO_RANGE[0] <= ratio <= LOTS_RATIO_RANGE[1]


def is_holding_confirmed_in_shares(
    filing: dict,
    symbol: str,
    listed_shares: Decimal,
) -> bool:
    """
    True when an earlier filing of the same holder ends on this filing's holding_before
    and its own percentage fits that number as shares
    """
    if not filing.get("holding_before") or not filing.get("holder_name"):
        return False

    records = get_db(
        table="idx_filings",
        columns="holding_after, share_percentage_after",
        query_modifier=lambda query: (
            query
            .eq("symbol", symbol)
            .eq("holder_name", normalize_holder_name(filing["holder_name"].title()))
            .eq("holding_after", filing["holding_before"])
            .gte("share_percentage_after", MIN_UNIT_CHECK_PERCENTAGE)
        ),
    )

    # An earlier filing can be in lots itself, then it confirms nothing. A count that is
    # really in shares only looks like lots once it is divided by the lot size
    return any(
        looks_like_lots(
            parse_decimal(record["holding_after"]) / LOT_SIZE,
            record["share_percentage_after"],
            listed_shares,
        )
        for record in records
    )


def correct_holding_units(
    filing: dict,
    symbol: str,
    transactions: list[dict],
) -> None:
    """
    Holdings in lots show when holding / listed shares is about a hundredth of the
    reported percentage. Nothing is changed unless the percentage says so
    """
    dates = [transaction["date"] for transaction in transactions if transaction.get("date")]
    holding_keys = {
        "holding_before": "share_percentage_before",
        "holding_after": "share_percentage_after",
    }

    anchors = [
        (filing[holding_key], filing[percentage_key])
        for holding_key, percentage_key in holding_keys.items()
        if filing.get(holding_key)
        and (filing.get(percentage_key) or 0) >= MIN_UNIT_CHECK_PERCENTAGE
    ]

    if not dates or not anchors:
        return

    listed_shares = get_listed_shares(symbol, min(dates))

    if not listed_shares:
        return

    if not all(
        looks_like_lots(holding, percentage, listed_shares)
        for holding, percentage in anchors
    ):
        return

    # 24% typed for 0.24% is off by the same hundredth as lots are
    if is_holding_confirmed_in_shares(filing, symbol, listed_shares):
        LOGGER.warning(
            "[PARSE] %s: reported %% is about 100x too high, holdings match the previous "
            "filing and are kept",
            symbol,
        )
        return

    for holding_key in holding_keys:
        if filing.get(holding_key):
            filing[holding_key] = int(filing[holding_key]) * LOT_SIZE

    LOGGER.warning(
        "[PARSE] %s: holdings are lots (about 1/100 of the reported %% of listed shares), "
        "multiplied by %d",
        symbol,
        LOT_SIZE,
    )


def correct_lot_amounts(
    transactions: list[dict],
    holding_before: object,
    holding_after: object,
) -> None:
    """
    Some filers report lots. That shows when the rows add up to exactly a
    hundredth of the holdings change, which no other misreading produces
    """
    if any(
        transaction.get("type") not in SIGN_BY_TYPE
        or transaction.get("amount_transacted") is None
        for transaction in transactions
    ):
        return

    before = parse_decimal(holding_before)
    after = parse_decimal(holding_after)

    if before is None or after is None:
        return

    net_shares = sum(
        SIGN_BY_TYPE[transaction["type"]] * transaction["amount_transacted"]
        for transaction in transactions
    )

    if net_shares and net_shares * LOT_SIZE == after - before:
        for transaction in transactions:
            transaction["amount_transacted"] *= LOT_SIZE

        LOGGER.warning("[PARSE] share counts are lots, multiplied by %d", LOT_SIZE)


def describe_price_over_market(
    transaction: dict,
    symbol: str,
    market_price_range: tuple[Decimal, Decimal],
) -> str:
    lowest_price, highest_price = (
        normalize_price(price) for price in market_price_range
    )
    filed_price = normalize_price(parse_decimal(transaction["price"]))
    amount = transaction.get("amount_transacted") or 0
    repo_note = " (repurchase agreement)" if transaction.get("repurchase_agreement") else ""

    return (
        f"{symbol} {transaction['date']}: {transaction['type']} {amount:,} shares{repo_note}, "
        f"filed price {filed_price:,} is more than {MAX_PRICE_OVER_MARKET}x the market high "
        f"(market range {lowest_price:,}–{highest_price:,}), check the PDF and enter it manually"
    )


def validate_and_correct_transaction_prices(
    transactions: list[dict],
    symbol: str,
    filing: dict,
    market_window_days: int = 5,
) -> list[str]:
    """
    Corrects units and prices in place. Returns a reason for every price too far above
    the market to insert unseen, empty if the filing can go in
    """
    # First, because the unit price candidates below divide by the share count
    correct_holding_units(filing, symbol, transactions)

    holding_before = filing.get("holding_before")
    holding_after = filing.get("holding_after")

    correct_lot_amounts(transactions, holding_before, holding_after)

    reasons = []

    transaction_dates = [
        date.fromisoformat(transaction["date"])
        for transaction in transactions
        if transaction.get("date")
    ]

    if not transaction_dates:
        return []

    window_start = min(transaction_dates) - timedelta(days=market_window_days)
    latest_market_date = date.today() - timedelta(days=1)

    window_end = min(
        max(transaction_dates) + timedelta(days=market_window_days),
        latest_market_date,
    )

    daily_data = get_daily_data(
        symbol=symbol,
        earliest_date=str(window_start),
        latest_date=str(window_end),
    )

    for transaction in transactions:
        transaction_date = transaction.get("date")
        reported_price = parse_decimal(transaction.get("price"))

        # A missing price is handled by the existing filing checks. There is no
        # reported value here to validate or safely repair
        if not transaction_date or reported_price is None:
            continue

        # Repurchase agreements are validated too: filers put the total value in
        # the price column there just as often as on plain trades
        market_price_range = get_market_price_range(
            daily_data=daily_data,
            transaction_date=transaction_date,
            market_window_days=market_window_days,
        )

        if market_price_range is None:
            LOGGER.warning(
                "[PARSE] %s %s: no market data, price check skipped (filed price kept)",
                symbol,
                transaction_date,
            )
            continue

        if is_price_in_market_range(reported_price, market_price_range):
            continue

        unit_price_candidate = get_unit_price_candidate(
            reported_price=reported_price,
            amount_transacted=transaction.get("amount_transacted"),
        )

        if (
            unit_price_candidate is not None
            and is_price_in_market_range(
                unit_price_candidate, 
                market_price_range
            )
        ):
            transaction["price"] = normalize_price(unit_price_candidate)

            LOGGER.warning(
                "[PARSE] %s %s: price corrected %s → %s (filed value was outside the market range)",
                symbol,
                transaction_date,
                reported_price,
                unit_price_candidate,
            )

            continue

        # Some filers shift the row one column left: the share count lands in
        # "unexercised shares", the price in "Number of Shares" and the total in
        # "Transaction Price". The holdings change is then the only true share
        # count, and it only belongs to this row when the filing has one row
        holdings_change = (
            get_holdings_change(holding_before, holding_after)
            if len(transactions) == 1
            else None
        )

        holdings_price_candidate = (
            get_unit_price_candidate(reported_price, holdings_change)
            if holdings_change is not None
            else None
        )

        if (
            holdings_price_candidate is not None
            and is_price_in_market_range(
                holdings_price_candidate,
                market_price_range
            )
        ):
            filed_amount = transaction.get("amount_transacted")

            transaction["price"] = normalize_price(holdings_price_candidate)
            transaction["amount_transacted"] = int(holdings_change)

            LOGGER.warning(
                "[PARSE] %s %s: price corrected %s → %s and shares %s → %s "
                "(filed share count did not match the holdings change)",
                symbol,
                transaction_date,
                reported_price,
                holdings_price_candidate,
                filed_amount,
                int(holdings_change),
            )

            continue

        # A price this far above the market is either a typo or a real repo or takeover
        # price, and only the PDF can tell them apart, so a person enters the filing by
        # hand. Far below is normal for negotiated deals, and transfers and grants carry
        # nominal prices, so neither is held back
        if (
            transaction.get("type") in SIGN_BY_TYPE
            and reported_price > market_price_range[1] * MAX_PRICE_OVER_MARKET
        ):
            reasons.append(
                describe_price_over_market(transaction, symbol, market_price_range)
            )
            continue

        LOGGER.warning(
            "[PARSE] %s %s: filed price %s kept, outside market range %s",
            symbol,
            transaction_date,
            reported_price,
            f"{market_price_range[0]}–{market_price_range[1]}",
        )

    return reasons
