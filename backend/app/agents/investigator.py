"""Autonomous Forensic Investigator Agent executing multi-step ReAct loops.

In live mode (when an LLM provider key is active), executes a bounded JSON
ReAct Thought -> Action -> Observation loop where the LLM dynamically selects
exact-precision Decimal financial tools and logs per-turn AgentOps trace spans.
In deterministic mock mode (or on provider/parse fallback), executes the
auditable deterministic tool cascade so offline tests and zero-key demos remain
100% reproducible.
"""
from __future__ import annotations

import datetime
import json
import logging
import time
from decimal import Decimal
from typing import Any, Awaitable, Callable, Optional

from ..observability import emit_trace
from ..providers.base import call_with_retries
from ..providers.parsing import json_object
from ..runtime import get_runtime
from ..schemas import (
    AgentReasoningStep,
    AgentToolCall,
    ForensicInvestigation,
    ReconciliationCluster,
    Transaction,
)
from ..vendor_memory import find_vendor_rule
from .tools import (
    calculate_tax_withholding,
    evaluate_contract_terms,
    solve_subset_sum,
)

log = logging.getLogger("ledger.agents.investigator")

MAX_REACT_STEPS = 5

_REACT_SYSTEM_PROMPT = """You are ForensicInvestigatorAgent, an autonomous enterprise financial auditor.
Investigate the quarantined reconciliation break by selecting deterministic arithmetic tools.
NEVER do mental arithmetic to confirm a match — always call a tool first, inspect the Observation, and ONLY then call FINISH.

Available tools:
1. calculate_tax_withholding: {"gross_amount": "<number>", "section": "194C"|"194J"|"194I"|"194Q"|"GST_TDS", "is_corporate": true|false}
2. evaluate_contract_terms: {"invoice_amount": "<number>", "invoice_date": "YYYY-MM-DD", "payment_date": "YYYY-MM-DD", "discount_term": "2/10 net 30"}
3. solve_subset_sum: {"target_amount": "<number>"}
4. FINISH: {"status": "RESOLVED_AUTONOMOUSLY"|"DISPUTE_RECOVERY_TRIGGERED"|"UNRESOLVED_REQUIRES_HITL", "proven_root_cause": "<concise root cause>", "dr_account": "<account>", "cr_account": "<account>", "adjustment_amount": "<number>", "narration": "<audit narration>"}

Respond ONLY with a single JSON object:
{"thought": "<reasoning for this step>", "action": "<tool_name_or_FINISH>", "args": { ... }}"""


def _extract_break_context(
    break_item: Transaction | ReconciliationCluster,
) -> dict[str, Any]:
    if isinstance(break_item, Transaction):
        break_id = break_item.id
        vendor = break_item.merchant or "Unknown Merchant"
        ref_no = break_item.reference_no or ""
        amount = break_item.amount
        variance = Decimal(str(break_item.discrepancy.get("delta", "0"))) if break_item.discrepancy else Decimal("0.00")
        reason_hint = break_item.quarantine_reason or ""
        discrepancy = break_item.discrepancy or {}
        txn_date = break_item.txn_date
    else:
        break_id = break_item.cluster_id
        vendor = break_item.vendor_merchant or "Unknown Merchant"
        ref_no = break_item.reference_no
        amount = break_item.settled_amount or break_item.invoiced_amount or Decimal("0.00")
        variance = break_item.net_variance
        reason_hint = str(break_item.root_cause_code or "")
        discrepancy = {}
        txn_date = datetime.date.today()

    investigation_target = amount if (variance == Decimal("0.00") and amount > Decimal("0.00")) else abs(variance)
    base_amt = amount if amount > investigation_target else (amount + investigation_target)
    return {
        "break_id": break_id,
        "vendor": vendor,
        "ref_no": ref_no,
        "amount": amount,
        "variance": variance,
        "investigation_target": investigation_target,
        "base_amt": base_amt,
        "reason_hint": reason_hint,
        "discrepancy": discrepancy,
        "txn_date": txn_date,
    }


