# Accounting Receipt CSV

Use the `receipt-csv-skill` skill for this workflow.

## What To Provide

- Put transportation receipts in `receipts/transportation/`.
- Put food receipts in `receipts/food (half count)/`.
- Food receipts are counted at half value for CRA.

## What To Ask The Agent

Ask: `Use receipt-csv-skill to generate the receipt CSV. Treat unmarked amounts as USD.`

The agent should create `receipts_summary.csv`.

## What To Review

Open `receipts_summary.csv` and review:

- selected receipt amounts
- food rows are multiplied by `0.5`
- USD rows use the Bank of Canada rate
- final claimable CAD total

If an OCR amount is wrong, edit the CSV amount directly and verify the formulas.
