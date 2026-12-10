from collections import defaultdict
from itertools import permutations

from idx_pipeline.parser.utils.helper import (
    map_transaction_type,
    clean_number,
    clean_percentage,
    standardize_date,
    normalize_company_name,
    normalize_holder_name,
    to_kebab,
    pop_purpose,
    pop_classification,
    enrich_transaction
)
from idx_pipeline.parser.price_validation import validate_and_correct_transaction_prices
from idx_pipeline.alerts.filter import (
    check_missing_fields,
    check_transaction_mismatch
)
from .amend import run_ammend
from .audit import (
    HoldingsCheck,
    record_check,
    RECONCILES,
    AMENDED,
    KEPT_AS_FILED,
    PRICE_CLEARED,
)

import fitz
import re
import logging 


LOGGER = logging.getLogger(__name__)

TRANSACTION_TYPES = (
    'penjualan', 
    'pembelian', 
    'lainnya', 
    'hibah', 
    'koreksi', 
    'pelaksanaan'
)


def extract_holder_name(text: str) -> str:
    try: 
        holder_name_pattern = r"Nama \(sesuai SID\)\s*:\s*(.+?)(?:\n|$)"

        holder_name = re.search(holder_name_pattern, text, re.IGNORECASE)
        holder_name = holder_name.group(1) if holder_name else None 
        
        if holder_name:
            holder_name = holder_name.title()
            # Convert any form of "pt" to "PT"
            holder_name = re.sub(r'\bPt\b', 'PT', holder_name)

        return holder_name
    
    except Exception as error: 
        LOGGER.error(f'extract holder name error: {error}')
        return None 


def extract_symbol_and_company_name(text: str) -> dict[str, str]:
    try: 
        # Company Name (with or without line breaks)
        pattern1 = r"Nama Perusahaan Tbk\s*:\s*([A-Z]+)\s*-\s*(.+?)(?=Tbk|PT|Jumlah Saham)"
        
        match = re.search(pattern1, text, re.DOTALL)
        
        if match:
            symbol = match.group(1).strip()
            company_name = match.group(2).strip()
            
            # Clean up company name: remove extra whitespace, newlines, and trailing commas
            company_name = re.sub(r'\s+', ' ', company_name) 
            company_name = company_name.rstrip(',').strip()   
            
            if 'Tbk' in text[match.end():match.end()+20]:
                company_name += ' Tbk'
            
            # LOGGER.info(f'Extracted symbol: {symbol}, company_name: {company_name}')
            symbol = f'{symbol}.JK'
            company_name = company_name

            return symbol, company_name
        
        return None, None 

    except Exception as error: 
        LOGGER.error(f'extract symbol and company name error: {error}')
        return None, None 


def extract_shares(text: str) -> dict[str, any]: 
    try:
        # Regex Patterns
        shares_before = r"Jumlah Saham Sebelum Transaksi\s*:\s*([\d\.,]+)"
        shares_after = r"Jumlah Saham Setelah Transaksi\s*:\s*([\d\.,]+)"
        
        # New Patterns for Voting Rights (handles optional % sign)
        vote_before = r"Hak Suara Sebelum Transaksi\s*:\s*([\d,]+)\s*%?"
        vote_after = r"Hak Suara Setelah Transaksi\s*:\s*([\d,]+)\s*%?"

        # Search
        shares_before = re.search(shares_before, text, re.IGNORECASE)
        shares_after = re.search(shares_after, text, re.IGNORECASE)
        vote_before = re.search(vote_before, text, re.IGNORECASE)
        vote_after = re.search(vote_after, text, re.IGNORECASE)

        shares_payload = {
            "holding_before": clean_number(shares_before.group(1)) if shares_before else None,
            "holding_after": clean_number(shares_after.group(1)) if shares_after else None,
            "share_percentage_before": clean_percentage(vote_before.group(1)) if vote_before else None,
            "share_percentage_after": clean_percentage(vote_after.group(1)) if vote_after else None
        }

        return shares_payload
    
    except Exception as error:
        LOGGER.error(f'extract shares error: {error}')
        return {} 


