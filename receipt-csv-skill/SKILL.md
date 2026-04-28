# Receipt CSV Skill

Use this skill when asked to total receipt PDFs/images, count transportation receipts fully, count food receipts as total divided by 2, convert USD to CAD with the Bank of Canada rate, and produce a CSV summary.

## Workflow

1. Put transportation receipt files in `receipts/transportation/`.
2. Put food receipt files in `receipts/food (half count)/`.
3. Food receipts are counted at `50%` by default, meaning the detected food total is divided by `2` for the CRA amount.
4. Ensure `tesseract` is installed and on `PATH`.
5. For PDF support, install one renderer:
   - Preferred: `python3 -m pip install -r requirements.txt`
   - Alternative: install Poppler so `pdftoppm` is on `PATH`.
6. Run:

```bash
python3 scripts/generate_receipt_csv.py
```

7. Read `receipts_summary.csv`.
8. If `receipts_summary.txt` was manually corrected, regenerate CSV from it:

```bash
python3 scripts/generate_receipt_csv.py --from-summary receipts_summary.txt --output receipts_summary.csv --default-currency USD
```

## Script Behavior

- Scans `receipts/transportation/` recursively at `100%`.
- Scans `receipts/food (half count)/` recursively at `50%`.
- For food files, counts multiple total-like lines because one food image may contain multiple receipts.
- Ignores selected food totals above `100` by default as OCR noise; use `--max-food-total` to change this.
- Supports `.pdf`, `.jpg`, `.jpeg`, `.png`, `.tif`, `.tiff`, `.bmp`, `.gif`, `.webp`, `.heic`, and `.heif`.
- OCRs images through the `tesseract` CLI.
- Converts `.heic` and `.heif` images to PNG with macOS `sips` before OCR.
- Tries raster image rotations at `0`, `90`, `180`, and `270` degrees and keeps the strongest receipt-like OCR result.
- Reads PDF embedded text with PyMuPDF where possible; otherwise renders pages and OCRs them.
- Extracts likely totals by preferring payment lines and lines containing words like `total`, `amount due`, `paid`, or `charge`.
- Treats unmarked currency as CAD unless `--default-currency USD` is passed.
- Fetches `FXUSDCAD` from the Bank of Canada Valet API for today's date. If today's daily rate is not yet published, the script uses the latest available Bank of Canada rate and records that note in the output.
- Writes CSV by default, with no candidates column.
- CSV has one row per selected receipt total plus spreadsheet formulas for claimable amount, CAD conversion, and summary totals.

## Useful Options

```bash
python3 scripts/generate_receipt_csv.py --output receipts_summary.csv
python3 scripts/generate_receipt_csv.py --transportation-folder receipts/transportation --food-folder "receipts/food (half count)"
python3 scripts/generate_receipt_csv.py --food-multiplier 0.5
python3 scripts/generate_receipt_csv.py --max-food-total 100
python3 scripts/generate_receipt_csv.py --default-currency USD
python3 scripts/generate_receipt_csv.py --keep-ocr-text
python3 scripts/generate_receipt_csv.py --date 2026-04-28
```

## Review Notes

OCR and receipt-total extraction are heuristic. Review the generated CSV and edit selected amounts directly if OCR picks the wrong receipt total.
