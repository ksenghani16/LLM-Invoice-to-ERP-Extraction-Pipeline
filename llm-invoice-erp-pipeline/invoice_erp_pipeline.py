"""invoice_erp_pipeline.py (v3.4, Anthropic/Gemini/Ollama readers) - supplier PDFs -> autodraft JSON, one file per PDF in output/.

Put it next to erp.py (ERP calculation module) and a documents/ folder, or pass --kit.

    python invoice_erp_pipeline.py --selftest                          # offline logic tests, no model needed
    python invoice_erp_pipeline.py --estimate                          # page count + estimated USD cost, no API call
    python invoice_erp_pipeline.py --backend anthropic --only INV-01 HLD-01 INV-04 INV-35 DU-08 HLD-03   # smoke test
    python invoice_erp_pipeline.py --list-models                       # Gemini models your key can call
    python invoice_erp_pipeline.py                                     # every PDF in documents/ -> output/
    python invoice_erp_pipeline.py --docs-dir D:\\my_docs --out output
    python invoice_erp_pipeline.py --owed due                          # book "amount due" instead of invoice gross
    python invoice_erp_pipeline.py --quotes book                       # treat estimates/proformas as payables

Readers (--backend auto|anthropic|gemini|ollama|none; default auto):
    anthropic  ANTHROPIC_API_KEY. Default model claude-sonnet-5-5. Uses Anthropic structured JSON outputs (no forced tool call),
               adaptive high-effort extraction, live cost meter, hard --budget cap (default 4.5 USD, cumulative in cache/spend.json).
               Sonnet is used for both first pass and repair by default for accuracy.
    gemini     GEMINI_API_KEY (free key from aistudio.google.com/apikey) + optional BP_HOSTED_MODEL, BP_RPM
    ollama     local vision model (nothing leaves the machine)
    none       no reader: every PDF still gets a valid JSON with a declined[] reason
    auto       best available: Anthropic key, else Gemini key, else a local Ollama model, else none.

Keys can live in a .env file next to this script (ANTHROPIC_API_KEY=... / GEMINI_API_KEY=...). Never commit .env or cache/.

Flow per PDF: render pages -> reader copies values AS PRINTED (Anthropic structured JSON schema) -> group pages into
payables -> CODE converts numbers/dates/currency, places taxes (line vs header), matches master data
-> erp_book() vs the PRINTED owed figure -> if it does not foot: try the other fixed STRUCTURE (taxes placed
at the header with their printed amounts), then ONE re-read at higher resolution; each is accepted only if the ERP
then reproduces the printed total -> output/X.json + report/report.json + report/summary.csv.
The reader never calculates. Code never edits a number to make it foot.

v3.5: Anthropic reader uses structured JSON outputs because Sonnet 5.5/Opus 5.5 reject forced tool calls;
adaptive high effort, strict JSON schema, retries, cost meter, budget cap, and high-resolution images. v3.3: currency words (BAHT / Thai) normalised; a discount printed twice (percent + amount on the row, or restated in
the totals) is counted once; row-tax arithmetic no longer mis-parses decimal-comma documents; the ERP's own
percentage-wins rule is used in the line check; prompt tells the reader never to use a document-type code
(ZF1, Original) as the invoice number.
"""
import argparse, base64, copy, csv, hashlib, json, math, os, re, sys, tempfile, time, unicodedata
from datetime import date
from difflib import SequenceMatcher
from itertools import product
from pathlib import Path

try:
    import pymupdf as fitz
except ImportError:                       # older PyMuPDF
    import fitz
import requests

OLLAMA = os.environ.get("OLLAMA_URL", "http://localhost:11434")
CACHE_ROOT = Path("cache/pipeline_v3")
erp_book = None                           # loaded from erp.py in main()/selftest()
LEDGER = Path("cache/spend.json")          # cumulative hosted spend across runs: the budget is a PROJECT-wide cap
SPEND = {"usd": 0.0, "calls": 0, "in": 0, "out": 0}
DEFAULT_HOSTED = {"anthropic": "claude-sonnet-5-5", "gemini": "gemini-2.5-flash"}


class BudgetExceeded(Exception):
    """Spending cap reached (own --budget, Console spend limit, or no credit left). Stops the run cleanly."""


# USD per million tokens (input, output): platform.claude.com/docs/en/about-claude/pricing (checked 2 Oct 2026)
PRICES = [("claude-haiku-4-5", 1.0, 5.0), ("claude-sonnet-5-5", 2.0, 10.0), ("claude-sonnet-5", 2.0, 10.0),
          ("claude-sonnet-4", 3.0, 15.0), ("claude-opus-5-5", 4.0, 20.0), ("claude-opus-5", 5.0, 25.0),
          ("claude-opus-4-8", 5.0, 25.0), ("claude-opus-4-7", 5.0, 25.0), ("claude-fable", 10.0, 50.0),
          ("claude-mythos", 10.0, 50.0)]


def price_of(model):
    m = (model or "").lower()
    hits = [(len(p), pin, pout) for p, pin, pout in PRICES if m.startswith(p)]
    return max(hits)[1:] if hits else (10.0, 50.0)           # unknown model: assume the dearest tier


def highres(model):
    """Claude 4.7+ models see up to 2576 px / 4784 visual tokens; older ones 1568 px / 1568 tokens."""
    m = (model or "").lower()
    return any(k in m for k in ("sonnet-5", "opus-5", "opus-4-7", "opus-4-8", "fable", "mythos"))


def image_tokens(w, h, model):
    """Visual tokens = ceil(w/28) * ceil(h/28) after the API's own downscale to the model's limits."""
    long_edge, max_tok = (2576, 4784) if highres(model) else (1568, 1568)
    s = min(1.0, long_edge / max(w, h))
    w, h = w * s, h * s
    while math.ceil(w / 28) * math.ceil(h / 28) > max_tok:
        w, h = w * 0.99, h * 0.99
    return math.ceil(w / 28) * math.ceil(h / 28)


def page_cost_estimate(model, w, h, max_side):
    """(USD, input tokens, output tokens) for ONE page; rough: prompt+schema+tool overhead, ~1500 output tokens."""
    z = max_side / max(w, h)
    k = 1.3 if highres(model) else 1.0                        # newer tokenizer: ~30% more tokens for the same text
    tin = image_tokens(w * z, h * z, model) + (len(PROMPT) / 3.6 + len(json.dumps(SCHEMA)) / 3.2) * k \
        + (286 if highres(model) else 588)
    tout = 1500 * k
    pin, pout = price_of(model)
    return (tin * pin + tout * pout) / 1e6, int(tin), int(tout)


def ledger_load():
    try:
        d = json.loads(LEDGER.read_text(encoding="utf-8"))
        for k in SPEND:
            SPEND[k] = d.get(k, SPEND[k])
    except Exception:
        pass


def ledger_add(model, tin, tout):
    pin, pout = price_of(model)
    cost = (tin * pin + tout * pout) / 1e6
    SPEND["usd"] += cost; SPEND["calls"] += 1; SPEND["in"] += tin; SPEND["out"] += tout
    try:
        LEDGER.parent.mkdir(parents=True, exist_ok=True)
        LEDGER.write_text(json.dumps(SPEND), encoding="utf-8")
    except Exception:
        pass
    return cost


def load_dotenv():
    """Read KEY=VALUE lines from .env (cwd, script folder) so the key is never typed or committed."""
    for base in (Path.cwd(), Path(__file__).resolve().parent):
        f = base / ".env"
        if f.exists():
            for ln in f.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#") and "=" in ln:
                    k, v = ln.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return


load_dotenv()
OLLAMA = os.environ.get("OLLAMA_URL", "http://localhost:11434")


def load_erp(kit):
    global erp_book
    for p in (str(Path(kit).resolve()), str(Path(__file__).resolve().parent), os.getcwd()):
        if (Path(p) / "erp.py").exists():
            sys.path.insert(0, p)
            break
    from erp import erp_book as _e
    erp_book = _e
    from erp import round2 as _r
    return _r


round2 = lambda x: round(x + (1e-9 if x >= 0 else -1e-9), 2)   # replaced by erp.round2 once loaded


# ====================================================================== prompt + schema
PROMPT = """You are reading ONE page of a supplier document. Copy every value EXACTLY as printed
(same digits, same separators, same currency symbols). Never calculate, never correct, never guess,
never copy a value from elsewhere. Use "" (or [] / false) for anything not printed on this page. An
unreadable value is "", not zero.
Labels may be in any language (Thai "\u0e20\u0e32\u0e29\u0e35\u0e21\u0e39\u0e25\u0e04\u0e48\u0e32\u0e40\u0e1e\u0e34\u0e48\u0e21" = VAT,
"\u0e2b\u0e31\u0e01 \u0e13 \u0e17\u0e35\u0e48\u0e08\u0e48\u0e32\u0e22" = withholding tax). Copy numbers and dates in the script they are printed in.

Rules:
- document_type: invoice, credit_note, quote (estimate / quotation / proforma), reminder (dunning / Mahnung),
  statement, purchase_order, remittance, cover_page or other (delivery note, waybill, customs form ...).
  is_payable is true ONLY if this page itself asks for payment for the goods or services it lists.
- page_role: "first" (has the header, lines or totals), "continuation" (more lines or totals of an
  earlier page of the SAME document) or "other".
- supplier_* = the company that ISSUED the document. buyer_* = the company being billed.
- invoice_number: the number printed next to the label Invoice No. / Rechnung Nr. / N\u00famero / Factura / Fatura.
  If that field is empty, blanked out or unreadable, return "". Never use a document-type or copy code such as
  "ZF1", "Original", "Duplicate" or "Copy", and never a customer number or a page number.
- currency: the ISO code if printed (EUR, USD, ZAR ...), otherwise the symbol or currency word exactly as printed
  (\u20ac, R, BAHT, \u0e1a\u0e32\u0e17). Look in the column headers, the totals area, the footer and the bank details.
- payment_terms: the printed payment-term text (for example "Net 30", "zahlbar innerhalb von 10 Tagen").
- line_items: ONLY rows of the invoiced line table. Do NOT list "Subtotal", "Sales Tax", "Total", "Balance
  Due" or similar summary rows as line items, even when they sit in the description column. Copy quantity,
  unit price and the row amount independently; leave quantity and unit_price "" when the row prints only an
  amount. discount_percentage = a discount PERCENT printed on the row; discount = a discount AMOUNT printed on the
  row. If one promotional discount is printed on the row as both a percent and an amount, copy both as printed.
  line_tax_rate / line_tax_amount = tax printed ON THAT ROW (a rate or tax column), else "".
- header_discount: a discount printed ONLY in the totals area. If the same discount is already printed on the
  line rows, leave header_discount "".
- fees_or_other_charges: ONLY separate surcharges printed outside the line table and outside the tax
  summary (for example a "management fee", a fuel surcharge, an excise/IEC total, a deposit). Never repeat a
  line item, a tax or a total here.
- tax_lines: each tax in the tax summary, one entry per printed tax (levies too). rate = the percentage only
  (e.g. "15%"). base = the amount printed as its base, if any. amount = the printed tax amount.
  level = "line" if taxes are printed per row, otherwise "header".
- withholding_tax: tax that is DEDUCTED from the payment (e.g. "withholding tax 3%"), else empty.
- amounts_credited_or_prepaid: amounts subtracted for a prepayment, credit or "less amount credited".
- total_printed: the grand total BEFORE withholding, credits or prepayments. If the page prints no grand total,
  use the last total it prints (for example "Sub-total incl. VAT"), never a figure you computed.
- total_tax_printed: ONLY the document's explicitly printed/declared TOTAL TAX amount (for example "Total VAT",
  "Tax Total", "Total Tax"). Do not calculate it by adding tax lines. If no total-tax figure is explicitly printed,
  return "". A tax line amount is not automatically the total tax.
- payment_due: the final amount the buyer must pay ("amount due", "total payment", "balance due") if that is
  a separate printed figure, else "".
Return ONLY the JSON object."""

S = {"type": "string"}


def _obj(**props):
    return {"type": "object", "properties": props, "required": list(props)}


SCHEMA = _obj(
    document_type={"type": "string", "enum": ["invoice", "credit_note", "quote", "reminder", "statement",
                                              "purchase_order", "remittance", "cover_page", "other"]},
    is_payable={"type": "boolean"},
    page_role={"type": "string", "enum": ["first", "continuation", "other"]},
    supplier_name=S, supplier_address=S, supplier_tax_id=S, supplier_iban=S,
    buyer_name=S, buyer_address=S,
    po_number=S, currency=S, invoice_number=S, invoice_date=S, due_date=S, payment_terms=S,
    subtotal=S, header_discount=S, freight=S, insurance=S,
    fees_or_other_charges={"type": "array", "items": _obj(label=S, amount=S)},
    tax_lines={"type": "array", "items": _obj(label=S, rate=S, base=S, amount=S,
                                              level={"type": "string", "enum": ["line", "header"]})},
    withholding_tax=_obj(label=S, rate=S, amount=S),
    amounts_credited_or_prepaid={"type": "array", "items": _obj(label=S, amount=S)},
    total_printed=S, total_tax_printed=S, payment_due=S,
    line_items={"type": "array", "items": _obj(description=S, uom=S, quantity=S, unit_price=S,
                                               discount=S, discount_percentage=S, total=S,
                                               line_tax_rate=S, line_tax_amount=S)},
)

