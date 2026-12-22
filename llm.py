"""
Ollama-backed LLM helpers for contact classification, drafting, and self-review.
"""

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import requests
from dotenv import load_dotenv

from cv_utils import build_cv_text_for_llm
from db import profile_full_name, profile_signature_block
from scraper import EmployerSearchBrief, EmployerSearchResult

load_dotenv()

log = logging.getLogger("llm")

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma3:4b-it-qat")
# Read timeout — CPU gemma3:4b drafts often need 2–4 min (~3 tok/s).
OLLAMA_TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT", "300"))

# Prompt / generation caps — oversized CV context is what made drafts hang.
BIO_CHARS = 800
CV_CHARS = 900
PAGE_CHARS = 600
CLASSIFY_NUM_PREDICT = 96
DRAFT_NUM_PREDICT = 350
REVIEW_NUM_PREDICT = 400
PLAN_NUM_PREDICT = 500
DISCOVER_NUM_PREDICT = 1400
PLAN_CV_CHARS = 1600

TASK_GENERATION_DEFAULTS = {
    "classify": (CLASSIFY_NUM_PREDICT, 0.2),
    "draft": (DRAFT_NUM_PREDICT, 0.3),
    "review": (REVIEW_NUM_PREDICT, 0.2),
    "plan": (PLAN_NUM_PREDICT, 0.4),
    "discover": (DISCOVER_NUM_PREDICT, 0.1),
}


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} must be true or false, got {value!r}")


def _env_positive_int(name: str, default: int) -> int:
    raw_value = os.getenv(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer, got {raw_value!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value}")
    return value


def _env_temperature(name: str, default: float) -> float:
    raw_value = os.getenv(name, str(default))
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be between 0 and 2, got {raw_value!r}") from exc
    if not 0 <= value <= 2:
        raise ValueError(f"{name} must be between 0 and 2, got {value}")
    return value


@dataclass(frozen=True)
class OllamaTaskConfig:
    model: str
    think: bool
    num_ctx: int
    num_predict: int
    temperature: float


def _task_config(task: str) -> OllamaTaskConfig:
    prefix = f"OLLAMA_{task.upper()}"
    try:
        default_num_predict, default_temperature = TASK_GENERATION_DEFAULTS[task]
    except KeyError as exc:
        raise ValueError(f"Unknown Ollama task: {task}") from exc
    return OllamaTaskConfig(
        model=os.getenv(f"{prefix}_MODEL", "").strip() or OLLAMA_MODEL,
        think=_env_bool(f"{prefix}_THINK", False),
        num_ctx=_env_positive_int(
            f"{prefix}_NUM_CTX", 8192 if task == "discover" else 2048
        ),
        num_predict=_env_positive_int(f"{prefix}_NUM_PREDICT", default_num_predict),
        temperature=_env_temperature(f"{prefix}_TEMPERATURE", default_temperature),
    )


OLLAMA_TASK_CONFIG = {
    task: _task_config(task)
    for task in ("classify", "draft", "review", "plan", "discover")
}

VALID_APP_TYPES = ("Internship", "Full-time job", "Spontaneous application")


def _timeout() -> Tuple[float, float]:
    """(connect, read) — fail fast if server is down, allow long generation."""
    return (10, OLLAMA_TIMEOUT)


def _extract_json(content: str) -> Dict[str, Any]:
    """Parse JSON from model output; tolerate markdown fences if present."""
    text = (content or "").strip()
    if not text:
        raise ValueError("Empty response from Ollama")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            raise
        return json.loads(match.group(0))


def _chat_json(
    system: str,
    user: str,
    *,
    task: str,
    num_predict: Optional[int] = None,
    temperature: Optional[float] = None,
    label: str = "chat",
) -> Dict[str, Any]:
    """
    Call Ollama /api/chat with JSON output.

    Retries once on connection / parse errors only — NOT on read timeout.
    Timing out and immediately retrying stacks a second job behind the still-
    running first one on CPU, which is what made the worker look "stuck".

    The task selects its own model, reasoning mode, and context size.
    """
    try:
        config = OLLAMA_TASK_CONFIG[task]
    except KeyError as exc:
        raise ValueError(f"Unknown Ollama task: {task}") from exc

    payload = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "format": "json",
        "think": config.think,
        "keep_alive": "10m",
        "options": {
            "temperature": config.temperature if temperature is None else temperature,
            "num_predict": config.num_predict if num_predict is None else num_predict,
            "num_ctx": config.num_ctx,
        },
    }
    last_err: Optional[Exception] = None
    for attempt in range(2):
        t0 = time.time()
        try:
            resp = requests.post(
                f"{OLLAMA_HOST}/api/chat",
                json=payload,
                timeout=_timeout(),
            )
            resp.raise_for_status()
            data = resp.json()
            message = data.get("message") or {}
            content = message.get("content") or ""
            if not content and message.get("thinking"):
                done_reason = data.get("done_reason") or "unknown"
                raise RuntimeError(
                    f"Ollama returned reasoning but no final content for {task} "
                    f"(model={config.model}, done_reason={done_reason}, "
                    f"num_predict={payload['options']['num_predict']}). "
                    f"Increase OLLAMA_{task.upper()}_NUM_PREDICT or set "
                    f"OLLAMA_{task.upper()}_THINK=false. The request was not retried."
                )
            wall = time.time() - t0
            log.info(
                "%s ok in %.1fs (prompt=%d chars, eval=%s, attempt=%d)",
                label,
                wall,
                len(system) + len(user),
                data.get("eval_count"),
                attempt + 1,
            )
            return _extract_json(content)
        except requests.Timeout as exc:
            wall = time.time() - t0
            log.warning(
                "%s timed out after %.1fs — not retrying (Ollama may still be "
                "generating; raise OLLAMA_TIMEOUT or use a faster model). %s",
                label,
                wall,
                exc,
            )
            raise RuntimeError(
                f"Ollama timed out after {wall:.0f}s (OLLAMA_TIMEOUT={OLLAMA_TIMEOUT}). "
                f"On CPU, gemma3:4b drafts often need 200–300s. Try raising "
                f"OLLAMA_TIMEOUT or use a smaller/faster model."
            ) from exc
        except (requests.RequestException, json.JSONDecodeError, ValueError) as exc:
            last_err = exc
            wall = time.time() - t0
            log.warning("%s failed in %.1fs (attempt %d): %s", label, wall, attempt + 1, exc)
            if attempt == 0:
                time.sleep(1.0)
                continue
            raise RuntimeError(f"Ollama request failed after retry: {last_err}") from last_err
    raise RuntimeError("Ollama request failed")


