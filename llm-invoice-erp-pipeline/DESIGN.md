# DESIGN.md — LLM Invoice-to-ERP Extraction Pipeline

## 1. System Overview

The system is an AI-assisted payable-document extraction pipeline. It processes PDFs, identifies payable invoice content, extracts structured fields, matches master data, and validates the result using the supplied ERP calculation logic.

The central design principle is:

```text
LLM for document interpretation
        +
ERP for deterministic financial validation
        +
grounding for source evidence
        +
structural checks for document fidelity
```

## 2. Problem

The input contains invoices and other business/financial PDF documents.

The system must:

1. Identify payable invoices.
2. Decline non-payable content.
3. Group pages belonging to the same document.
4. Extract the required fields.
5. Match supplied master data.
6. Produce the AutoDraft schema.
7. Recompute the payable through `erp.py`.
8. Detect mismatches.
9. Preserve document-level evidence.

The challenge is that a numerically matching total is not sufficient: the extracted financial structure must also reflect the source document.

## 3. Architecture

```text
PDF
 ↓
PAGE CLASSIFICATION
 ↓
DOCUMENT GROUPING
 ↓
DOCUMENT-LEVEL LLM EXTRACTION
 ↓
MASTER DATA MATCHING
 ↓
ERP RECONCILIATION
 ↓
GROUNDING + STRUCTURAL VALIDATION
 ↓
REPAIR / REVIEW when required
 ↓
STRUCTURED OUTPUT + REPORT
```

## 4. Page Classification

Pages are evaluated to distinguish payable-related content from:

- reminders
- statements
- supporting documents
- repeated pages
- unrelated documents
- purchase-order material

This prevents unrelated pages from contaminating payable extraction.

## 5. Document Grouping

Multi-page documents are grouped using available document signals such as:

- invoice number
- supplier
- page numbering
- repeated headers
- document titles
- dates
- purchase-order references
- document structure

Grouping is performed before final extraction.

## 6. LLM Extraction

The LLM interprets the document and extracts the fields required by the AutoDraft schema.

The extraction instructions emphasize:

- use only values supported by the document
- do not invent balancing figures
- preserve printed monetary values
- distinguish unit price from line total
- preserve negative values
- preserve tax placement
- distinguish line-level and header-level charges
- preserve decimal representation correctly

## 7. Structured Output

The extraction response is constrained to the required JSON schema.

This gives downstream validation a predictable structure.

Nested object schemas are recursively made strict so unexpected fields are not silently accepted.

The authoritative schema is:

```text
AUTODRAFT_SCHEMA.md
```

## 8. Numeric Extraction

One major change from the earlier pipeline was separating:

```text
individual tax components
```

from:

```text
printed total
```

An earlier implementation could incorrectly sum extracted tax values when determining total tax.

The revised extraction explicitly captures the printed document total where available rather than creating an inferred balancing total.

The pipeline preserves:

- quantity
- tax-exclusive unit price
- discount
- tax
- line total
- header charges
- printed total

This is important because `erp.py` recomputes the gross from the supplied raw parts.

## 9. ERP Reconciliation

`erp.py` is the deterministic financial validation layer.

```text
Extracted payable
      ↓
ERP calculation
      ↓
ERP gross
      ↓
target comparison
```

The delta is:

```text
delta = ERP gross - target
```

A document is numerically reconciled when the absolute delta is within the configured tolerance.

This is separate from grounding and structural validation.

## 10. Grounding and Structural Validation

Validation checks include:

### Grounding

Extracted numbers should be supported by the source document.

### Line validation

Quantity, unit price, discounts, tax, and line totals should be structurally consistent.

### Tax placement

A line-level tax should not automatically be converted into a header-level tax.

### Master-data validation

Codes should correspond to actual entries in the supplied master files.

### Document grouping

Repeated or unrelated pages should not be booked as part of the payable.

## 11. Repair Strategy

Repair is triggered only after validation identifies a problem.

Priority:

1. Target exists but ERP does not reconcile.
2. Line total mismatch.
3. Missing critical identifier.
4. Grounding failure.
5. Questionable document grouping.

Already-valid documents should not be unnecessarily rewritten.

## 12. Model Experiments

### Ollama

Ollama was tested for local inference.

Advantages:

- local processing
- no hosted API required
- better control over data locality

Observed limitation:

- it was too slow for this multi-page workload.

Potential fix:

- GPU acceleration
- quantization
- smaller/faster local model
- batching
- local OCR plus LLM only for difficult cases


### Anthropic

Anthropic was used for the final hosted workflow because it provided practical latency and structured-output support.

## 13. Structured Output API Fix

During development, structured output initially failed because nested object schemas did not explicitly specify:

