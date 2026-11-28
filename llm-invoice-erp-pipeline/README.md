# LLM Invoice-to-ERP Extraction Pipeline

## 1. Overview

This project implements an AI-assisted document extraction pipeline for identifying payable invoices from PDF documents and producing structured payable data that can be validated against the supplied ERP calculation logic.

Architecture:

```text
PDF documents
      ↓
Page classification
      ↓
Document grouping
      ↓
LLM-based extraction
      ↓
Structured payable JSON
      ↓
Master-data matching
      ↓
ERP reconciliation
      ↓
Grounding / structural validation
      ↓
Validation report
```

The goal is not only to extract text, but to preserve the document's financial structure and verify that the extracted values can reproduce the amount owed according to the supplied ERP logic.

## 2. Project Structure

```text
.
├── invoice_erp_pipeline.py     # main pipeline
├── make_evaluation_summary.py  # builds report from summary.csv
├── DESIGN.md
├── README.md
├── report1/evaluation_summary.txt
├── .env.example
└── requirements.txt
```

`output1/` contains generated payable outputs.

`report1/` contains validation and evaluation evidence.

## 3. Requirements

Recommended:

- Python 3.10+
- Windows/PowerShell or another Python-compatible environment
- Anthropic API key for the hosted backend

Create a virtual environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Install dependencies:

```powershell
pip install -r requirements.txt
```

Install the packages imported by `invoice_erp_pipeline.py`.

## 4. API Key

PowerShell:

```powershell
$env:ANTHROPIC_API_KEY="YOUR_API_KEY"
```

Never commit the API key to the repository or ZIP.

## 5. Run

Main command:

```powershell
python invoice_erp_pipeline.py --backend anthropic --hosted-model claude-sonnet-5-5 --repair-model claude-sonnet-5-5 
```

The pipeline supports command-line options such as:

```text
--estimate
--only
--max-pages
--ref
--owed
--quotes
--no-repair
--backend
--hosted-model
--repair-model
--budget
```

Use:

```powershell
python invoice_erp_pipeline.py --help
```

for the exact options in the current version.

## 6. Generated Output

Generated structured results are stored in:

```text
output1/
```

Validation/evaluation artifacts are stored in:

```text
report1/
```

Important files:

```text
report1/summary.csv
report1/evaluation_summary.txt
```

`summary.csv` records document-level information including document ID, pages, invoice number, target, ERP gross, delta, grounding information, and validation notes.

## 7. Output Schema

Each processed PDF follows the required AutoDraft structure:

```json
{
  "file": "example.pdf",
  "payables": [],
  "declined": []
}
```

The exact required fields are defined by:

```text
AUTODRAFT_SCHEMA.md
```

The implementation is designed not to invent financial values. Codes are matched against the supplied master data where applicable.

## 8. ERP Reconciliation

The supplied `erp.py` is used as the deterministic financial validator.

Conceptually:

```text
extracted payable
       ↓
ERP calculation
       ↓
ERP gross
       ↓
compare with target
```

A zero ERP delta means that the extracted payable structure recomputes to the target amount within the selected tolerance.

ERP reconciliation is reported separately from grounding and structural validation. A zero delta alone is not treated as proof of complete correctness.

## 9. Model Experiments

### Ollama

Ollama was tested as a local LLM option.

Advantages included local processing and avoiding a hosted API. However, it was significantly slower for the multi-page extraction workload.

The final run therefore used a hosted Anthropic model.

Possible future improvements for local inference include GPU acceleration, quantization, smaller/faster models, batching, and hybrid local preprocessing.

### Anthropic

Anthropic was used for the final hosted extraction workflow because it provided practical latency and structured-output support.

## 10. Important Changes Before Output1

The pipeline was iteratively improved from the earlier `invoice_erp_pipeline.py` version.

### Structured output

Extraction was moved toward schema-constrained structured output to reduce malformed responses and make downstream validation deterministic.

### Strict schema handling

Nested object schemas were recursively made strict, including:

```text
additionalProperties = false
```

where required by the structured-output API.

### Numeric extraction

An earlier approach could incorrectly combine multiple tax values when determining total tax.

The revised approach distinguishes:

```text
individual tax components
```

from:

```text
printed document total
```

The printed total is extracted explicitly where available instead of creating an inferred balancing value.

### Monetary-value preservation

The extraction prompt was strengthened to preserve:

- decimal separators
- negative amounts
- printed monetary values
- quantity
- unit price
- line total
- tax values
- document totals

The model is discouraged from changing values just to force ERP reconciliation.

### Tax placement

Line-level tax and header-level tax are kept distinct because the target schema requires financial placement to mirror the source document.

### Document grouping

Multi-page documents are grouped before final extraction so repeated/supporting/unrelated pages are less likely to contaminate a payable.

### Validation before repair

The pipeline validates an extraction before attempting repair. This reduces unnecessary LLM calls and avoids rewriting already-good documents.


## 12. Limitations and Improvements

### Complex PDF/table layouts

Columns can be confused, particularly quantity, unit price, and line total.

**Fix:** use layout-aware OCR, table extraction, bounding boxes, or vision-language models.

### Decimal/locale ambiguity

Values can appear as `1,628.16`, `1.628,16`, or `1628.16`.

**Fix:** normalize numbers for comparison while retaining the original printed representation for evidence.

### Multi-page repetition

Supporting or repeated pages can complicate grouping.

**Fix:** stronger document clustering using invoice number, supplier, dates, page headers, PO references, and layout similarity.

### Ambiguous dates

Some documents do not establish day/month ordering.

**Fix:** use supplier locale, payment terms, due-date relationships, and other document evidence; leave unresolved values blank rather than inventing them.

### LLM hallucination

A model may produce plausible but unsupported values.

**Fix:** combine structured output, grounding checks, ERP validation, confidence scores, and human review for unresolved cases.

### API dependency and cost

Hosted inference requires connectivity and incurs cost.

**Fix:** cache results, use smaller models for easy cases, preprocess deterministically, and reserve stronger models for difficult cases.

### Ollama latency

The tested Ollama setup was too slow for this workload.

**Fix:** GPU acceleration, quantization, faster local models, batching, or a hybrid OCR/local-LLM architecture.

## 13. Future Production Improvements

A production-oriented version could add:

1. OCR/layout-aware preprocessing.
2. Vision-language extraction for scanned PDFs.
3. Deterministic table extraction.
4. Field-level confidence and source coordinates.
5. Stronger document clustering.
6. Extraction caching.
7. Smaller-model routing.
8. Human-review queues.
9. Automated regression tests.
10. Better grounding normalization.

## 14. Data and Privacy

This repository contains code and documentation only. Source invoices, master data, the ERP calculation module (`erp.py`), the output schema, model-response caches and generated outputs are not included. To run the pipeline, place your own PDFs in `documents/`, your reference data in `master_data/`, and an `erp.py` exposing your ERP calculation logic next to the script.

- Copy `.env.example` to `.env` and add your own key. Never commit `.env`.
- For sensitive documents, use the local Ollama backend (`--backend ollama`) so nothing leaves the machine.
