# FinProof — Prompt Engineering Documentation

This document explains every prompt used by the extraction pipeline, **why** it
was designed the way it is, and the self-consistency technique that turns two
cheap calls into a confidence signal without a labelled dataset.

---

## The Core Technique — Two-Read Self-Consistency

Instead of asking the model once and trusting the answer, FinProof asks **twice**:

1. **Read 1 (full extraction):** extract all fields (merchant, amount, date)
2. **Read 2 (amount-only recheck):** re-read *only* the amount independently

The two reads are **compared deterministically by code** (not by the model):

```
|read1_amount - read2_amount| ≤ 0.01  →  confidence = 0.97  (VERIFIED → POSTED)
|read1_amount - read2_amount| > 0.01  →  confidence = 0.55  (QUARANTINE)
```

This catches the classic OCR/vision failure: the model silently misreads `₹450`
as `₹480`. One read might be wrong; both reads making the *same* error on an
independent call is far less likely. The guardrail is deterministic — no amount
reaches POSTED unless the model agrees with itself.

---

## Prompt 1 — Text Receipt Extraction (`_EXTRACT_PROMPT`)

```
Extract this receipt as JSON with keys merchant (string),
amount (number, the final total paid), date (YYYY-MM-DD).
Return ONLY JSON.

<receipt text>
```

**Why this design:**
- **Schema-constrained output** — specifying exact JSON keys forces structured output
  that the deterministic parser can validate. Free-form responses are rejected.
- **"final total paid"** — explicitly disambiguates from subtotals, taxes, and
  per-item amounts. Early versions without this phrase returned line-item amounts.
- **"Return ONLY JSON"** — prevents the model adding explanatory prose that breaks
  the JSON parser. Critical for reliability.
- **YYYY-MM-DD** — ISO format avoids locale-specific date parsing bugs (DD/MM vs
  MM/DD ambiguity).

**What was tried and rejected:**
- Asking for currency separately → unnecessary complexity; ₹ is inferred from context
- Including item-level extraction → too verbose; the pipeline only needs the total
- JSON schema in the prompt → model compliance was worse than plain-English keys

---

## Prompt 2 — Text Receipt Amount Recheck (`_RECHECK_PROMPT`)

```
Return only the final total amount as a number.

<receipt text>
```

**Why this design:**
- Deliberately minimal — a long prompt biases the second read toward the first
  read's answer (the model "remembers" what it said). Keeping it simple maximises
  independence.
- Single scalar output — no JSON, just a number. Easier to parse, harder to
  hallucinate structure around.

---

## Prompt 3 — Vision/Image Extraction (`_VISUAL_EXTRACT_PROMPT`)

```
You are reading a financial document (photo, screenshot, or PDF).
Classify it and extract as JSON with keys:
kind ('receipt' | 'upi_payment' | 'bank_statement' | 'other'),
merchant (string — the merchant/payee; for UPI payments the recipient),
amount (number, the final total paid), date (YYYY-MM-DD).
If this is NOT a financial transaction document, set kind to 'other'.
Return ONLY JSON.
```

**Why this design:**
- **Document classification first (`kind`)** — a random photo (a selfie, a map
  screenshot) must be classified as `'other'` before any extraction. The pipeline
  sets confidence = 0.0 for `kind='other'`, which quarantines it with a clear reason
  instead of hallucinating a transaction (guardrail F10).
- **"for UPI payments the recipient"** — UPI screenshots list a person/UPI ID as the
  payee, not a merchant name. This clause prevents `merchant = null` for UPI inputs.
- Same `Return ONLY JSON` discipline as Prompt 1.

**Iteration history:**
- v1: no classification field → random images produced hallucinated transactions
- v2: added `kind` field with binary financial/non-financial → too coarse; bank
  statements and receipts need different downstream handling
- v3 (current): four-way classification drives routing logic, not just quarantine

---

## Prompt 4 — Vision Amount Recheck (`_VISUAL_RECHECK_PROMPT`)

```
Return ONLY the final total amount paid in this document, as a plain number.
If no amount is present, return 0.
```

**Why this design:**
- "If no amount is present, return 0" — handles non-financial images where the
  model saw `kind='other'` in read 1. Returning 0 gives a clean numeric parse
  and the confidence check (|read1 - 0| will be large) confirms low confidence.

---

## Prompt 5 — Bank Statement Row Extraction (`_STATEMENT_PROMPT`)

```
This document is a bank/card statement. Extract EVERY transaction row, across
all pages, as a JSON array of objects with keys: date (YYYY-MM-DD),
description (string), amount (number — the absolute transaction amount).
Exclude opening/closing balance lines. Return ONLY the JSON array.
```

