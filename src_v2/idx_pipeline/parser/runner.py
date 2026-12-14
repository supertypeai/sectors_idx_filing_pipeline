from typing import Optional 
from tavily import TavilyClient

from .core import parser_new_document 
from .llm_parser import parser_with_llm
from idx_pipeline.utils.helper import open_json, write_json
from .utils.helper import *
from .utils.controller_parser import parse_controller
from src_v2.idx_pipeline.config.settings import TAVILY_API_KEY
from src_v2.idx_pipeline.utils.helper import get_db
from idx_pipeline.utils.log_setup import pdf_id
from .audit import pop_check, marker, format_card, AMENDED, KEPT_AS_FILED

import logging


LOGGER = logging.getLogger(__name__)

ALERT_PATH = 'data_v2/alert/not_inserted.json'

# The LLM re-reads the document, so it can only help where the document holds the
# answer and our extraction fell short. A stale company_map and a filing that is
# genuinely about a non-common instrument are not extraction problems - re-parsing
# either one just burns a call and fails the same way. A price far above the market
# needs a person to check the PDF.
NOT_RETRYABLE = (
    'company_map.json',
    'classification shares',
    "x the market high",
)


def push_alert(alert: dict):
    existing_alerts = open_json(ALERT_PATH) or []

    existing_alerts.append(alert)
    write_json(existing_alerts, ALERT_PATH)


def is_retryable(reasons: list[str]) -> bool:
    if not reasons:
        return False

    return not any(
        marker in reason
        for reason in reasons
        for marker in NOT_RETRYABLE
    )


def detect_tags(
    purpose: str,
    share_percentage_before: Optional[float],
    share_percentage_after: Optional[float],
    transaction_type: str,
) -> list[str]: 
    purpose = (purpose or '').lower()

    detect_tag = {
        "mesop": contains_any_keyword(purpose, KEYWORD_MESOP),
        "free_float_compliance": contains_any_keyword(purpose, KEYWORD_FREEFLOAT),
        "inheritance": contains_any_keyword(purpose, KEYWORD_INHERIT),
        "share-transfer": contains_any_keyword(purpose, KEYWORD_TRANSFER),
        'capital-restructuring': contains_any_keyword(purpose, KEYWORD_RESTRUCTURING),
        'investment': contains_any_keyword(purpose, KEYWORD_BUY),
        'divestment': contains_any_keyword(purpose, KEYWORD_SELL),
        'repurchase-agreement': contains_any_keyword(purpose, KEYWORD_REPURCHASE),
        'placement': contains_any_keyword(purpose, KEYWORD_PLACEMENT)
    }
    
    tags = set()

    for tag, found in detect_tag.items(): 
        if found: 
            tags.add(tag)
    
    if transaction_type == 'buy' and 'divestment' in tags:
        tags.discard('divestment')
        tags.add('investment')

    elif transaction_type == 'sell' and 'investment' in tags:
        tags.discard('investment')
        tags.add('divestment')

    if not tags:
        if transaction_type == 'buy':
            tags.add('investment')

        elif transaction_type == 'sell':
            tags.add('divestment')

    if crosses_50_percent_threshold(share_percentage_before, share_percentage_after):
        tags.add("takeover")

    tags = list(tags)
    return sorted(tags)


def search_tavily(
    holder_name: str,
    symbol: str,
    type_question: str = "individual"
) -> str:
    companies = open_json("data_v2/idx_companies/company_map.json")

    api_keys = [
        TAVILY_API_KEY
    ]

    company = companies.get(symbol)
    if company is None and symbol and not symbol.upper().endswith(".JK"):
        company = companies.get(f"{symbol.upper()}.JK")

    company_name = (company or {}).get("company_name") or symbol or "the issuer"

    if type_question == "individual":
        query = (
            f"Is '{holder_name}', a shareholder in {company_name}, a person or a company? "
            "Answer with this format: {company or person}, explanation"
        )

    elif type_question == "relation":
        query = (
            f"Is '{holder_name}' a parent company, subsidiary, or affiliate of {company_name}? "
            "Answer with this format: {yes or no}, explanation"
        )

    last_error = None

    for key_number, api_key in enumerate(api_keys, start=1):
        if not api_key:
            LOGGER.warning("Tavily API key %d is not configured; skipping it", key_number)
            continue

        try:
            client = TavilyClient(api_key)
            response = client.search(
                query=query,
                include_answer="advanced",
                topic="finance",
                search_depth="advanced",
                max_results=7,
                chunks_per_source=5,
                include_domains=[
                    "idx.co.id",
                    "id.wikipedia.org",
                    "id.investing.com",
                    "ranking.fortuneidn.com",
                    "finance.yahoo.com",
                ]
            )

            LOGGER.debug("tavily raw response for %r: %s", query, response)
            answer = response.get("answer")

            if answer:
                LOGGER.debug(
                    "tavily answered in %ss with key %d", response.get("response_time"), key_number
                )
                return answer

            raise RuntimeError("Tavily returned no answer")

        except Exception as error:
            last_error = error
            LOGGER.warning(
                "[PARSE] Tavily key %d failed (%s), trying the next key",
                key_number,
                str(error)[:160],
            )

    raise RuntimeError("All configured Tavily API keys failed") from last_error