HEADER_KEYS = ["document_type", "supplier_name", "supplier_address", "supplier_tax_id", "supplier_iban",
               "buyer_name", "buyer_address", "po_number", "currency", "invoice_number", "invoice_date",
               "due_date", "payment_terms"]
TOTAL_KEYS = ["subtotal", "header_discount", "freight", "insurance", "fees_or_other_charges", "tax_lines",
              "withholding_tax", "amounts_credited_or_prepaid", "total_printed", "total_tax_printed", "payment_due"]
NON_PAYABLE = {"reminder", "statement", "purchase_order", "remittance", "cover_page", "other"}
# keys whose strings are text, not amounts (skipped by decimal inference and grounding)
TEXT_KEYS = {"description", "label", "invoice_date", "due_date", "invoice_number", "document_type", "currency",
             "rate", "supplier_name", "supplier_tax_id", "supplier_address", "supplier_iban", "buyer_name",
             "buyer_address", "po_number", "page_role", "level", "line_tax_rate", "discount_percentage",
             "uom", "payment_terms"}


def skeleton(sch):
    t = sch.get("type")
    if t == "object":
        return {k: skeleton(v) for k, v in sch["properties"].items()}
    if t == "array":
        return [skeleton(sch["items"])]
    if t == "boolean":
        return False
    return "|".join(sch["enum"]) if "enum" in sch else ""


# ====================================================================== readers
def ollama_ready(model):
    try:
        tags = requests.get(f"{OLLAMA}/api/tags", timeout=5).json().get("models", [])
    except Exception:
        return False
    names = {m["name"] for m in tags}
    return model in names or f"{model}:latest" in names


def call_ollama(model, prompt, png, schema=None, num_ctx=12288, num_predict=3500):
    msg = {"role": "user", "content": prompt}
    if png:
        msg["images"] = [base64.b64encode(png).decode()]
    body = {"model": model, "stream": False, "messages": [msg], "keep_alive": "30m", "think": False,
            "options": {"temperature": 0, "num_ctx": num_ctx, "num_predict": num_predict}}
    if schema:
        body["format"] = schema
    for _ in range(3):                                    # degrade: drop think, then schema -> plain json
        r = requests.post(f"{OLLAMA}/api/chat", json=body, timeout=3600)
        if r.status_code != 400:
            break
        if "think" in body:
            body.pop("think")
        elif schema and body.get("format") != "json":
            body["format"] = "json"
        else:
            break
    r.raise_for_status()
    return r.json()["message"]["content"]


def _strict_output_schema(schema):
    """Make the extraction schema acceptable to Anthropic structured outputs."""
    if isinstance(schema, dict):
        out = {k: _strict_output_schema(v) for k, v in schema.items()}
        if out.get("type") == "object":
            out["additionalProperties"] = False
        return out
    if isinstance(schema, list):
        return [_strict_output_schema(x) for x in schema]
    return schema


_NO_TEMP = set()


def call_anthropic(prompt, png, model=None, budget=None):
    """Anthropic Messages API using structured JSON output.

    Claude Sonnet 5.5 explicitly rejects forced tool_choice=tool/any. Structured outputs
    are the supported way to get schema-valid JSON from the model.
    """
    model = model or DEFAULT_HOSTED["anthropic"]
    if budget is not None and SPEND["usd"] + 0.03 > budget:
        raise BudgetExceeded(f"budget ${budget:.2f} reached (spent ${SPEND['usd']:.2f}); raise --budget to continue")

    schema = _strict_output_schema(SCHEMA)
    body = {
        "model": model,
        "max_tokens": 12000,
        "output_config": {
            "effort": "high",
            "format": {"type": "json_schema", "schema": schema},
        },
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": base64.b64encode(png).decode()}},
            {"type": "text", "text": prompt + "\n\nThink carefully through the page before producing the final JSON. Return only the structured record."}
        ]}]
    }
    headers = {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    last = ""
    for attempt in range(7):
        try:
            r = requests.post("https://api.anthropic.com/v1/messages", json=body, headers=headers, timeout=300)
        except requests.RequestException as e:
            last = str(e); time.sleep(4 * (attempt + 1)); continue
        if r.status_code == 200:
            j = r.json()
            u = j.get("usage") or {}
            ledger_add(model, int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0)))
            if j.get("stop_reason") in ("max_tokens", "model_context_window_exceeded"):
                raise RuntimeError(f"reply truncated ({j.get('stop_reason')})")
            text = "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")
            if not text.strip():
                raise RuntimeError("Anthropic returned no JSON text")
            return text

        txt = r.text or ""
        low = txt.lower()
        last = f"HTTP {r.status_code}: {txt[:500]}"
        if "credit balance" in low or "reached your specified" in low or "enforced_spend_limit_reached" in low:
            raise BudgetExceeded(last)
        if r.status_code in (401, 403):
            raise SystemExit(f"\nAnthropic rejected the key (HTTP {r.status_code}). Check ANTHROPIC_API_KEY in .env "
                             "and that the account has credit (Console > Billing).")
        if r.status_code in (429, 500, 502, 503, 529):
            wait = float((getattr(r, "headers", None) or {}).get("retry-after", 0) or 0)
            time.sleep(min(90, max(wait, 5 * (attempt + 1)))); continue
        # Structured-output/schema errors are deterministic; make one diagnostic retry without effort only.
        if r.status_code == 400 and "output_config" in low and attempt == 0:
            body["output_config"].pop("effort", None)
            continue
        break
    raise RuntimeError(last or "Anthropic call failed")


# ---- Gemini (free tier friendly) -------------------------------------------------------------
_LAST_CALL = [0.0]
GEM_SCHEMA = None


def _gem_schema(s):
    """Our JSON schema -> Gemini responseSchema (uppercase types, fixed key order, all keys required)."""
    t = s["type"].upper()
    o = {"type": t}
    if "enum" in s:
        o["enum"] = s["enum"]
    if t == "OBJECT":
        o["properties"] = {k: _gem_schema(v) for k, v in s["properties"].items()}
        o["required"] = list(s["properties"])
        o["propertyOrdering"] = list(s["properties"])
    elif t == "ARRAY":
        o["items"] = _gem_schema(s["items"])
    return o


def call_gemini(prompt, png, rpm=None, model=None):
    """Schema-constrained JSON, thinking off, throttled below the per-minute limit, retries on 429/5xx.
    A daily-quota 429 stops the run with a clear message (finished pages stay cached: re-run later)."""
    global GEM_SCHEMA
    GEM_SCHEMA = GEM_SCHEMA or _gem_schema(SCHEMA)
    model = model or os.environ.get("BP_HOSTED_MODEL", "gemini-2.5-flash")
    rpm = rpm or float(os.environ.get("BP_RPM", "8"))
    gen = {"temperature": 0, "responseMimeType": "application/json", "responseSchema": GEM_SCHEMA,
           "maxOutputTokens": 8192}
    if model.startswith("gemini-2.5-flash"):
        gen["thinkingConfig"] = {"thinkingBudget": 0}          # extraction, not reasoning: faster + cheaper
    body = {"contents": [{"parts": [{"text": prompt},
                                    {"inline_data": {"mime_type": "image/png",
                                                     "data": base64.b64encode(png).decode()}}]}],
            "generationConfig": gen}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    last_err = ""
    for attempt in range(6):
        wait = 60.0 / rpm - (time.time() - _LAST_CALL[0])
        if wait > 0:
            time.sleep(wait)
        _LAST_CALL[0] = time.time()
        try:
            r = requests.post(url, json=body, timeout=300, headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]})
        except requests.RequestException as e:
            last_err = str(e); time.sleep(5 * (attempt + 1)); continue
        if r.status_code == 200:
            j = r.json()
            cands = j.get("candidates") or []
            if not cands or "content" not in cands[0]:
                raise RuntimeError(f"Gemini returned no content: {str(j)[:300]}")
            parts = cands[0]["content"].get("parts", [])
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        last_err = f"HTTP {r.status_code}: {r.text[:300]}"
        if r.status_code == 400 and "responseSchema" in r.text and "responseSchema" in gen:
            gen.pop("responseSchema")                           # schema rejected: fall back to plain JSON mode
            body["contents"][0]["parts"][0]["text"] = prompt + "\nJSON keys (exact): " + json.dumps(skeleton(SCHEMA))
            continue
        if r.status_code == 429:
            if "PerDay" in r.text or "per day" in r.text.lower():
                raise SystemExit("\nGemini DAILY free quota is used up. Finished pages are cached: run the same "
                                 "command again tomorrow (or set BP_HOSTED_MODEL to another Flash model).")
            time.sleep(min(65, 15 * (attempt + 1))); continue
        if r.status_code >= 500:
            time.sleep(5 * (attempt + 1)); continue
        break                                                   # 400/401/403/404: retrying will not help
    raise RuntimeError(last_err or "Gemini call failed")


def list_gemini_models():
    if not os.environ.get("GEMINI_API_KEY"):
        sys.exit("GEMINI_API_KEY not set (put it in .env or the environment).")
    r = requests.get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                     headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=30)
    r.raise_for_status()
    for m in r.json().get("models", []):
        if "generateContent" in m.get("supportedGenerationMethods", []):
            print(m["name"].replace("models/", ""))


def resolve_backend(a):
    b = a.backend
    if b == "auto":                                    # best available: a hosted key first, then a local model
        if os.environ.get("ANTHROPIC_API_KEY"):
            return "anthropic"
        if os.environ.get("GEMINI_API_KEY"):
            return "gemini"
        if ollama_ready(a.model):
            return "ollama"
        return "none"
    if b == "ollama" and not ollama_ready(a.model):
        print(f"  [!] Ollama model '{a.model}' not available (is Ollama running? `ollama pull {a.model}`)")
        return "none"
    if b == "anthropic" and not os.environ.get("ANTHROPIC_API_KEY"):
        print("  [!] ANTHROPIC_API_KEY not set (put it in .env or the environment)"); return "none"
    if b == "gemini" and not os.environ.get("GEMINI_API_KEY"):
        print("  [!] GEMINI_API_KEY not set (put it in .env or the environment)"); return "none"
    return b


def hosted_model(a, repair=False):
    """Model id for the hosted reader. BP_HOSTED_MODEL is honoured only if it belongs to the active backend."""
    if repair and getattr(a, "repair_model", None):
        return a.repair_model
    if getattr(a, "hosted_model", None):
        return a.hosted_model
    env = os.environ.get("BP_HOSTED_MODEL", "")
    want = {"anthropic": "claude", "gemini": "gemini"}.get(a.backend_resolved, "\0")
    return env if env.lower().startswith(want) else DEFAULT_HOSTED.get(a.backend_resolved, "")


def call_reader(a, prompt, png, model=None):
    b = a.backend_resolved
    if b == "ollama":
        return call_ollama(a.model, prompt, png, SCHEMA)
    model = model or hosted_model(a)
    if b == "anthropic":
        return call_anthropic(prompt, png, model, getattr(a, "budget", None))
    if b == "gemini":
        return call_gemini(prompt, png, a.rpm, model)
    raise RuntimeError("no reader available")


def parse_json(txt):
    try:
        d = json.loads(txt)
        return (d, None) if isinstance(d, dict) else (None, "JSON is not an object")
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", txt or "", re.S)
        try:
            return json.loads(m.group(0)), None
        except Exception:
            return None, "invalid JSON"


_PADDLE, _PADDLE_WARNED = {}, False


def paddle_text(png, langs):
    """Optional independent read (PaddleOCR 2.x/3.x, local) used ONLY for the grounding check."""
    global _PADDLE_WARNED
    try:
        from paddleocr import PaddleOCR
    except Exception as e:
        if not _PADDLE_WARNED:
            print(f"  [paddleocr not usable: {e}]"); _PADDLE_WARNED = True
        return ""
    out = []
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(png); path = f.name
    try:
        for lang in langs:
            eng = _PADDLE.setdefault(lang, PaddleOCR(lang=lang))
            if hasattr(eng, "predict"):
                for r in eng.predict(path):
                    try: out += list(r["rec_texts"])
                    except Exception: out += list(r["res"]["rec_texts"])
            else:
                for pg in eng.ocr(path, cls=True) or []:
                    out += [ln[1][0] for ln in pg or []]
    except Exception as e:
        if not _PADDLE_WARNED:
            print(f"  [paddleocr failed: {type(e).__name__}: {e}]"); _PADDLE_WARNED = True
    finally:
        try: os.unlink(path)
        except Exception: pass
    return "\n".join(out)


