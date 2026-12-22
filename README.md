# AutoApply

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Local LLM](https://img.shields.io/badge/LLM-Ollama-black.svg)](https://ollama.com)

**Find company contacts, draft tailored outreach with a local LLM, and send applications — on your machine, under your control.**

AutoApply is a local-first job outreach toolkit: a Streamlit dashboard for review & sending, plus an unattended worker that turns your profile into cross-industry employer searches, ranks evidence-backed company candidates, scrapes contact pages, drafts emails with Ollama, self-reviews them, and queues only the ones that pass.

No SaaS. No cloud LLM required. Your `.env`, your CVs, your `leads.db`.

---

## How it works

```
┌─────────────────────┐     ┌──────────────────────┐     ┌─────────────────┐
│  Your Profile       │────>|  outreach_worker.py  │────>│  leads.db       │
│  (bio, CV, phone)   │     │  plan → scrape →     │     │  ready_to_send  │
└─────────────────────┘     │  draft → self-review │     │  / flagged      │
                            └──────────────────────┘     └────────┬────────┘
                                                                  │
                            ┌──────────────────────┐              │
                            │  streamlit run app.py│◀────────────┘
                            │  edit·preview·send   │
                            └──────────────────────┘
```

1. **Profile** — name, phone, bio, CVs in the dashboard (or `docs/`).
2. **Worker** — Ollama suggests diversified job-search angles from your bio/CV, scrapes company emails, drafts + self-reviews each message.
3. **Dashboard** — review **Ready to Send** drafts (optional edits), send via Gmail when you choose. The worker never sends email.

---

## Features

| Area | What you get |
|---|---|
| **Profile-driven search** | Local LLM proposes 4–6 search angles (not only “Data Science”) from your bio & CV |
| **Smart scraping** | Multi-backend search, job-board / ATS link following, contact-page crawling, domain filters |
| **Email scoring** | 0–100 quality score; jobs/contact prefixes and company domains rank higher |
| **Local drafting** | Ollama drafts subject/body, then critiques and revises its own draft |
| **Quality gates** | Deterministic pre-filter + LLM self-review of the final revised email |
| **SQLite queue** | Concurrent-safe `leads.db` shared by worker and dashboard |
| **Manual send** | Dry-run previews, delay + jitter, daily send cap, CV attachment by country |
| **CSV export** | Export anytime; CSV is no longer the source of truth |

---

## Requirements

- **Python 3.11+**
- **[Ollama](https://ollama.com)** with a chat model pulled (e.g. `gemma3:4b-it-qat`, `gemma4:e4b`, `qwen3.5:4b`)
- **Gmail** with an [App Password](https://support.google.com/accounts/answer/185833) (only needed when *sending*)
- Optional GPU — CPU works; drafts are slower (often 2–5 minutes each on small models)

---

## Quick start

### 1. Clone & install

```bash
git clone https://github.com/Rackam06/AutoApply.git
cd AutoApply

python -m venv venv
# macOS / Linux
source venv/bin/activate
# Windows
# venv\Scripts\activate

pip install -r requirements.txt
```

### 2. Configure environment

```bash
cp .env.example .env
```

Edit `.env` at least for sending and Ollama:

| Variable | Purpose |
|---|---|
| `MY_EMAIL` / `MY_APP_PASSWORD` | Gmail SMTP (sending only) |
| `APPLICANT_*` | Prefill fallbacks for name/phone/website/LinkedIn |
| `CV_FILE_EN` / `CV_FILE_FR` | Default PDF paths under `docs/` |
| `OLLAMA_HOST` | Default `http://localhost:11434` |
| `OLLAMA_MODEL` | Shared fallback model, e.g. `gemma3:4b-it-qat` |
| `OLLAMA_TIMEOUT` | Read timeout in seconds (use **300+** on CPU) |
| `DAILY_EMAIL_CAP` | Max real sends per day (default `50`) |

Each LLM step (classify, draft, review, plan, and employer discovery) can override the shared
model and set Ollama reasoning and context independently. For each step,
configure `OLLAMA_<STEP>_MODEL`, `OLLAMA_<STEP>_THINK` (`true`/`false`), and
`OLLAMA_<STEP>_NUM_CTX` (positive integer). Output length and sampling can be
set with `OLLAMA_<STEP>_NUM_PREDICT` and `OLLAMA_<STEP>_TEMPERATURE`
(0–2). For example:

```dotenv
OLLAMA_DRAFT_MODEL=qwen3.5:4b
OLLAMA_DRAFT_THINK=true
OLLAMA_DRAFT_NUM_CTX=4096
OLLAMA_DRAFT_NUM_PREDICT=400
OLLAMA_DRAFT_TEMPERATURE=0.25
```

Blank per-step model values inherit `OLLAMA_MODEL`. Reasoning defaults to
`false` and context defaults to `2048`, preserving the existing request
behavior. Output length and temperature also default to the prior per-step
values. Supported step names are `CLASSIFY`, `DRAFT`, `REVIEW`, `PLAN`, and
`DISCOVER`.
The shared `OLLAMA_TIMEOUT` setting still applies to every step. The
`.env.example` file lists every setting and its default.

> Prefer filling **name, phone, bio, and CVs in the Streamlit profile UI** — that is what the worker uses for planning and drafting. `.env` values are fallbacks.

### 3. Add CVs

```text
docs/
  CV_English.pdf
  CV_French.pdf    # used when lead country is France
```

You can also upload PDFs from the dashboard; they are saved into `docs/`.

### 4. Start Ollama

```bash
ollama serve          # if not already running as a service
ollama pull gemma4:e4b   # or whichever model you set in .env
```

### 5. Fill your profile (dashboard)

```bash
streamlit run app.py
```

Open the app → **Your Profile**:

- First / last name (exact spelling — small models often garble surnames)
- Phone (appended to the email signature — strongly recommended)
- Website / LinkedIn (optional)
- Bio + English/French CV PDFs  
→ **Save Profile**

### 6. Run the outreach worker

```bash
# Recommended: profile-driven plan + scrape + draft loop
python outreach_worker.py

# Preview search angles only (no scraping)
python outreach_worker.py --plan-only

# Preview profile-based angles constrained to one city
python outreach_worker.py --plan-only --city "Toronto"

# Reuse the last plan without calling the LLM again
python outreach_worker.py --reuse-plan

# Manual override — field + city (company discovery, no job boards)
python outreach_worker.py --field "IT" --city "Montreal"
python outreach_worker.py --field "FinTech" --city "Paris" --type "Spontaneous application"
```

When `--city` (or its `--location` alias) is supplied with a profile-based or
reused plan, it overrides the location on every search angle. The model is also
told to use the requested city, and the final override is applied deterministically.

Stop with **Ctrl+C** — you get a run summary. Logs go to stdout and `worker.log`.

### 7. Review & send

Keep (or restart) the dashboard:

1. **Ready to Send** — edit subject/body if you want, select rows  
2. **Flagged** — drafts that failed self-review (check notes)  
3. **Email Operations** — dry-run first, then send  

The dashboard also shows **Pending Drafts**. Scraped leads are committed as
soon as each company is scraped, before any LLM drafting. If the worker is
interrupted, those rows remain visible and an undrafted row can be resumed when
the scraper finds that lead again.

The worker **never** sends mail. Sending is always a manual click. In the
dashboard, **Queue & Send** first persists selected drafts in the **To Be Sent**
list, then processes that queue one email at a time using the configured delay.
The visible queue shrinks after each successful send. If the daily cap is
reached, remaining queued emails stay available to send later; failed sends
return to Ready to Send. If the dashboard stops during an in-flight send, check
your mail provider's Sent folder before using the explicit recovery control,
since delivery may have succeeded even if the dashboard did not record it.

---

## Recommended daily workflow

1. Morning: ensure Ollama is up and profile is saved.  
2. `python outreach_worker.py` (or `--reuse-plan` if yesterday’s plan was good).  
3. Leave it running; it rotates search angles across cycles (default 2 min apart).
4. Open the dashboard when you have time → skim Ready to Send → dry-run → send a small batch.  
5. Ctrl+C the worker when you’re done for the day.

Edit `search_plan.json` by hand anytime, then use `--reuse-plan`.

### Preview employer discovery

The worker's profile plan now targets job functions across relevant employer
industries, searches through DDGS auto-selection, and asks the configured local
discovery model to rank only companies supported by search-result evidence.
Preview candidates and their evidence without scraping company sites, saving
leads, or rewriting the saved plan:

```bash
python outreach_worker.py --discovery-preview --city "Toronto"
```

The preview reports query/result/candidate counts, candidate websites, fit
rationales, evidence URLs, and contact-page search terms. Normal worker runs
use the same discovery flow before scraping accepted employer sites. Search
provider results are best-effort, not a complete list of employers. Configure
the discovery LLM independently with `OLLAMA_DISCOVER_*`; its default context
is 8192 tokens to accommodate compact batches of web results.

The worker writes detailed output to `worker.log` (rotated at 2 MB, keeping
three backups). Search retries, failures, and per-query result counts are
recorded there; the active log path is printed when the worker starts.

## Test email drafting with a scraped lead

With Ollama running, your profile saved, and CVs in `docs/`, draft one email
without running classification/review or changing the database:

```bash
python tests/test_ollama.py --draft-only
```

By default, this uses a lead already in `leads.db`; select a specific lead with
`--lead-id <id>`. The script reports the generated draft and its deterministic
pre-filter result. To experiment with prompts, edit `DRAFT_SYSTEM_PROMPT`,
`DRAFT_NAME_BLOCK_TEMPLATE`, and `DRAFT_USER_PROMPT_TEMPLATE` near the top of
`tests/test_ollama.py`. They mirror the system, name-block, and user-context
sections in `llm.py`; changes are used by the diagnostic script only.
In the full diagnostic run, review issues from the original draft are printed
before the revision, and the final pass verdict is printed last.

## Test scraping

Run the offline scraper tests (they use sample HTML and make no network
requests):

```bash
python tests/test_scraper.py
```

To inspect how the scraper handles one live company page, including any
contact-page crawl, run:

```bash
python tests/test_scraper.py --url https://company.example
```

The live mode prints the matched email, category, score, country, and page
context. It checks the supplied site and any same-site contact pages, but does
not run search or save leads.

---

## Project layout

| Path | Role |
|---|---|
| `app.py` | Streamlit dashboard (profile, leads, send) |
| `outreach_worker.py` | CLI worker (plan → scrape → draft → queue) |
| `scraper.py` | Search, domain filters, email extraction & scoring |
| `llm.py` | Ollama client: plan, classify, draft, self-review |
| `db.py` | SQLite (`leads.db`) + profile helpers |
| `cv_utils.py` | CV paths, PDF text extraction for drafting |
| `test_ollama.py` | Diagnose Ollama + run the draft pipeline on one lead |
| `.env.example` | Documented config template |
| `search_plan.json` | Last generated search plan (gitignored) |
| `leads.db` | Lead queue + profile (gitignored) |
| `worker.log` | Rotating worker log (gitignored) |

---

## Worker CLI reference

```text
python outreach_worker.py [options]

  (no --field)            Build a company-discovery plan from your profile, then scrape
  --plan-only             Generate/print plan and exit
  --reuse-plan            Use search_plan.json instead of regenerating
  --field                 Field / domain to find companies in (e.g. "IT", "FinTech")
  --city                  City to find companies in (e.g. "Montreal", "Paris")
  --location              Alias for --city (kept for backward compatibility)
  --type                  Application type (default: Spontaneous application)
  --remote                Include remote (manual mode)
  --searches-per-cycle N  Angles per cycle (default 1; rotates through plan)
  --cycle-interval SEC    Sleep between cycles (default 120)
  --min-score N           Skip leads below this score (default 40)
  --max-results N         Search hits per backend query (default 10)
```

---

## Testing Ollama

If drafts time out or look empty:

```bash
# Clear a stuck generation (common after client timeouts on CPU)
curl -s http://localhost:11434/api/generate \
  -d '{"model":"gemma3:4b-it-qat","keep_alive":0}'

python test_ollama.py              # uses a lead from leads.db if present
python test_ollama.py --lead-id 6
python test_ollama.py --ping-only
python test_ollama.py --model gemma4:e4b
```

**Thinking model note:** With `OLLAMA_<STEP>_THINK=true`, Ollama returns
reasoning separately from final content. If reasoning uses the generation
budget and no JSON answer is produced, AutoApply reports the task, model, and
stop reason without retrying the same request. Increase that step's
`OLLAMA_<STEP>_NUM_PREDICT` (for example `OLLAMA_REVIEW_NUM_PREDICT`) or disable
thinking for that step.

**CPU tip:** raise `OLLAMA_TIMEOUT` (300–600). Do not lower it and spam retries — timed-out jobs keep running on the server and block the next request.

---

## Dashboard overview

| Section | Purpose |
|---|---|
| **Your Profile** | Name, phone, links, bio, CV uploads → used by planning & drafting |
| **Auto-Scrape** | Optional one-off scrape from the UI (worker is preferred for drafting) |
| **Ready to Send** | Editable drafts queued by the worker |
| **Flagged** | Failed self-review with notes |
| **Email Operations** | Dry-run / send with delay jitter and daily cap |
| **Export CSV** | Snapshot of all leads |

Score guide (scraped contacts):

| Score | Meaning |
|---|---|
| ≥ 60 | Strong — worth prioritizing |
| 40–59 | Worth reviewing (worker default cutoff) |
| < 40 | Speculative / noisy |

---

## Privacy & data

Everything stays local by default:

- `leads.db`, `search_plan.json`, `worker.log`, `.env`, and `docs/` are **gitignored**
- LLM calls go to **your** Ollama host
- Email is sent only through **your** Gmail SMTP when you click Send

Never commit `.env` or CVs with personal data.

---

## Contributing

Issues and pull requests are welcome. See **[CONTRIBUTING.md](CONTRIBUTING.md)** for setup, PR guidelines, and what fits the project.

Please keep personal data (`.env`, CVs, databases, outreach logs) out of PRs.

---

## Disclaimer

AutoApply is for **personal, responsible job outreach**. Respect websites’ terms of service and applicable anti-spam / privacy laws. Prefer genuine, targeted messages over volume. The authors are not responsible for account bans, blocked SMTP, or misuse.

---

## License

Released under the [MIT License](LICENSE). Copyright © 2026 Wail Ameur.