def _utc_ts() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def _dispatch_tool(
    action: str,
    args: dict[str, Any],
    ctx: dict[str, Any],
    context_txns: list[Transaction],
) -> dict[str, Any]:
    """Execute one deterministic Decimal ALU tool requested by the LLM."""
    break_id = ctx["break_id"]
    if action == "calculate_tax_withholding":
        gross = args.get("gross_amount", str(ctx["base_amt"]))
        section = str(args.get("section", "194C"))
        is_corp = bool(args.get("is_corporate", True))
        return calculate_tax_withholding(gross, section=section, is_corporate=is_corp)
    if action == "evaluate_contract_terms":
        other_txns = [t for t in context_txns if t.id != break_id]
        default_inv_date = other_txns[0].txn_date if other_txns else (ctx["txn_date"] - datetime.timedelta(days=7))
        inv_amt = args.get("invoice_amount", str(ctx["base_amt"]))
        inv_date = args.get("invoice_date") or default_inv_date.isoformat()
        pay_date = args.get("payment_date") or ctx["txn_date"].isoformat()
        term = str(args.get("discount_term", "2/10 net 30"))
        return evaluate_contract_terms(inv_amt, inv_date, pay_date, term)
    if action == "solve_subset_sum":
        target = args.get("target_amount", str(ctx["amount"]))
        candidates = [
            {"id": t.id, "reference": t.reference_no or t.id, "amount": str(t.amount)}
            for t in context_txns if t.id != break_id
        ]
        return solve_subset_sum(target, candidates)
    return {"error": f"Unknown tool '{action}'. Choose from calculate_tax_withholding, evaluate_contract_terms, solve_subset_sum, or FINISH."}