def render(page, max_side):
    z = max_side / max(page.rect.width, page.rect.height)
    return page.get_pixmap(matrix=fitz.Matrix(z, z)).tobytes("png")


def text_layer(page):
    t = page.get_text().strip()
    return t if len(t) > 30 else ""


# ====================================================================== numbers
THAI_DIGITS = str.maketrans("\u0e50\u0e51\u0e52\u0e53\u0e54\u0e55\u0e56\u0e57\u0e58\u0e59", "0123456789")


def parse_num(s, dec="."):
    """Parse a number as PRINTED on the page (dec = the document's decimal mark)."""
    if s is None or str(s).strip() == "":
        return None
    s = str(s).translate(THAI_DIGITS).replace("\u2212", "-").strip()
    neg = s.startswith("(") or s.startswith("-") or s.endswith("-") or s.upper().endswith("CR")
    s = re.sub(r"[^\d.,]", "", s)
    if not re.search(r"\d", s):
        return None
    s = s.replace(".", "").replace(",", ".") if dec == "," else s.replace(",", "")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def D(s):
    """Parse a string that is ALREADY dot-decimal (output of to_dot). Never use parse_num(.., dec) on those."""
    return parse_num(s, ".")


def close(a, b, tol=0.02):
    return a is not None and b is not None and abs(a - b) <= tol + 0.0005 * abs(b)


def to_dot(s, dec, keep_sign=True):
    """printed string -> dot-decimal string keeping the printed decimals ('73,00' -> '73.00')."""
    if s is None:
        return ""
    t = str(s).translate(THAI_DIGITS).replace("\u2212", "-").strip()
    if not re.search(r"\d", t):
        return ""
    neg = t.startswith("(") or t.startswith("-") or t.endswith("-") or t.upper().endswith("CR")
    t = re.sub(r"[^\d.,]", "", t)
    d, th = (",", ".") if dec == "," else (".", ",")
    ip, fp = t.rsplit(d, 1) if d in t else (t, "")
    ip = ip.replace(th, "").replace(d, "") or "0"
    return ("-" if neg and keep_sign else "") + ip + ("." + fp if fp else "")


def as_list(x):
    return [i for i in (x or []) if isinstance(i, dict)]


def nonempty(x):
    if isinstance(x, dict):
        return any(nonempty(v) for v in x.values())
    if isinstance(x, list):
        return any(nonempty(v) for v in x)
    return bool(str(x).strip()) if x not in (None, False) else False


def numeric_strings(d):
    out = []
    def walk(x, key=""):
        if isinstance(x, dict):
            for k, v in x.items(): walk(v, k)
        elif isinstance(x, list):
            for v in x: walk(v, key)
        elif isinstance(x, str) and key not in TEXT_KEYS and re.search(r"\d", x):
            out.append(x.translate(THAI_DIGITS))
    walk(d)
    return out


def decimal_votes(strings):
    votes = {".": 0.0, ",": 0.0}
    for s in strings:
        t = re.sub(r"[^\d.,]", "", s)
        if "." in t and "," in t:
            votes[t[max(t.rfind("."), t.rfind(","))]] += 2
            continue
        sep = "." if "." in t else ("," if "," in t else None)
        if not sep:
            continue
        other = "," if sep == "." else "."
        if t.count(sep) > 1:
            votes[other] += 1
        elif len(t.split(sep)[1]) == 3:
            votes[other] += 0.5
        else:
            votes[sep] += 1
    return votes


def _lines_ok(data, dec):
    ok = tot = 0
    for l in as_list(data.get("line_items")):
        q, p, t = (parse_num(l.get(k), dec) for k in ("quantity", "unit_price", "total"))
        if None not in (q, p, t):
            tot += 1
            ok += close(q * p, t)
    return ok, tot


def infer_decimal(data):
    """Decide the decimal mark IN CODE: vote on the printed strings, confirm with arithmetic."""
    score = decimal_votes(numeric_strings(data))
    for sep in (".", ","):
        score[sep] += 3 * _lines_ok(data, sep)[0]
        lt = [parse_num(l.get("total"), sep) for l in as_list(data.get("line_items"))]
        st = parse_num(data.get("subtotal"), sep)
        if lt and None not in lt and st is not None and close(sum(lt), st):
            score[sep] += 3
    return "," if score[","] > score["."] else "."


# ====================================================================== dates
def _strip(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).lower()


MONTHP = {"jan": 1, "ene": 1, "gen": 1, "feb": 2, "fev": 2, "mar": 3, "mrt": 3, "apr": 4, "abr": 4, "avr": 4,
          "may": 5, "mai": 5, "mei": 5, "mag": 5, "jun": 6, "giu": 6, "jul": 7, "lug": 7, "aug": 8, "ago": 8,
          "aou": 8, "sep": 9, "set": 9, "oct": 10, "okt": 10, "out": 10, "ott": 10, "nov": 11, "dec": 12,
          "dez": 12, "dic": 12}
EN3 = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
_TH = ["\u0e21\u0e01\u0e23\u0e32\u0e04\u0e21 \u0e21.\u0e04.", "\u0e01\u0e38\u0e21\u0e20\u0e32\u0e1e\u0e31\u0e19\u0e18\u0e4c \u0e01.\u0e1e.",
       "\u0e21\u0e35\u0e19\u0e32\u0e04\u0e21 \u0e21\u0e35.\u0e04.", "\u0e40\u0e21\u0e29\u0e32\u0e22\u0e19 \u0e40\u0e21.\u0e22.",
       "\u0e1e\u0e24\u0e29\u0e20\u0e32\u0e04\u0e21 \u0e1e.\u0e04.", "\u0e21\u0e34\u0e16\u0e38\u0e19\u0e32\u0e22\u0e19 \u0e21\u0e34.\u0e22.",
       "\u0e01\u0e23\u0e01\u0e0e\u0e32\u0e04\u0e21 \u0e01.\u0e04.", "\u0e2a\u0e34\u0e07\u0e2b\u0e32\u0e04\u0e21 \u0e2a.\u0e04.",
       "\u0e01\u0e31\u0e19\u0e22\u0e32\u0e22\u0e19 \u0e01.\u0e22.", "\u0e15\u0e38\u0e25\u0e32\u0e04\u0e21 \u0e15.\u0e04.",
       "\u0e1e\u0e24\u0e28\u0e08\u0e34\u0e01\u0e32\u0e22\u0e19 \u0e1e.\u0e22.", "\u0e18\u0e31\u0e19\u0e27\u0e32\u0e04\u0e21 \u0e18.\u0e04."]
THAI_MONTHS = {n: i + 1 for i, names in enumerate(_TH) for n in names.split()}


def month_of(word):
    w = _strip(word)
    if w.startswith("juil"): return 7
    if w.startswith("juin"): return 6
    return MONTHP.get(w[:3])


def date_candidates(s):
    """-> (list of ISO dates, note). 0 = unparsed, 1 = certain, 2 = day/month order ambiguous."""
    if not s:
        return [], ""
    s = s.translate(THAI_DIGITS).strip()
    for k in sorted(THAI_MONTHS, key=len, reverse=True):
        s = s.replace(k, f" {EN3[THAI_MONTHS[k] - 1]} ")
    trip = []
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?[\s.\-/]*([A-Za-z\u00C0-\u024F]{3,})\.?[\s.,\-/]*(\d{2,4})\b", s)
    m2 = re.search(r"([A-Za-z\u00C0-\u024F]{3,})\.?\s*(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", s)
    if m and month_of(m.group(2)):
        trip = [(m.group(3), month_of(m.group(2)), int(m.group(1)))]
    elif m2 and month_of(m2.group(1)):
        trip = [(m2.group(3), month_of(m2.group(1)), int(m2.group(2)))]
    else:
        n = re.search(r"(\d{1,4})[./\-](\d{1,2})[./\-](\d{1,4})", s)
        if not n:
            return [], "unparsed date"
        a, b, c = n.groups()
        if len(a) == 4:
            trip = [(a, int(b), int(c))]
        else:
            x, z = int(a), int(b)
            if x > 12: trip = [(c, z, x)]
            elif z > 12: trip = [(c, x, z)]
            elif x == z: trip = [(c, x, z)]
            else: trip = [(c, z, x), (c, x, z)]              # d/m/y first, then m/d/y
    out, note = [], ""
    for y, mo, d in trip:
        y = int(y) + (2000 if len(str(y)) == 2 else 0)
        if 2400 < y < 2700:
            y -= 543; note = "Buddhist-era year converted"
        try:
            out.append(date(y, mo, d).isoformat())
        except ValueError:
            pass
    return out, note if len(out) == 1 else ("ambiguous day/month" if len(out) > 1 else "unparsed date")


def norm_date(s):
    c, note = date_candidates(s)
    return (c[0] if len(c) == 1 else None), note


def resolve_dates(inv_s, due_s, term_days=None):
    """Ambiguous d/m vs m/d is settled ONLY by printed facts: due date and payment terms. Else left blank."""
    ci, ni = date_candidates(inv_s); cd, nd = date_candidates(due_s)
    notes = [n for n in (ni, nd) if n and n not in ("ambiguous day/month",)]
    if len(ci) <= 1 and len(cd) <= 1:
        return (ci[0] if ci else ""), (cd[0] if cd else ""), notes
    combos = [(i, d) for i, d in product(ci or [None], cd or [None])
              if i is None or d is None or 0 <= (date.fromisoformat(d) - date.fromisoformat(i)).days <= 200]
    if term_days is not None:
        exact = [(i, d) for i, d in combos if i and d and (date.fromisoformat(d) - date.fromisoformat(i)).days == term_days]
        if len(exact) == 1:
            combos = exact
    if len(combos) == 1 and combos[0][0] is not None and combos[0][1] is not None:
        notes.append("day/month order settled from due date / payment terms")
        return combos[0][0], combos[0][1], notes
    if len(ci) == 1 and len(cd) > 1:
        ok = [d for d in cd if 0 <= (date.fromisoformat(d) - date.fromisoformat(ci[0])).days <= 200]
        if len(ok) == 1:
            return ci[0], ok[0], notes + ["due date order settled from invoice date"]
    notes.append("ambiguous day/month order: dates left blank (no printed fact settles it)")
    return (ci[0] if len(ci) == 1 else ""), (cd[0] if len(cd) == 1 else ""), notes


# ====================================================================== sanitise obvious structural slips
RATE_OK = re.compile(r"^\s*\d{1,2}([.,]\d{1,3})?\s*%?\s*$")
PCT_RE = re.compile(r"(\d{1,2}(?:[.,]\d{1,3})?)\s*%")
DATEISH = re.compile(r"^\s*\d{1,2}[./\-]\d{1,2}[./\-]\d{2,4}\s*$")
TOTAL_WORD = re.compile(r"sub\s*-?\s*total|total|gross|amount due|balance|summe|gesamt|zwischensumme|betrag", re.I)
TAX_WORD = re.compile(r"vat|tax|mwst|ust|iva|gst|levy|nhil|getfund|covid|moms|steuer", re.I)
SUMMARY_ROW = re.compile(r"^\s*(sub\s*-?\s*total|total|invoice total|balance due|amount due|grand total|"
                         r"sales tax|tax|vat|zwischensumme|gesamt|summe)\b", re.I)


def similar(a, b):
    a, b = (a or "").lower().strip(), (b or "").lower().strip()
    return bool(a and b) and (a in b or b in a or SequenceMatcher(None, a, b).ratio() > 0.6)


def clean_rate(rate, label=""):
    r = (rate or "").strip()
    if r and RATE_OK.match(r):
        return r
    for s in (r, label or ""):
        m = PCT_RE.search(s)
        if m:
            return m.group(1) + "%"
    return ""


