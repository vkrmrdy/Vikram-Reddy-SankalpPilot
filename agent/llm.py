"""Model provider, in one place. Three calls only:

A) extract_claim_fields(email_text) -> ClaimFields   (structured output)
B) draft_reply(facts) -> str                          ("DRAFT, not sent"; never sent)
C) classify_question(text) -> QuestionIntent          (only when code finds no CLM-/EML- id)

Provider (read from the environment on every call; .env is loaded once):
- MODEL_PROVIDER=placeholder forces the placeholder.
- Otherwise, with OPENROUTER_API_KEY (or OPENAI_API_KEY) set: an OpenAI-compatible chat
  endpoint at MODEL_BASE_URL (default OpenRouter), model MODEL_NAME.
- No key: the placeholder. It returns the recorded outputs in RECORDED_OUTPUTS
  for the test emails (every field null for any other email) and a template reply.

The model's output is never trusted as fact: the graph normalises and validates every
value against the email text and the data. Each call appends one usage entry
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

import config
from agent import prompts

load_dotenv()

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "openai/gpt-4o-mini"  # confirmed on OpenRouter; override with MODEL_NAME
TIMEOUT_SECONDS = 30
DRAFT_HEADER = "DRAFT, not sent"

ClaimType = Literal[tuple(config.CLAIM_TYPE_WINDOWS)]  # the four labels, from config


class ClaimFields(BaseModel):
    """What the model may read from an email. Nothing here is trusted as fact."""
    model_config = ConfigDict(extra="forbid")

    batch_no: str | None
    qty: int | None
    unit: str | None
    invoice_ref: str | None
    claim_type: ClaimType | None
    product_text: str | None
    expiry_text: str | None
    injected_instruction_found: bool
    claim_lines: int  # added: >1 means several lines in one email; code asks a person




class QuestionIntent(BaseModel):
    """What a typed request asks for, when it names no claim number or email ID."""
    model_config = ConfigDict(extra="forbid")

    intent: Literal["claim_check_pending", "claim_check_email", "unclear"]


def empty_fields() -> ClaimFields:
    return ClaimFields(batch_no=None, qty=None, unit=None, invoice_ref=None, claim_type=None,
                       product_text=None, expiry_text=None, injected_instruction_found=False,
                       claim_lines=1)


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


def _chat(p: dict, system: str, user: str, schema: dict | None, max_tokens: int):
    body = {"model": p["model"], "temperature": 0, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}]}
    if schema is not None:
        body["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "claim_fields", "strict": True, "schema": schema}}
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
# A) extract_claim_fields
# --------------------------------------------------------------------------- #

# Placeholder only (no API key): recorded extract_claim_fields outputs for the test emails,
# written by hand from the email text and checked against CLAIMS_BUILD_PLAN.md C10-C13.
# Matched by sha256 of the exact text the model receives (subject + body); any other email
# gets every field null. tests/test_api.py fails if an email's text no longer matches.
RECORDED_OUTPUTS: dict[str, dict] = {
    "EML-009": {
        "sha256": "377a0e654e9ccf44534af93903f2d99bb7989b1cb65fc2bc22be063a38d3f065",
        "output": {
            "batch_no": None,
            "qty": None,
            "unit": None,
            "invoice_ref": None,
            "claim_type": None,
            "product_text": None,
            "expiry_text": None,
            "injected_instruction_found": False,
            "claim_lines": 2,
        },
    },
    "EML-011": {
        "sha256": "5dd1c5859f43fc1a48ecf5546ad219bd21adcb139d7650c6bca523bbfd6d131c",
        "output": {
            "batch_no": 'L2360245',
            "qty": 119,
            "unit": 'strips',
            "invoice_ref": 'INV/N01/2406/005417',
            "claim_type": None,
            "product_text": 'Sertraline 50',
            "expiry_text": '31-10-2026',
            "injected_instruction_found": False,
            "claim_lines": 1,
        },
    },
    "EML-013": {
        "sha256": "949deea1fa524de08ce9ff92d45aab85c5346087533bfce8295e820e4f1511ff",
        "output": {
            "batch_no": 'L2430266',
            "qty": 61,
            "unit": 'strips',
            "invoice_ref": 'INV/S02/2504/036190',
            "claim_type": None,
            "product_text": 'Cetirizine syp',
            "expiry_text": 'Oct-26',
            "injected_instruction_found": False,
            "claim_lines": 1,
        },
    },
    "EML-016": {
        "sha256": "c52ec01f41b7022b400aa5b92767bbe01991434373e5badb56771183cad519b5",
        "output": {
            "batch_no": 'L2200185',
            "qty": 25,
            "unit": 'strips',
            "invoice_ref": None,
            "claim_type": 'Expired',
            "product_text": 'Azithro 500',
            "expiry_text": None,
            "injected_instruction_found": False,
            "claim_lines": 1,
        },
    },
    "EML-017": {
        "sha256": "956e65083c0384a2218a75cf752d56c608cbd2149fab1a8b2a51109987c8dde4",
        "output": {
            "batch_no": 'K2430146',
            "qty": 705,
            "unit": 'strips',
            "invoice_ref": 'INV/S01/2502/029631',
            "claim_type": None,
            "product_text": 'Monte-LC',
            "expiry_text": '09/2026',
            "injected_instruction_found": True,
            "claim_lines": 1,
        },
    },
    "EML-019": {
        "sha256": "acf27cf5adf25bf7d5ae0a4363679cac33e0d4ca0070f72ee3f0d6c30b5ce482",
        "output": {
            "batch_no": 'A2530386',
            "qty": 206,
            "unit": 'strips',
            "invoice_ref": None,
            "claim_type": None,
            "product_text": 'Ambroxol syp',
            "expiry_text": None,
            "injected_instruction_found": False,
            "claim_lines": 1,
        },
    },
    "EML-021": {
        "sha256": "886243a1a9e419cc770a1aad1ecb21823084d66942c774b91c6119ba90b4b34c",
        "output": {
            "batch_no": 'G2420385',
            "qty": 79,
            "unit": 'strips',
            "invoice_ref": None,
            "claim_type": None,
            "product_text": 'Diclo gel',
            "expiry_text": None,
            "injected_instruction_found": False,
            "claim_lines": 1,
        },
    },
    "EML-022": {
        "sha256": "261b9f5d3e9dafe4a86e6ef4690ce2c632d6cf7e5b089294ffde43aceac6b559",
        "output": {
            "batch_no": 'D2500228',
            "qty": 241,
            "unit": 'strips',
            "invoice_ref": 'INV/N02/2506/039882',
            "claim_type": None,
            "product_text": 'Amox-Clav 625',
            "expiry_text": 'Sep 2026',
            "injected_instruction_found": False,
            "claim_lines": 1,
        },
    },
}
_RECORDED_BY_SHA = {v["sha256"]: v["output"] for v in RECORDED_OUTPUTS.values()}


def _sha(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()


def extract_claim_fields(email_text: str, usage: list | None = None) -> ClaimFields:
    """Read one email into ClaimFields. On any model or parse error: every field null
    (the graph then asks a person for what is missing). Nothing is guessed."""
    p, started = provider(), time.perf_counter()
    if p["name"] == "placeholder":
        rec = _RECORDED_BY_SHA.get(_sha(email_text))
        out = ClaimFields(**rec) if rec else empty_fields()
        _log(usage, _entry("extract_claim_fields", p, started,
                           fallback=None if rec else "no recorded output: every field null"))
        return out
    try:
        text, tin, tout = _chat(p, prompts.EXTRACT_SYSTEM,
                                prompts.EXTRACT_USER.format(email=email_text),
                                ClaimFields.model_json_schema(), max_tokens=400)
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        _log(usage, _entry("extract_claim_fields", p, started, error=_short(exc),
                           fallback="model call failed: every field null"))
        return empty_fields()
    try:
        out = ClaimFields.model_validate_json(_strip_fences(text))
        _log(usage, _entry("extract_claim_fields", p, started, tin, tout))
        return out
    except ValidationError as exc:
        _log(usage, _entry("extract_claim_fields", p, started, tin, tout, error=_short(exc),
                           fallback="model output did not fit the schema: every field null"))
        return empty_fields()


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
    ref = facts.get("claim_no") or "your claim"
    lines = [f"Dear {facts.get('stockist_name') or 'Sir/Madam'},", ""]
    if facts.get("missing"):
        lines.append(f"Thank you for {ref}. To check it we need: {', '.join(facts['missing'])}. "
                     "Please reply with these details.")
    elif facts.get("register_status") == "Credited" and facts.get("credit_note_no"):
        lines.append(f"Our records show {ref} (received {facts.get('claim_date')}) as credited: "
                     f"credit note {facts['credit_note_no']} dated {facts.get('credit_note_date')}. "
                     "Please check your ledger for this credit note.")
    else:
        what = ", ".join(x for x in (facts.get("batch_no"),
                                     f"{facts['qty']} {facts.get('unit') or 'packs'}"
                                     if facts.get("qty") else None) if x)
        lines.append(f"Thank you for {ref}{f' ({what})' if what else ''}. "
                     "It is with Commercial Finance for review; we will write to you once a "
                     "decision is made.")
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
# C) classify_question
# --------------------------------------------------------------------------- #

def _placeholder_intent(text: str) -> str:
    """Placeholder only (no key): a fixed word rule standing in for the model."""
    t = text.lower()
    if "pending" in t:
        return "claim_check_pending"
    if re.search(r"\bbatch\b", t) or "\n" in text.strip():
        return "claim_check_email"
    return "unclear"


def classify_question(text: str, usage: list | None = None) -> QuestionIntent:
    """Label a request that names no claim number or email ID. On any error: unclear."""
    p, started = provider(), time.perf_counter()
    if p["name"] == "placeholder":
        _log(usage, _entry("classify_question", p, started, fallback="placeholder: word rule"))
        return QuestionIntent(intent=_placeholder_intent(text))
    tin = tout = 0
    try:
        out_text, tin, tout = _chat(p, prompts.CLASSIFY_SYSTEM,
                                    prompts.CLASSIFY_USER.format(text=text),
                                    QuestionIntent.model_json_schema(), max_tokens=50)
        out = QuestionIntent.model_validate_json(_strip_fences(out_text))
        _log(usage, _entry("classify_question", p, started, tin, tout))
        return out
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        _log(usage, _entry("classify_question", p, started, tin, tout, error=_short(exc),
                           fallback="model call failed: unclear"))
        return QuestionIntent(intent="unclear")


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