def match_historical_holder_type(holder_name: str) -> str | None:
    if not holder_name:
        return None

    records = get_db(
        table="idx_filings",
        query_modifier=lambda query: (
            query
            .eq("holder_name", holder_name)
            .not_.is_("holder_type", "null")
            .limit(1)
        ),
        columns="holder_type"
    )

    return next(
        (record.get("holder_type") for record in records if record.get("holder_type")),
        None,
    )


def detect_holder_type(
    symbol: str,
    holder_name: str,
    pdf_local_path: str,
    share_pct_before: float,
    share_pct_after: float
) -> str:
    holder_type = match_historical_holder_type(holder_name)

    if holder_type:
        return holder_type

    share_pct = max(
        share_pct_before or 0,
        share_pct_after or 0,
    )

    if share_pct > 5:
        return "insider"

    try:
        is_controller = parse_controller(pdf_local_path)

    except Exception as error:
        LOGGER.warning(
            "[PARSE] could not read controller status from %s: %s",
            pdf_id(pdf_local_path),
            error
        )
        is_controller = None

    if is_controller:
        return "insider"

    tavily_raw_output_individual = search_tavily(holder_name, symbol)
    is_individual = tavily_raw_output_individual.split(",", 1)[0].strip().lower()

    if is_individual == "person":
        LOGGER.info("[PARSE] %s: Tavily says person → holder type insider", holder_name)
        return "insider"

    tavily_raw_output_relation = search_tavily(holder_name, symbol, "relation")
    is_relation = tavily_raw_output_relation.split(",", 1)[0].strip().lower()

    if is_relation == "yes":
        LOGGER.info(
            "[PARSE] %s: Tavily says company related to %s → holder type insider",
            holder_name, symbol
        )
        return "insider"

    LOGGER.info(
        "[PARSE] %s: Tavily says unrelated company → holder type institution", holder_name
    )
    return "institution"


def log_pdf_outcome(pdf_url: str, results: list[dict], check) -> None:
    """
    One line per PDF saying what came out of it, plus a card when the holdings
    did not add up
    """
    first = results[0]
    transaction_types = sorted({
        result.get("transaction_type") or "-" for result in results
    })

    line = (
        f"[PARSE] {pdf_id(pdf_url)} {first.get('symbol')}  {first.get('holder_name')}  "
        f"{'/'.join(transaction_types)}  → {len(results)} filing(s) {marker(check)}"
    ).rstrip()

    if check is not None and check.status == AMENDED:
        LOGGER.info("%s\n%s", line, format_card(check, pdf_url))

    elif check is not None and check.status == KEPT_AS_FILED:
        LOGGER.warning("%s\n%s", line, format_card(check, pdf_url))

    else:
        LOGGER.info(line)


def flagged_entry(pdf_url: str, timestamp: str, results: list[dict], check) -> dict:
    first = results[0]

    return {
        "pdf_id": pdf_id(pdf_url),
        "source": pdf_url,
        "timestamp": timestamp,
        "symbol": first.get("symbol"),
        "holder_name": first.get("holder_name"),
        "transaction_type": first.get("transaction_type"),
        **check.to_dict(),
    }