def word_count(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text or ""))


def pre_filter_draft(
    subject: str,
    body: str,
    company: str,
    full_name: str = "",
    phone: str = "",
) -> Optional[str]:
    """
    Cheap deterministic pre-filter before self_review.
    Returns rejection reason string, or None if draft passes.
    """
    combined = f"{subject}\n{body}"
    if "[" in combined or "{{" in combined:
        return "Unresolved placeholders detected"
    wc = word_count(body)
    if wc < 40:
        return f"Body too short ({wc} words, need 40+)"
    if wc > 250:
        return f"Body too long ({wc} words, max 250)"
    if not company or not company.strip():
        return "Missing company name for validation"
    company_lower = company.strip().lower()
    body_lower = (body or "").lower()
    if company_lower not in body_lower:
        tokens = [t for t in re.split(r"[\s\-_]+", company_lower) if len(t) > 2]
        if not any(t in body_lower for t in tokens):
            return f"Company name '{company}' not mentioned in body"
    # Require exact last-name spelling when provided (blocks Amour vs Ameur)
    name = (full_name or "").strip()
    if name:
        parts = name.split()
        last = parts[-1] if len(parts) > 1 else ""
        if last and last.lower() not in body_lower:
            return f"Applicant last name '{last}' missing or misspelled in body"
    phone_clean = (phone or "").strip()
    if phone_clean:
        # Match on digit sequence so "+33 6 95 02 72 99" ≈ "33695027299"
        phone_digits = re.sub(r"\D", "", phone_clean)
        body_digits = re.sub(r"\D", "", body or "")
        if phone_digits and phone_digits not in body_digits:
            return f"Phone number '{phone_clean}' missing from signature"
    return None