def sanitise(data, dec):
    """Remove duplicates / impossible entries using ONLY printed facts. Returns notes."""
    notes, P = [], (lambda v: parse_num(v, dec))
    taxes = as_list(data.get("tax_lines"))
    ref_totals = [x for x in (P(data.get("subtotal")), P(data.get("total_printed")), P(data.get("payment_due"))) if x]
    tax_amts = [x for x in (P(t.get("amount")) for t in taxes) if x]

    lines = []
    for l in as_list(data.get("line_items")):
        if not any(str(l.get(k) or "").strip() for k in l):
            continue
        t = P(l.get("total"))
        if SUMMARY_ROW.match(l.get("description") or "") and t is not None and \
                any(close(t, x) for x in ref_totals + tax_amts):
            notes.append(f"dropped summary row listed as a line item: {l.get('description')!r} {l.get('total')}")
            continue
        if DATEISH.match(str(l.get("unit_price") or "")):
            notes.append(f"line unit_price looked like a date, blanked: {l['unit_price']}")
            l["unit_price"] = ""
        l["line_tax_rate"] = clean_rate(l.get("line_tax_rate"))
        lines.append(l)
    data["line_items"] = lines

    kept = []
    for f in as_list(data.get("fees_or_other_charges")):
        a, lab = P(f.get("amount")), f.get("label") or ""
        dup_line = a is not None and any(close(a, P(l.get("total"))) and similar(lab, l.get("description")) for l in lines)
        dup_tax = a is not None and any(close(a, P(t.get("amount"))) and (similar(lab, t.get("label")) or TAX_WORD.search(lab))
                                        for t in taxes)
        is_total = a not in (None, 0) and bool(TOTAL_WORD.search(lab)) and any(close(a, x) for x in ref_totals)
        if dup_line or dup_tax or is_total:
            notes.append(f"dropped fee that repeats another figure: {lab!r} {f.get('amount')}")
        else:
            kept.append(f)
    data["fees_or_other_charges"] = kept

    kept = []
    for t in taxes:
        a = P(t.get("amount"))
        if a not in (None, 0) and any(close(a, x) for x in ref_totals) and not TAX_WORD.search(t.get("label") or ""):
            notes.append(f"dropped 'tax' equal to a total: {t.get('label')!r} {t.get('amount')}")
            continue
        new = clean_rate(t.get("rate"), t.get("label"))
        if (t.get("rate") or "").strip() != new:
            notes.append(f"tax rate {t.get('rate')!r} -> {new!r} (percentage taken from printed text)" if new
                         else f"tax rate not a percentage, blanked: {t.get('rate')!r}")
        t["rate"] = new
        kept.append(t)
    data["tax_lines"] = kept
    return notes


# ====================================================================== master data
LEGAL = {"gmbh", "ou", "oy", "ltd", "llc", "inc", "sdn", "bhd", "co", "the", "limited", "ag", "sa", "bv", "as",
         "ab", "pty", "plc", "lda"}
COUNTRY_WORDS = {"germany": "DE", "deutschland": "DE", "estonia": "EE", "eesti": "EE", "south africa": "ZA",
                 "ghana": "GH", "malaysia": "MY", "thailand": "TH", "singapore": "SG", "united kingdom": "GB",
                 "england": "GB", "kenya": "KE", "poland": "PL", "polska": "PL", "portugal": "PT", "romania": "RO",
                 "sweden": "SE", "sverige": "SE", "denmark": "DK", "danmark": "DK", "switzerland": "CH",
                 "schweiz": "CH", "canada": "CA", "united states": "US", "usa": "US", "vietnam": "VN",
                 "viet nam": "VN"}
CUR_COUNTRY = {"ZAR": "ZA", "THB": "TH", "GHS": "GH", "KES": "KE", "MYR": "MY", "PLN": "PL", "GBP": "GB",
               "CHF": "CH", "SEK": "SE", "DKK": "DK", "RON": "RO", "VND": "VN", "SGD": "SG", "CAD": "CA"}
CUR = {"\u20ac": "EUR", "\u00a3": "GBP", "\u20b9": "INR", "RS": "INR", "R": "ZAR", "\u0e3f": "THB", "RM": "MYR",
       "\u00a5": "JPY", "Z\u0141": "PLN", "ZL": "PLN", "GH\u20b5": "GHS", "\u20b5": "GHS"}
CUR_WORDS = {"BAHT": "THB", "RAND": "ZAR", "EURO": "EUR", "EUROS": "EUR", "CEDI": "GHS", "CEDIS": "GHS",
             "RINGGIT": "MYR", "ZLOTY": "PLN", "SHILLING": "KES", "SHILLINGS": "KES"}
DOLLAR = {"CA": "CAD", "SG": "SGD", "US": "USD"}
RC_RE = re.compile(r"reverse|autoliquid|steuerschuld|13b|\brc\b", re.I)
GENERIC = {"vat", "tax", "ghana", "german", "germany", "levy", "estonian", "thailand", "uk", "kenya", "poland",
           "portugal", "romania", "sweden", "denmark", "switzerland", "canada", "malaysia", "singapore", "vietnam",
           "south", "africa", "denmark", "exempt", "rate", "code"}


def norm_name(s):
    s = _strip(s or "")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", s)).strip()


def alnum_up(s):
    return re.sub(r"[^A-Za-z0-9]", "", s or "").upper()


def norm_currency(c, country=""):
    """ISO code from what the page prints: 'EUR', '\u20ac', 'R', 'BAHT', '\u0e1a\u0e32\u0e17 / BAHT', 'Euro' ... else ''."""
    raw = (c or "").strip()
    if "\u0e1a\u0e32\u0e17" in raw:                      # Thai word for baht
        return "THB"
    for tok in re.findall(r"[A-Za-z]+", raw):
        if tok.upper() in CUR_WORDS:
            return CUR_WORDS[tok.upper()]
        if re.fullmatch(r"[A-Za-z]{3}", tok):
            return tok.upper()
    letters = re.sub(r"[\d\s.,]", "", raw)
    u = letters.upper()
    if u in ("$", "US$"):
        return DOLLAR.get(country, "USD")
    return CUR.get(u) or CUR.get(letters) or ""


class Master:
    def __init__(self, kit):
        md = Path(kit) / "master_data"
        ld = lambda n: json.loads((md / n).read_text(encoding="utf-8"))
        self.sup = ld("suppliers.json")["suppliers"]
        self.by_vat, self.by_iban, self.by_name, self.tok = {}, {}, {}, {}
        for s in self.sup:
            if s.get("vat_id"): self.by_vat[alnum_up(s["vat_id"])] = s
            if s.get("bank_iban"): self.by_iban[alnum_up(s["bank_iban"])] = s
            n = norm_name(s["name"]); self.by_name[n] = s
            for t in set(n.split()) - LEGAL:
                self.tok.setdefault(t, []).append(s)
        self.taxes = ld("tax_master.json")["taxes"]
        self.tax_idx = {}
        for t in self.taxes:
            self.tax_idx.setdefault((t["country"], round(float(t["rate"]), 3)), []).append(t)
        self.tax_countries = {t["country"] for t in self.taxes}
        self.terms = ld("payment_terms.json")["payment_terms"]
        self.pos = {alnum_up(p["po_number"]): p for p in ld("po_master.json")["purchase_orders"]}
        self.companies = ld("chart_of_books.json")["companies"]

    # ---- supplier: VAT id -> IBAN -> exact name -> strict fuzzy (unique, >=0.92)
    def supplier(self, name, vat, iban):
        for tok in re.split(r"[\s:]+", vat or ""):
            if tok and alnum_up(tok) in self.by_vat:
                return self.by_vat[alnum_up(tok)]
        if alnum_up(iban) and alnum_up(iban) in self.by_iban:
            return self.by_iban[alnum_up(iban)]
        n = norm_name(name)
        if not n:
            return None
        if n in self.by_name:
            return self.by_name[n]
        cands = {id(s): s for t in set(n.split()) - LEGAL for s in self.tok.get(t, [])}
        sc = sorted(((SequenceMatcher(None, n, norm_name(s["name"])).ratio(), s) for s in cands.values()),
                    key=lambda x: -x[0])
        if sc and sc[0][0] >= 0.92 and (len(sc) == 1 or sc[0][0] - sc[1][0] > 0.03):
            return sc[0][1]
        return None

    def country(self, sup, vat, address, currency):
        if sup and sup.get("country"):
            return sup["country"]
        tok = next((t for t in re.split(r"[\s:]+", vat or "") if re.search(r"\d", t)), "")
        pre = alnum_up(tok)[:2]
        if pre in self.tax_countries and re.match(r"[A-Za-z]{2}", tok):
            return pre
        al = _strip(address or "")
        for w, c in COUNTRY_WORDS.items():
            if re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", al):
                return c
        m = re.search(r",\s*([A-Za-z]{2})\s*$", (address or "").strip())
        if m and m.group(1).upper() in self.tax_countries:
            return m.group(1).upper()
        return CUR_COUNTRY.get((currency or "").upper(), "")

    # ---- tax: country + rate, then label evidence; consensus rule (blank unless ONE code fits)
    def tax_code(self, country, rate, label):
        if not country or rate is None:
            return "", ""
        lab = (label or "").lower()
        c = list(self.tax_idx.get((country, round(rate, 3)), []))
        def special_ok(t):
            n = t["name"].lower()
            if "reverse" in n: return bool(RC_RE.search(lab))
            if "self-assessed" in n or "use tax" in n: return bool(re.search(r"\buse\b|self", lab))
            if "not-subject" in n or "not subject" in n: return bool(re.search(r"not subject|nicht steuerbar|\bnp\b|nie podlega", lab))
            return True
        c = [t for t in c if special_ok(t)]
        if RC_RE.search(lab):
            c = [t for t in c if "reverse" in t["name"].lower()]
        if len(c) > 1:
            def score(t):
                toks = {w for w in re.split(r"[^a-z]+", (t["name"] + " " + t["tax_type"]).lower()) if len(w) >= 3} - GENERIC
                return sum(1 for w in toks if w in lab)
            ranked = sorted(((score(t), t) for t in c), key=lambda x: -x[0])
            if ranked[0][0] > 0 and ranked[0][0] > ranked[1][0]:
                c = [ranked[0][1]]
        codes = {t["code"] for t in c}
        return (c[0]["code"], c[0]["tax_type"]) if len(codes) == 1 else ("", "")

    # ---- payment term: text alias -> days in text -> due-invoice difference (only if unique)
    def term_days(self, text):
        t = (text or "").lower()
        if re.search(r"end of month|eom|ende des monats|fin de mois", t):
            return None
        m = re.search(r"(\d{1,3})\s*(?:days?|tage[n]?|tg\b|jours|dias|dagen)", t) or re.search(r"net\s*(\d{1,3})", t)
        return int(m.group(1)) if m else None

    def term(self, text, inv_iso, due_iso):
        t = " " + (text or "").lower() + " "
        best = None
        for p in self.terms:
            for al in p.get("text_aliases", []):
                if re.search(r"(?<![\w])" + re.escape(al.lower()) + r"(?![\w])", t):
                    if best is None or len(al) > best[0]:
                        best = (len(al), p["payment_term_id"])
        if best:
            return best[1]
        days = self.term_days(text)
        if days is None and inv_iso and due_iso:
            days = (date.fromisoformat(due_iso) - date.fromisoformat(inv_iso)).days
        if days:
            ids = [p["payment_term_id"] for p in self.terms if p["days"] == days]
            if len(ids) == 1:
                return ids[0]
        return ""

    def po(self, po_number):
        k = alnum_up(po_number)
        if not k:
            return ""
        if k in self.pos:
            return self.pos[k]["po_id"]
        hit = [p for kk, p in self.pos.items() if kk in k]
        return hit[0]["po_id"] if len(hit) == 1 else ""

    def buyer(self, name, address):
        n = norm_name(name)
        comp = self.companies[0] if len(self.companies) == 1 else None
        for c in self.companies:
            if n and norm_name(c["company_name"]) in n:
                comp = c
        out = {"company_code": comp["company_code"] if comp else "", "business_unit_code": "", "location_code": ""}
        if not comp or not n:
            return out
        for bu in comp["business_units"]:
            bn = norm_name(bu["business_unit_name"])
            if bn == n or bn in n or SequenceMatcher(None, n, bn).ratio() >= 0.88:
                out["business_unit_code"] = bu["business_unit_code"]
                locs = bu["locations"]
                if len(locs) == 1:
                    out["location_code"] = locs[0]["location_code"]
                else:
                    ad = set(norm_name(address).split())
                    ok = [l for l in locs if len(ad & set(norm_name(l["invoice_to_address"]).split())) >= 3]
                    if len(ok) == 1: out["location_code"] = ok[0]["location_code"]
                break
        return out