**Why this design:**
- **"across all pages"** — without this, multi-page PDFs are truncated at page 1.
- **"the absolute transaction amount"** — bank statements show negative numbers for
  debits. The pipeline handles sign internally; asking for absolute values prevents
  the model returning -₹200 for a debit.
- **"Exclude opening/closing balance lines"** — balance rows look like transactions
  but aren't. Without this exclusion they appear as phantom transactions.
- **Uses `deep_model`** — bank statements are the most token-intensive document type.
  The deep (more capable) model is used for correctness-critical extraction.

---

## Prompt 6 — Bank Statement Amount Recheck (`_STATEMENT_RECHECK_PROMPT`)

```
Re-read ONLY the transaction amounts in this bank/card statement, across all
pages, in document order (exclude opening/closing balance lines).
Return ONLY a JSON array of plain numbers.
```

**Why this design:**
- **Element-wise comparison** — Read 2 returns an array of just amounts in document
  order. Code compares `read1[i].amount` vs `read2[i]` for every row individually.
  A single suspicious row quarantines alone; the rest still post.
- **"in document order"** — critical for the index alignment. If the model skips a
  row in read 2, every subsequent index is misaligned and the whole statement gets
  low confidence (F11 guardrail).
- **Row-count mismatch handling** — if `len(read2) != len(read1)`, all rows collapse
  to 0.55 confidence. Better to quarantine the whole statement than silently
  misalign amounts.

---

| # | Prompt | Model tier | Output type | Self-consistency role |
|---|---|---|---|---|
| 1 | Receipt text extraction | fast | JSON object | Read 1 (full) |
| 2 | Receipt amount recheck | fast | plain number | Read 2 (amount only) |
| 3 | Vision extraction + classify | fast | JSON object | Read 1 (full) |
| 4 | Vision amount recheck | fast | plain number | Read 2 (amount only) |
| 5 | Statement row extraction | **deep** | JSON array | Read 1 (all rows) |
| 6 | Statement amount recheck | **deep** | number array | Read 2 (amounts only) |
| 7 | Quarantine resolution suggestion | fast | JSON (`explanation` + `actions[]`) | Advisory — human decides |
| 8 | Conversational ledger query | fast | JSON (`answer` + optional `chart`) | Single-shot Q&A |
| 9 | Forensic ReAct break investigator | **deep** | JSON (`thought`, `action`, `args`) | Multi-turn tool calling (max 5) |
| 10 | Statutory dispute recovery notice | fast | Plain-text legal notice | Cites ALU-verified GST figures |

---

## Prompt 7 — AI Quarantine Resolution Suggestion

```
You are an expert AI financial reconciliation assistant.
A transaction has been quarantined for human review.

Transaction:
  Merchant: {merchant}
  Amount: ₹{amount}
  Date: {txn_date}
  Quarantine Reason: {quarantine_reason}

Posted Transactions Context:
  - {merchant} | ₹{amount} | {date} | {category}
  ...

Other Quarantined Transactions:
  ...

Provide a brief explanation of the problem (2 sentences) and exactly
2 or 3 actions a human could take to resolve it.
Respond ONLY as JSON matching this schema:
{"explanation": "...", "actions": [{"label": "...", "action": "override|reject", "amount": 0.0, "merchant": "...", "category": "..."}]}
```

**Why this design:**
- **Context injection** — the full quarantine reason, the transaction, and nearby
  posted/quarantined entries give the model the evidence trail it needs to advise
  accurately instead of guessing.
- **Constrained action schema** — `action` is restricted to `override` or `reject`;
  the backend enforces this. Free-text action names would be unparseable.
- **Deterministic mock fallback** — when running in mock mode, curated golden
  suggestions are returned for the sample data files (BREW & CO, CAFE ZEST) so
  the feature is always demonstrable with no API key.
- **2–3 actions rule** — fewer gives too little choice; more increases
  decision fatigue for the reviewer.

**What was tried and rejected:**
- Returning plain text advice — not actionable in the UI; users need buttons, not
  a wall of text.
- Asking the model to *decide* instead of suggest — violates the human-in-the-loop
  principle. The AI advises; the human clicks.

---

## Prompt 8 — Conversational Ledger Query