def ensure_signature(body: str, profile: Dict[str, str]) -> str:
    """
    Append a contact signature (name + phone [+ website/linkedin]) when missing.
    Deterministic — do not rely on the model remembering the phone number.
    """
    text = (body or "").rstrip()
    sig = profile_signature_block(profile)
    if not sig:
        return text

    phone = (profile.get("phone") or "").strip()
    phone_digits = re.sub(r"\D", "", phone)
    body_digits = re.sub(r"\D", "", text)
    has_phone = bool(phone_digits) and phone_digits in body_digits

    full_name = profile_full_name(profile)
    has_name = bool(full_name) and full_name.lower() in text.lower()

    if has_phone and has_name:
        return text

    # If model already signed with the name but forgot the phone, append remaining lines
    if has_name and phone and not has_phone:
        extra = []
        if phone_digits not in body_digits:
            extra.append(phone)
        for line in ((profile.get("website") or "").strip(), (profile.get("linkedin") or "").strip()):
            if line and line.lower() not in text.lower():
                extra.append(line)
        if extra:
            return text + "\n" + "\n".join(extra)
        return text

    return text + "\n\n" + sig


def classify_contact(company: str, email: str, page_context: str) -> Dict[str, str]:
    """Classify contact quality: personal | generic | invalid."""
    system = (
        "You classify job-application email contacts. "
        "Respond with JSON only: {\"quality\": \"personal\"|\"generic\"|\"invalid\", \"reason\": \"...\"}. "
        "personal = named person or direct hiring contact; "
        "generic = info@, contact@, jobs@; "
        "invalid = noreply, bounce, unrelated domain, or clearly wrong address."
    )
    user = (
        f"Company: {company}\n"
        f"Email: {email}\n"
        f"Page context:\n{(page_context or '')[:PAGE_CHARS]}"
    )
    result = _chat_json(
        system, user, task="classify", label="classify"
    )
    quality = str(result.get("quality", "generic")).lower()
    if quality not in ("personal", "generic", "invalid"):
        quality = "generic"
    return {"quality": quality, "reason": str(result.get("reason", ""))}


def draft_email(
    profile: Dict[str, str],
    lead: Dict[str, Any],
    field: str,
    app_type: str,
) -> Dict[str, str]:
    """Draft a tailored outreach email subject and body."""
    bio = (profile.get("bio") or "")[:BIO_CHARS]
    cv = build_cv_text_for_llm(profile)[:CV_CHARS]
    company = lead.get("company", "")
    page_context = (lead.get("page_context") or "")[:PAGE_CHARS]
    full_name = profile_full_name(profile)
    first = (profile.get("first_name") or "").strip()
    last = (profile.get("last_name") or "").strip()
    phone = (profile.get("phone") or "").strip()
    website = (profile.get("website") or "").strip()
    linkedin = (profile.get("linkedin") or "").strip()
    signature = profile_signature_block(profile)

    system = (
        "You write concise, professional job-application emails. "
        'Start with "Dear [Company] team,".'
        "Respond with JSON only: {\"subject\": \"...\", \"body\": \"...\"}. "
        "Rules: 80-180 words in body; one clear ask matching the application type; "
        "mention the company by its real name; use only facts from page_context and profile; "
        "no placeholders like [Company]; professional but human tone; plain text, no markdown. "
        "End with a signature block using the EXACT name and phone provided "
        "(phone on the line after the name). Never invent or approximate the name spelling."
        "Never use '—' em-dashes."
    )
    name_block = (
        f"Applicant name (spell EXACTLY like this everywhere, including signature): "
        f"{full_name or '(not set)'}\n"
        f"First name: {first or '(not set)'}\n"
        f"Last name: {last or '(not set)'}\n"
        f"Phone (MUST appear in the signature, exact digits): {phone or '(not set)'}\n"
        f"Website: {website or '(optional)'}\n"
        f"LinkedIn: {linkedin or '(optional)'}\n"
        f"Required signature block to end the email with:\n{signature or '(name + phone)'}\n\n"
    )
    user = (
        f"{name_block}"
        f"Applicant bio:\n{bio}\n\n"
        f"CV highlights:\n{cv}\n\n"
        f"Target field: {field}\n"
        f"Application type: {app_type}\n"
        f"Company: {company}\n"
        f"Contact email: {lead.get('email', '')}\n"
        f"Country: {lead.get('country', '')}\n"
        f"Page context (only source for company-specific claims):\n{page_context}"
    )
    result = _chat_json(
        system,
        user,
        task="draft",
        label="draft",
    )
    body = ensure_signature(str(result.get("body", "")).strip(), profile)
    return {
        "subject": str(result.get("subject", "")).strip(),
        "body": body,
    }