# ====================================================================== read pages (cached)
def read_pdf_pages(a, pdf, scale=1.0, hint="", model=None):
    doc = fitz.open(pdf)
    mname = a.model if a.backend_resolved == "ollama" else (model or hosted_model(a))
    key = hashlib.md5((PROMPT + json.dumps(SCHEMA, sort_keys=True) +
                       f"{a.max_side}|{scale}|{hint}|{a.ref}|{a.backend_resolved}|{mname}").encode()).hexdigest()[:8]
    cdir = CACHE_ROOT / f"{a.backend_resolved}_{mname.replace(':', '_').replace('/', '_')}" / key
    cdir.mkdir(parents=True, exist_ok=True)
    n = len(doc) if not a.max_pages else min(len(doc), a.max_pages)
    res = []
    for i in range(n):
        f = cdir / f"{Path(pdf).stem}_p{i + 1}.json"
        if f.exists() and not a.force:
            res.append(json.loads(f.read_text(encoding="utf-8"))); continue
        page = doc[i]
        png = render(page, int(a.max_side * scale))
        layer = text_layer(page)
        prompt = PROMPT + (("\n\n" + hint) if hint else "") + f"\n\n(This is page {i + 1} of {len(doc)}.)"
        if layer:
            prompt += ("\n\nThe page also has a machine-readable text layer (order may be wrong; may be "
                       "incomplete). Use it to confirm digits, but the image is the truth:\n" + layer[:4000])
        t0 = time.time()
        data, err = None, "no attempt"
        for attempt in range(2):                            # one retry on empty / invalid / truncated JSON
            try:
                data, err = parse_json(call_reader(a, prompt, png, mname))
            except BudgetExceeded:
                raise
            except Exception as e:
                data, err = None, f"model call failed: {e}"
            if not err:
                break
        ref = layer
        if not ref and a.ref == "paddle":
            ref = paddle_text(png, a.paddle_lang.split(","))
        rec = {"data": data, "err": err, "ref": ref, "secs": round(time.time() - t0, 1)}
        if not err:                                        # never cache failures
            f.write_text(json.dumps(rec, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"    {Path(pdf).stem} p{i + 1}/{len(doc)} {rec['secs']}s" + (f"  ERR {err}" if err else ""), flush=True)
        res.append(rec)
    return res


# ====================================================================== pages -> payables
def is_payable_page(d, a):
    t = d.get("document_type")
    if t in NON_PAYABLE:
        return False
    if t == "quote" and a.quotes == "decline":
        return False
    return bool(d.get("is_payable")) or bool(d.get("total_printed") or d.get("payment_due") or d.get("line_items"))


def merge_pages(pages):
    pages = copy.deepcopy(pages)
    m = pages[0]
    for d in pages[1:]:
        for k in HEADER_KEYS:
            if not nonempty(m.get(k)) and nonempty(d.get(k)): m[k] = d[k]
        m["line_items"] = as_list(m.get("line_items")) + as_list(d.get("line_items"))
        for k in TOTAL_KEYS:
            if nonempty(d.get(k)): m[k] = d[k]
    return m


def group_pages(recs, a):
    groups, declined, cur = [], [], None
    for i, r in enumerate(recs):
        d = r["data"]
        if d is None:
            declined.append({"doc_type": "unreadable", "reason": f"page {i + 1}: {r.get('err')}"}); continue
        if not is_payable_page(d, a):
            why = "quote/estimate (use --quotes book to book it)" if d.get("document_type") == "quote" and a.quotes == "decline" \
                else f"not a payable ({d.get('document_type')}, is_payable={d.get('is_payable')})"
            declined.append({"doc_type": d.get("document_type") or "other", "reason": f"page {i + 1}: {why}"}); continue
        num, role = (d.get("invoice_number") or "").strip(), d.get("page_role")
        if cur is None:
            new = True
        else:
            cnum = (cur[1][0].get("invoice_number") or "").strip()
            has_tot = any(nonempty(p.get("total_printed") or p.get("payment_due")) for p in cur[1])
            if role == "continuation": new = False
            elif num and cnum: new = num != cnum
            elif not num and not cnum and role == "first" and has_tot: new = True
            else: new = False
        if new:
            cur = ([i + 1], [d]); groups.append(cur)
        else:
            cur[0].append(i + 1); cur[1].append(d)
    return groups, declined


# ====================================================================== build one autodraft
FREIGHT_RE = re.compile(r"freight|shipping|delivery|carriage|fracht|versand|transport|porto|postage", re.I)
INSUR_RE = re.compile(r"insur|versicher", re.I)
EXCISE_RE = re.compile(r"excise|customs|duty|zoll|verbrauchsteuer|\biec\b|\bakts", re.I)       # IEC (PT), akts (EE)
SERVICE_RE = re.compile(r"\b(hr|hrs|hour|hours|std|stunden|day|days|tag|month|monat|service|consult|fee|labou?r|"
                        r"support|licen[cs]e|subscription|rental|rent)\b", re.I)


def erp_line_base(q, p, pct, amt):
    """The ERP's own line-base rule (erp.py): a percentage wins over an amount."""
    sub = q * p
    if pct > 0:
        return sub - sub * pct / 100.0
    if amt > 0 and q != 0:
        return (p - amt / abs(q)) * q
    return sub


def build_autodraft(m, master, a, variant="as_placed"):
    """m = merged page data -> (payable, printed owed figure as float, notes).
    variant 'as_placed': taxes stay where the document prints them (a row's own rate stays on the row).
    variant 'header'   : every printed tax is entered at the header with its PRINTED amount (used only when
                         'as_placed' does not reproduce the printed total, e.g. VAT charged on net + excise)."""
    notes = []
    dec = infer_decimal(m)
    notes += sanitise(m, dec)
    credit = m.get("document_type") == "credit_note"
    F = lambda v, sign=True: to_dot(v, dec, keep_sign=sign and not credit)    # printed -> dot string
    P = lambda v: parse_num(v, dec)                                           # printed -> float

    sup = master.supplier(m.get("supplier_name"), m.get("supplier_tax_id"), m.get("supplier_iban"))
    vat_raw = m.get("supplier_tax_id") or ""
    vat_tok = next((t for t in re.split(r"[\s:]+", vat_raw) if re.search(r"\d", t)), "")
    country = master.country(sup, vat_raw, m.get("supplier_address"), norm_currency(m.get("currency")))

    # ---- header charges
    fees = {"freight": F(m.get("freight")), "insurance": F(m.get("insurance")), "extra": [], "excise": ""}
    for f in as_list(m.get("fees_or_other_charges")):
        amt, lab = F(f.get("amount")), f.get("label") or ""
        if not amt: continue
        if FREIGHT_RE.search(lab) and not fees["freight"]: fees["freight"] = amt
        elif INSUR_RE.search(lab) and not fees["insurance"]: fees["insurance"] = amt
        elif EXCISE_RE.search(lab) and not fees["excise"]: fees["excise"] = amt
        else: fees["extra"].append(amt)

    # ---- credits / prepayments: only ever a decision, never silently applied
    cred = [c for c in as_list(m.get("amounts_credited_or_prepaid")) if F(c.get("amount"), False)]
    if cred and a.owed == "due":                    # document arithmetic in ERP vocabulary: negative header charge
        fees["extra"].append("-" + F(cred[0]["amount"], False) if len(cred) == 1 else
                             f"-{sum(abs(P(c.get('amount')) or 0) for c in cred):.2f}")
        notes.append("--owed due: printed credit/prepayment entered as a NEGATIVE extra_charges so the ERP reproduces the amount due")
    extra = ""
    if fees["extra"]:
        extra = fees["extra"][0]
        if len(fees["extra"]) > 1:
            extra = f"{sum(D(x) or 0 for x in fees['extra']):.2f}"
            notes.append(f"{len(fees['extra'])} separate charges summed into extra_charges (sum is not printed)")

    # ---- lines and line-level taxes (a row that prints its own rate/amount keeps its tax on the row)
    tl = as_list(m.get("tax_lines"))
    lines_in = as_list(m.get("line_items"))
    row_rate = [P(l["line_tax_rate"].replace("%", "")) if RATE_OK.match(l.get("line_tax_rate") or "") else None
                for l in lines_in]
    row_amt = [F(l.get("line_tax_amount"), False) for l in lines_in]                 # dot strings
    line_level = (any(r is not None for r in row_rate) or any(row_amt)) and variant == "as_placed"
    if not line_level and variant == "as_placed" and tl and sum(t.get("level") == "line" for t in tl) > len(tl) / 2:
        notes.append("reader said taxes are per line but no row prints a rate/amount: kept at header")

    def tax_obj(label, rate_s, amount_s, neg=False):
        rate = P(rate_s.replace("%", "")) if rate_s and RATE_OK.match(rate_s) else None
        code, ttype = master.tax_code(country, rate, label)
        amt = F(amount_s, sign=False)
        if amt and neg: amt = "-" + amt.lstrip("-")
        return {"tax_type": ttype or ("WHT" if neg else "VAT"), "tax_name": label or "",
                "tax_rate": F(rate_s, sign=False) if rate is not None else "", "tax_amount": amt, "tax_type_code": code}

    def row_label(rate):
        for t in tl:
            if t.get("rate") and RATE_OK.match(t["rate"]) and P(t["rate"].replace("%", "")) == rate and t.get("label"):
                return re.sub(r"^\s*(total|sum of)\s+", "", t["label"], flags=re.I)
        if len(tl) == 1 and tl[0].get("label"):
            return re.sub(r"^\s*(total|sum of)\s+", "", tl[0]["label"], flags=re.I)
        return "VAT"

    lines_out, row_tax_total, row_rates, line_disc_total = [], 0.0, set(), 0.0
    for l, r, ramt in zip(lines_in, row_rate, row_amt):
        desc, uom = l.get("description") or "", l.get("uom") or ""
        qty_s, up_s, tot_s = F(l.get("quantity")), F(l.get("unit_price")), F(l.get("total"))
        disc, discp = F(l.get("discount"), False), F(l.get("discount_percentage"), False)
        if not qty_s and not up_s and tot_s:        # row prints only an amount: implicit quantity 1
            qty_s, up_s, disc, discp = "1", tot_s, "", ""
            notes.append(f"line {desc[:30]!r}: no quantity/unit price printed; implicit quantity 1 at the printed amount")
        q_, p_ = D(qty_s) or 0.0, D(up_s) or 0.0
        if disc and discp:                          # one discount printed twice (percent + amount): the ERP uses the percent
            if close(q_ * p_ * abs(D(discp) or 0) / 100.0, abs(D(disc) or 0), 0.05):
                notes.append(f"line {desc[:30]!r}: discount printed as {discp}% and as an amount {disc}: counted once (percentage)")
                disc = ""
        line_disc_total += (q_ * p_ - erp_line_base(q_, p_, abs(D(discp) or 0), abs(D(disc) or 0)))
        itype = "FREIGHT" if FREIGHT_RE.search(desc) else ("SERVICE" if SERVICE_RE.search(desc + " " + uom) else "GOODS")
        taxes = []
        if line_level and (r is not None or ramt):
            taxes = [tax_obj(row_label(r) if r is not None else "VAT",
                             l.get("line_tax_rate") if r is not None else "", l.get("line_tax_amount"))]
            base = erp_line_base(q_, p_, abs(D(discp) or 0), abs(D(disc) or 0))
            row_tax_total += (D(ramt) if ramt else round2(base * (r or 0) / 100.0))
            if r is not None: row_rates.add(r)
        lines_out.append({"description": desc, "item_type": itype, "uom": uom, "quantity": qty_s, "unit_price": up_s,
                          "total": tot_s, "discount": disc, "discount_percentage": discp,
                          "tax_rate": "", "tax_amount": "", "taxes": taxes})

    # ---- header discount that merely restates the discounts already on the rows is counted once
    hdisc = F(m.get("header_discount"), False)
    if hdisc and line_disc_total > 0.005 and close(abs(D(hdisc) or 0), line_disc_total, 0.05):
        notes.append(f"header discount {hdisc} equals the discounts already on the lines ({line_disc_total:.2f}): counted once, on the lines")
        hdisc = ""

    # ---- header taxes (+ withholding as a negative tax). Row taxes are not repeated at the header.
    htaxes = []
    for t in tl:
        amt, rt = P(t.get("amount")), (P(t["rate"].replace("%", "")) if t.get("rate") else None)
        aggregate = line_level and ((rt is not None and rt in row_rates) or (amt is not None and close(amt, row_tax_total)))
        if aggregate:
            continue
        htaxes.append(tax_obj(t.get("label"), t.get("rate"), t.get("amount")))
    wht = m.get("withholding_tax") if isinstance(m.get("withholding_tax"), dict) else {}
    if nonempty(wht) and F(wht.get("amount"), False):
        htaxes.append(tax_obj(wht.get("label") or "Withholding tax", wht.get("rate"), wht.get("amount"), neg=True))

    # ---- what is owed (printed figure the ERP must reproduce)
    has_wht = any(t["tax_type"] == "WHT" or t["tax_amount"].startswith("-") for t in htaxes)
    if has_wht and m.get("payment_due"):
        target_s = m["payment_due"]
    elif cred and a.owed == "due" and m.get("payment_due"):
        target_s = m["payment_due"]
    else:
        target_s = m.get("total_printed") or m.get("payment_due") or ""
    if cred:
        notes.append(f"document subtracts a credit/prepayment ({[c.get('amount') for c in cred]}); policy --owed {a.owed}: "
                     f"gross_total = {'amount due' if a.owed == 'due' else 'invoice gross'}. HUMAN DECISION: the credit is settled "
                     "against another document that this page does not contain")

    # ---- dates, terms, codes
    days = master.term_days(m.get("payment_terms"))
    inv_iso, due_iso, dn = resolve_dates(m.get("invoice_date"), m.get("due_date"), days)
    notes += [f"date: {n}" for n in dn]
    # total_tax_amount is a DECLARED document field. Never synthesize it by summing component taxes:
    # the target schema requires the value to be printed on the document.
    payable = {
        "invoice_number": (m.get("invoice_number") or "").strip(), "invoice_date": inv_iso, "due_date": due_iso,
        "invoice_type": "CREDIT_MEMO" if credit else "INVOICE", "currency": norm_currency(m.get("currency"), country),
        "supplier": {"name": m.get("supplier_name") or "", "supplier_id": (sup or {}).get("supplier_id", ""),
                     "address": m.get("supplier_address") or "", "vat_id": vat_tok or vat_raw},
        "buyer": master.buyer(m.get("buyer_name"), m.get("buyer_address")),
        "payment_term_id": master.term(m.get("payment_terms"), inv_iso, due_iso),
        "po_number": m.get("po_number") or "", "po_id": master.po(m.get("po_number")),
        "gross_total": F(target_s), "subtotal": F(m.get("subtotal")),
        "total_tax_amount": F(m.get("total_tax_printed"), False),
        "discount_amount": hdisc, "freight_charges": fees["freight"],
        "insurance_charges": fees["insurance"], "extra_charges": extra, "excise_duties": fees["excise"],
        "taxes": htaxes, "line_items": lines_out,
    }
    return payable, P(target_s), notes


# ====================================================================== verification
def verify(p, target):
    r = erp_book(p)["will_book_gross"]
    want = None if target is None else round(abs(target) if p["invoice_type"] == "CREDIT_MEMO" else target, 2)
    foots = want is not None and abs(round(r, 2) - want) < 0.005
    issues = []
    for l in p["line_items"]:
        q, pr, t = D(l["quantity"]), D(l["unit_price"]), D(l["total"])
        d, dp = abs(D(l["discount"]) or 0), abs(D(l["discount_percentage"]) or 0)
        if None not in (q, pr, t):
            base = erp_line_base(q, pr, dp, d)                        # the ERP's rule: a percentage wins over an amount
            if abs(base - t) > 0.02 + 0.0005 * abs(t):
                issues.append(f"line '{l['description'][:25]}': ERP line base {base:.2f} != printed total {t:.2f}")
    return {"erp_gross": r, "target": want, "foots": bool(foots), "delta": None if want is None else round(r - want, 2),
            "line_issues": issues}


def grounding(m, ref):
    if not ref:
        return "no reference text"
    hay = re.sub(r"[^\d.,]", "", re.sub(r"\s", "", ref.translate(THAI_DIGITS)))
    strs = numeric_strings(m)
    miss = [s for s in strs if re.sub(r"[^\d.,]", "", s) not in hay]
    return f"{len(strs) - len(miss)}/{len(strs)} numbers found" + (f"; NOT FOUND: {miss[:6]}" if miss else "")


def best_for_group(pages_no, pages, master, a):
    """Merge the group's pages and build. If the ERP does not reproduce the printed total, try (1) the other fixed
    STRUCTURE (taxes at the header with printed amounts) and (2) the page range that does reconcile (detail pages
    that repeat amounts are excluded). The printed total is the independent fact that justifies any change; if nothing
    foots, the FIRST (most faithful) build is kept and flagged."""
    n = len(pages)
    ranges = [(0, n)]
    if n > 1:
        ranges += [(0, k) for k in range(n - 1, 0, -1)] + [(i, n) for i in range(1, n)] + [(i, i + 1) for i in range(n)]
    first = chosen = None
    for i, j in ranges:
        m0 = merge_pages(pages[i:j])
        res0 = None
        for variant in ("as_placed", "header"):
            if variant == "header" and not any(l["taxes"] for l in res0[1]["line_items"]):
                break                                   # nothing is placed at line level: no alternative structure
            m = copy.deepcopy(m0)
            p, target, notes = build_autodraft(m, master, a, variant)
            if variant == "header":
                notes = notes + ["taxes entered at the HEADER with their printed amounts: the line-level placement did not "
                                 "reproduce the printed total (REVIEW placement against the page)"]
            res = (m, p, verify(p, target), notes, (i, j))
            if variant == "as_placed":
                res0 = res
            first = first or res
            if res[2]["foots"]:
                chosen = res; break
        if chosen:
            break
    m, p, v, notes, (i, j) = chosen or first
    if (i, j) != (0, n):
        notes = notes + [f"pages {pages_no[i]}-{pages_no[j - 1]} of the group reconcile on their own; the other pages "
                         f"({[x for k, x in enumerate(pages_no) if not i <= k < j]}) repeat or break the arithmetic and are NOT booked: REVIEW"]
    return m, p, v, notes, [pages_no[k] for k in range(i, j)]


def analyse(recs, master, a):
    groups, declined = group_pages(recs, a)
    outs, ref = [], "\n".join(r.get("ref") or "" for r in recs)
    for pages_no, pages in groups:
        m, p, v, notes, used = best_for_group(pages_no, pages, master, a)
        for x in pages_no:
            if x not in used:
                declined.append({"doc_type": "excluded_pages", "reason": f"page {x}: grouped with invoice "
                                 f"{p['invoice_number']!r} but excluded so the payable reconciles (repeated/detail page)"})
        outs.append({"payable": p, "pages": used, "verify": v, "notes": notes, "grounded": grounding(m, ref)})
    return outs, declined


REREAD_HINT = ("IMPORTANT: a first read of this document did not reconcile. Re-read every number digit by digit "
               "(quantities, unit prices, row amounts, each tax amount, any explicitly printed TOTAL TAX, and grand total). "
               "Do not calculate TOTAL TAX by adding components; copy only what is explicitly printed.")


def process_pdf(a, pdf, master):
    if a.backend_resolved == "none":
        return [], [{"doc_type": "not_processed", "reason": "no reader available (set ANTHROPIC_API_KEY or GEMINI_API_KEY in .env, "
                     "or start Ollama with a vision model)"}], False
    recs = read_pdf_pages(a, pdf)
    outs, declined = analyse(recs, master, a)
    repaired = False
    if any(not o["verify"]["foots"] for o in outs) and not a.no_repair:
        rm = hosted_model(a, repair=True) if a.backend_resolved != "ollama" else None
        # Re-read only reasonably sized documents by default; increase --repair-max-pages if needed.
        if len(recs) <= a.repair_max_pages:
            rscale = min(1.4, 2576 / a.max_side) if (rm and highres(rm)) else 1.4
            recs2 = read_pdf_pages(a, pdf, scale=rscale, hint=REREAD_HINT, model=rm)
            outs2, declined2 = analyse(recs2, master, a)
            old_score = (sum(o["verify"]["foots"] for o in outs), -sum(abs(o["verify"]["delta"] or 0) for o in outs))
            new_score = (sum(o["verify"]["foots"] for o in outs2), -sum(abs(o["verify"]["delta"] or 0) for o in outs2))
            if new_score > old_score and len(outs2) >= len(outs):
                outs, declined, repaired = outs2, declined2, True
    return outs, declined, repaired


def write_outputs(a, name, outs, declined):
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps({"file": f"{name}.pdf", "payables": [o["payable"] for o in outs],
                                                  "declined": declined}, indent=2, ensure_ascii=False), encoding="utf-8")