def validate_transaction_type(transaction_type: str) -> str | None:
    """
    The type cell holds exactly one value. Two means the parser ran columns
    together, the purpose text carries these same words, so a purpose like
    'Investasi Lainnya' sitting above a 'Penjualan' row gets swallowed into it.
    map_transaction_type would still substring-match its way to an answer, which
    is worse than failing: the type is right by luck and the purpose is gone.
    """
    found = [
        keyword 
        for keyword in TRANSACTION_TYPES
        if keyword in transaction_type.lower()
    ]

    if len(found) > 1:
        return (
            f"ambiguous transaction type '{transaction_type}', the parser ran two "
            'columns together, the transaction rows cannot be trusted'
        )

    return None


def extract_price_transaction(text: str) -> tuple[list[dict] | None, list[str]]:
    try:
        lines = [line.strip() for line in text.split('\n') if line.strip()]

        # Header Detection
        header_start_idx = None
        for index, line in enumerate(lines):
            if line == "Jenis" and index + 1 < len(lines) and lines[index + 1] == "Transaksi":
                header_start_idx = index
                break

        if header_start_idx is None:
            return None, ['could not find the transaction table header']
        
        # Find Start of Data (After "Tujuan Transaksi")
        data_start_idx = None
        for index in range(header_start_idx, len(lines) - 1):
            if lines[index] == "Tujuan" and lines[index + 1] == "Transaksi":
                data_start_idx = index + 2
                break
        
        # Fallback for data start
        if data_start_idx is None:
             transaction_keywords = ["Penjualan", "Pembelian", "Lainnya", "Koreksi", 'Pelaksanaan', '(exercise)']
             for index in range(header_start_idx, len(lines)):
                 if lines[index] in transaction_keywords:
                     if lines[index] == "Pelaksanaan" and index + 1 < len(lines) and lines[index+1] in ["Jumlah", "Saham"]:
                         continue 
                     data_start_idx = index
                     break

        if data_start_idx is None:
            return None, ['could not find the start of the transaction rows']

        # Parse Transactions
        transactions = []
        index = data_start_idx
        
        transaction_keywords = [
            "Penjualan", "Pembelian", "Lainnya", 
            "Koreksi", 'Pelaksanaan', '(exercise)', 'Hibah'
        ]

        footer_keywords = [
            "Pemberi", "Keterangan", "Jika", 
            "Nama pemegang", "Informasi", "Saya bertanggung", "Hak Suara"
        ]

        while index < len(lines):
            line = lines[index]
            
            # If we hit a footer line, stop everything
            if any(line.startswith(k) for k in footer_keywords):
                break
            
            # Skip table headers
            if line == "Jenis" and index + 1 < len(lines) and lines[index + 1] == "Transaksi":
                while index < len(lines):
                    if lines[index] == "Tujuan" and index + 1 < len(lines) and lines[index + 1] == "Transaksi":
                        index += 2
                        break
                    index += 1
                continue
            
            if line in transaction_keywords:
                # A real transaction typically followed by "Tidak", "Ya", or "Langsung" 
                # before hitting a footer
                is_real_start = False
                # Look ahead 10 lines
                for i in range(1, 10): 
                    if index + i >= len(lines): break
                    val = lines[index + i]
                    if val in ["Tidak", "Ya", "Langsung"]:
                        is_real_start = True
                        break
                    if any(val.startswith(fk) for fk in footer_keywords):
                        break 
                
                # If it's not a real start (e.g., it's just the word "Penjualan" in the purpose),
                # skip this block and let the 'else' handle it or the previous purpose loop consume it
                if not is_real_start:
                    index += 1
                    continue

                # Parse Transaction Type 
                type_parts = [line]
                index += 1
                while index < len(lines):
                    curr = lines[index]
                    if curr in ["Tidak", "Ya"]:
                        break
                    if curr == "Jenis" or any(curr.startswith(k) for k in footer_keywords): 
                        break
                    type_parts.append(curr)
                    index += 1
                
                transaction_type = ' '.join(type_parts)

                reason = validate_transaction_type(transaction_type)

                if reason:
                    LOGGER.error('extract price transaction: %s', reason)
                    return None, [reason]

                repurchase_agreement = None

                if index < len(lines) and lines[index] in ["Tidak", "Ya"]:
                    repurchase_agreement = lines[index] == "Ya"
                    index += 1

                if index < len(lines) and lines[index] == "Langsung": 
                    index += 1

                # Find Amount (Anchor to "Saham" with validation)
                scan_limit = min(index + 100, len(lines))
                saham_found = False

                for saham_idx in range(index, scan_limit):
                    if lines[saham_idx] == "Saham":
                        if saham_idx > 0:
                            prev_line = lines[saham_idx - 1]
                            
                            if "," in prev_line and any(char.isdigit() for char in prev_line):
                                index = saham_idx - 1
                                saham_found = True
                                break

                if not saham_found:
                    index += 1
                    continue

                amount = lines[index] if index < len(lines) else None
                index += 1

                if index < len(lines) and lines[index] == "Saham":
                    index += 1

                # Collect Klasifikasi Saham
                classification_parts = ["Saham"]
                klasifikasi_scan_limit = min(index + 10, len(lines))

                for klasifikasi_idx in range(index, klasifikasi_scan_limit):
                    current_line = lines[klasifikasi_idx]

                    if "," in current_line and any(char.isdigit() for char in current_line):
                        index = klasifikasi_idx
                        break

                    if any(current_line.startswith(footer_keyword) for footer_keyword in footer_keywords):
                        index = klasifikasi_idx
                        break

                    if current_line in transaction_keywords:
                        index = klasifikasi_idx
                        break

                    # A bare dash is the null placeholder for Harga, never part of Klasifikasi Saham
                    if current_line == "-":
                        index = klasifikasi_idx
                        break

                    classification_parts.append(current_line)
                else:
                    index = klasifikasi_scan_limit

                classification_saham = " ".join(classification_parts)

                # Find Price
                scan_limit_price = min(index + 10, len(lines))
                price = None
                price_found = False

                for price_idx in range(index, scan_limit_price):
                    candidate = lines[price_idx]

                    if candidate == "-":
                        price = None
                        price_found = True
                        index = price_idx + 1
                        break

                    if "," in candidate and any(char.isdigit() for char in candidate):
                        price = candidate
                        price_found = True
                        index = price_idx + 1
                        break

                if not price_found:
                    price = lines[index] if index < len(lines) else None
                    index += 1
                
                # Find Date
                date_parts = []
                while index < len(lines):
                    part = lines[index]
                    # Check if this line starts a date
                    if re.match(r'^\d{1,2}[\s-]', part):
                        date_parts.append(part)
                        index += 1

                        # Collect remaining date parts
                        while index < len(lines):
                            part = lines[index]
                            date_parts.append(part)
                            index += 1
                            
                            if part.isdigit() and len(part) == 4: 
                                break
                            if len(date_parts) >= 5: 
                                break
                        break

                    index += 1
                    if len(date_parts) > 0 or index >= min(len(lines), index + 10):
                        break

                date = ' '.join(date_parts) if date_parts else None
                
                # Find Purpose (always exactly one line after date)
                purpose_parts = []
                while index < len(lines):
                    curr = lines[index]
                    
                    # Stop if footer
                    if any(curr.startswith(k) for k in footer_keywords): 
                        break
                    
                    # Stop if table header
                    if curr == "Jenis" and index + 1 < len(lines) and lines[index + 1] == "Transaksi":
                        break

                    # Check if NEXT line is start of new transaction (look ahead)
                    if index + 1 < len(lines) and lines[index + 1] in transaction_keywords:
                        # Verify next line is real transaction start
                        is_next_real_start = False
                        for i in range(2, 12):  # Look from index+2 onwards
                            if index + i >= len(lines): break
                            val = lines[index + i]
                            if val in ["Tidak", "Ya", "Langsung"]:
                                is_next_real_start = True
                                break
                            if any(val.startswith(fk) for fk in footer_keywords):
                                break
                        
                        if is_next_real_start:
                            # Next line starts new transaction, current line is last part of purpose
                            purpose_parts.append(curr)
                            index += 1
                            break
                    
                    # Current line is part of purpose
                    purpose_parts.append(curr)
                    index += 1

                purpose = ' '.join(purpose_parts)

                # Build Object
                type_mapped = map_transaction_type(transaction_type)
                amount_clean = clean_number(amount) 
                price_clean = clean_number(price) 
                date_clean = standardize_date(date) 

                transaction = {
                    "type": type_mapped,
                    "amount_transacted": amount_clean,
                    "price": price_clean,
                    "date": date_clean,
                    "purpose": purpose,
                    "classification": classification_saham,
                    "repurchase_agreement": repurchase_agreement,
                }

                transactions.append(transaction)

            else:
                index += 1
      
        if not transactions:
            return None, ['no transaction rows found in the table']

        return transactions, []

    except Exception as error:
        LOGGER.error(f'extract price transaction error: {error}', exc_info=True)
        return None, [f'extract price transaction error: {error}']
    

