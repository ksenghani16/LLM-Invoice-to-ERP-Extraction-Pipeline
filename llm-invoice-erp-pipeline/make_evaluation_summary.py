import csv
from pathlib import Path

REPORT_DIR = Path("report1")
CSV_FILE = REPORT_DIR / "summary.csv"
OUTPUT_FILE = REPORT_DIR / "evaluation_summary.txt"


def clean_column(name):
    """Remove BOM, spaces, and surrounding quotes from column names."""
    return name.strip().strip('"').strip().lower()


# Read CSV
with CSV_FILE.open("r", encoding="utf-8-sig", newline="") as f:
    reader = csv.DictReader(f)

    # Normalize column names
    reader.fieldnames = [clean_column(name) for name in reader.fieldnames]

    rows = list(reader)


# Check that required columns exist
required_columns = {"doc", "delta"}

missing = required_columns - set(reader.fieldnames)

if missing:
    print("ERROR: Required columns not found.")
    print("Columns detected:")
    print(reader.fieldnames)
    print("Missing:")
    print(missing)
    raise SystemExit(1)


total = len(rows)

reconciled = []
mismatched = []


for row in rows:
    doc = row["doc"].strip()

    try:
        delta = float(row["delta"].strip())
    except (ValueError, TypeError):
        continue

    if abs(delta) <= 0.01:
        reconciled.append(doc)
    else:
        mismatched.append(doc)


# Create evaluation report
report = f"""LLM INVOICE-TO-ERP EXTRACTION PIPELINE
EVALUATION SUMMARY
===================

Run: Report 1
Source: report1/summary.csv

DATASET
-------
Evaluation dataset: 38 document IDs

SUMMARY CSV
-----------
Document records present in summary.csv: {total}

ERP RECONCILIATION
------------------
ERP-reconciled documents: {len(reconciled)}/{total}
ERP mismatch documents: {len(mismatched)}/{total}

ERP-reconciled documents:
{chr(10).join(reconciled)}

ERP mismatch documents:
{chr(10).join(mismatched)}

VALIDATION NOTE
---------------
ERP reconciliation is reported separately from grounding and
structural validation.

A zero ERP delta means that the extracted payable structure
recomputed by the supplied ERP logic matches the target amount.
It is not treated by itself as proof of complete correctness.

The detailed document-level evidence is available in:
report1/summary.csv
"""


OUTPUT_FILE.write_text(report, encoding="utf-8")

print(f"Created: {OUTPUT_FILE}")
print(f"ERP-reconciled: {len(reconciled)}/{total}")
print(f"ERP mismatches: {len(mismatched)}/{total}")