def run_parser(downloader_ingestion: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Returns (filings, flagged). flagged holds one entry per PDF whose holdings did
    not add up, amended or kept as filed, for the corrections file and the alert email.
    """
    company_lookup = open_json('data_v2/idx_companies/company_map.json')

    payload_combined = []
    flagged = []

    for record in downloader_ingestion: 
        pdf_local_path = record.get('pdf_local')
        pdf_url = record.get('pdf_url')
        timestamp = record.get('timestamp') 
        type_document = record.get('type')  # return only idx or non_idx

        LOGGER.debug("parsing pdf_url: %s", pdf_url)
        
        if type_document == 'idx':
            results, reasons = parser_new_document(
                pdf_local_path=pdf_local_path,
                pdf_url=pdf_url,
                company_lookup=company_lookup,
                timestamp=timestamp
            )

            # The regex parser reads a fixed layout. When it comes up short the data
            # is still on the page, so hand the same PDF to the LLM before giving up
            if not results and is_retryable(reasons):
                LOGGER.info(
                    "[PARSE] %s regex parser fell short (%s), retrying with the LLM",
                    pdf_id(pdf_url), "; ".join(reasons)
                )

                results, reasons = parser_with_llm(
                    pdf_local_path=pdf_local_path,
                    pdf_url=pdf_url,
                    company_lookup=company_lookup,
                    timestamp=timestamp
                )

        elif type_document == 'non_idx':
            LOGGER.debug("non-idx layout, parsing with the LLM: %s", pdf_url)
            results, reasons = parser_with_llm(
                pdf_local_path=pdf_local_path,
                pdf_url=pdf_url,
                company_lookup=company_lookup,
                timestamp=timestamp
            )

        else:
            LOGGER.warning("[PARSE] %s unknown document type '%s'", pdf_id(pdf_url), type_document)
            continue

        check = pop_check(pdf_url)

        if not results:
            # No reasons means nothing went wrong the holdings were unchanged, so
            # there was never a filing to insert
            if reasons:
                push_alert({
                    'date': timestamp or '-',
                    'reasons': reasons,
                    'source': pdf_url,
                    'symbol': '-'
                })

                LOGGER.warning(
                    "[PARSE] %s not inserted: %s (sent to the alert email)",
                    pdf_id(pdf_url), "; ".join(reasons)
                )

            else:
                LOGGER.info("[PARSE] %s holdings unchanged, nothing to insert", pdf_id(pdf_url))

            continue

        log_pdf_outcome(pdf_url, results, check)

        if check is not None and check.is_flagged:
            flagged.append(flagged_entry(pdf_url, timestamp, results, check))

        for result in results: 
            purpose = result.get('purpose')
            share_percentage_before = result.get('share_percentage_before')
            share_percentage_after = result.get('share_percentage_after')
            transaction_type = result.get('transaction_type')
            holder_name = result.get('holder_name')
            source = result.get('source')
            symbol = result.get('symbol')

            tags = detect_tags(
                purpose=purpose,
                share_percentage_before=share_percentage_before, 
                share_percentage_after=share_percentage_after, 
                transaction_type=transaction_type
            )

            holder_type = detect_holder_type(
                symbol=symbol,
                holder_name=holder_name,
                share_pct_before=share_percentage_before,
                share_pct_after=share_percentage_after,
                pdf_local_path=pdf_local_path
            )
            
            is_share_transfer = 'share-transfer' in tags

            if is_share_transfer:
                push_alert({
                    'date': timestamp or '-',
                    'reasons': ['need to check manually if the document need UID generation'],
                    'tags': tags,
                    'holder_name': result['holder_name'],
                    'source': source,
                    'symbol': symbol
                })

                LOGGER.warning(
                    "[PARSE] %s %s share transfer, not inserted (sent to the alert email for a manual check)",
                    pdf_id(pdf_url), symbol
                )
                continue

            result['tags'] = tags
            result['holder_type'] = holder_type
            result['timestamp'] = timestamp

            payload_combined.append(result)

    filename = 'data_v2/parser/pdf_parsed.json'
    write_json(payload_combined, filename)

    return payload_combined, flagged


if __name__ == '__main__': 
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
    )
    
    downloader_path = 'data_v2/downloader/downlod_ingestion.json'
    downloader_ingestion = open_json(downloader_path)

    payload, flagged = run_parser(downloader_ingestion=downloader_ingestion)
    print(payload)


# uv run -m idx_pipeline.parser.runner
