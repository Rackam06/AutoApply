#!/usr/bin/env python3
"""
Diagnose Ollama connectivity and time the real drafting pipeline.

Usage:
    python test_ollama.py                  # ping + classify/draft/review on a DB lead
    python test_ollama.py --draft-only     # draft one email from a DB lead without classify/review
    python test_ollama.py --lead-id 6      # specific lead
    python test_ollama.py --ping-only      # health check only
    python test_ollama.py --model ministral-3:3b
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import replace
from string import Template
from typing import Any, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests
from dotenv import load_dotenv

load_dotenv()

import db
import llm
from cv_utils import build_cv_text_for_llm


# Edit these prompts to experiment in this diagnostic script before changing llm.py.
DRAFT_SYSTEM_PROMPT = (
    "You write concise, professional job-application emails. "
    'Start with "Dear [Company] team,".'
    'Respond with JSON only: {"subject": "...", "body": "..."}. '
    "Rules: 80-180 words in body; one clear ask matching the application type; "
    "mention the company by its real name; use only facts from page_context and profile; "
    "no placeholders like [Company]; professional but human tone; plain text, no markdown. "
    "End with a signature block using the EXACT name and phone provided "
    "(phone on the line after the name). Never invent or approximate the name spelling."
)
DRAFT_NAME_BLOCK_TEMPLATE = """Applicant name (spell EXACTLY like this everywhere, including signature): $full_name
First name: $first_name
Last name: $last_name
Phone (MUST appear in the signature, exact digits): $phone
Website: $website
LinkedIn: $linkedin
Required signature block to end the email with:
$signature

"""
DRAFT_USER_PROMPT_TEMPLATE = """Applicant bio:
$bio

CV highlights:
$cv

