<div align="center">

# LLM Invoice-to-ERP Extraction Pipeline

**Turn messy, multi-page invoice PDFs into structured payable records, then prove the numbers add up with deterministic ERP logic.**

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![LLM](https://img.shields.io/badge/LLM-Claude%20%7C%20Gemini%20%7C%20Ollama-6B46C1)
![PyMuPDF](https://img.shields.io/badge/PDF-PyMuPDF-0A7B83)
![Validation](https://img.shields.io/badge/Validation-ERP%20%2B%20Grounding-2E8B57)

</div>

---

## Why this project exists

Accounts-payable teams receive invoices in every imaginable shape: scanned pages, multi-page statements, reminders stapled to real invoices, mixed currencies, `1,628.16` vs `1.628,16`. Reading them is easy for a vision LLM. **Trusting the result is the hard part**, because an LLM can return a plausible number that is simply wrong.

This pipeline uses the LLM only for what it is good at (interpreting the document) and hands everything that must be *correct* to deterministic code:

```text
LLM for document interpretation
        +
ERP logic for deterministic financial validation
        +
grounding checks for source evidence
        +
structural checks for document fidelity
```

A total that happens to match is **not** enough. The extracted structure (line items, line-level vs header-level tax, discounts, charges) must also mirror the source document.

---

## Pipeline at a glance

```mermaid
flowchart TD
    A[PDF documents] --> B[Page classification]
    B --> C[Document grouping]
    C --> D[Document-level LLM extraction<br/>schema-constrained JSON]
    D --> E[Master-data matching<br/>suppliers, POs, tax, payment terms, accounts]
    E --> F[ERP reconciliation<br/>recompute gross, compare to target]
    F --> G[Grounding + structural validation]
    G -->|problem found| H[Targeted repair]
    H --> F
    G -->|passes| I[Structured output + report]
```

| Stage | What it does |
|---|---|
| **Page classification** | Separates real payables from reminders, statements, supporting pages, repeats, purchase-order material and unrelated documents. |
| **Document grouping** | Groups pages of the same document using invoice number, supplier, page numbering, repeated headers, dates and PO references **before** extraction, so stray pages can't contaminate a payable. |
| **LLM extraction** | A vision model reads the pages and fills a strict JSON schema. The prompt forbids invented balancing figures and preserves printed values, negatives, decimals and tax placement. |
| **Master-data matching** | Codes (supplier, PO, tax, payment terms, chart of accounts) are matched against real master-data entries instead of being guessed. |
| **ERP reconciliation** | The extracted parts are fed through the ERP calculation module. `delta = ERP gross − target`; a document reconciles when `|delta|` is within tolerance. |
| **Grounding + structural validation** | Checks that numbers are supported by the document, that quantity × price − discount + tax is consistent per line, that tax is not silently moved from line to header, and that codes exist. |
| **Targeted repair** | Only runs *after* validation flags a problem, so already-good documents are never rewritten and LLM calls are saved. |

---

## Features

- **Three interchangeable readers**: Anthropic Claude (hosted), Google Gemini (hosted), or local **Ollama** vision models for documents that must never leave the machine.
- **Schema-constrained output** with recursively strict nested objects (`additionalProperties: false`) so malformed or unexpected fields are rejected, not silently accepted.
- **Printed-total extraction**: individual tax components are kept separate from the document's printed total, avoiding the classic "summed the taxes twice" error.
- **Validate-then-repair** loop that spends extra model calls only where needed.
- **Cost control**: `--estimate` prints page count and projected USD cost with no API call; `--budget` caps spend.
- **Response caching** so reruns don't pay twice for the same page.
- **Offline self-test** (`--selftest`) that exercises the logic with mocked model responses and no API key.
- **Evidence trail**: a per-document `summary.csv` (pages, invoice number, target, ERP gross, delta, grounding notes) and a human-readable evaluation summary.

---
## Quick start

### 1. Install

```bash
git clone https://github.com/<your-username>/LLM-Invoice-to-ERP-Extraction-Pipeline.git
cd LLM-Invoice-to-ERP-Extraction-Pipeline

python -m venv .venv
source .venv/bin/activate        # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Add your API key

```bash
cp .env.example .env
# then edit .env and set ANTHROPIC_API_KEY (or GEMINI_API_KEY)
```

Keys are read from `.env` or the environment and are never written to outputs. `.env` is git-ignored.

### 3. Provide your inputs

This repository ships **code and documentation only**. Bring your own data:

```text
.
├── documents/      # your invoice PDFs
├── master_data/    # suppliers, POs, tax codes, payment terms, chart of accounts (JSON)
└── erp.py          # your ERP calculation module (deterministic gross computation)
```

### 4. Run

```bash
# Sanity check, no model and no key needed
python invoice_erp_pipeline.py --selftest

# See page count and estimated cost before spending anything
python invoice_erp_pipeline.py --estimate

# Smoke test on a few documents
python invoice_erp_pipeline.py --backend anthropic --only INV-01 HLD-01

# Full run (every PDF in documents/ -> output1/)
python invoice_erp_pipeline.py --backend anthropic \
    --hosted-model claude-sonnet-5-5 --repair-model claude-sonnet-5-5

# Fully local, nothing leaves your machine
python invoice_erp_pipeline.py --backend ollama --model qwen3-vl:4b
```

---

## Command-line options

| Option | Purpose |
|---|---|
| `--backend` | `anthropic`, `gemini`, `ollama`, or `auto` (default) |
| `--hosted-model` / `--repair-model` | Model for extraction / for the repair pass |
| `--model` | Ollama vision model (default `qwen3-vl:4b`) |
| `--docs-dir`, `--out`, `--report-dir` | Input folder, output folder, report folder |
| `--only ID [ID ...]` | Process only specific document IDs |
| `--max-pages N` | Limit pages per document (`0` = all) |
| `--estimate` | Print page count and estimated cost, make no API call |
| `--budget USD` | Spending cap (default `4.5`) |
| `--owed gross\|due` | Book the invoice gross (default) or the "amount due" |
| `--quotes decline\|book` | Decline (default) or book estimates / proformas |
| `--no-repair` | Skip the repair pass |
| `--ref paddle` | Optional independent second read of scanned pages (grounding only) |
| `--force` | Ignore the cache and re-extract |
| `--selftest` | Offline logic tests with mocked responses |
| `--list-models` | List the Gemini models your key can call |

Run `python invoice_erp_pipeline.py --help` for the full list.

---

## Output

Each PDF produces one JSON file in the output folder:

```json
{
  "file": "example.pdf",
  "payables": [],
  "declined": []
}
```

- **`payables`** holds the booked records (header, lines, tax, charges, matched master-data codes).
- **`declined`** records pages or documents deliberately not booked, with a reason (reminder, statement, quote, unrelated).

Alongside the outputs, the report folder gets:

- `summary.csv`: per-document ID, pages, invoice number, target, ERP gross, delta, grounding information and validation notes
- `evaluation_summary.txt`: aggregate results (generate it with `python make_evaluation_summary.py`)

The pipeline is built **not to invent financial values**: codes come from master data, amounts come from the document, and unresolved fields are left blank rather than guessed.

---

## Key engineering decisions

**Structured output over free text.** Constraining the model to a strict schema makes downstream validation deterministic and removes a whole class of parsing failures.

**Separate tax components from the printed total.** An early version summed extracted tax values and sometimes double-counted. The current version extracts each component *and* the printed total explicitly, instead of fabricating a balancing figure.

**Preserve how it was printed.** Decimal separators, negative amounts, quantity, unit price, line total and tax values are kept as printed, and normalized only for comparison.

**Validate before repair.** Repair is triggered only by a concrete validation failure (for example "target exists but ERP doesn't reconcile"). This saves cost and avoids damaging correct extractions.

**Hosted vs local.** Local Ollama was tested for privacy and cost. It worked, but was too slow for multi-page workloads on a laptop, so the final run used a hosted Claude model. The local backend remains available for sensitive data and is the natural target for future GPU, quantization or hybrid-OCR work.

---

## Known limitations and next steps

| Limitation | Planned improvement |
|---|---|
| Complex tables can confuse quantity, unit price and line total | Layout-aware OCR, table extraction, bounding boxes |
| Locale ambiguity (`1,628.16` vs `1.628,16`) | Normalize for comparison while keeping the printed form as evidence |
| Repeated or supporting pages complicate grouping | Stronger clustering on invoice number, supplier, dates, headers, PO refs, layout similarity |
| Ambiguous day/month dates | Use supplier locale, payment terms and due-date relationships; leave blank if unresolved |
| Plausible but unsupported LLM values | Field-level confidence scores, source coordinates, human-review queue |
| Hosted API cost and connectivity | Smaller-model routing for easy cases, extraction caching, deterministic preprocessing |
| Local inference latency | GPU acceleration, quantized models, batching, hybrid OCR + local LLM |

---

## Data and privacy

This repository contains **no invoices, master data, ERP module, schema files, cached model responses or generated outputs**. Bring your own.

- Keep API keys in `.env`. Never commit them.
- For sensitive documents, use `--backend ollama` so nothing leaves the machine.
- `.gitignore` already excludes `.env`, `documents/`, `master_data/`, `erp.py`, `cache/` and `output*/`.

---

## Repository layout

```text
.
├── invoice_erp_pipeline.py      # main pipeline: classify, group, extract, match, reconcile, validate, repair
├── make_evaluation_summary.py   # builds the evaluation summary from summary.csv
├── DESIGN.md                    # detailed design notes and rationale
├── report1/
│   └── evaluation_summary.txt   # results of the first evaluation run
├── requirements.txt
├── .env.example
└── .gitignore
```

For the full reasoning behind each stage, see [DESIGN.md](DESIGN.md).

---

## Tech stack

Python · Anthropic Claude API · Google Gemini API · Ollama (local vision models) · PyMuPDF · Requests · optional PaddleOCR reference reader
