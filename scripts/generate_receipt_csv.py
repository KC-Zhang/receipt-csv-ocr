#!/usr/bin/env python3
"""OCR receipt PDFs/images and summarize USD/CAD totals.

The script reads transportation receipts at full value and food receipts at half
value by default. Food images may contain more than one receipt, so all
total-like amounts found in a food file are counted. USD totals are converted to
CAD using the Bank of Canada daily FXUSDCAD rate, and a text report is written.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from io import StringIO
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Iterable

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".tif",
    ".tiff",
    ".bmp",
    ".gif",
    ".webp",
    ".heic",
    ".heif",
}
DOCUMENT_EXTENSIONS = IMAGE_EXTENSIONS | {".pdf"}
TOTAL_SELECTION_THRESHOLD = 10
TOTAL_WORDS = (
    "total",
    "amount due",
    "balance due",
    "grand total",
    "paid",
    "payment",
    "charge",
)
SUBTOTAL_WORDS = ("subtotal", "sub total", "tax", "tip", "hst", "gst", "pst", "qst")
PAYMENT_WORDS = ("apple pay", "visa", "mastercard", "amex", "paypal", "payment")
NON_TOTAL_CONTEXT_WORDS = ("mi,", "mi)", "mile", "miles", "min", "minutes")
MONEY_RE = re.compile(
    r"(?P<prefix>(?:(?:\b(?:USD|CAD)\b)|US\$|C\$|CA\$|\$)\s*)?"
    r"(?P<amount>(?:\d{1,3}(?:,\d{3})+|\d+)(?:[.,]\d{2})?)"
    r"\s*(?P<suffix>\b(?:USD|CAD|US|CA)\b)?",
    re.IGNORECASE,
)
CONVERSION_RE = re.compile(
    r"Conversion\s+(\d+(?:\.\d{2})?)\s+USD\s+=\s+(\d+(?:\.\d{2})?)\s+CAD",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str


@dataclass(frozen=True)
class ReceiptResult:
    path: Path
    category: str
    multiplier: Decimal
    selected: tuple[Money, ...]
    candidates: tuple[Money, ...]
    text: str
    error: str | None = None


@dataclass(frozen=True)
class CsvReceiptRow:
    category: str
    path: str
    multiplier: Decimal
    selected: Money
    error: str = ""


def money(value: Decimal | str) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--transportation-folder",
        type=Path,
        default=Path("receipts/transportation"),
        help="Folder containing transportation PDFs/images. Default: receipts/transportation",
    )
    parser.add_argument(
        "--food-folder",
        type=Path,
        default=Path("receipts/food (half count)"),
        help="Folder containing food PDFs/images counted at half value. Default: receipts/food (half count)",
    )
    parser.add_argument(
        "--food-multiplier",
        type=Decimal,
        default=Decimal("0.5"),
        help="Claimable multiplier for food receipts. Default: 0.5",
    )
    parser.add_argument(
        "--max-food-total",
        type=Decimal,
        default=Decimal("100"),
        help="Ignore selected food totals above this amount as likely OCR noise. Default: 100",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("receipts_summary.csv"),
        help="CSV report path. Default: receipts_summary.csv",
    )
    parser.add_argument(
        "--from-summary",
        type=Path,
        help="Build CSV from an edited legacy text summary instead of rerunning OCR.",
    )
    parser.add_argument(
        "--default-currency",
        choices=("USD", "CAD"),
        default="CAD",
        help="Currency to assume when OCR text has no explicit USD/CAD marker. Default: CAD",
    )
    parser.add_argument(
        "--date",
        default=dt.date.today().isoformat(),
        help="Bank of Canada rate date in YYYY-MM-DD. Default: today",
    )
    parser.add_argument(
        "--keep-ocr-text",
        action="store_true",
        help="Include full OCR text in the report for audit/debugging.",
    )
    return parser.parse_args()


def run_text_command(args: list[str]) -> str:
    completed = subprocess.run(args, check=True, capture_output=True, text=True)
    return completed.stdout


def ocr_image(path: Path) -> str:
    if not shutil.which("tesseract"):
        raise RuntimeError("tesseract is not installed or not on PATH")
    if path.suffix.lower() in {".heic", ".heif"}:
        return ocr_heic(path)
    return ocr_raster_image(path)


def ocr_heic(path: Path) -> str:
    if not shutil.which("sips"):
        raise RuntimeError("HEIC OCR needs macOS `sips` on PATH to convert to PNG")
    with tempfile.TemporaryDirectory() as tmpdir:
        image_path = Path(tmpdir) / f"{path.stem}.png"
        subprocess.run(
            ["sips", "-s", "format", "png", str(path), "--out", str(image_path)],
            check=True,
            capture_output=True,
            text=True,
        )
        return ocr_raster_image(image_path)


def ocr_raster_image(path: Path) -> str:
    variants = [(0, path)]
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            from PIL import Image

            image = Image.open(path)
            for angle in (90, 180, 270):
                rotated_path = Path(tmpdir) / f"{path.stem}-{angle}.png"
                image.rotate(angle, expand=True).save(rotated_path)
                variants.append((angle, rotated_path))
        except Exception:
            pass

        best_text = ""
        best_score = -1
        for _, variant_path in variants:
            try:
                text = run_text_command(["tesseract", str(variant_path), "stdout", "--psm", "6"])
            except subprocess.CalledProcessError:
                continue
            quality = ocr_text_quality(text)
            if quality > best_score:
                best_text = text
                best_score = quality
        return best_text


def ocr_text_quality(text: str) -> int:
    lower = text.lower()
    receipt_words = sum(lower.count(word) for word in TOTAL_WORDS + PAYMENT_WORDS)
    money_matches = sum(1 for line in text.splitlines() for _ in MONEY_RE.finditer(line))
    alnum = sum(character.isalnum() for character in text)
    return receipt_words * 50 + money_matches * 5 + min(alnum, 1000)


def ocr_pdf_with_pymupdf(path: Path) -> str | None:
    try:
        import fitz  # type: ignore
    except ImportError:
        return None

    text_parts: list[str] = []
    with tempfile.TemporaryDirectory() as tmpdir:
        document = fitz.open(path)
        for index, page in enumerate(document, start=1):
            native_text = page.get_text("text").strip()
            if native_text:
                text_parts.append(native_text)
                continue

            pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            image_path = Path(tmpdir) / f"page-{index}.png"
            pixmap.save(image_path)
            text_parts.append(ocr_image(image_path))
    return "\n".join(text_parts)


def ocr_pdf_with_pdftoppm(path: Path) -> str | None:
    if not shutil.which("pdftoppm"):
        return None

    with tempfile.TemporaryDirectory() as tmpdir:
        prefix = Path(tmpdir) / "page"
        subprocess.run(
            ["pdftoppm", "-png", "-r", "220", str(path), str(prefix)],
            check=True,
            capture_output=True,
            text=True,
        )
        pages = sorted(Path(tmpdir).glob("page-*.png"))
        if not pages:
            raise RuntimeError("pdftoppm did not render any pages")
        return "\n".join(ocr_image(page) for page in pages)


def ocr_document(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in IMAGE_EXTENSIONS:
        return ocr_image(path)
    if suffix == ".pdf":
        text = ocr_pdf_with_pymupdf(path)
        if text is not None:
            return text
        text = ocr_pdf_with_pdftoppm(path)
        if text is not None:
            return text
        raise RuntimeError(
            "PDF OCR needs PyMuPDF (`python3 -m pip install PyMuPDF`) "
            "or Poppler's `pdftoppm` on PATH"
        )
    raise RuntimeError(f"unsupported file type: {path.suffix}")


def detect_currency(raw: str, default_currency: str) -> str:
    upper = raw.upper()
    if "USD" in upper or "US$" in upper or upper.endswith(" US"):
        return "USD"
    if "CAD" in upper or "CAS" in upper or "C$" in upper or "CA$" in upper or upper.endswith(" CA"):
        return "CAD"
    return default_currency


def parse_decimal(raw: str) -> Decimal | None:
    if raw.count(".") == 0 and raw.count(",") == 1:
        normalized = raw.replace(",", ".")
    else:
        normalized = raw.replace(",", "")
    try:
        return money(normalized)
    except InvalidOperation:
        return None


def extract_money_from_line(line: str, default_currency: str) -> list[Money]:
    matches: list[Money] = []
    for match in MONEY_RE.finditer(line):
        raw_currency = " ".join(part for part in (match.group("prefix"), match.group("suffix")) if part)
        raw_amount = match.group("amount")
        if not raw_currency and "." not in raw_amount and "," not in raw_amount:
            continue
        value = parse_decimal(raw_amount)
        if value is None or value <= 0:
            continue
        matches.append(Money(value, detect_currency(raw_currency or line, default_currency)))
    return matches


def score_line(line: str, previous_line: str = "") -> int:
    lower = line.lower()
    previous = previous_line.lower()
    score = 0
    if any(word in lower for word in TOTAL_WORDS):
        score += 10
    if any(word in previous for word in TOTAL_WORDS):
        score += 20
    if any(word in previous for word in PAYMENT_WORDS):
        score += 15
    if any(word in lower for word in SUBTOTAL_WORDS):
        score -= 5
    if any(word in lower for word in NON_TOTAL_CONTEXT_WORDS):
        score -= 20
    return score


def find_cad_conversion_total(text: str) -> Money | None:
    if "converted to CAD" not in text and "transaction was in CAD" not in text:
        return None
    match = CONVERSION_RE.search(text)
    if not match:
        return None
    return Money(money(match.group(2)), "CAD")


def extract_receipt_totals(
    text: str,
    default_currency: str,
    allow_multiple_totals: bool,
    max_selected_total: Decimal | None = None,
) -> tuple[tuple[Money, ...], tuple[Money, ...]]:
    candidates: list[tuple[int, int, Money]] = []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line_number, line in enumerate(lines):
        previous_line = lines[line_number - 1] if line_number > 0 else ""
        for item in extract_money_from_line(line, default_currency):
            candidates.append((score_line(line, previous_line), line_number, item))

    if not candidates:
        return tuple(), tuple()

    conversion_total = None if allow_multiple_totals else find_cad_conversion_total(text)
    if conversion_total is not None:
        if max_selected_total is not None and conversion_total.amount > max_selected_total:
            return tuple(), tuple(item[2] for item in candidates)
        return (conversion_total,), tuple(item[2] for item in candidates)

    selectable_candidates = [
        candidate
        for candidate in candidates
        if max_selected_total is None or candidate[2].amount <= max_selected_total
    ]
    if not selectable_candidates:
        return tuple(), tuple(item[2] for item in candidates)

    totals = [candidate for candidate in selectable_candidates if candidate[0] >= TOTAL_SELECTION_THRESHOLD]
    if allow_multiple_totals and totals:
        seen: set[tuple[int, Decimal, str]] = set()
        selected: list[Money] = []
        for _, line_number, item in totals:
            key = (line_number, item.amount, item.currency)
            if key in seen:
                continue
            seen.add(key)
            selected.append(item)
        return tuple(selected), tuple(item[2] for item in candidates)

    pool = totals or selectable_candidates
    # Prefer explicit total-like lines, then later lines, then larger amounts.
    selected = max(pool, key=lambda item: (item[0], item[1], item[2].amount))[2]
    return (selected,), tuple(item[2] for item in candidates)


def find_documents(folder: Path) -> list[Path]:
    return sorted(
        path
        for path in folder.rglob("*")
        if path.is_file() and path.suffix.lower() in DOCUMENT_EXTENSIONS
    )


def configured_categories(args: argparse.Namespace) -> list[tuple[str, Path, Decimal, bool, Decimal | None]]:
    return [
        ("transportation", args.transportation_folder, Decimal("1"), False, Decimal("1000")),
        ("food", args.food_folder, args.food_multiplier, True, args.max_food_total),
    ]


def get_boc_usd_cad_rate(date: str) -> tuple[Decimal, str, str]:
    url = (
        "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json"
        f"?start_date={date}&end_date={date}"
    )
    data = fetch_json(url)
    observations = data.get("observations", [])
    note = ""
    if not observations:
        fallback_url = "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json?recent=1"
        data = fetch_json(fallback_url)
        observations = data.get("observations", [])
        note = f"No Bank of Canada observation was available for {date}; used latest available rate."
    if not observations:
        raise RuntimeError("Bank of Canada returned no FXUSDCAD observations")

    observation = observations[-1]
    rate_date = observation["d"]
    value = observation["FXUSDCAD"]["v"]
    return Decimal(value), rate_date, note


def fetch_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "transportation-ocr/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(f"failed to fetch Bank of Canada rate: {exc}") from exc


def process_documents(
    category: str,
    multiplier: Decimal,
    allow_multiple_totals: bool,
    max_selected_total: Decimal | None,
    paths: Iterable[Path],
    default_currency: str,
) -> list[ReceiptResult]:
    results: list[ReceiptResult] = []
    for path in paths:
        try:
            text = ocr_document(path)
            selected, candidates = extract_receipt_totals(
                text,
                default_currency,
                allow_multiple_totals,
                max_selected_total,
            )
            results.append(
                ReceiptResult(
                    path=path,
                    category=category,
                    multiplier=multiplier,
                    selected=selected,
                    candidates=candidates,
                    text=text,
                )
            )
        except Exception as exc:  # Keep one bad receipt from aborting the full batch.
            results.append(
                ReceiptResult(
                    path=path,
                    category=category,
                    multiplier=multiplier,
                    selected=tuple(),
                    candidates=tuple(),
                    text="",
                    error=str(exc),
                )
            )
    return results


def format_money(value: Decimal, currency: str) -> str:
    return f"{currency} {money(value):,.2f}"


def apply_multiplier(item: Money, multiplier: Decimal) -> Money:
    return Money(money(item.amount * multiplier), item.currency)


def sum_by_currency(items: Iterable[Money], currency: str) -> Decimal:
    return sum((item.amount for item in items if item.currency == currency), Decimal("0"))


def rows_from_results(results: list[ReceiptResult]) -> list[CsvReceiptRow]:
    rows: list[CsvReceiptRow] = []
    for result in results:
        if result.error:
            rows.append(
                CsvReceiptRow(
                    category=result.category,
                    path=str(result.path),
                    multiplier=result.multiplier,
                    selected=Money(Decimal("0"), "USD"),
                    error=result.error,
                )
            )
            continue
        for selected in result.selected:
            rows.append(
                CsvReceiptRow(
                    category=result.category,
                    path=str(result.path),
                    multiplier=result.multiplier,
                    selected=selected,
                )
            )
    return rows


def parse_money_list(raw: str, default_currency: str) -> list[Money]:
    values: list[Money] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned or cleaned.lower() == "not found":
            continue
        match = re.match(r"(?:(USD|CAD|CAS)\s+)?([0-9][0-9,]*(?:\.[0-9]+)?)$", cleaned, re.IGNORECASE)
        if not match:
            continue
        currency = detect_currency(match.group(1) or "", default_currency)
        values.append(Money(money(match.group(2)), currency))
    return values


def rows_from_legacy_summary(path: Path, default_currency: str) -> tuple[list[CsvReceiptRow], Decimal, str, str]:
    rows: list[CsvReceiptRow] = []
    rate = Decimal("0")
    rate_date = ""
    rate_note = ""
    category = ""
    receipt_path = ""
    multiplier = Decimal("1")
    entry_re = re.compile(r"^- \[([^ ]+) ([0-9.]+)%\] (.+)$")

    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("Bank of Canada FXUSDCAD rate date:"):
            rate_date = line.split(":", 1)[1].strip()
            continue
        if line.startswith("Bank of Canada FXUSDCAD rate:"):
            match = re.search(r"=\s*([0-9.]+)\s+CAD", line)
            if match:
                rate = Decimal(match.group(1))
            continue
        if line.startswith("Rate note:"):
            rate_note = line.split(":", 1)[1].strip()
            continue

        entry = entry_re.match(line)
        if entry:
            category = entry.group(1)
            multiplier = Decimal(entry.group(2)) / Decimal("100")
            receipt_path = entry.group(3)
            continue

        stripped = line.strip()
        if not stripped.startswith("Selected totals:"):
            continue
        raw_totals = stripped.split(":", 1)[1].strip()
        for selected in parse_money_list(raw_totals, default_currency):
            rows.append(
                CsvReceiptRow(
                    category=category,
                    path=receipt_path,
                    multiplier=multiplier,
                    selected=selected,
                )
            )

    if rate == 0:
        raise RuntimeError(f"No Bank of Canada FXUSDCAD rate found in {path}")
    return rows, rate, rate_date, rate_note


def build_csv_report(
    rows: list[CsvReceiptRow],
    usd_cad_rate: Decimal,
    rate_date: str,
    rate_note: str,
) -> str:
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "category",
            "file",
            "selected_currency",
            "selected_amount",
            "claim_multiplier",
            "claimable_amount",
            "fx_usd_to_cad",
            "claimable_cad",
            "rate_date",
            "note",
        ]
    )

    data_start = 2
    for index, row in enumerate(rows, start=data_start):
        if row.error:
            writer.writerow(
                [
                    row.category,
                    row.path,
                    "",
                    "",
                    row.multiplier,
                    "",
                    usd_cad_rate,
                    "",
                    rate_date,
                    row.error,
                ]
            )
            continue
        writer.writerow(
            [
                row.category,
                row.path,
                row.selected.currency,
                row.selected.amount,
                row.multiplier,
                f"=ROUND(D{index}*E{index},2)",
                usd_cad_rate,
                f'=ROUND(IF(C{index}="USD",F{index}*G{index},F{index}),2)',
                rate_date,
                rate_note,
            ]
        )

    data_end = max(data_start, data_start + len(rows) - 1)
    writer.writerow([])
    writer.writerow(["summary", "", "currency", "amount", "", "", "", "amount_cad", "", ""])
    writer.writerow(["original_usd_total", "", "USD", f'=SUMIF(C{data_start}:C{data_end},"USD",D{data_start}:D{data_end})', "", "", "", "", "", ""])
    writer.writerow(["original_cad_total", "", "CAD", f'=SUMIF(C{data_start}:C{data_end},"CAD",D{data_start}:D{data_end})', "", "", "", "", "", ""])
    writer.writerow(["claimable_usd_total", "", "USD", f'=SUMIF(C{data_start}:C{data_end},"USD",F{data_start}:F{data_end})', "", "", "", "", "", ""])
    writer.writerow(["claimable_cad_total", "", "CAD", f'=SUMIF(C{data_start}:C{data_end},"CAD",F{data_start}:F{data_end})', "", "", "", "", "", ""])
    writer.writerow(["converted_claimable_usd_total", "", "CAD", "", "", "", "", f'=SUMIF(C{data_start}:C{data_end},"USD",H{data_start}:H{data_end})', "", ""])
    writer.writerow(["final_claimable_cad_total", "", "CAD", "", "", "", "", f"=SUM(H{data_start}:H{data_end})", "", ""])
    return output.getvalue()


def build_report(
    categories: list[tuple[str, Path, Decimal, bool, Decimal | None]],
    results: list[ReceiptResult],
    usd_cad_rate: Decimal,
    rate_date: str,
    rate_note: str,
    keep_ocr_text: bool,
) -> str:
    now = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    selected = [item for result in results for item in result.selected]
    claimable = [
        apply_multiplier(item, result.multiplier)
        for result in results
        for item in result.selected
    ]
    cad_original = sum_by_currency(selected, "CAD")
    usd_original = sum_by_currency(selected, "USD")
    cad_claimable = sum_by_currency(claimable, "CAD")
    usd_claimable = sum_by_currency(claimable, "USD")
    usd_claimable_as_cad = money(usd_claimable * usd_cad_rate)
    cad_claimable_total = money(cad_claimable + usd_claimable_as_cad)

    lines = [
        "Receipt OCR Summary",
        f"Generated: {now}",
        "Source folders:",
    ]
    lines.extend(
        f"- {name}: {path} at {money(multiplier * Decimal('100'))}%"
        + ("; multiple total lines counted" if allow_multiple_totals else "")
        for name, path, multiplier, allow_multiple_totals, _ in categories
    )
    lines.extend(
        [
        f"Bank of Canada FXUSDCAD rate date: {rate_date}",
        f"Bank of Canada FXUSDCAD rate: 1 USD = {usd_cad_rate} CAD",
        ]
    )
    if rate_note:
        lines.append(f"Rate note: {rate_note}")
    lines.extend(
        [
            "",
            f"Original USD total: {format_money(usd_original, 'USD')}",
            f"Original CAD total: {format_money(cad_original, 'CAD')}",
            f"Claimable USD total after multipliers: {format_money(usd_claimable, 'USD')}",
            f"Claimable CAD total after multipliers: {format_money(cad_claimable, 'CAD')}",
            f"Converted claimable USD total: {format_money(usd_claimable_as_cad, 'CAD')}",
            f"Final claimable CAD total: {format_money(cad_claimable_total, 'CAD')}",
            "",
            "Per-file results:",
        ]
    )

    for result in results:
        multiplier_percent = money(result.multiplier * Decimal("100"))
        lines.append(f"- [{result.category} {multiplier_percent}%] {result.path}")
        if result.error:
            lines.append(f"  ERROR: {result.error}")
            continue
        if not result.selected:
            lines.append("  Selected totals: not found")
        else:
            selected_text = ", ".join(format_money(item.amount, item.currency) for item in result.selected)
            claimable_totals = [apply_multiplier(item, result.multiplier) for item in result.selected]
            claimable_text = ", ".join(format_money(item.amount, item.currency) for item in claimable_totals)
            lines.append(f"  Selected totals: {selected_text}")
            lines.append(f"  Claimable totals: {claimable_text}")
        if result.candidates:
            candidate_text = ", ".join(format_money(item.amount, item.currency) for item in result.candidates[:12])
            lines.append(f"  Candidates: {candidate_text}")
        if keep_ocr_text:
            lines.append("  OCR text:")
            lines.extend(f"    {line}" for line in result.text.splitlines())

    return "\n".join(lines) + "\n"


def main() -> int:
    args = parse_args()
    if args.from_summary:
        rows, rate, rate_date, rate_note = rows_from_legacy_summary(args.from_summary, args.default_currency)
        args.output.write_text(build_csv_report(rows, rate, rate_date, rate_note), encoding="utf-8")
        print(f"Wrote {args.output}")
        return 0

    categories = configured_categories(args)
    missing = [path for _, path, _, _, _ in categories if not path.exists()]
    if missing:
        raise SystemExit("Input folder does not exist: " + ", ".join(str(path) for path in missing))

    results: list[ReceiptResult] = []
    document_count = 0
    for category, folder, multiplier, allow_multiple_totals, max_selected_total in categories:
        documents = find_documents(folder)
        document_count += len(documents)
        results.extend(
            process_documents(
                category,
                multiplier,
                allow_multiple_totals,
                max_selected_total,
                documents,
                args.default_currency,
            )
        )

    if document_count == 0:
        raise SystemExit("No PDFs or images found in configured receipt folders")

    rate, rate_date, rate_note = get_boc_usd_cad_rate(args.date)
    report = build_csv_report(rows_from_results(results), rate, rate_date, rate_note)
    args.output.write_text(report, encoding="utf-8")
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