def self_review(
    profile: Dict[str, str],
    lead: Dict[str, Any],
    draft: Dict[str, str],
    field: str,
    app_type: str,
) -> Dict[str, Any]:
    """
    Revise a draft and judge whether the final revised version passes.
    Returns pass, issues, and always-populated revised_subject/revised_body.
    """
    bio = (profile.get("bio") or "")[:BIO_CHARS]
    company = lead.get("company", "")
    page_context = (lead.get("page_context") or "")[:PAGE_CHARS]
    full_name = profile_full_name(profile)
    phone = (profile.get("phone") or "").strip()
    signature = profile_signature_block(profile)

    system = (
        "You are a strict editor for job-application emails. "
        "Respond with JSON only:\n"
        "{\n"
        '  "issues": ["..."],\n'
        '  "revised_subject": "...",\n'
        '  "revised_body": "...",\n'
        '  "pass": true|false\n'
        "}\n\n"
        "Rubric — the email must:\n"
        "1. Name the actual company correctly; no [Company] or template placeholders.\n"
        "2. Not invent specifics about the company beyond page_context.\n"
        "3. Be 80-180 words with one clear ask matching field/app_type.\n"
        "4. Sound professional but human, not templated.\n"
        "5. Ground claims in the applicant profile, relevant background only.\n"
        "6. Be a spontaneous outreach email, not an application for a strict position.\n"
        "7. Sign / refer to the applicant with the EXACT full name provided.\n"
        "8. (letter-for-letter). Fix any misspelling.\n"
        "9. Never use '—' em-dashes.\n"
        "Signature must include the phone number on the line after the name "
        "When a phone is provided — this is required for callback responses.\n\n"
        "Workflow: first identify issues in the input draft, then fix them in "
        "revised_subject and revised_body, then evaluate that revised version "
        "against every rubric item. The pass field MUST describe the final "
        "revised version, not the original draft. Set pass=true when your "
        "revision satisfies every rubric item, even if the original draft did "
        "not. The issues array must always list problems found in the original "
        "draft, even when your revision fixes them; note which problems were "
        "fixed. Set pass=false only if the revised version still has an "
        "unresolved rubric violation, and make that clear in the issue text. "
        "Return the pass field last.\n\n"
        "Always provide revised_subject and revised_body (your fixed version), even if pass=false."
    )
    user = (
        f"Applicant full name (must appear spelled exactly): {full_name or '(not set)'}\n"
        f"First name: {(profile.get('first_name') or '').strip() or '(not set)'}\n"
        f"Last name: {(profile.get('last_name') or '').strip() or '(not set)'}\n"
        f"Phone (must appear in signature): {phone or '(not set)'}\n"
        f"Required signature block:\n{signature or '(name + phone)'}\n\n"
        f"Applicant bio:\n{bio}\n\n"
        f"Field: {field}\nApplication type: {app_type}\n"
        f"Company: {company}\n"
        f"Page context:\n{page_context}\n\n"
        f"Draft subject: {draft.get('subject', '')}\n"
        f"Draft body:\n{draft.get('body', '')}"
    )
    result = _chat_json(
        system,
        user,
        task="review",
        label="self_review",
    )
    issues = result.get("issues") or []
    if isinstance(issues, str):
        issues = [issues]
    revised_body = ensure_signature(
        str(result.get("revised_body", draft.get("body", ""))).strip(),
        profile,
    )
    return {
        "issues": [str(i) for i in issues],
        "revised_subject": str(result.get("revised_subject", draft.get("subject", ""))).strip(),
        "revised_body": revised_body,
        "pass": bool(result.get("pass")),
    }