```text
additionalProperties: false
```

The schema handling was changed to recursively mark nested objects as strict.

Conceptually:

```python
def make_strict(schema):
    if schema["type"] == "object":
        schema["additionalProperties"] = False
        for child in schema["properties"].values():
            make_strict(child)
    elif schema["type"] == "array":
        make_strict(schema["items"])
    return schema
```

The schema is deep-copied before modification so the original schema definition is not changed.

## 14. Output and Reports

The final version uses:

```text
output1/
```

for generated structured outputs and:

```text
report1/
```

for evaluation artifacts.

Important files:

```text
report1/summary.csv
report1/evaluation_summary.txt
```

`summary.csv` contains document-level evidence.

`evaluation_summary.txt` provides a concise run-level summary.

## 15. Report 1 Evaluation

The evaluation dataset contains:

```text
38 document IDs
```

Report 1 contains:

```text
38 document records
30 ERP-reconciled
8 ERP mismatches
```

ERP-reconciled documents:

```text
DU-02
DU-03
DU-06
DU-10
DU-11
HLD-01
HLD-03
HLD-08
HLD-10
INV-01
INV-02
INV-03
INV-04
INV-07
INV-09
INV-10
INV-11
INV-13
INV-14
INV-15
INV-16
INV-19
INV-21
INV-27
INV-28
INV-31
INV-32
INV-33
INV-34
INV-35
```

ERP mismatch documents:

```text
DU-05
HLD-05
INV-06
INV-20
INV-25
INV-26
INV-36
INV-37
```

These figures describe ERP reconciliation only. They are not presented as a complete correctness score.

## 16. Limitations

### 16.1 Complex tables

PDF text extraction can lose column relationships and confuse quantity, unit price, and line total.

**Fix:** layout-aware OCR, table extraction, bounding boxes, or vision-language models.

### 16.2 Decimal/locale differences

The same value may appear as:

```text
1,628.16
1.628,16
1628.16
```

**Fix:** normalize values for comparison while retaining the printed representation for evidence.

### 16.3 Multi-page repetition

Supporting pages and repeated pages can complicate grouping.

**Fix:** stronger clustering using invoice number, supplier, dates, page headers, PO references, and layout similarity.

### 16.4 Ambiguous dates

Some documents do not establish day/month ordering.

**Fix:** use supplier locale, payment terms, due-date relationships, and document evidence. If still ambiguous, leave the value unresolved.

### 16.5 LLM hallucination

The model may produce plausible but unsupported values.

**Fix:** combine structured output, grounding, ERP validation, confidence scores, and human review.

### 16.6 Hosted API dependency

The hosted solution requires API access and has usage cost.

**Fix:** caching, deterministic preprocessing, smaller models for easy cases, and stronger models only for difficult cases.

### 16.7 Local-model latency

The tested Ollama configuration was too slow for this workload.

**Fix:** GPU acceleration, quantization, faster local models, batching, or hybrid processing.


## 18. Efficiency and Cost

The pipeline reduces unnecessary LLM work through:

1. page classification
2. document grouping
3. structured extraction
4. validation before repair
5. avoiding repair of already-reconciled documents

Further improvements:

- extraction caching
- smaller models for easy documents
- stronger models only for difficult cases
- deterministic OCR/table extraction before LLM calls

## 19. Future Production Architecture

```text
PDF
 ↓
OCR / Layout Parser
 ↓
Page Classifier
 ↓
Document Clustering
 ↓
Deterministic Table Extraction
 ↓
Small LLM
 ↓
ERP Validation
 ↓
Grounding Validation
 ↓
 ┌───────────────┐
 │               │
valid           review
 │               │
output       human-in-loop
```

## 20. Reproducibility

A complete evaluation should retain:

```text
source documents
pipeline version
model/backend
command
configuration
output1/
report1/
summary.csv
evaluation_summary.txt
```

The evaluation summary should be generated from `summary.csv` so that reported figures remain traceable to document-level results.

## 21. Submission Structure

```text
project/
├── invoice_erp_pipeline.py
├── erp.py
├── AUTODRAFT_SCHEMA.md
├── README.md
├── DESIGN.md
├── master_data/
├── documents/
├── output1/
└── report1/
    ├── summary.csv
    └── evaluation_summary.txt
```

Do not include API keys or other secrets.

## 22. Conclusion

The solution combines LLM-based document understanding with deterministic ERP validation.

The design separates:

```text
interpretation
financial validation
source grounding
structural validation
```

This is intended to make the extraction pipeline more reliable than relying on OCR or an LLM alone.

Report 1 preserves the current document-level reconciliation evidence in `report1/summary.csv`.