# ====================================================================== self test (no model needed)
def _mock(**kw):
    base = {"document_type": "invoice", "is_payable": True, "page_role": "first", "line_items": [], "tax_lines": [],
            "fees_or_other_charges": [], "amounts_credited_or_prepaid": [], "withholding_tax": {}}
    base.update(kw); return base


class _A:                                                    # default policy object for tests
    owed, quotes = "gross", "decline"
    hosted_model = repair_model = budget = None
    max_side = 1400


def selftest(kit):
    global round2
    round2 = load_erp(kit)
    master, A = Master(kit), _A()
    run = lambda pages, a=A: analyse([{"data": d, "ref": ""} for d in pages], master, a)

    # 1 INV-01: German reverse charge -> sample autodraft shape + codes
    p = _mock(supplier_name="Phocus Direct Communication GmbH", supplier_tax_id="DE209177122", currency="EUR",
              invoice_number="265345", invoice_date="02.02.2026", due_date="12.02.2026", subtotal="438,00",
              total_printed="438,00", payment_terms="10 Tage netto", buyer_name="Bolt Holdings OU",
              tax_lines=[{"label": "zzgl. 0 % MwSt Reverse Charge", "rate": "0 %", "base": "438,00", "amount": "0,00", "level": "header"}],
              line_items=[{"description": "Projektmanagement Nachberechnung aus November", "uom": "Std", "quantity": "4", "unit_price": "73,00", "total": "292,00"},
                          {"description": "Projektmanagement Nachberechnung aus Dezember", "uom": "Std", "quantity": "2", "unit_price": "73,00", "total": "146,00"}])
    o = run([p])[0][0]; q = o["payable"]
    assert o["verify"]["foots"] and q["supplier"]["supplier_id"] == "2845695" and q["invoice_date"] == "2026-02-02"
    assert q["taxes"][0]["tax_type_code"] == "DE_000_RC" and q["payment_term_id"] == "Net_10" and q["buyer"]["business_unit_code"] == "EE004", q

    # 2 HLD-01: fee outside lines, VAT on lines+fee, withholding, Buddhist year, owed = total payment, currency word
    h = _mock(supplier_name="Some Thai Co", currency="BAHT", invoice_date="05.05.2569", subtotal="7,200.00",
              total_printed="8,397.36", payment_due="8,161.92",
              fees_or_other_charges=[{"label": "MANAGEMENT FEE 9%", "amount": "648.00"}],
              tax_lines=[{"label": "Vat 7%", "rate": "7%", "base": "7,848.00", "amount": "549.36", "level": "header"}],
              withholding_tax={"label": "Withholding tax 3%", "rate": "3%", "amount": "235.44"},
              line_items=[{"description": "Staff", "quantity": "12", "unit_price": "600.00", "total": "7,200.00"}])
    o = run([h])[0][0]; q = o["payable"]
    assert o["verify"]["foots"] and q["extra_charges"] == "648.00" and q["invoice_date"] == "2026-05-05" and q["currency"] == "THB", o
    assert q["taxes"][1]["tax_amount"] == "-235.44" and q["taxes"][1]["tax_type_code"] == "TH_WHT_003" and q["taxes"][0]["tax_type_code"] == "TH_070_VAT", q["taxes"]

    # 3 INV-04: per-row 15% column + "TOTAL VAT" summary -> tax stays ON THE LINE, summary not double counted
    i4 = _mock(currency="ZAR", invoice_date="30 Apr 2025", due_date="31 May 2025", subtotal="17,157.00",
               total_printed="19,730.55", payment_due="6,620.55",
               amounts_credited_or_prepaid=[{"label": "Less Amount Credited", "amount": "13,110.00"}],
               tax_lines=[{"label": "TOTAL VAT", "rate": "", "base": "", "amount": "2,573.55", "level": "header"}],
               line_items=[{"description": "Standard Criminal Verification", "quantity": "133.00", "unit_price": "129.00",
                            "total": "17,157.00", "line_tax_rate": "15%"}])
    o = run([i4])[0][0]; q = o["payable"]
    assert o["verify"]["foots"] and not q["taxes"] and q["line_items"][0]["taxes"][0]["tax_type_code"] == "ZAF_150_VAT", q
    assert q["gross_total"] == "19730.55" and q["invoice_date"] == "2025-04-30" and any("HUMAN DECISION" in n for n in o["notes"])
    class B(_A): owed = "due"
    o = run([i4], B())[0][0]
    assert o["verify"]["foots"] and o["payable"]["gross_total"] == "6620.55" and o["payable"]["extra_charges"] == "-13110.00", o["payable"]

    # 4 INV-35: amount-only rows, summary rows wrongly listed as lines, header sales tax w/o rate, M/D/Y date
    i35 = _mock(supplier_name="Ciox Health", currency="$", invoice_date="6/27/2018", po_number="Acme PO# 1000020040",
                subtotal="27.50", total_printed="30.25", payment_due="30.25",
                tax_lines=[{"label": "Sales Tax", "rate": "", "base": "", "amount": "2.75", "level": "header"}],
                line_items=[{"description": "Basic Fee", "total": "25.50"}, {"description": "Retrieval Fee", "total": "0.00"},
                            {"description": "Per Page Copy (Paper) 1", "quantity": "13", "unit_price": "0.00", "total": "0.00"},
                            {"description": "Electronic Data Archive Fee", "total": "2.00"},
                            {"description": "Subtotal", "total": "27.50"}, {"description": "Sales Tax", "total": "2.75"},
                            {"description": "Invoice Total", "total": "30.25"}, {"description": "Balance Due", "total": "30.25"}])
    o = run([i35])[0][0]; q = o["payable"]
    assert o["verify"]["foots"] and len(q["line_items"]) == 4 and q["invoice_date"] == "2018-06-27" and q["po_id"] == "" and q["currency"] == "USD", o

    # 5 INV-23: Ghana estimate -> declined by default; with --quotes book the levies foot and map to codes by label
    est = _mock(document_type="quote", currency="GHS", supplier_name="Kingsley Supply LIMITED", invoice_date="31 Dec 2025",
                subtotal="13,646.04", total_printed="GHS13,724.19",
                tax_lines=[{"label": "GETFund (2.5%)", "rate": "", "base": "", "amount": "8.92", "level": "header"},
                           {"label": "NHIL (2.5%)", "rate": "", "base": "", "amount": "8.92", "level": "header"},
                           {"label": "Covid Levy (1%)", "rate": "", "base": "", "amount": "3.57", "level": "header"},
                           {"label": "VAT Output-15 (15%)", "rate": "", "base": "", "amount": "56.74", "level": "header"}],
                line_items=[{"description": "Custom Duties - IAS001", "quantity": "1.00", "unit_price": "13,289.19", "total": "13,289.19"},
                            {"description": "Service Charges - FDX0001", "quantity": "1.00", "unit_price": "356.85", "total": "356.85"}])
    outs, dec = run([est]); assert not outs and "quote" in dec[0]["reason"]
    class Q(_A): quotes = "book"
    o = run([est], Q())[0][0]; codes = [t["tax_type_code"] for t in o["payable"]["taxes"]]
    assert o["verify"]["foots"] and codes == ["TAX029", "TAX028", "TAX030", "TAX024"], (codes, o["verify"])

    # 6 reminder -> declined (DU-08)
    outs, dec = run([_mock(document_type="reminder", is_payable=False, total_printed="4,10")])
    assert not outs and dec[0]["doc_type"] == "reminder"

    # 7 multi-page: continuation page carries lines + totals; then a second invoice
    pg1 = _mock(invoice_number="A1", supplier_name="X", currency="EUR",
                line_items=[{"description": "a", "quantity": "1", "unit_price": "10.00", "total": "10.00"}])
    pg2 = _mock(page_role="continuation", subtotal="30.00", total_printed="30.00",
                line_items=[{"description": "b", "quantity": "2", "unit_price": "10.00", "total": "20.00"}])
    pg3 = _mock(invoice_number="A2", currency="EUR", total_printed="5.00", subtotal="5.00",
                line_items=[{"description": "c", "quantity": "1", "unit_price": "5.00", "total": "5.00"}])
    outs, dec = run([pg1, pg2, pg3])
    assert len(outs) == 2 and all(o["verify"]["foots"] for o in outs) and outs[0]["pages"] == [1, 2]

    # 8 DU-02 style: consolidated invoice + detail pages repeating amounts under the same number -> detail excluded
    c1 = _mock(invoice_number="554701215", currency="EUR", subtotal="30.00", total_printed="30.00",
               line_items=[{"description": "Duty", "quantity": "1", "unit_price": "30.00", "total": "30.00"}])
    d1 = _mock(invoice_number="554701215", currency="EUR", page_role="continuation",
               line_items=[{"description": "Duty item 1", "quantity": "1", "unit_price": "12.00", "total": "12.00"},
                           {"description": "Duty item 2", "quantity": "1", "unit_price": "18.00", "total": "18.00"}])
    outs, dec = run([c1, d1])
    assert len(outs) == 1 and outs[0]["verify"]["foots"] and outs[0]["pages"] == [1] and dec[0]["doc_type"] == "excluded_pages"

    # 9 three rates on the lines stay on the lines
    t3 = _mock(currency="EUR", total_printed="128.00", subtotal="100.00",
               line_items=[{"description": "a", "quantity": "1", "unit_price": "50.00", "total": "50.00", "line_tax_rate": "20%"},
                           {"description": "b", "quantity": "1", "unit_price": "30.00", "total": "30.00", "line_tax_rate": "10%"},
                           {"description": "c", "quantity": "1", "unit_price": "20.00", "total": "20.00", "line_tax_rate": "75%"}])
    o = run([t3])[0][0]
    assert not o["payable"]["taxes"] and all(l["taxes"] for l in o["payable"]["line_items"]) and o["verify"]["foots"], o

    # 10 credit memo -> positive magnitudes
    cm = _mock(document_type="credit_note", currency="GBP", subtotal="-100.00", total_printed="-120.00",
               tax_lines=[{"label": "VAT 20%", "rate": "20%", "base": "-100.00", "amount": "-20.00", "level": "header"}],
               line_items=[{"description": "Return", "quantity": "1", "unit_price": "-100.00", "total": "-100.00"}])
    o = run([cm])[0][0]
    assert o["payable"]["invoice_type"] == "CREDIT_MEMO" and o["payable"]["gross_total"] == "120.00" and o["verify"]["foots"], o["payable"]

    # 11 dates: ambiguity settled only by printed facts
    assert resolve_dates("06/05/2018", "05/06/2018", 30)[:2] == ("2018-05-06", "2018-06-05")
    assert resolve_dates("06/05/2018", "", None)[:2] == ("", "")                         # nothing settles it -> blank
    assert resolve_dates("05.05.2569", "", None)[0] == "2026-05-05"
    assert resolve_dates("5 \u0e1e.\u0e04. 2569", "", None)[0] == "2026-05-05"
    assert resolve_dates("March 3, 2025", "", None)[0] == "2025-03-03" and resolve_dates("5. Mai 2026", "", None)[0] == "2026-05-05"
    assert resolve_dates("30 Apr 2025", "31 May 2025", None)[:2] == ("2025-04-30", "2025-05-31")

    # 12 numbers, codes, misc
    assert to_dot("1.234,56 \u20ac", ",") == "1234.56" and to_dot("73,00", ",") == "73.00" and to_dot("(12.50)", ".") == "-12.50"
    assert to_dot("\u0e58,\u0e51\u0e56\u0e51.\u0e59\u0e52", ".") == "8161.92"
    assert infer_decimal({"subtotal": "438,00 \u20ac", "line_items": []}) == "," and infer_decimal({"subtotal": "17,157.00", "line_items": []}) == "."
    assert master.tax_code("DE", 19.0, "MwSt 19%")[0] == "DE_190_VAT" and master.tax_code("DE", 0.0, "0% MwSt") == ("", "")
    assert master.tax_code("US", 0.0, "Sales tax") == ("", "") and master.tax_code("XX", 5.0, "VAT") == ("", "")
    assert clean_rate("0,00 \u20ac", "0 % MwSt") == "0%" and clean_rate("19 %", "") == "19 %"
    assert master.supplier("phocus direct communication gmbh", "", "") is not None and master.supplier("Unknown Ltd", "", "") is None

    # 13 no reader: still a valid record
    class N(_A): backend_resolved = "none"
    outs, dec, _ = process_pdf(N(), Path("x.pdf"), master)
    assert not outs and dec[0]["doc_type"] == "not_processed"

    # 14 Gemini schema conversion keeps every key, uppercase types, enums
    gs = _gem_schema(SCHEMA)
    assert gs["type"] == "OBJECT" and set(gs["required"]) == set(SCHEMA["properties"])
    assert gs["properties"]["is_payable"]["type"] == "BOOLEAN" and "invoice" in gs["properties"]["document_type"]["enum"]
    assert gs["properties"]["line_items"]["items"]["type"] == "OBJECT"

    # 15 VAT charged on (net + excise), rate printed on the row -> as-placed does not foot, header structure with the
    #    PRINTED VAT amount does. A correct line-level document (tests 3 and 9) must NOT be moved.
    pt = _mock(currency="EUR", subtotal="100,00", total_printed="123,00",
               fees_or_other_charges=[{"label": "Total Valor IEC", "amount": "10,00"}],
               tax_lines=[{"label": "IVA 23%", "rate": "23%", "base": "", "amount": "23,00", "level": "header"}],
               line_items=[{"description": "Beer", "quantity": "1", "unit_price": "100,00", "discount_percentage": "10,00",
                            "total": "100,00", "line_tax_rate": "23%"}])
    o = run([pt])[0][0]; q = o["payable"]
    assert o["verify"]["foots"] and q["taxes"][0]["tax_amount"] == "23.00" and not q["line_items"][0]["taxes"], o
    assert q["excise_duties"] == "10.00" and any("HEADER" in n for n in o["notes"]), o["notes"]
    bad = copy.deepcopy(pt); bad["total_printed"] = "999,00"
    o = run([bad])[0][0]
    assert not o["verify"]["foots"] and o["payable"]["line_items"][0]["taxes"] and not any("HEADER" in n for n in o["notes"]), o

    # 16 invalid JSON from the reader is retried once and never cached as a failure
    g = globals(); old_cr, old_cache = g["call_reader"], g["CACHE_ROOT"]
    calls = []
    def fake(a_, prompt, png, model=None):
        calls.append(1)
        return "not json" if len(calls) == 1 else json.dumps(_mock(total_printed="1.00"))
    class R(_A): max_side, ref, backend_resolved, model, max_pages, force = 600, "none", "gemini", "x", 0, True
    pdf = Path(kit) / "documents" / "INV-01.pdf"
    if pdf.exists():
        g["call_reader"], g["CACHE_ROOT"] = fake, Path(tempfile.mkdtemp())
        try:
            recs = read_pdf_pages(R(), pdf)
        finally:
            g["call_reader"], g["CACHE_ROOT"] = old_cr, old_cache
        assert len(calls) == 2 and recs[0]["data"] is not None and recs[0]["err"] is None

    # 17 Gemini 429 (per-minute) is retried, then succeeds
    class Resp:
        def __init__(s, code, js=None, text="", headers=None): s.status_code, s._js, s.text, s.headers = code, js, text, headers or {}
        def json(s): return s._js
    seq = [Resp(429, text="rate limit"), Resp(200, {"candidates": [{"content": {"parts": [{"text": "{\"a\": 1}"}]}}]})]
    old_post, old_sleep = requests.post, time.sleep
    os.environ.setdefault("GEMINI_API_KEY", "test")
    requests.post, time.sleep = (lambda *a_, **k_: seq.pop(0)), (lambda s: None)
    try:
        assert call_gemini("p", b"png", rpm=1000) == "{\"a\": 1}"
    finally:
        requests.post, time.sleep = old_post, old_sleep

    # 18 excise labels (PT 'IEC', EE 'akts') land in excise_duties, not extra_charges
    assert EXCISE_RE.search("Total Valor IEC") and EXCISE_RE.search("Akts\u00e4is") and not EXCISE_RE.search("Management fee")

    # 19 v3.3 HLD-03: ONE promotional discount printed as % AND amount on the row, then restated in the totals,
    #    VAT 13% printed on the row. It must be counted once and the document must foot to 67,25.
    h3 = _mock(currency="\u20ac", subtotal="123,36", header_discount="63,85", total_printed="67,25",
               tax_lines=[{"label": "IVA", "rate": "13,00", "base": "59,51", "amount": "7,74", "level": "line"}],
               line_items=[{"description": "TRINCA ALE T22 6X1500 CXE NTT", "quantity": "1", "unit_price": "123,36",
                            "discount": "63,85", "discount_percentage": "51,76", "total": "123,36", "line_tax_rate": "13,00"}])
    o = run([h3])[0][0]; q = o["payable"]
    assert o["verify"]["foots"] and q["discount_amount"] == "" and q["line_items"][0]["discount"] == "" \
        and q["line_items"][0]["discount_percentage"] == "51.76", (q, o["verify"], o["notes"])
    assert not o["verify"]["line_issues"] or all("ERP line base" in x for x in o["verify"]["line_issues"])

    # 20 v3.3 decimal-comma document whose row taxes are restated by an aggregate 'IVA' summary row WITHOUT a rate:
    #    the summary must not be added a second time (v3.2 mis-parsed the row amounts and double-taxed it)
    dc = _mock(currency="EUR", subtotal="100,00", total_printed="113,00",
               tax_lines=[{"label": "IVA", "rate": "", "base": "", "amount": "13,00", "level": "header"}],
               line_items=[{"description": "Widget", "quantity": "1", "unit_price": "100,00", "total": "100,00", "line_tax_rate": "13,00"}])
    o = run([dc])[0][0]
    assert o["verify"]["foots"] and not o["payable"]["taxes"] and o["payable"]["line_items"][0]["taxes"], o

    # 21 v3.3 currency words
    assert norm_currency("BAHT") == "THB" and norm_currency("\u0e1a\u0e32\u0e17 / BAHT") == "THB" and norm_currency("THB") == "THB"
    assert norm_currency("\u20ac") == "EUR" and norm_currency("Euro") == "EUR" and norm_currency("R") == "ZAR"
    assert norm_currency("$", "SG") == "SGD" and norm_currency("") == "" and norm_currency("Rand") == "ZAR"

    # 22 v3.5 Anthropic reader: structured JSON output, 429 retry, cost meter, budget + spend-limit stops
    global LEDGER
    old_ledger, LEDGER = LEDGER, Path(tempfile.mkdtemp()) / "spend.json"
    SPEND.update({"usd": 0.0, "calls": 0, "in": 0, "out": 0})
    os.environ["ANTHROPIC_API_KEY"] = "test"
    ok = {"content": [{"type": "text", "text": "{\"a\": 1}"}], "stop_reason": "end_turn",
          "usage": {"input_tokens": 7000, "output_tokens": 1000}}
    seq = [Resp(429, text="{}", headers={"retry-after": "0"}), Resp(200, ok)]
    old_post, old_sleep = requests.post, time.sleep
    requests.post, time.sleep = (lambda *a_, **k_: seq.pop(0)), (lambda s_: None)
    try:
        assert call_anthropic("p", b"png", "claude-sonnet-5-5", 4.5) == '{"a": 1}'
        assert abs(SPEND["usd"] - 0.024) < 1e-9 and SPEND["calls"] == 1             # (7000*2 + 1000*10) / 1e6
        assert json.loads(LEDGER.read_text())["calls"] == 1                          # persisted for the cumulative cap
        seq = [Resp(400, text="output_config schema validation failed"), Resp(200, ok)]
        assert call_anthropic("p", b"png", "claude-x-test", 4.5) == '{"a": 1}'
        SPEND["usd"] = 4.49                                                          # next call would break the cap
        try:
            call_anthropic("p", b"png", "claude-sonnet-5-5", 4.5); raise AssertionError("budget guard did not stop")
        except BudgetExceeded:
            pass
        SPEND["usd"] = 0.0
        for msg in ('{"error":{"message":"You have reached your specified API usage limits"}}',
                    "Your credit balance is too low to access the Anthropic API", "enforced_spend_limit_reached"):
            seq = [Resp(400 if "credit" in msg or "specified" in msg else 429, text=msg)]
            try:
                call_anthropic("p", b"png", "claude-sonnet-5-5", 4.5); raise AssertionError("no stop for: " + msg)
            except BudgetExceeded:
                pass
        seq = [Resp(200, {"content": [], "stop_reason": "max_tokens", "usage": {"input_tokens": 1, "output_tokens": 1}})]
        try:
            call_anthropic("p", b"png", "claude-sonnet-5-5"); raise AssertionError("truncation not flagged")
        except RuntimeError:
            pass
    finally:
        requests.post, time.sleep, LEDGER = old_post, old_sleep, old_ledger

    # 23 v3.4 pricing + image-token estimate (official table: 1000x1000 = 1296 tokens; 1920x1080 on 4.7+ = 2691)
    assert price_of("claude-sonnet-5-5") == (2.0, 10.0) and price_of("claude-haiku-4-5-20251001") == (1.0, 5.0)
    assert price_of("claude-opus-5-5") == (4.0, 20.0) and price_of("claude-made-up") == (10.0, 50.0)
    assert highres("claude-sonnet-5-5") and not highres("claude-haiku-4-5-20251001")
    assert image_tokens(1000, 1000, "claude-haiku-4-5") == 1296 and image_tokens(1920, 1080, "claude-sonnet-5-5") == 2691
    assert image_tokens(3840, 2160, "claude-haiku-4-5") <= 1568 and image_tokens(3840, 2160, "claude-sonnet-5-5") <= 4784
    c_s, tin_s, _ = page_cost_estimate("claude-sonnet-5-5", 595, 842, 2200)
    c_h = page_cost_estimate("claude-haiku-4-5-20251001", 595, 842, 1500)[0]
    assert 0.02 < c_s < 0.05 and 0.005 < c_h < 0.02 and c_s > 1.5 * c_h, (c_s, c_h)

    # 24 v3.4 backend choice and model-id hygiene
    class AB(_A): backend, model = "auto", "no-such-model"
    saved = {k: os.environ.pop(k, None) for k in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "BP_HOSTED_MODEL")}
    try:
        os.environ["GEMINI_API_KEY"] = "g"; assert resolve_backend(AB()) == "gemini"
        os.environ["ANTHROPIC_API_KEY"] = "k"; assert resolve_backend(AB()) == "anthropic"
        del os.environ["ANTHROPIC_API_KEY"], os.environ["GEMINI_API_KEY"]; assert resolve_backend(AB()) == "none"
        os.environ["BP_HOSTED_MODEL"] = "gemini-2.5-flash-lite"           # a Gemini id must never reach the Anthropic API
        class HA(_A): backend_resolved = "anthropic"
        class HG(_A): backend_resolved = "gemini"
        class HR(_A): backend_resolved = "anthropic"; repair_model = "claude-opus-5-5"; hosted_model = "claude-haiku-4-5-20251001"
        assert hosted_model(HA()) == "claude-sonnet-5-5" and hosted_model(HG()) == "gemini-2.5-flash-lite"
        assert hosted_model(HR()) == "claude-haiku-4-5-20251001" and hosted_model(HR(), repair=True) == "claude-opus-5-5"
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
    print("selftest OK (24 groups)")