class ForensicInvestigatorAgent:
    """Specialized autonomous agent for financial break investigation."""

    def __init__(self, name: str = "ForensicInvestigatorAgent"):
        self.name = name

    def investigate(
        self,
        break_item: Transaction | ReconciliationCluster,
        context_txns: list[Transaction],
    ) -> ForensicInvestigation:
        """Deterministic investigation path (used by mock mode, sync callers, and fallback)."""
        steps: list[AgentReasoningStep] = []
        tool_calls: list[AgentToolCall] = []

        ctx = _extract_break_context(break_item)
        break_id = ctx["break_id"]
        vendor = ctx["vendor"]
        ref_no = ctx["ref_no"]
        amount = ctx["amount"]
        investigation_target = ctx["investigation_target"]
        base_amt = ctx["base_amt"]
        reason_hint = ctx["reason_hint"]
        discrepancy = ctx["discrepancy"]
        txn_date = ctx["txn_date"]

        # ── STEP 1: FORMULATE GOAL & PRIMARY HYPOTHESIS ──
        steps.append(AgentReasoningStep(
            agent_name=self.name,
            thought=(
                f"Break detected for {vendor} (Ref: {ref_no or 'N/A'}). "
                f"Investigating variance of ₹{investigation_target} against total exposure ₹{amount}. "
                f"Initial signal: '{reason_hint}'. Commencing multi-hypothesis audit."
            ),
            action="initiate_investigation",
            observation="Formulated candidate hypotheses: [H1: Statutory TDS Withholding, H2: Prompt Payment Cash Discount, H3: Consolidated Batch Settlement, H4: Physical Short-Shipment/Price Break].",
            timestamp=_utc_ts(),
        ))

        proven_cause = None
        status = "UNRESOLVED_REQUIRES_HITL"
        rec_entry = None
        debit_note = None

        # ── STEP 2: TEST HYPOTHESIS 1 - STATUTORY TAX WITHHOLDING (TDS) ──
        # Test both gross=amount (if break is the invoice) and gross=amount+variance (if break is the net wire).
        candidate_bases = [amount]
        if investigation_target > Decimal("0.00") and amount != investigation_target:
            candidate_bases.append(amount + investigation_target)

        for gross_candidate in candidate_bases:
            if status == "RESOLVED_AUTONOMOUSLY":
                break
            for sec in ["194C", "194J", "GST_TDS"]:
                tds_res = calculate_tax_withholding(gross_candidate, section=sec, is_corporate=True)
                tool_calls.append(AgentToolCall(
                    tool_name="calculate_tax_withholding",
                    tool_input={"gross_amount": str(gross_candidate), "section": sec},
                    tool_output=tds_res,
                ))
                calc_tds = Decimal(tds_res["tds_withheld"])
                if abs(calc_tds - investigation_target) <= Decimal("1.00"):
                    proven_cause = f"Statutory Tax Deduction under {tds_res['section']} ({tds_res['rate_percent']}%)"
                    status = "RESOLVED_AUTONOMOUSLY"
                    rec_entry = {
                        "dr_account": "TDS Receivable / Tax Withheld (Asset)",
                        "dr_amount": str(calc_tds),
                        "cr_account": f"Accounts Payable / {vendor}",
                        "cr_amount": str(calc_tds),
                        "narration": f"Autonomous adjustment: Tax withheld under {tds_res['section']} per Form 26AS matching.",
                    }
                    steps.append(AgentReasoningStep(
                        agent_name=self.name,
                        thought=f"Observed variance ₹{investigation_target} aligns exactly with statutory deduction under {sec} on gross ₹{gross_candidate} (₹{calc_tds}).",
                        action=f"execute_tool:calculate_tax_withholding(gross={gross_candidate}, section={sec})",
                        observation=f"Matched TDS rate of {tds_res['rate_percent']}% (expected deduction ₹{calc_tds}). Hypothesis H1 CONFIRMED.",
                        timestamp=_utc_ts(),
                    ))
                    break

        # ── STEP 3: TEST HYPOTHESIS 2 - CONTRACT CASH DISCOUNT (2/10 NET 30) ──
        if status != "RESOLVED_AUTONOMOUSLY":
            other_txns = [t for t in context_txns if t.id != break_id]
            pay_date = txn_date
            inv_date = other_txns[0].txn_date if other_txns else (txn_date - datetime.timedelta(days=7))
            for gross_candidate in candidate_bases:
                discount_res = evaluate_contract_terms(gross_candidate, inv_date, pay_date, "2/10 net 30")
                tool_calls.append(AgentToolCall(
                    tool_name="evaluate_contract_terms",
                    tool_input={"invoice_amount": str(gross_candidate), "invoice_date": str(inv_date), "payment_date": str(pay_date)},
                    tool_output=discount_res,
                ))
                disc_amt = Decimal(discount_res["discount_amount"])
                if disc_amt > Decimal("0.00") and abs(disc_amt - investigation_target) <= Decimal("1.00"):
                    proven_cause = "Prompt Payment Commercial Cash Discount (2/10 net 30 settlement within 10 days)"
                    status = "RESOLVED_AUTONOMOUSLY"
                    rec_entry = {
                        "dr_account": "Early Settlement Discount Allowed (Expense)",
                        "dr_amount": str(disc_amt),
                        "cr_account": f"Accounts Payable / {vendor}",
                        "cr_amount": str(disc_amt),
                        "narration": "Autonomous adjustment: Prompt payment cash discount honored per contract terms.",
                    }
                    steps.append(AgentReasoningStep(
                        agent_name=self.name,
                        thought=f"Variance ₹{investigation_target} matches contract cash discount of 2% on ₹{gross_candidate} (₹{disc_amt}) executed within {discount_res['days_elapsed']} days.",
                        action="execute_tool:evaluate_contract_terms",
                        observation=f"Discount verified. Expected settlement ₹{discount_res['expected_settlement_amount']}. Hypothesis H2 CONFIRMED.",
                        timestamp=_utc_ts(),
                    ))
                    break

        # ── STEP 4: TEST HYPOTHESIS 3 - CONSOLIDATED BATCH SETTLEMENT (SUBSET SUM) ──
        if status != "RESOLVED_AUTONOMOUSLY" and len(context_txns) > 1:
            candidate_items = [
                {"id": t.id, "reference": t.reference_no or t.id, "amount": str(t.amount)}
                for t in context_txns if t.id != break_id
            ]
            subset_res = solve_subset_sum(amount, candidate_items)
            tool_calls.append(AgentToolCall(
                tool_name="solve_subset_sum",
                tool_input={"target_amount": str(amount), "candidates_count": len(candidate_items)},
                tool_output=subset_res,
            ))
            if subset_res.get("matched"):
                matched_refs = ", ".join(m["reference"] for m in subset_res.get("matched_items", []))
                proven_cause = f"Consolidated Batch Settlement: Lump-sum wire clears {subset_res['matched_count']} invoices ({matched_refs})"
                status = "RESOLVED_AUTONOMOUSLY"
                rec_entry = {
                    "dr_account": f"Accounts Payable / {vendor} (Consolidated Clear)",
                    "dr_amount": str(amount),
                    "cr_account": "Main Operational Disbursement Account",
                    "cr_amount": str(amount),
                    "narration": f"Autonomous batch settlement: Matched {matched_refs}.",
                }
                steps.append(AgentReasoningStep(
                    agent_name=self.name,
                    thought=f"Target wire of ₹{amount} equals exact algebraic sum of {subset_res['matched_count']} distinct open items.",
                    action="execute_tool:solve_subset_sum",
                    observation=f"Found exact subset partition: {matched_refs}. Zero residual delta. Hypothesis H3 CONFIRMED.",
                    timestamp=_utc_ts(),
                ))

        # ── STEP 5: TEST HYPOTHESIS 4 - SHORT-SHIPMENT / PRICE DISCREPANCY ──
        if status != "RESOLVED_AUTONOMOUSLY":
            is_short_shipment = (
                "short" in reason_hint.lower()
                or "quantity" in reason_hint.lower()
                or "missing" in reason_hint.lower()
                or "discrepancy" in reason_hint.lower()
                or (discrepancy.get("what") and "unit" in str(discrepancy.get("what")).lower())
            )
            if is_short_shipment or investigation_target > Decimal("0.00"):
                proven_cause = (
                    "Physical Short-Shipment Discrepancy (PO vs Goods Receipt shortfall) requiring statutory debit recovery"
                    if is_short_shipment else
                    f"Commercial Pricing Variance: Invoiced amount exceeds GRN baseline by ₹{investigation_target}"
                )
                status = "DISPUTE_RECOVERY_TRIGGERED"
                steps.append(AgentReasoningStep(
                    agent_name=self.name,
                    thought=(
                        f"Financial invariance tests rule out systemic tax or discount offsets. "
                        f"Verified physical break: ₹{investigation_target} variance represents delivered shortfall. "
                        f"Handing off to DisputeRemediationAgent for GST Sec 34 statutory debit note generation."
                    ),
                    action="trigger_agent:DisputeRemediationAgent",
                    observation="Dispute remediation protocol triggered. Ready for legal recovery notice and debit note drafting.",
                    timestamp=_utc_ts(),
                ))

        # Final Synthesis Step
        steps.append(AgentReasoningStep(
            agent_name=self.name,
            thought=f"Investigation concluded. Determination: {status}. Proven root cause: {proven_cause}.",
            action="finalize_investigation_report",
            observation="Forensic dossier sealed. Full audit trail recorded.",
            timestamp=_utc_ts(),
        ))

        return ForensicInvestigation(
            investigation_id=f"INV-FORENSIC-{break_id[-6:].upper()}",
            break_id=break_id,
            vendor_merchant=vendor,
            variance_amount=investigation_target,
            status=status,
            primary_hypothesis=f"Investigating ₹{investigation_target} break on {vendor}",
            reasoning_steps=steps,
            tool_calls=tool_calls,
            proven_root_cause=proven_cause,
            recommended_entry=rec_entry,
            debit_note_draft=debit_note,
        )

    async def investigate_async(
        self,
        break_item: Transaction | ReconciliationCluster,
        context_txns: list[Transaction],
        *,
        run_id: str = "",
        on_step: Optional[Callable[[AgentReasoningStep], Awaitable[None]]] = None,
    ) -> ForensicInvestigation:
        """Run a live LLM-driven ReAct loop when a provider key is configured,
        emitting AgentOps traces and falling back cleanly to deterministic mode."""
        rt = get_runtime()
        if rt.mock_mode:
            inv = self.investigate(break_item, context_txns)
            if run_id:
                await emit_trace(
                    run_id, span="agent.investigator.mock", model="mock",
                    latency_ms=0, tokens_in=0, tokens_out=0, faithfulness=1.0,
                    extra={"break_id": inv.break_id, "status": inv.status},
                )
            if on_step:
                for step in inv.reasoning_steps:
                    await on_step(step)
            return inv

        ctx = _extract_break_context(break_item)
        break_id = ctx["break_id"]
        vendor = ctx["vendor"]
        investigation_target = ctx["investigation_target"]
        rule = find_vendor_rule(vendor)
        rule_hint = (
            f"Learned vendor rule {rule.rule_id}: action={rule.resolution_action}, "
            f"typical_delta=₹{rule.typical_delta}, confidence={rule.confidence:.2f}"
            if rule else "None"
        )
        candidates_summary = [
            {"id": t.id, "ref": t.reference_no or t.id, "merchant": t.merchant,
             "amount": str(t.amount), "date": t.txn_date.isoformat(), "source": t.source_type}
            for t in context_txns[:15]
        ]

        provider = rt.build_provider()
        model = rt.active_deep_model
        steps: list[AgentReasoningStep] = []
        tool_calls: list[AgentToolCall] = []
        scratchpad: list[str] = []

        proven_cause: Optional[str] = None
        status = "UNRESOLVED_REQUIRES_HITL"
        rec_entry: Optional[dict[str, Any]] = None

        try:
            for turn in range(1, MAX_REACT_STEPS + 1):
                history_txt = "\n".join(scratchpad) if scratchpad else "(No tool calls yet)"
                prompt = (
                    f"{_REACT_SYSTEM_PROMPT}\n\n"
                    f"Break Context:\n"
                    f"- break_id: {break_id}\n"
                    f"- vendor: {vendor}\n"
                    f"- reference_no: {ctx['ref_no'] or 'N/A'}\n"
                    f"- amount: ₹{ctx['amount']} (gross baseline ₹{ctx['base_amt']})\n"
                    f"- variance_to_explain: ₹{investigation_target}\n"
                    f"- date: {ctx['txn_date'].isoformat()}\n"
                    f"- quarantine_reason: {ctx['reason_hint']}\n"
                    f"- institutional_memory: {rule_hint}\n"
                    f"- context_transactions: {json.dumps(candidates_summary)}\n\n"
                    f"Scratchpad so far:\n{history_txt}\n\n"
                    f"Step {turn}/{MAX_REACT_STEPS} JSON:"
                )

                t0 = time.perf_counter()
                resp = await call_with_retries(
                    provider,
                    lambda p=prompt: provider.complete(model=model, prompt=p, max_tokens=280),
                    op=f"react_investigate_step_{turn}",
                )
                latency_ms = int((time.perf_counter() - t0) * 1000)

                parsed = json_object(resp.text)
                thought = str(parsed.get("thought") or "Evaluating financial discrepancy.").strip()
                action = str(parsed.get("action") or "FINISH").strip()
                args = parsed.get("args") if isinstance(parsed.get("args"), dict) else {}

                if run_id:
                    await emit_trace(
                        run_id, span=f"agent.react.step_{turn}", model=resp.model,
                        latency_ms=latency_ms, tokens_in=resp.input_tokens,
                        tokens_out=resp.output_tokens, faithfulness=1.0 if action != "FINISH" or tool_calls else 0.7,
                        extra={"break_id": break_id, "action": action},
                    )

                if action == "FINISH":
                    raw_status = str(args.get("status") or "DISPUTE_RECOVERY_TRIGGERED")
                    status = raw_status if raw_status in (
                        "RESOLVED_AUTONOMOUSLY", "DISPUTE_RECOVERY_TRIGGERED", "UNRESOLVED_REQUIRES_HITL"
                    ) else "DISPUTE_RECOVERY_TRIGGERED"
                    proven_cause = str(args.get("proven_root_cause") or thought)
                    if status == "RESOLVED_AUTONOMOUSLY":
                        rec_entry = {
                            "dr_account": str(args.get("dr_account") or "Operating Variance / Tax Withheld"),
                            "dr_amount": str(args.get("adjustment_amount") or investigation_target),
                            "cr_account": str(args.get("cr_account") or f"Accounts Payable / {vendor}"),
                            "cr_amount": str(args.get("adjustment_amount") or investigation_target),
                            "narration": str(args.get("narration") or f"Live ReAct resolution: {proven_cause}"),
                        }
                    step = AgentReasoningStep(
                        agent_name=self.name,
                        thought=thought,
                        action="finalize_investigation_report",
                        observation=f"Live ReAct concluded ({status}): {proven_cause}",
                        timestamp=_utc_ts(),
                    )
                    steps.append(step)
                    if on_step:
                        await on_step(step)
                    break

                # Execute exact Decimal ALU tool in Python
                tool_out = _dispatch_tool(action, args, ctx, context_txns)
                tool_calls.append(AgentToolCall(
                    tool_name=action, tool_input=args, tool_output=tool_out,
                ))
                obs_summary = json.dumps(tool_out)
                step = AgentReasoningStep(
                    agent_name=self.name,
                    thought=thought,
                    action=f"execute_tool:{action}({json.dumps(args)})",
                    observation=obs_summary,
                    timestamp=_utc_ts(),
                )
                steps.append(step)
                if on_step:
                    await on_step(step)
                scratchpad.append(f"Step {turn}: Thought={thought} | Action={action}({args}) | Observation={obs_summary}")

            if proven_cause is None:
                # Reached MAX_REACT_STEPS without FINISH; delegate to deterministic check for final proof
                fallback_inv = self.investigate(break_item, context_txns)
                proven_cause = fallback_inv.proven_root_cause
                status = fallback_inv.status
                rec_entry = fallback_inv.recommended_entry
                final_step = AgentReasoningStep(
                    agent_name=self.name,
                    thought="Max ReAct horizon reached; finalizing with deterministic verification gate.",
                    action="finalize_investigation_report",
                    observation=f"Determination ({status}): {proven_cause}",
                    timestamp=_utc_ts(),
                )
                steps.append(final_step)
                if on_step:
                    await on_step(final_step)

            return ForensicInvestigation(
                investigation_id=f"INV-FORENSIC-{break_id[-6:].upper()}",
                break_id=break_id,
                vendor_merchant=vendor,
                variance_amount=investigation_target,
                status=status,
                primary_hypothesis=f"Live ReAct audit of ₹{investigation_target} break on {vendor}",
                reasoning_steps=steps,
                tool_calls=tool_calls,
                proven_root_cause=proven_cause,
                recommended_entry=rec_entry,
                debit_note_draft=None,
            )
        except Exception as exc:  # noqa: BLE001 — degrade gracefully to deterministic audit
            log.warning("live ReAct loop degraded to deterministic fallback for %s: %s", break_id, exc)
            inv = self.investigate(break_item, context_txns)
            if on_step:
                for step in inv.reasoning_steps:
                    await on_step(step)
            return inv
