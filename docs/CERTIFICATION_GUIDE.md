# Certified RDE Certification — Reviewer & Interview Defense Guide

This guide maps **FinProof** directly to the **Certified RDE Certification — Candidate Job Aid** evaluation rubric and serves as a concise architectural walkthrough for review and the Part 4 technical interview.

---

## 1. Certification Rubric Alignment Map

| Certification Requirement | Where It Lives in FinProof | How to Verify |
|---|---|---|
| **1. Problem Definition & 2–3+ Use Cases** | [docs/USE_CASES.md](./USE_CASES.md) · [README.md](../README.md#the-problem-and-who-this-is-for) | 6 real-world scenarios (Enterprise 3-Way AP, Commercial Lending, Bank Settlement, Retail/SME, Schema Drift, Faded Receipts) with explicit expected outputs in `USE_CASES.md §6`. |
| **2. Solution Design & Architecture Diagram** | [docs/ARCHITECTURE.md](./ARCHITECTURE.md) | Mermaid architecture & state machine diagrams showing components, data flow, and deterministic vs. LLM boundaries. |
| **3. AI Capabilities & Practical Prompt Engineering** | [docs/PROMPTS.md](./PROMPTS.md) · [backend/app/providers/base.py](../backend/app/providers/base.py) · [backend/app/ai_enrichment.py](../backend/app/ai_enrichment.py) · [backend/app/agents/investigator.py](../backend/app/agents/investigator.py) | 10 documented prompts: Two-Read Self-Consistency OCR, Vision triage, Bank Statement arrays, Quarantine Advisor, Ledger RAG Chat, Live ReAct Tool Loop (`MAX_REACT_STEPS = 5`), and CGST Sec 34 Notice Synthesis. |
| **4. AI Usage in Development Process** | [docs/AI_USAGE_JOURNAL.md](./AI_USAGE_JOURNAL.md) | Prompt iterations and design review logs across all 6 build phases. |
| **5. Testing Approach & Reviewer Runnability** | [backend/tests/](../backend/tests) · [backend/evals/](../backend/evals) · [backend/scripts/run_local.py](../backend/scripts/run_local.py) | Zero-API-key deterministic Mock mode + `pytest -q` + gated eval scorecard (`python -m evals.run`) + 1-click scenarios in live dashboard. |
| **6. Working Code, Logging & Reflection** | [backend/app/observability.py](../backend/app/observability.py) · [docs/REFLECTION.md](./REFLECTION.md) | Per-span latency/token/USD/faithfulness SSE trace logging + optional Langfuse integration + candid retrospective. |

---

## 2. How Reviewers Can Run & Verify Locally in < 2 Minutes

No external API key is needed (boots in deterministic **Mock mode** by default; supply Anthropic/Gemini/OpenAI keys from the dashboard ⚙️ modal to exercise live model calls):

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# 1. Run all unit, API, provider, ReAct agent, and eval-gate tests
pytest -q

# 2. Run the gated evaluation scorecard (Quarantine Recall safety gate >= 1.0)
python -m evals.run

# 3. Run the end-to-end offline CLI pipeline demo
python -m scripts.run_local

# 4. Launch the full-stack server + Autonomous Agent War Room UI
uvicorn app.main:app --port 8000
# Open http://localhost:8000/app.html -> Click "Enterprise 3-Way AP" -> Click "Reconcile"
```

---

## 3. Neurosymbolic Architecture: Where AI Stops & Deterministic Code Starts

A core principle of FinProof is: **"The LLM proposes; deterministic code disposes."**

| Stage | Component | AI vs. Deterministic | Why This Choice Matters |
|---|---|---|---|
| **Perception** | `extraction/vision.py`, `pdf_ingest.py` | **Multimodal LLM** (with `MockProvider` fallback) | Handles unstructured camera receipts, UPI screenshots, and scanned PDFs without brittle templates. |
| **Egress Privacy** | `privacy.py` | **Deterministic Regex** | Masks PAN, Aadhaar, account numbers, IFSC, email, and phone *before* text reaches external LLM APIs. |
| **Self-Consistency Gate** | `providers/base.py`, `extraction/verify.py` | **Deterministic Check** over **2 Independent LLM Reads** | Compares Read 1 (JSON) vs. Read 2 (scalar amount); variance `> 0.01` drops confidence to `0.55` and quarantines. |
| **Schema Firewall** | `extraction/csv_ingest.py` | **Deterministic Pandera + RapidFuzz** | Self-heals drifted bank CSV column names (`Transaction Date` -> `Date`) and quarantines invalid rows instead of crashing. |
| **Graph & Math** | `graph/reconciliation.py`, `matching.py` | **LangGraph + RapidFuzz + `Decimal`** | Zero float arithmetic (`ROUND_HALF_UP`). Exact 3-way PO/GRN/Invoice/Bank matching + SHA-256 audit seals. |
| **Break Investigation** | `agents/investigator.py`, `agents/tools.py` | **LLM ReAct Loop** calling **Deterministic ALU Tools** | Live LLM chooses hypotheses (`194C`/`194J` TDS, `2/10 net 30`, `solve_subset_sum`); Python executes exact `Decimal` math. |
| **Dispute Recovery** | `agents/dispute_agent.py` | **Deterministic GST Split + LLM Letter** | `draft_statutory_debit_note()` computes exact 9% CGST + 9% SGST; LLM drafts formal letter grounded strictly in audited numbers. |

---

## 4. Scope Defense & 1-Hour Interview Talking Points (Part 4)

### Q1: "The job aid recommends 200–500 LOC. Why is FinProof larger?"
- FinProof evolved from a compact reconciliation core into a full enterprise trust stack (`backend/app` ≈ 5,960 lines, `backend/tests` ≈ 1,610 lines, `frontend` ≈ 4,410 lines) with clear modular boundaries rather than one monolithic file:
  - Each core concern (`providers/base.py`, `extraction/verify.py`, `graph/reconciliation.py`, `agents/investigator.py`, `agents/tools.py`, `observability.py`) is ~90–480 lines and independently testable.
  - The 1-method `LLMProvider.complete()` contract keeps vendor swaps decoupled, while `MockProvider` makes the full pipeline runnable with zero cost or network dependencies.

### Q2: "How do you prevent LLM hallucinations in financial numbers?"
1. **Two-Read Self-Consistency:** Independent extraction + scalar amount recheck (`|r1 - r2| <= 0.01`).
2. **Deterministic Citation Faithfulness (`score_faithfulness`):** Checks `txn.evidence` and field confidence keys without asking another LLM to grade itself.
3. **ALU Tool Offloading:** In the ReAct loop, the LLM *cannot* do mental arithmetic to close a break—it invokes `calculate_tax_withholding`, `evaluate_contract_terms`, or `solve_subset_sum` using Python `Decimal`.
4. **Human-in-the-Loop Quarantine:** Anything uncertain stops in `QUARANTINE` until resolved via Approve/Reject/AI Suggest.

### Q3: "How does Token-onomics work at enterprise scale?"
- **Zero-Token Pre-Filter:** Born-digital CSVs and balanced 3-way matches clear through Pandera + RapidFuzz + `Decimal` with **0 LLM tokens**.
- **Hierarchical Tiering:** Routine multimodal extraction & enrichment use fast/cheap models (`gemini-2.5-flash` / `gpt-4o-mini` / `claude-haiku`); deep reasoning (`active_deep_model`) is reserved for multi-page statements and quarantined breaks (`investigator.py`).
- **Bounded Calls:** Strict `max_tokens` limits (`60`–`450`) and `MAX_REACT_STEPS = 5`, tracked per span via `observability.estimate_cost()`.

### Q4: "How do you support air-gapped enterprise security / local AI models?"
- **Local On-Prem Provider (`providers/ollama_provider.py`):** Supports open-weights local inference via Ollama (`http://localhost:11434`) or OpenAI-compatible local servers (`http://localhost:1234/v1` for LM Studio / vLLM) with **zero API key** and **zero external data egress** (`$0.00` token cost in AgentOps).
- **Dynamic Model Discovery:** Clicking **Scan local models** in the dashboard ⚙️ modal queries `/api/tags` (or `/models`) live and routes Fast (`qwen2.5:7b`) vs. Deep (`qwen2.5:14b`) or Vision (`llama3.2-vision:11b`) models automatically.

### Q5: "How is it deployed and how would you scale it in production?"
- **Current Demo:** Single-origin FastAPI + vanilla JS container (`Dockerfile`, `docker-compose.yml`) deployed on Render, with an SSE replay buffer (`events.py`) so reconnects never lose run history.
- **Enterprise Production Path (`ARCHITECTURE.md §6`):** Swap in-memory `EventBus` for Redis Streams / SQS worker queues, `RuntimeConfig` for SSM Parameter Store / Redis, and LangGraph's `PostgresSaver` checkpointer for durable multi-replica state.