# ====================================================================== cost estimate (no API call)
def print_estimate(docs, names, budget):
    sizes, pages = [], 0
    for n in names:
        f = docs / f"{n}.pdf"
        if f.exists():
            for pg in fitz.open(f):
                sizes.append((pg.rect.width, pg.rect.height)); pages += 1
    if not pages:
        print("no PDFs found"); return
    print(f"{len(names)} documents, {pages} pages. Estimated Anthropic cost (list prices, 2 Oct 2026; rough: the live meter "
          f"during a run shows the real figure):")
    prof = {}
    for label, model, side in (("Sonnet 5.5 (default, most accurate)", "claude-sonnet-5-5", 2576),
                               ("Haiku 4.5 (cheapest)", "claude-haiku-4-5-20251001", 1500)):
        c = sum(page_cost_estimate(model, w, h, side)[0] for w, h in sizes)
        prof[model] = c
        print(f"  {label:<40} first pass ~${c:5.2f}   with ~25% of documents re-read ~${c * 1.25:5.2f}")
    econ = prof["claude-haiku-4-5-20251001"] + 0.3 * prof["claude-sonnet-5-5"]
    print(f"  {'Economy: Haiku first, Sonnet re-read':<40} ~${econ:5.2f}  (re-read of the ~30% of documents that do not reconcile)")
    print(f"Cap in force: --budget {budget:.2f} USD (cumulative, cache/spend.json). Also set a spend limit in Console > Billing.")


