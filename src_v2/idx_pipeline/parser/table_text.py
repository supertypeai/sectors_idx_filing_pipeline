import fitz


ENGLISH_COPY_TITLE = "REPORT OF OWNERSHIP OR ANY CHANGES"

COLUMNS = (
    "Jenis Transaksi",
    "Repurchase Agreement",
    "Status Kepemilikan",
    "Nama Pemilik Langsung",
    "Jumlah EBE yang belum dilaksanakan (Unit)",
    "Batas Akhir Periode Pelaksanaan",
    "Jumlah Saham (Unit)",
    "Klasifikasi Saham",
    "Harga (Rp)",
    "Tanggal Transaksi",
    "Tujuan Transaksi",
)
HEADER_LINE = " | ".join(COLUMNS)
FIRST_WORDS = {column.split()[0] for column in COLUMNS}
AMOUNT_COLUMN = COLUMNS.index("Jumlah Saham (Unit)")

# Cell text can start a little left of its column's header
COLUMN_TOLERANCE = 4


def is_english_copy(page_text: str) -> bool:
    return page_text.lstrip().startswith(ENGLISH_COPY_TITLE)


def get_words_in_row(words: list[tuple], row_box: tuple) -> list[tuple]:
    return [
        word for word in words
        if row_box[1] <= (word[1] + word[3]) / 2 < row_box[3]
    ]


def split_into_cells(row_words: list[tuple], column_starts: list[float]) -> list[list[str]]:
    cells = [[] for _ in column_starts]

    for word in sorted(row_words, key=lambda word: (round(word[1]), word[0])):
        column = max(
            (
                index for index, start in enumerate(column_starts)
                if start <= word[0] + COLUMN_TOLERANCE
            ),
            default=0,
        )
        cells[column].append(word[4])

    return cells


def get_page_rows(page: fitz.Page) -> list[list[list[str]]]:
    page_rows = []

    for table in page.find_tables().tables:
        words = page.get_text("words", clip=table.bbox)
        column_starts = None

        for row in table.rows:
            row_words = get_words_in_row(words, row.bbox)

            if any(word[4] == "Repurchase" for word in row_words):
                column_starts = sorted(
                    word[0] for word in row_words if word[4] in FIRST_WORDS
                )
                continue

            if row_words and column_starts and len(column_starts) == len(COLUMNS):
                page_rows.append(split_into_cells(row_words, column_starts))

    return page_rows


def get_joined_table_text(pdf_local_path: str) -> str | None:
    """
    The cover page plus one line per transaction, with the rows that a page break
    cut in two joined again. In the plain text their halves are a page header apart,
    and neither the regex parser nor the LLM puts them back together reliably.

    Returns None when the document does not have the standard IDX table.
    """
    rows = []
    cover_text = ""

    with fitz.open(pdf_local_path) as doc:
        for page in doc:
            page_text = page.get_text()

            if cover_text and is_english_copy(page_text):
                break

            page_rows = get_page_rows(page)

            if not page_rows and not rows:
                cover_text += page_text
                continue

            # Every real row has a share count, so a first row without one is the
            # rest of the last row on the page before
            if rows and page_rows and not page_rows[0][AMOUNT_COLUMN]:
                rest = page_rows.pop(0)
                rows[-1] = [cell + more for cell, more in zip(rows[-1], rest)]

            rows.extend(page_rows)

    if not rows or not all(row[AMOUNT_COLUMN] for row in rows):
        return None

    lines = [" | ".join(" ".join(cell) or "-" for cell in row) for row in rows]

    return "\n".join([cover_text, HEADER_LINE, *lines])


def count_table_rows(joined_text: str) -> int:
    return len(joined_text.split(f"{HEADER_LINE}\n", 1)[1].splitlines())