def suggest_search_plan(
    profile: Dict[str, str], requested_city: str = ""
) -> Dict[str, Any]:
    """
    Derive a diversified job-search plan from bio + CV.

    Returns:
      {
        "summary": str,
        "searches": [
          {"field": str, "app_type": str, "location": str, "remote": bool, "why": str},
          ...
        ]
      }
    """
    bio = (profile.get("bio") or "")[:BIO_CHARS]
    cv = build_cv_text_for_llm(profile)[:PLAN_CV_CHARS]
    full_name = profile_full_name(profile)

    if not bio.strip() and not cv.strip():
        raise ValueError(
            "Profile bio/CV empty — fill Your Profile in the dashboard before auto-planning."
        )

    system = (
        "You are a career-search strategist. Find job functions this applicant can "
        "perform and the kinds of employers across different industries that need "
        "those functions. Do not assume they only want to work for companies whose "
        "main business is their specialty; for example, a data scientist may fit "
        "retail, logistics, manufacturing, finance, or other relevant employers. "
        "This stage plans searches; it does not invent or name employers.\n\n"
        "Respond with JSON only:\n"
        "{\n"
        '  "summary": "1-2 sentence overview of this candidates positioning",\n'
        '  "searches": [\n'
        "    {\n"
        '      "field": "short job-function / capability focus",\n'
        '      "functions": ["specific job functions the applicant can perform"],\n'
        '      "industries": ["distinct employer industries that may need those functions"],\n'
        '      "keywords": ["skills or role terms useful in employer searches"],\n'
        '      "app_type": "Internship" | "Full-time job" | "Spontaneous application",\n'
        '      "location": "" or city if strongly implied (e.g. Montreal, Paris, Toronto),\n'
        '      "location_variants": ["city", "metro area", "country"],\n'
        '      "remote": true|false,\n'
        '      "why": "one sentence tying these functions and industries to their experience"\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        "Rules:\n"
        "- Return 4 to 6 searches, ranked best-first.\n"
        "- Prioritize transferable functions and include several employer industries per search.\n"
        "- Do not make every industry a specialist in the applicant's field.\n"
        "- Include industries only where the applicant's documented skills have a credible use.\n"
        "- Keep functions, industries, keywords, and location_variants concise (at most 4 each).\n"
        "- If a requested city is provided, use that exact city for every search; do not substitute another city.\n"
        "- If a city is requested, location_variants must include that exact city, its metro area, and its country; keep the exact city first.\n"
        "- Without a requested city, use the location implied by the profile, if any.\n"
        "- Diversify across functions and industries where their background applies.\n"
        "- Prefer Spontaneous application (we email companies directly, not posted roles).\n"
        "- Set remote=true only when they are clearly location-flexible.\n"
        "- Do not invent employers or degrees not in the profile."
    )
    user = (
        f"Applicant: {full_name or '(name not set)'}\n\n"
        f"Requested city: {requested_city or '(not specified)'}\n\n"
        f"Bio:\n{bio or '(empty)'}\n\n"
        f"CV highlights:\n{cv or '(empty)'}"
    )
    result = _chat_json(
        system,
        user,
        task="plan",
        label="search_plan",
    )

    raw_searches = result.get("searches") or []
    if isinstance(raw_searches, dict):
        raw_searches = list(raw_searches.values())

    def string_list(value: Any, limit: int = 4) -> List[str]:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return []
        output: List[str] = []
        seen: set[str] = set()
        for entry in value:
            text = " ".join(str(entry or "").split()).strip()
            key = text.casefold()
            if text and key not in seen:
                seen.add(key)
                output.append(text)
            if len(output) >= limit:
                break
        return output

    searches: list[Dict[str, Any]] = []
    seen_fields: set[str] = set()
    for item in raw_searches:
        if not isinstance(item, dict):
            continue
        field = " ".join(str(item.get("field") or "").split()).strip()
        if not field:
            continue
        key = field.lower()
        if key in seen_fields:
            continue
        seen_fields.add(key)

        app_type = str(item.get("app_type") or "Full-time job").strip()
        if app_type not in VALID_APP_TYPES:
            # Fuzzy map common variants
            lo = app_type.lower()
            if "intern" in lo or "stage" in lo:
                app_type = "Internship"
            elif "spontan" in lo:
                app_type = "Spontaneous application"
            else:
                app_type = "Full-time job"

        remote = item.get("remote")
        if isinstance(remote, str):
            remote = remote.strip().lower() in ("1", "true", "yes", "y")
        else:
            remote = bool(remote) if remote is not None else True

        location = str(item.get("location") or "").strip()
        locations = string_list(item.get("location_variants"), limit=4)
        if requested_city:
            locations = [requested_city] + [
                value for value in locations
                if value.casefold() != requested_city.casefold()
            ]
            location = requested_city
        elif not locations and location:
            locations = [location]

        functions = string_list(item.get("functions"), limit=4)
        if not functions:
            functions = [field]

        searches.append({
            "field": field,
            "functions": functions,
            "industries": string_list(item.get("industries"), limit=4),
            "keywords": string_list(item.get("keywords"), limit=4),
            "app_type": app_type,
            "location": location,
            "location_variants": locations,
            "remote": remote,
            "why": str(item.get("why") or "").strip(),
        })
        if len(searches) >= 6:
            break

    if not searches:
        raise ValueError("LLM returned no usable search angles — retry or set --field manually.")

    return {
        "summary": str(result.get("summary") or "").strip(),
        "searches": searches,
    }