```
You are a precise financial AI assistant for a reconciliation system.
Answer questions about the ledger using ONLY the data below.
If asked for a category breakdown or spending summary, include a
\"chart\" field in your JSON response.

Posted Transactions:
  - {merchant} | ₹{amount} | {category} | {date}
  ...

Quarantined Transactions:
  - {merchant} | ₹{amount} | {quarantine_reason}
  ...

User question: {query}

Respond ONLY as JSON:
{"answer": "...", "chart": {"title": "...", "data": [{"label": "...", "value": 0}]}}
(omit the \"chart\" key if the question does not call for one)
```

**Why this design:**
- **Grounded in ledger data** — "using ONLY the data below" prevents the model
  hallucinating transactions that don't exist in the current run.
- **Optional `chart` field** — category/spend questions include a chart; factual
  questions ("why is X quarantined?") omit it. The frontend renders the chart only
  when the key is present — a clean conditional rendering contract.
- **CSS-native charts** — the frontend renders the `chart.data` array as animated
  HTML+CSS bar charts with no third-party library. The model returns numbers;
  layout and animation are pure CSS.
- **`answer` always present** — even if the chart is missing, the user gets a
  plain-text answer. Graceful degradation for non-chart questions.

**What was tried and rejected:**
- Asking the model to return Chart.js config — too brittle; schema changes between
  library versions break the response.
- Embedding SVG in the response — XSS risk; CSS bars are safe by construction.

---

## Prompt 9 — Forensic Investigator ReAct Loop (`_REACT_SYSTEM_PROMPT`)

Located in `backend/app/agents/investigator.py`:

```
You are ForensicInvestigatorAgent, an autonomous enterprise financial auditor.
Investigate the quarantined reconciliation break by selecting deterministic arithmetic tools.
NEVER do mental arithmetic to confirm a match — always call a tool first, inspect the Observation, and ONLY then call FINISH.

Available tools:
1. calculate_tax_withholding: {"gross_amount": "<number>", "section": "194C"|"194J"|"194I"|"194Q"|"GST_TDS", "is_corporate": true|false}
2. evaluate_contract_terms: {"invoice_amount": "<number>", "invoice_date": "YYYY-MM-DD", "payment_date": "YYYY-MM-DD", "discount_term": "2/10 net 30"}
3. solve_subset_sum: {"target_amount": "<number>"}
4. FINISH: {"status": "RESOLVED_AUTONOMOUSLY"|"DISPUTE_RECOVERY_TRIGGERED"|"UNRESOLVED_REQUIRES_HITL", "proven_root_cause": "<concise root cause>", ...}

Respond ONLY with a single JSON object:
{"thought": "<reasoning for this step>", "action": "<tool_name_or_FINISH>", "args": { ... }}
```

**Why this design:**
- **Neurosymbolic tool boundary** — The LLM decides *which* hypothesis to test (TDS Section 194C/194J, 2/10 net 30 cash discount, or subset-sum batch settlement), while Python computes exact `Decimal` arithmetic (`0.00` float tolerance) inside `backend/app/agents/tools.py`.
- **In-context institutional memory** — Prior human resolutions stored in `backend/app/vendor_memory.py` are retrieved via `find_vendor_rule()` and injected into the break context so the agent converges in fewer turns.
- **Bounded horizon & graceful fallback** — Capped at `MAX_REACT_STEPS = 5` (`max_tokens=280` per turn); every turn logs a trace span via `emit_trace()`. In mock mode or on malformed JSON/API error, the deterministic rule cascade takes over seamlessly.

---

## Prompt 10 — Statutory GST Sec 34 Recovery Notice (`DisputeRemediationAgent`)

Located in `backend/app/agents/dispute_agent.py`:

```
You are a corporate legal & tax compliance specialist. Draft a concise, formal commercial
recovery notice citing ONLY the verified figures below (do NOT invent numbers or dates).

Debit Note: {debit_note_number} | Date: {date_of_issue}
Vendor: {vendor_merchant}
Purchase Order: {po_ref} | Tax Invoice: {invoice_ref}
Finding: {proven_root_cause}
Total Debit: ₹{total_debit_amount} (Taxable: ₹{taxable_value}, CGST 9%: ₹{cgst_rate_9pct}, SGST 9%: ₹{sgst_rate_9pct})
Statute: CGST Act 2017 Section 34(1), Rule 53, and Section 16(2) ITC reversal.
Write ONLY the formal letter body.
```

**Why this design:**
- **Math-before-prose invariant** — `draft_statutory_debit_note()` computes exact 18% GST (`9% CGST + 9% SGST`) split with `ROUND_HALF_UP` *before* invoking the fast LLM (`max_tokens=450`), ensuring the legal notice can never miscalculate statutory taxes.