def build_lookup_price_transaction(transactions: list[dict[str, any]]):
    try: 
        transaction_lookup = defaultdict(list)

        for transaction in transactions:
            transaction_type = transaction.get('type')
            transaction_lookup[transaction_type].append(transaction)

        return transaction_lookup

    except Exception as error:
        LOGGER.error(f'Error split_price_transaction: {error}')
        return {}


def detect_transaction_tables(doc) -> dict:
    keys = ['jenis transaksi', 'klasifikasi saham']
    pages_with_tables = []
    
    for page_num, page in enumerate(doc, start=0):
        text = page.get_text().lower()
        # Normalize all whitespace to single spaces
        text = re.sub(r'\s+', ' ', text)
        
        if all(key in text for key in keys):
            pages_with_tables.append(page_num)
    
    return {
        'count': len(pages_with_tables),
        'pages': pages_with_tables
    }


def collect_extract_shares(doc: fitz.Document, pdf_url: str) -> dict | None:
    extracted_data = {}

    for page_index in [0, 1]:
        if page_index >= len(doc):
            break

        text = doc[page_index].get_text()
        shares_data = extract_shares(text)

        for key, value in shares_data.items():
            if value is not None:
                extracted_data[key] = value

        share_before = extracted_data.get('holding_before')
        share_after = extracted_data.get('holding_after')

        if share_before is not None and share_after is not None:
            if share_before == share_after:
                LOGGER.debug("skipping %s: shares unchanged", pdf_url)
                return None

    # LOGGER.info(f"extracted shares: {extracted_data}\n")

    share_percentage_transaction = round(abs(
        (extracted_data.get('share_percentage_after') or 0.0) -
        (extracted_data.get('share_percentage_before') or 0.0)
    ), 3)
    extracted_data['share_percentage_transaction'] = share_percentage_transaction

    return extracted_data