# ====================================================================== main
def main():
    global round2
    try: sys.stdout.reconfigure(encoding="utf-8")
    except Exception: pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=os.environ.get("BP_MODEL", "qwen3-vl:4b"), help="Ollama model (vision)")
    ap.add_argument("--backend", default=os.environ.get("BP_BACKEND", "auto"),
                    choices=["auto", "ollama", "anthropic", "gemini", "none"])
    ap.add_argument("--rpm", type=float, default=float(os.environ.get("BP_RPM", "8")),
                    help="max Gemini requests per minute (free tier is low; lower it if you see 429s)")
    ap.add_argument("--list-models", action="store_true", help="print the Gemini models your key can call, then exit")
    ap.add_argument("--hosted-model", default=None,
                    help="model id for the hosted reader (anthropic: claude-sonnet-5-5, gemini: gemini-2.5-flash by default)")
    ap.add_argument("--repair-model", default=None,
                    help="model for the ONE re-read of documents that do not reconcile (default: same as --hosted-model)")
    ap.add_argument("--budget", type=float, default=float(os.environ.get("BP_BUDGET", "4.5")),
                    help="hard USD cap for the Anthropic reader, cumulative across runs (cache/spend.json)")
    ap.add_argument("--estimate", action="store_true", help="print page count and estimated cost, then exit (no API call)")
    ap.add_argument("--kit", default=".")
    ap.add_argument("--docs-dir", default=None)
    ap.add_argument("--out", default="output1")
    ap.add_argument("--report-dir", default="report1")
    ap.add_argument("--only", nargs="+", default=None, help="document ids, e.g. INV-01 HLD-01")
    ap.add_argument("--max-pages", type=int, default=0, help="0 = all pages")
    ap.add_argument("--max-side", type=int, default=None,
                    help="longest image side in px (default: 2576 modern Claude, 1500 older Claude, 1800 Gemini, 1400 local)")
    ap.add_argument("--ref", default="none", help="none | paddle : independent 2nd read of scanned pages (grounding only)")
    ap.add_argument("--paddle-lang", default="en")
    ap.add_argument("--owed", choices=["gross", "due"], default="gross",
                    help="'less amount credited' documents: book the invoice gross (default) or the amount due")
    ap.add_argument("--quotes", choices=["decline", "book"], default="decline", help="estimates / proformas")
    ap.add_argument("--no-repair", action="store_true")
    ap.add_argument("--repair-max-pages", type=int, default=20)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest(a.kit)
    if a.list_models:
        return list_gemini_models()

    docs = Path(a.docs_dir or Path(a.kit) / "documents")
    names = a.only or sorted(p.stem for p in docs.glob("*.pdf"))
    ledger_load()
    if a.estimate:
        return print_estimate(docs, names, a.budget)

    round2 = load_erp(a.kit)
    a.backend_resolved = resolve_backend(a)
    if a.max_side is None:
        if a.backend_resolved == "ollama":
            a.max_side = 1400
        elif a.backend_resolved == "anthropic":
            a.max_side = 2576 if highres(hosted_model(a)) else 1500
        else:
            a.max_side = 1800
    shown = a.model if a.backend_resolved == "ollama" else hosted_model(a)
    extra = f", {a.rpm:g} req/min" if a.backend_resolved == "gemini" else ""
    if a.backend_resolved == "anthropic":
        rm = hosted_model(a, repair=True)
        extra = (f", re-read model {rm}" if rm != shown else "") + f", image {a.max_side}px, budget ${a.budget:.2f} " \
                f"(already spent ${SPEND['usd']:.2f})"
    print(f"reader: {a.backend_resolved} ({shown}){extra}")
    master = Master(a.kit)
    report, rows = {}, []
    for name in names:
        pdf = docs / f"{name}.pdf"
        if not pdf.exists():
            print(f"{name}: not found"); continue
        print(f"\n=== {name}", flush=True)
        try:
            outs, declined, repaired = process_pdf(a, pdf, master)
        except BudgetExceeded as e:                           # stop cleanly; cached pages are reused on the next run
            print(f"\nSTOPPED at {name}: {e}\nFinished documents are saved. Add credit / raise --budget and run the same "
                  "command again: cached pages are not paid for twice.")
            for rest in names[names.index(name):]:
                if not (Path(a.out) / f"{rest}.json").exists():
                    write_outputs(a, rest, [], [{"doc_type": "not_processed", "reason": "spending budget reached before "
                                                 "this document was read (re-run with a higher --budget)"}])
            break
        except Exception as e:                                # one bad file must never stop the run
            print(f"  FAILED: {type(e).__name__}: {e}")
            outs, declined, repaired = [], [{"doc_type": "error", "reason": f"{type(e).__name__}: {e}"}], False
        write_outputs(a, name, outs, declined)
        report[name] = {"repaired": repaired, "declined": declined,
                        "payables": [{"pages": o["pages"], "invoice_number": o["payable"]["invoice_number"], **o["verify"],
                                      "notes": o["notes"], "grounded": o["grounded"]} for o in outs]}
        for o in outs:
            v = o["verify"]
            print(f"  payable pages {o['pages']} inv={o['payable']['invoice_number']!r} target={v['target']} "
                  f"erp={v['erp_gross']} {'OK' if v['foots'] else 'MISMATCH'}{' (re-read)' if repaired else ''}  {o['grounded']}")
            for n in o["notes"] + v["line_issues"]:
                print("    note:", n)
            rows.append({"doc": name, "pages": str(o["pages"]), "invoice": o["payable"]["invoice_number"], "target": v["target"],
                         "erp_gross": v["erp_gross"], "foots": v["foots"], "delta": v["delta"], "grounded": o["grounded"],
                         "notes": " | ".join(o["notes"] + v["line_issues"])})
        for d in declined:
            print("  declined:", d["reason"])
    rd = Path(a.report_dir); rd.mkdir(parents=True, exist_ok=True)
    (rd / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    with open(rd / "summary.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["doc", "pages", "invoice", "target", "erp_gross", "foots", "delta", "grounded", "notes"])
        w.writeheader(); w.writerows(rows)
    print(f"\n{sum(r['foots'] for r in rows)}/{len(rows)} payables foot to the printed owed figure. Outputs in {a.out}/, report in {rd}/")
    print("MISMATCH = misread digit, wrong field, or a document needing a human decision (see notes).")
    if a.backend_resolved == "anthropic":
        print(f"Anthropic spend so far (project total): ${SPEND['usd']:.2f} of ${a.budget:.2f} cap "
              f"({SPEND['calls']} calls, {SPEND['in']:,} input / {SPEND['out']:,} output tokens)")


if __name__ == "__main__":
    main()