Target field: $field
Application type: $app_type
Company: $company
Contact email: $email
Country: $country
Page context (only source for company-specific claims):
$page_context"""


def _host() -> str:
    return os.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")


def _model(override: Optional[str] = None) -> str:
    return override or os.getenv("OLLAMA_MODEL", "gemma4:e4b")


def check_stuck_runner() -> None:
    """Warn if an ollama runner is pegging CPU (usually a timed-out leftover job)."""
    try:
        import subprocess

        out = subprocess.check_output(
            ["ps", "-eo", "pid,%cpu,etime,cmd"], text=True, stderr=subprocess.DEVNULL
        )
        for line in out.splitlines():
            if "ollama runner" not in line:
                continue
            parts = line.split(None, 3)
            if len(parts) < 4:
                continue
            cpu = float(parts[1])
            if cpu > 50:
                print(
                    f"⚠ Ollama runner is busy (CPU {cpu:.0f}%, elapsed {parts[2]}).\n"
                    "  A previous timed-out request may still be generating and will\n"
                    "  block new ones. Clear it with:\n"
                    "    curl -s http://localhost:11434/api/generate "
                    "-d '{\"model\":\"gemma4:e4b\",\"keep_alive\":0}'\n"
                    "  or: sudo systemctl restart ollama\n"
                )
    except Exception:
        pass


def check_server() -> bool:
    print(f"Host:  {_host()}")
    task_models = {
        task: config.model for task, config in llm.OLLAMA_TASK_CONFIG.items()
    }
    task_models["diagnostic"] = _model()
    print("Models:")
    for task, model in task_models.items():
        print(f"  {task}: {model}")
    print(f"Timeout (OLLAMA_TIMEOUT): {os.getenv('OLLAMA_TIMEOUT', '30')}s")
    print()
    check_stuck_runner()
    try:
        r = requests.get(f"{_host()}/api/tags", timeout=5)
        r.raise_for_status()
        models = [m.get("name") for m in r.json().get("models", [])]
        print(f"✅ Ollama reachable — {len(models)} model(s):")
        configured = set(task_models.values())
        for name in models:
            mark = " ← configured" if name in configured else ""
            print(f"   • {name}{mark}")
        missing = sorted(configured.difference(models))
        if missing:
            print(f"\n❌ Configured model(s) not installed: {', '.join(missing)}")
            for name in missing:
                print(f"   Run: ollama pull {name}")
            return False
        return True
    except requests.RequestException as exc:
        print(f"❌ Cannot reach Ollama at {_host()}: {exc}")
        print("   Is `ollama serve` running?")
        return False


def timed_chat(label: str, system: str, user: str, num_predict: int = 256) -> dict:
    """Low-level timed /api/chat call with timing breakdown."""
    payload = {
        "model": _model(),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "format": "json",
        # Thinking models (gemma4:e4b) otherwise burn num_predict on reasoning
        # and return empty content → JSON parse fail.
        "think": False,
        "keep_alive": "10m",
        "options": {
            "temperature": 0.2,
            "num_predict": num_predict,
        },
    }
    prompt_chars = len(system) + len(user)
    print(f"\n── {label} ──")
    print(f"prompt chars: {prompt_chars}  num_predict: {num_predict}")
    t0 = time.time()
    try:
        r = requests.post(
            f"{_host()}/api/chat",
            json=payload,
            timeout=(10, int(os.getenv("OLLAMA_TIMEOUT", "180"))),
        )
        wall = time.time() - t0
        r.raise_for_status()
        data = r.json()
        content = data.get("message", {}).get("content", "")
        print(f"wall time:   {wall:.1f}s")
        print(f"ollama total:{ (data.get('total_duration') or 0)/1e9 :.1f}s"
              f"  load:{(data.get('load_duration') or 0)/1e9:.1f}s"
              f"  prompt_eval:{data.get('prompt_eval_count')}"
              f"  eval:{data.get('eval_count')}"
              f"  tok/s:{(data.get('eval_count') or 0) / max((data.get('eval_duration') or 1)/1e9, 0.001):.1f}")
        print(f"raw JSON response:\n{content[:1200]}")
        if len(content) > 1200:
            print(f"... ({len(content)} chars total)")
        try:
            parsed = json.loads(content)
            print("parsed OK ✅")
            return {"ok": True, "wall": wall, "parsed": parsed, "raw": content}
        except json.JSONDecodeError as exc:
            print(f"JSON parse FAIL ❌: {exc}")
            return {"ok": False, "wall": wall, "parsed": None, "raw": content}
    except requests.Timeout:
        wall = time.time() - t0
        print(f"TIMEOUT after {wall:.1f}s ❌")
        return {"ok": False, "wall": wall, "parsed": None, "raw": None}
    except requests.RequestException as exc:
        wall = time.time() - t0
        print(f"ERROR after {wall:.1f}s ❌: {exc}")
        return {"ok": False, "wall": wall, "parsed": None, "raw": None}


def pick_lead(lead_id: Optional[int]) -> Optional[dict]:
    if lead_id:
        lead = db.get_lead(lead_id)
        if not lead:
            print(f"No lead with id={lead_id}")
            return None
        return lead
    leads = db.get_leads()
    if not leads:
        print("No leads in leads.db — run the worker once, or use the sample below.")
        return None
    # Prefer a flagged / high-score lead so the test matches real worker pain
    ranked = sorted(
        leads,
        key=lambda L: (
            0 if L.get("draft_status") == "flagged" else 1,
            -(L.get("score") or 0),
        ),
    )
    return ranked[0]


def sample_lead() -> dict:
    return {
        "id": 0,
        "company": "Conroar",
        "email": "info@conroar.com",
        "country": "International",
        "page_context": (
            "Hire Remote Data Scientists - Conroar\n"
            "Conroar helps companies hire remote data scientists and ML engineers. "
            "Roles listed include Data Scientist, ML Engineer, and Analytics."
        ),
    }


def draft_email_with_test_prompts(
    profile: dict, lead: dict, field: str, app_type: str
) -> dict:
    """Draft with locally editable prompts while reusing the production Ollama client."""
    full_name = db.profile_full_name(profile)
    name_block = Template(DRAFT_NAME_BLOCK_TEMPLATE).substitute(
        full_name=full_name or "(not set)",
        first_name=(profile.get("first_name") or "").strip() or "(not set)",
        last_name=(profile.get("last_name") or "").strip() or "(not set)",
        phone=(profile.get("phone") or "").strip() or "(not set)",
        website=(profile.get("website") or "").strip() or "(optional)",
        linkedin=(profile.get("linkedin") or "").strip() or "(optional)",
        signature=db.profile_signature_block(profile) or "(name + phone)",
    )
    user_prompt = name_block + Template(DRAFT_USER_PROMPT_TEMPLATE).substitute(
        bio=(profile.get("bio") or "")[: llm.BIO_CHARS],
        cv=build_cv_text_for_llm(profile)[: llm.CV_CHARS],
        field=field,
        app_type=app_type,
        company=lead.get("company") or "",
        email=lead.get("email") or "",
        country=lead.get("country") or "",
        page_context=(lead.get("page_context") or "")[: llm.PAGE_CHARS],
    )
    result = llm._chat_json(
        DRAFT_SYSTEM_PROMPT,
        user_prompt,
        task="draft",
        label="test draft",
    )
    body = llm.ensure_signature(str(result.get("body", "")).strip(), profile)
    return {"subject": str(result.get("subject", "")).strip(), "body": body}


def run_pipeline(lead: dict, field: str, app_type: str) -> None:
    profile = db.get_profile()
    bio = profile.get("bio") or ""
    cv = build_cv_text_for_llm(profile)
    print("\n=== Profile / lead sizes ===")
    print(f"bio chars:          {len(bio)}")
    print(f"name:               {db.profile_full_name(profile)!r}")
    print(f"phone:              {(profile.get('phone') or '')!r}")
    print(f"cv_text (cached):   {len(profile.get('cv_text') or '')}")
    print(f"cv for LLM (full):  {len(cv)}")
    print(f"cv used in draft:   {len(cv[: llm.CV_CHARS])}")
    print(f"company:            {lead.get('company')}")
    print(f"email:              {lead.get('email')}")
    print(f"page_context chars: {len(lead.get('page_context') or '')}")
    print(f"draft_status:       {lead.get('draft_status')}")
    notes = lead.get("self_review_notes") or ""
    if notes:
        print(f"self_review_notes:  {notes[:300]}")

    if not bio and not cv:
        print("\n⚠ Profile bio/CV empty — drafts will be generic. Save profile in the dashboard first.")

    print("\n=== 1) llm.classify_contact ===")
    t0 = time.time()
    try:
        result = llm.classify_contact(
            lead.get("company", ""),
            lead.get("email", ""),
            lead.get("page_context") or "",
        )
        print(f"OK in {time.time()-t0:.1f}s → {json.dumps(result, indent=2)}")
    except Exception as exc:
        print(f"FAIL in {time.time()-t0:.1f}s → {exc}")
        return

    print("\n=== 2) test draft prompts ===")
    t0 = time.time()
    try:
        draft = draft_email_with_test_prompts(profile, lead, field, app_type)
        print(f"OK in {time.time()-t0:.1f}s")
        print(f"subject: {draft.get('subject')}")
        print(f"body ({llm.word_count(draft.get('body',''))} words):\n{draft.get('body')}")
    except Exception as exc:
        print(f"FAIL in {time.time()-t0:.1f}s → {exc}")
        return

    reject = llm.pre_filter_draft(
        draft["subject"],
        draft["body"],
        lead.get("company", ""),
        full_name=db.profile_full_name(profile),
        phone=profile.get("phone") or "",
    )
    print(f"\n=== pre-filter === {'PASS' if reject is None else 'REJECT: ' + reject}")

    print("\n=== 3) llm.self_review ===")
    t0 = time.time()
    try:
        review = llm.self_review(profile, lead, draft, field, app_type)
        print(f"OK in {time.time()-t0:.1f}s")
        print(f"issues: {review.get('issues')}")
        print(f"revised subject: {review.get('revised_subject')}")
        print(f"revised body ({llm.word_count(review.get('revised_body',''))} words):\n{review.get('revised_body')}")
        print(f"pass:   {review.get('pass')}")
    except Exception as exc:
        print(f"FAIL in {time.time()-t0:.1f}s → {exc}")


def run_draft_only(lead: dict, field: str, app_type: str) -> None:
    """Draft one email from the saved profile/CVs and a real database lead."""
    profile = db.get_profile()
    cv = build_cv_text_for_llm(profile)
    print("\n=== Draft-only context ===")
    print(f"profile:           {db.profile_full_name(profile) or '(name not set)'}")
    print(f"bio chars:         {len(profile.get('bio') or '')}")
    print(f"CV text chars:     {len(cv)}")
    print(f"lead id:           {lead.get('id')}")
    print(f"company:           {lead.get('company')}")
    print(f"contact email:     {lead.get('email')}")
    print(f"page context chars:{len(lead.get('page_context') or '')}")
    print(f"target field:      {field}")
    print(f"application type:  {app_type}")

    draft = draft_email_with_test_prompts(profile, lead, field, app_type)
    reject = llm.pre_filter_draft(
        draft["subject"],
        draft["body"],
        lead.get("company", ""),
        full_name=db.profile_full_name(profile),
        phone=profile.get("phone") or "",
    )
    print("\n=== Draft ===")
    print(f"subject: {draft['subject']}")
    print(f"body ({llm.word_count(draft['body'])} words):\n{draft['body']}")
    print(f"\npre-filter: {'PASS' if reject is None else 'REJECT: ' + reject}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Test Ollama for AutoApply drafting")
    parser.add_argument("--lead-id", type=int, default=None, help="Use this lead id from leads.db")
    parser.add_argument("--ping-only", action="store_true", help="Only check server + tiny JSON")
    parser.add_argument(
        "--draft-only",
        action="store_true",
        help="Draft one email from a real database lead; skip classification and review",
    )
    parser.add_argument("--model", default=None, help="Override OLLAMA_MODEL for this run")
    parser.add_argument("--field", default="Data Science")
    parser.add_argument("--type", default="Full-time job", dest="app_type")
    parser.add_argument(
        "--raw-bench",
        action="store_true",
        help="Also run raw timed calls (tiny / classify-sized / draft-sized) before the pipeline",
    )
    args = parser.parse_args()

    if args.model:
        os.environ["OLLAMA_MODEL"] = args.model
        llm.OLLAMA_MODEL = args.model
        llm.OLLAMA_TASK_CONFIG = {
            task: replace(config, model=args.model)
            for task, config in llm.OLLAMA_TASK_CONFIG.items()
        }

    print("=" * 60)
    print("AutoApply — Ollama diagnostic")
    print("=" * 60)

    if not check_server():
        sys.exit(1)

    # Tiny ping
    tiny = timed_chat(
        "tiny JSON ping",
        "Reply with JSON only.",
        'Return {"ok": true, "msg": "pong"}',
        num_predict=32,
    )
    if not tiny["ok"]:
        print("\nTiny ping failed — fix Ollama before debugging the pipeline.")
        sys.exit(1)

    if args.ping_only:
        print("\nPing-only done.")
        return

    lead = pick_lead(args.lead_id)
    if args.draft_only and lead is None:
        print("\nDraft-only needs a lead in leads.db. Scrape a lead first or pass a valid --lead-id.")
        sys.exit(1)
    lead = lead or sample_lead()
    print(f"\nUsing lead id={lead.get('id')} company={lead.get('company')!r}")

    if args.draft_only:
        run_draft_only(lead, args.field, args.app_type)
        print("\nDone.")
        return

    if args.raw_bench:
        system = 'Respond JSON only: {"quality":"personal"|"generic"|"invalid","reason":"..."}'
        user = (
            f"Company: {lead.get('company')}\nEmail: {lead.get('email')}\n"
            f"Page context:\n{(lead.get('page_context') or '')[:800]}"
        )
        timed_chat("classify-sized raw", system, user, num_predict=128)

        profile = db.get_profile()
        bio = (profile.get("bio") or "")[:800]
        cv = build_cv_text_for_llm(profile)[: llm.CV_CHARS]
        system = 'Respond JSON only: {"subject":"...","body":"..."}'
        user = (
            f"Applicant bio:\n{bio}\n\nCV highlights:\n{cv}\n\n"
            f"Target field: {args.field}\nApplication type: {args.app_type}\n"
            f"Company: {lead.get('company')}\n"
            f"Page context:\n{(lead.get('page_context') or '')[:600]}"
        )
        timed_chat("draft-sized raw", system, user, num_predict=llm.DRAFT_NUM_PREDICT)

    run_pipeline(lead, args.field, args.app_type)
    print("\nDone.")


if __name__ == "__main__":
    main()