def enrich_payload(
    doc: fitz.Document,
    extracted_data: dict,
    company_lookup: dict,
    pdf_url: str
) -> list[str]:
    """
    Returns the reasons this payload could not be enriched, empty on success.
    Alerting is the caller's job the LLM parser may still recover the filing.
    """
    text = doc[0].get_text()

    holder_name = extract_holder_name(text)
    symbol, company_name = extract_symbol_and_company_name(text)

    if not symbol:
        LOGGER.error('failed to extract symbol for PDF: %s', pdf_url)
        return ['failed to extract symbol from PDF text']

    company_entry = company_lookup.get(symbol)

    if not company_entry:
        LOGGER.error('symbol %s not found in company_map for PDF: %s', symbol, pdf_url)
        return [f'{symbol} might not in company_map.json']

    company_name = company_entry.get('company_name')
    sector = company_entry.get('sector')
    sub_sector = company_entry.get('sub_sector')

    extracted_data['symbol'] = symbol.upper()
    extracted_data['company_name'] = normalize_company_name(company_name)
    extracted_data['holder_name'] = normalize_holder_name(holder_name)
    extracted_data['source'] = pdf_url
    extracted_data['sector'] = to_kebab(sector)
    extracted_data['sub_sector'] = to_kebab(sub_sector)

    return []


def extract_prices(doc: fitz.Document) -> tuple[list[dict] | None, list[str]]:
    detected_pages = detect_transaction_tables(doc=doc)
    pages_index = detected_pages.get('pages')

    if not pages_index:
        return None, ['no transaction table found in the document']

    full_text_lines = [
        doc[page_index].get_text()
        for page_index in range(pages_index[0], pages_index[-1] + 1)
    ]
    combined_text = "\n".join(full_text_lines)

    return extract_price_transaction(combined_text)


