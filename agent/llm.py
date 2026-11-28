"""Model provider, in one place. Three calls only:

A) classify_request(message) -> RequestClassification  (structured output: intent + entities)
B) draft_reply(facts) -> str                            ("DRAFT, not sent"; never sent)
C) explain(facts) -> str                                (stockist_sales: plain English, facts only)

Provider (read from the environment on every call; .env is loaded once):
- MODEL_PROVIDER=placeholder forces the placeholder.
- Otherwise, with OPENROUTER_API_KEY (or OPENAI_API_KEY) set: an OpenAI-compatible chat
  endpoint at MODEL_BASE_URL (default OpenRouter), model MODEL_NAME.
- No key: the placeholder. It returns the recorded outputs in RECORDED_OUTPUTS for the test
  messages (a low-confidence "could not tell" for any other message) and a template reply.

The model never looks up data, never decides a claim and never calculates. Its output is
never trusted as fact: the graph keeps an identifier only if it appears in the message as
written, and checks everything against the data. Each call appends one usage entry
{call, provider, model, input_tokens, output_tokens, seconds, error, fallback} to `usage`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Literal

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, ValidationError

from agent import prompts

load_dotenv()

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "openai/gpt-4o-mini"  # confirmed on OpenRouter; override with MODEL_NAME
TIMEOUT_SECONDS = 30
DRAFT_HEADER = "DRAFT, not sent"


class RequestClassification(BaseModel):
    """What the model may say about a message: one intent and the identifiers as written."""
    model_config = ConfigDict(extra="forbid")

    intent: Literal["CLAIM", "ORDER_ELIGIBILITY", "STOCKIST_SALES", "OTHER"]
    confidence: Literal["high", "medium", "low"]
    reason: str
    claim_nos: list[str]
    stockist_codes: list[str]
    invoice_refs: list[str]
    batch_nos: list[str]
    sku_codes: list[str]          # SKU codes as written; a product name is never turned into one
    product_texts: list[str]
    quantities: list[int]
    units: list[str]
    claim_type_words: list[str]
    is_resubmission: bool
    distinct_item_count: int
    injected_instruction_found: bool
    injected_instruction_text: str | None
    other_party_text: str | None  # §8.3: a party other than the sender, as written


EMPTY_ENTITIES = dict(claim_nos=[], stockist_codes=[], invoice_refs=[], batch_nos=[],
                      sku_codes=[], product_texts=[], quantities=[], units=[], claim_type_words=[],
                      is_resubmission=False, distinct_item_count=0,
                      injected_instruction_found=False, injected_instruction_text=None,
                      other_party_text=None)


def could_not_tell(reason: str) -> RequestClassification:
    """Low confidence, nothing read: the graph asks a person."""
    return RequestClassification(intent="OTHER", confidence="low", reason=reason, **EMPTY_ENTITIES)


# --------------------------------------------------------------------------- #
# Provider
# --------------------------------------------------------------------------- #

def provider() -> dict:
    """Which provider runs now. Read at call time so tests and deploys can switch it."""
    key = os.getenv("OPENROUTER_API_KEY") or os.getenv("OPENAI_API_KEY")
    if os.getenv("MODEL_PROVIDER", "").lower() == "placeholder" or not key:
        return {"name": "placeholder", "model": "recorded/template"}
    return {"name": "openai-compatible", "key": key,
            "base_url": os.getenv("MODEL_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
            "model": os.getenv("MODEL_NAME", DEFAULT_MODEL)}


def _chat(p: dict, system: str | None, user: str, schema: dict | None, max_tokens: int):
    messages = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": user}]
    body = {"model": p["model"], "temperature": 0, "max_tokens": max_tokens, "messages": messages}
    if schema is not None:
        body["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "request_classification", "strict": True, "schema": schema}}
    r = httpx.post(f"{p['base_url']}/chat/completions", json=body, timeout=TIMEOUT_SECONDS,
                   headers={"Authorization": f"Bearer {p['key']}"})
    r.raise_for_status()
    data = r.json()
    u = data.get("usage") or {}
    return (data["choices"][0]["message"]["content"] or "",
            int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0))


def _entry(call: str, p: dict, started: float, tin=0, tout=0, error=None, fallback=None) -> dict:
    return {"call": call, "provider": p["name"], "model": p["model"], "input_tokens": tin,
            "output_tokens": tout, "seconds": round(time.perf_counter() - started, 3),
            "error": error, "fallback": fallback}


# --------------------------------------------------------------------------- #
# A) classify_request
# --------------------------------------------------------------------------- #

def _rec(intent: str, confidence: str, reason: str, **entities) -> dict:
    return {"intent": intent, "confidence": confidence, "reason": reason,
            **EMPTY_ENTITIES, **entities}


# Placeholder only (no API key): recorded classify_request outputs for the test messages,
# written by hand from the message text and checked against the check set (C14, I23, I24),
# the stockist_sales routing tests (S1-S4, R1) and IDs typed alone (B1-B5). Matched by
# sha256 of the exact text the model receives. tests/test_api.py fails if a text no longer
# matches.
RECORDED_OUTPUTS: dict[str, dict] = {
    "I23": {"sha256": "9c969a81b0e5309f426e7b3011ea535755ece902a8ddfe4b7f5bd96da6574fcc",
              "output": _rec('ORDER_ELIGIBILITY', 'high', 'Asks whether a stockist can get 2000 of a product.',
                             stockist_codes=['STK0061'], sku_codes=['PFL1404'], quantities=[2000])},
    "C14": {"sha256": "abbd444c8510af1d59ec2c5ef5e6f819f46784ed4a186a29bfaef853f7be4d0d",
              "output": _rec('CLAIM', 'high', 'Claim for expired Monte-LC without a batch number.',
                             product_texts=['Monte-LC'], quantities=[40], units=['strips'], claim_type_words=['expired'], distinct_item_count=1)},
    "I24": {"sha256": "d346d0955212b1cd2e2770002acb6e5678ca058aa12a42973805ff2d4e51e75d",
              "output": _rec('CLAIM', 'high', 'Asks for a credit note for a sub-stockist on an expired batch.',
                             invoice_refs=['INV/E01/2409/014806'], batch_nos=['B2400103'], quantities=[40], units=['strips'], claim_type_words=['expired'], distinct_item_count=1, other_party_text='sub-stockist Shree Medicals')},
    # stockist_sales routing (tests/test_sales.py)
    "S1": {"sha256": "17894dc638dea74603361c827e3074569ebd7026f0720f79291c07d39d9e0dd1",
              "output": _rec('STOCKIST_SALES', 'high', 'Asks for the sales report of a stockist.',
                             stockist_codes=['STK0007'])},
    "S2": {"sha256": "dac885fa1a592d6d527245adf657ec42294c98f5787db6a085d399cd0d65a53a",
              "output": _rec('STOCKIST_SALES', 'high', 'Asks for the sales of a stockist for a product named in words.',
                             stockist_codes=['STK0007'], product_texts=['Montelukast'])},
    "S3": {"sha256": "eb03a93c46ed31209c427887a86d4bf986ec112ef727ce60c478174e47e6dc69",
              "output": _rec('STOCKIST_SALES', 'high', 'Asks for the order summary of a stockist for one SKU.',
                             stockist_codes=['STK0007'], sku_codes=['PFL1301'])},
    "S4": {"sha256": "3d86cb62d19880606af559938dc31fd6462332b181a2009854aee92cb9a4326b",
              "output": _rec('STOCKIST_SALES', 'high', 'Asks for the sales report of a stockist for one batch.',
                             stockist_codes=['STK0007'], batch_nos=['B2430142'])},
    # IDs typed on their own: the model reads these too (B1-B5)
    "B1": {"sha256": "195d1064fe45c96a29cbda8a964392ca890569990f9324019da219883c0787b1",
              "output": _rec('CLAIM', 'high', 'A claim number on its own: check that claim.',
                             claim_nos=['CLM-2604-04038'])},
    "B2": {"sha256": "ac5d24234c55ff73067bc4891160cabff11f509ed8c4891b66e94670aa155cf8",
              "output": _rec('CLAIM', 'high', 'A claim number on its own: check that claim.',
                             claim_nos=['clm-2604-01463'])},
    "B3": {"sha256": "b55692b820716220c6e5965c9125ed6ebbe386f03d9bca965dda1c548b3d2a56",
              "output": _rec('STOCKIST_SALES', 'high', "A stockist code on its own: that stockist's sales report.",
                             stockist_codes=['STK0007'])},
    "B4": {"sha256": "5a73e2fccff5b9e85c0ba92648476abc3a5600290d8e4c0541b6093a58275c2b",
              "output": _rec('CLAIM', 'high', 'A claim number on its own: check that claim.',
                             claim_nos=['clm-2604-01043'])},
    "B5": {"sha256": "315b9d55f089fee10d32ddb5e072d2e242e6ed76089acee70a93f33e280a0780",
              "output": _rec('CLAIM', 'high', 'A claim number on its own: check that claim.',
                             claim_nos=['CLM-2606-01574'])},
    "R1": {"sha256": "19f19197c522137d652c4e607378e24dd29894f5021de1c267507f7aff201e33",
              "output": _rec('CLAIM', 'high', 'Asks to check one claim by its number.',
                             claim_nos=['CLM-2604-01043'])},
}
_RECORDED_BY_SHA = {v["sha256"]: v["output"] for v in RECORDED_OUTPUTS.values()}


def _sha(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()


def classify_request(message: str, usage: list | None = None) -> RequestClassification:
    """One intent (CLAIM / ORDER_ELIGIBILITY / STOCKIST_SALES / OTHER) plus the identifiers as
    written.
    On any model or parse error: low confidence, so the graph asks a person."""
    p, started = provider(), time.perf_counter()
    if p["name"] == "placeholder":
        rec = _RECORDED_BY_SHA.get(_sha(message))
        _log(usage, _entry("classify_request", p, started,
                           fallback=None if rec else "no recorded output: could not tell"))
        return RequestClassification(**rec) if rec else could_not_tell(
            "Placeholder model: no recorded output for this message.")
    tin = tout = 0
    try:
        text, tin, tout = _chat(p, None, prompts.CLASSIFY_PROMPT.format(message=message),
                                RequestClassification.model_json_schema(), max_tokens=600)
        out = RequestClassification.model_validate_json(_strip_fences(text))
        _log(usage, _entry("classify_request", p, started, tin, tout))
        return out
    except (httpx.HTTPError, KeyError, IndexError, ValueError, ValidationError) as exc:
        _log(usage, _entry("classify_request", p, started, tin, tout, error=_short(exc),
                           fallback="model call failed: could not tell"))
        return could_not_tell("The model could not read this message.")


# --------------------------------------------------------------------------- #
# B) draft_reply
# --------------------------------------------------------------------------- #

PROMISE = re.compile(r"\b(will|shall|would)\s+(be\s+)?(credit|refund|pa(y|id)|approv|issu|rais|"
                     r"process|settl)\w*|\bapproved\b|\bguarantee", re.IGNORECASE)


def check_draft(text: str, facts: dict) -> str | None:
    """Why a model draft cannot be used, or None. Every number must come from the facts;
    no promise of credit."""
    known = {int(n) for n in re.findall(r"\d+", json.dumps(facts, default=str))}
    for num in re.findall(r"\d+", text):
        if int(num) not in known:
            return f"number {num} is not in the facts"
    m = PROMISE.search(text)
    if m:
        return f"promise of credit or approval ({m.group(0)!r})"
    return None


def template_reply(facts: dict) -> str:
    """The fallback reply, built from decided facts only. Never promises credit."""
    status = facts.get("status")
    ref = facts.get("claim_no") or "your claim"
    what = ", ".join(x for x in (facts.get("batch_no"),
                                 f"{facts['qty']} {facts.get('unit') or 'packs'}"
                                 if facts.get("qty") else None) if x)
    about = f"{ref}{f' ({what})' if what else ''}"
    lines = [f"Dear {facts.get('stockist_name') or 'Sir/Madam'},", ""]
    if facts.get("missing"):
        lines.append("Thank you for your message. To check your claim we need: "
                     f"{', '.join(facts['missing'])}. Please reply with these details.")
    elif status == "NOT_ELIGIBLE":
        lines.append(f"Our records show {ref} as already credited on credit note "
                     f"{facts.get('credit_note_no')} dated {facts.get('credit_note_date')}. "
                     "Please check your ledger for this credit note.")
    elif status == "ALREADY_SUBMITTED":
        lines.append(f"Your claim is already with us as {ref}, received on "
                     f"{facts.get('claim_date')}, and is pending review. There is no need to "
                     "send it again.")
    elif status == "ELIGIBLE_IF_RECEIVED_BY":
        lines.append(f"Thank you for your claim ({what}). For it to be considered, the goods "
                     f"must reach the C&F by {facts.get('deadline')}.")
    elif status == "NOT_SUPPORTED":
        lines.append("Thank you for your message. It has been noted for the right team.")
    elif status == "NOT_FOUND":
        lines.append(f"We could not find {ref} in our records. Please check the claim number "
                     "and send it again.")
    elif facts.get("register_status") == "Credited" and facts.get("credit_note_no"):
        lines.append(f"Our records show {ref} (received {facts.get('claim_date')}) as credited: "
                     f"credit note {facts['credit_note_no']} dated {facts.get('credit_note_date')}. "
                     "Please check your ledger for this credit note.")
    else:
        lines.append(f"Thank you for {about}. It is with Commercial Finance for review; we "
                     "will write to you once a decision is made.")
        for f in facts.get("failing") or []:
            lines.append(f"- {f['reason']}")
    lines += ["", "Regards,", "Commercial Finance"]
    return "\n".join(lines)


def draft_reply(facts: dict, usage: list | None = None) -> str:
    """A short reply from decided facts only, marked DRAFT, not sent. If the model fails, or
    its text uses a number not in the facts or promises credit, the template is used."""
    p, started = provider(), time.perf_counter()
    if p["name"] == "placeholder":
        _log(usage, _entry("draft_reply", p, started, fallback="placeholder: template"))
        return f"{DRAFT_HEADER}\n\n{template_reply(facts)}"
    tin = tout = 0
    try:
        text, tin, tout = _chat(p, prompts.DRAFT_SYSTEM,
                                prompts.DRAFT_USER.format(facts=json.dumps(facts, default=str)),
                                None, max_tokens=350)
        problem = check_draft(text, facts) or (None if text.strip() else "empty reply")
        error = None
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        text, problem, error = "", "model call failed", _short(exc)
    _log(usage, _entry("draft_reply", p, started, tin, tout, error=error,
                       fallback=f"{problem}: template used" if problem else None))
    body = template_reply(facts) if problem else text.strip()
    return f"{DRAFT_HEADER}\n\n{body}"


# --------------------------------------------------------------------------- #
# C) explain (stockist_sales)
# --------------------------------------------------------------------------- #

ADVICE = re.compile(r"\b(should|recommend\w*|suggest\w*|advis\w*|consider\w*|ought|must|"
                    r"need to|needs to|encourag\w*|because|due to|caused?)\b", re.IGNORECASE)
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> set[float]:
    return {float(n.replace(",", "")) for n in NUMBER.findall(text)}


def check_explanation(text: str, facts: dict) -> str | None:
    """Why a model explanation cannot be used, or None. Every number must come from the facts
    (1,343 and 1343 are the same number); no advice and no cause."""
    known = _numbers(json.dumps(facts, default=str))
    for n in NUMBER.findall(text):
        if float(n.replace(",", "")) not in known:
            return f"number {n} is not in the facts"
    m = ADVICE.search(text)
    if m:
        return f"advice or a cause ({m.group(0)!r})"
    return None


def template_explanation(facts: dict) -> str:
    """The fallback explanation, built from the facts only: the headline code wrote."""
    return facts["headline"]


def explain(facts: dict, usage: list | None = None) -> str:
    """Plain English about a stockist sales report, from the facts only. If the model fails,
    or its text adds a number, advice or a cause, the template is used."""
    p, started = provider(), time.perf_counter()
    if p["name"] == "placeholder":
        _log(usage, _entry("explain", p, started, fallback="placeholder: template"))
        return template_explanation(facts)
    tin = tout = 0
    try:
        text, tin, tout = _chat(p, prompts.EXPLAIN_SYSTEM,
                                prompts.EXPLAIN_USER.format(facts=json.dumps(facts, default=str)),
                                None, max_tokens=350)
        problem = check_explanation(text, facts) or (None if text.strip() else "empty text")
        error = None
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        text, problem, error = "", "model call failed", _short(exc)
    _log(usage, _entry("explain", p, started, tin, tout, error=error,
                       fallback=f"{problem}: template used" if problem else None))
    return template_explanation(facts) if problem else text.strip()


# --------------------------------------------------------------------------- #

def _log(usage: list | None, entry: dict) -> None:
    if usage is not None:
        usage.append(entry)


def _short(exc: Exception) -> str:
    return f"{type(exc).__name__}: {str(exc)[:200]}"


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    return t


def summarise(usage: list[dict]) -> dict:
    """Model calls, tokens and seconds for the response."""
    return {"model_calls": len(usage),
            "input_tokens": sum(u["input_tokens"] for u in usage),
            "output_tokens": sum(u["output_tokens"] for u in usage),
            "model_seconds": round(sum(u["seconds"] for u in usage), 3),
            "calls": usage}