def discover_employers(
    profile: Dict[str, str],
    search: EmployerSearchBrief,
    search_results: List[EmployerSearchResult],
) -> list[Dict[str, Any]]:
    """Rank employer candidates from web results; candidates must cite result URLs."""
    if not search_results:
        return []

    bio = (profile.get("bio") or "")[:BIO_CHARS]
    cv = build_cv_text_for_llm(profile)[:CV_CHARS]
    compact_results = [
        {
            "title": item.get("title", ""),
            "snippet": (item.get("snippet") or "")[:400],
            "url": item.get("url", ""),
            "query": item.get("query", ""),
            "backend": item.get("backend", ""),
        }
        for item in search_results[:36]
    ]
    system = (
        "You are an evidence-grounded employer discovery analyst. Select real "
        "employer companies across industries that could use the applicant's "
        "documented job functions. Do not restrict results to businesses whose "
        "main product is the applicant's specialty. The supplied web results "
        "are the only evidence: do not invent companies, domains, hiring claims, "
        "or source URLs. Do not return newspapers, rankings, directories, job "
        "boards, schools, training academies, or other intermediaries as employers. "
        "Only return a candidate when one supplied result appears to be that "
        "company's own website. `website_url` and `evidence_url` must be copied "
        "exactly from the supplied result URLs. Do not claim active hiring unless "
        "the result snippet supports it; otherwise state that no explicit hiring "
        "evidence was found and explain the plausible skills fit.\n\n"
        "Return JSON only with this shape:\n"
        '{"employers":[{"company":"...","website_url":"exact result URL",'
        '"industry":"...","location":"...","fit_reason":"...","hiring_evidence":"...",'
        '"evidence_url":"exact result URL",'
        '"contact_search_terms":["contact","careers","people team"]}]}\n'
        "Return at most 8 employers. Contact search terms should be short link-label "
        "or page-path clues useful for finding the company's own contact/team pages."
    )
    user = (
        f"Applicant bio:\n{bio or '(empty)'}\n\n"
        f"CV highlights:\n{cv or '(empty)'}\n\n"
        f"Search brief:\n{json.dumps(search, ensure_ascii=False)}\n\n"
        f"Web results:\n{json.dumps(compact_results, ensure_ascii=False)}"
    )
    result = _chat_json(
        system,
        user,
        task="discover",
        label="employer_discovery",
    )
    employers = result.get("employers") or []
    if not isinstance(employers, list):
        return []
    return [candidate for candidate in employers[:8] if isinstance(candidate, dict)]