def compute_intermediate_share_percentage(
    intermediate_holding: int,
    pdf_holding_before: int,
    pdf_share_percentage_before: float
) -> float:
    if pdf_share_percentage_before == 0 or pdf_holding_before == 0:
        return 0.0
    
    total_shares = pdf_holding_before / (pdf_share_percentage_before / 100)
    return round(intermediate_holding / total_shares * 100, 3)


def find_valid_ordering(
    type_signed_amounts: dict[str, int],
    holding_before: int,
    holding_after: int
) -> list[str]:
    transaction_types = list(type_signed_amounts.keys())

    for ordering in permutations(transaction_types):
        current_holding = holding_before
        valid = True

        for transaction_type in ordering:
            current_holding += type_signed_amounts[transaction_type]

            if current_holding < 0:
                valid = False
                break

        if valid and current_holding == holding_after:
            return list(ordering)

    return None 


def build_chained_filings(
    price_data_list: dict[str, list[dict]],
    extracted_data: dict
) -> list[dict]:
    pdf_holding_before = extracted_data.get('holding_before', 0)
    pdf_holding_after = extracted_data.get('holding_after', 0)
    pdf_share_percentage_before = extracted_data.get('share_percentage_before', 0.0)
    pdf_share_percentage_after = extracted_data.get('share_percentage_after', 0.0)

    type_amounts = {
        transaction_type: sum(
            transaction.get('amount_transacted', 0)
            for transaction in transactions
        )
        for transaction_type, transactions in price_data_list.items()
    }

    # Derive signed amounts - others direction is computed from net
    buy_total = type_amounts.get('buy', 0)
    sell_total = type_amounts.get('sell', 0)
    net_holding_change = pdf_holding_after - pdf_holding_before
    others_effect = net_holding_change - buy_total + sell_total

    type_signed_amounts = {}

    if 'buy' in type_amounts:
        type_signed_amounts['buy'] = buy_total

    if 'sell' in type_amounts:
        type_signed_amounts['sell'] = -sell_total

    if 'others' in type_amounts:
        type_signed_amounts['others'] = others_effect

    valid_ordering = find_valid_ordering(
        type_signed_amounts,
        pdf_holding_before,
        pdf_holding_after
    )

    if valid_ordering is None:
        LOGGER.error(f"No valid transaction ordering found for source: {extracted_data.get('source')}")
        return []

    results = []
    current_holding = pdf_holding_before
    current_share_percentage = pdf_share_percentage_before

    for index, transaction_type in enumerate(valid_ordering):
        is_last_filing = index == len(valid_ordering) - 1
        transactions = price_data_list[transaction_type]

        purpose = transactions[0].get('purpose') if transactions else None
        pop_purpose(transactions)
        pop_classification(transactions)

        filing_holding_before = current_holding
        filing_share_percentage_before = current_share_percentage

        next_holding = current_holding + type_signed_amounts[transaction_type]

        if is_last_filing:
            filing_holding_after = pdf_holding_after
            filing_share_percentage_after = pdf_share_percentage_after

        else:
            filing_holding_after = next_holding
            filing_share_percentage_after = compute_intermediate_share_percentage(
                next_holding,
                pdf_holding_before,
                pdf_share_percentage_before
            )

        filing = {
            **extracted_data,
            'price_transaction': transactions,
            'purpose': purpose,
            'holding_before': filing_holding_before,
            'holding_after': filing_holding_after,
            'share_percentage_before': filing_share_percentage_before,
            'share_percentage_after': filing_share_percentage_after,
            'share_percentage_transaction': round(
                abs(filing_share_percentage_after - filing_share_percentage_before), 3
            )
        }

        enrich_transaction(filing, 'split')
        results.append(filing)

        current_holding = next_holding
        current_share_percentage = filing_share_percentage_after

    return results


def check_filing(
    filing_record: dict,
    pdf_url: str,
    price_notes: list[str] | None = None,
) -> list[str]:
    """
    The three checks mean different things, so they get different outcomes.

    Classification and missing fields are dead ends for this parser (at the moment): 
    the filing is about a non-common instrument, or the extraction fell short. 
    Either way we hand the reasons back and the caller decides whether to retry or alert.

    A mismatch is not a dead end, the data is there, it just does not reconcile.
    run_ammend repairs it where it can, and where it cannot, the document itself is
    inconsistent and nobody can fix it, so the filing goes in as filed.

    Returns the reasons the filing cannot be used, empty if it can.
    """
    reasons = check_missing_fields(filing_record)

    if reasons:
        return reasons

    mismatch_reasons = check_transaction_mismatch(filing_record)

    check = HoldingsCheck(
        holding_before=filing_record.get("holding_before"),
        net_shares=filing_record.get("net_shares_transacted"),
        filed_holding_after=filing_record.get("holding_after"),
    )

    if mismatch_reasons:
        if run_ammend(filing_record, check):
            check.status = AMENDED
        else:
            check.status = KEPT_AS_FILED
            check.action = "none, inserted as filed"
            LOGGER.debug("could not amend, inserting as filed: %s | %s", pdf_url, mismatch_reasons)

    # check_transaction_mismatch also returns nothing when it skips the check (missing
    # numbers, others mixed with buy/sell), so an empty result alone does not prove the sum holds
    elif (
        check.expected_holding_after is not None
        and check.expected_holding_after == check.filed_holding_after
        and check.net_shares
    ):
        check.status = RECONCILES

    # A cleared price does not hold the filing back, it only needs a person to look
    if price_notes:
        check.evidence.extend(price_notes)

        if check.status not in (AMENDED, KEPT_AS_FILED):
            check.status = PRICE_CLEARED
            check.action = "price set to NULL, filing inserted"

    record_check(pdf_url, check)

    return []


def parse_document(
    doc: fitz.Document,
    pdf_url: str,
    company_lookup: dict,
    timestamp: str | None = None,
) -> tuple[list[dict], list[str]]:
    """
    Returns (filings, reasons). Reasons are empty on success. The caller decides
    what to do with them retry with the LLM parser, or alert.
    """
    extracted_data = collect_extract_shares(doc, pdf_url)

    # Holdings unchanged - a non-event, not a failure. Nothing to retry or alert.
    if extracted_data is None:
        return [], []

    reasons = enrich_payload(
        doc,
        extracted_data,
        company_lookup,
        pdf_url
    )

    if reasons:
        return [], reasons

    # run_ammend looks up the holder's previous filing by timestamp
    extracted_data["timestamp"] = timestamp

    price_transactions, reasons = extract_prices(doc)

    if reasons:
        return [], reasons

    # The validator corrects price_transactions in place before enrichment.
    price_notes = validate_and_correct_transaction_prices(
        transactions=price_transactions,
        symbol=extracted_data["symbol"],
        filing=extracted_data,
    )

    # The filter has to see every row at once - holding_before + net(all rows) ==
    # holding_after only reconciles across the whole document. Each filing below
    # then overrides price_transaction with its own rows and re-runs
    # enrich_transaction in 'split' mode, so nothing from 'combine' survives
    extracted_data["price_transaction"] = price_transactions
    enrich_transaction(extracted_data, "combine")

    # potentially change the price transaction on branch B 
    reasons = check_filing(extracted_data, pdf_url, price_notes)

    if reasons:
        return [], reasons

    # in case price transaction changed from check_filing (mutable)
    # so access it once again 
    price_transactions = extracted_data["price_transaction"]
    price_data_list = build_lookup_price_transaction(price_transactions)

    if len(price_data_list) > 1:
        results = build_chained_filings(price_data_list, extracted_data)

        if not results:
            return [], ['no valid transaction ordering reconciles the holdings']

    else:
        results = []

        _, transactions = next(iter(price_data_list.items()))
        purpose = transactions[0].get('purpose') if transactions else None

        pop_purpose(transactions)
        pop_classification(transactions)

        filing = {
            **extracted_data,
            'price_transaction': transactions,
            'purpose': purpose
        }

        enrich_transaction(filing, 'split')
        results.append(filing)

    return results, []


def parser_new_document(
    pdf_local_path: str,
    pdf_url: str,
    company_lookup: dict,
    timestamp: str | None = None,
) -> tuple[list[dict], list[str]]:
    doc = fitz.open(pdf_local_path)

    try:
        result = parse_document(
            doc,
            pdf_url,
            company_lookup,
            timestamp
        )

    finally:
        doc.close()

    return result


if __name__ == '__main__': 
    result = parser_new_document('test_pdf.pdf')
    # print(result)


# uv run -m idx_pipeline.parser.core
