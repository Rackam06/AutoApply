"""
AutoApply — Smart Lead Finder & Email Bot
Scrape company emails, score them, draft with local LLM, and send applications.
"""

import os
import smtplib
from datetime import datetime, timezone
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import List, Optional, Tuple

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

import db
import email_queue
from cv_utils import (
    build_cv_text_for_llm,
    cv_file_status,
    cv_for_country,
    resolve_cv_paths,
    save_cv_upload,
)
from scraper import (
    APP_TYPE_TERMS,
    build_company_discovery_queries,
    classify_email,
    domain_to_company_name,
    is_bad_company_name,
    is_blocked_domain,
    normalize_domain,
    score_email,
    search_and_scrape,
)

# ─── CONFIGURATION ────────────────────────────────────────────────────────────
load_dotenv()

MY_EMAIL = (os.getenv("MY_EMAIL") or "").strip().strip('"').strip("'")
MY_APP_PASSWORD = (os.getenv("MY_APP_PASSWORD") or "").strip().strip('"').strip("'")
# Gmail app passwords are often copied with spaces; SMTP accepts either form.
if MY_APP_PASSWORD:
    MY_APP_PASSWORD_NORM = MY_APP_PASSWORD.replace(" ", "")
else:
    MY_APP_PASSWORD_NORM = ""

APPLICANT_NAME = os.getenv("APPLICANT_NAME", "Jane Doe")
APPLICANT_PHONE = os.getenv("APPLICANT_PHONE", "+1 234 567 890")
APPLICANT_WEBSITE = os.getenv("APPLICANT_WEBSITE", "www.janedoe.com")
APPLICANT_LINKEDIN = os.getenv("APPLICANT_LINKEDIN", "")

CV_FILE_FR = os.getenv("CV_FILE_FR", "docs/CV_French.pdf")
CV_FILE_EN = os.getenv("CV_FILE_EN", "docs/CV_English.pdf")

EMAIL_SUBJECT_FR = os.getenv("EMAIL_SUBJECT_FR", "Candidature Spontanée – {company_name}")
EMAIL_BODY_FR = os.getenv(
    "EMAIL_BODY_FR",
    "Bonjour,\n\nJe vous contacte afin de soumettre ma candidature spontanée chez {company_name}.\n\n"
    "Cordialement,\n{signature}",
).replace("\\n", "\n")
EMAIL_SUBJECT_EN = os.getenv("EMAIL_SUBJECT_EN", "Internship Application – {company_name}")
EMAIL_BODY_EN = os.getenv(
    "EMAIL_BODY_EN",
    "Dear Hiring Manager,\n\nI would like to apply for an internship at {company_name}.\n\n"
    "Best regards,\n{signature}",
).replace("\\n", "\n")

DAILY_EMAIL_CAP = int(os.getenv("DAILY_EMAIL_CAP", "50"))

READY_COLUMNS = [
    "Select", "Company", "Website", "Email", "Email Type", "Score", "Country",
    "Date Added", "Draft Subject", "Draft Body", "Status",
]

db.migrate_csv_if_needed()


def _today_sent_count() -> int:
    conn = db.get_connection()
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM leads WHERE status = 'sent' AND sent_at LIKE ?",
            (f"{today}%",),
        ).fetchone()
        return int(row["n"]) if row else 0
    finally:
        conn.close()


def get_selection_state() -> dict:
    if "selections" not in st.session_state:
        st.session_state.selections = {}
    return st.session_state.selections


def load_ready_df() -> pd.DataFrame:
    # Include failed sends so the user can retry after fixing credentials
    leads = [
        L for L in db.get_leads(draft_status="ready_to_send")
        if (L.get("status") or "pending") in ("pending", "failed")
    ]
    rows = db.leads_to_dataframe_rows(leads)
    selections = get_selection_state()
    for row in rows:
        lid = row["id"]
        row["Select"] = bool(selections.get(lid, False))
    if not rows:
        return pd.DataFrame(columns=READY_COLUMNS)
    df = pd.DataFrame(rows)
    for col in READY_COLUMNS:
        if col not in df.columns:
            df[col] = "" if col != "Select" else False
    return df[READY_COLUMNS + (["id"] if "id" in df.columns else [])]


def sync_ready_edits(edited: pd.DataFrame, original: pd.DataFrame) -> bool:
    """
    Persist table edits back to SQLite / selection state.
    Returns True if any field other than Select changed (caller may rerun).
    Select-only changes update session_state without forcing a full rerun —
    that was racing the Send button and clearing the batch.
    """
    selections = get_selection_state()
    content_changed = False
    for i, row in edited.iterrows():
        orig = original.iloc[i]
        lead_id = int(orig.get("id") or row.get("id") or 0)
        if not lead_id:
            continue
        new_select = bool(row.get("Select", False))
        selections[lead_id] = new_select

        company = str(row.get("Company", ""))
        email = str(row.get("Email", "")).lower().strip()
        draft_subject = str(row.get("Draft Subject", ""))
        draft_body = str(row.get("Draft Body", ""))
        if (
            company != str(orig.get("Company", ""))
            or email != str(orig.get("Email", "")).lower().strip()
            or draft_subject != str(orig.get("Draft Subject", ""))
            or draft_body != str(orig.get("Draft Body", ""))
        ):
            db.update_lead(
                lead_id,
                company=company,
                email=email,
                draft_subject=draft_subject,
                draft_body=draft_body,
            )
            content_changed = True
    st.session_state.selections = selections
    return content_changed


def selected_ready_rows(ready_df: pd.DataFrame, edited: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """Prefer live editor Select checkboxes; fall back to session_state."""
    if ready_df is None or len(ready_df) == 0:
        return pd.DataFrame()
    if edited is not None and len(edited) == len(ready_df):
        merged = ready_df.copy()
        merged["Select"] = edited["Select"].astype(bool).values
        # Keep session_state in sync with what the user currently sees
        selections = get_selection_state()
        for i, row in merged.iterrows():
            selections[int(row["id"])] = bool(row["Select"])
        st.session_state.selections = selections
        return merged[merged["Select"] == True]
    return ready_df[ready_df["Select"] == True]

def get_email_content(company_name: str, country: str) -> Tuple[str, str]:
    """Fallback template when no draft exists (legacy preview)."""
    profile = db.get_profile()
    signature = db.profile_signature_block(profile)
    if not signature:
        signature = f"{APPLICANT_NAME}\n{APPLICANT_PHONE}\n{APPLICANT_WEBSITE}"
        if APPLICANT_LINKEDIN:
            signature += f"\n{APPLICANT_LINKEDIN}"
    signature = f"\n{signature}"
    try:
        if country.lower() == "france":
            subject = EMAIL_SUBJECT_FR.replace("{company_name}", company_name)
            body = EMAIL_BODY_FR.replace("{company_name}", company_name).replace("{signature}", signature)
        else:
            subject = EMAIL_SUBJECT_EN.replace("{company_name}", company_name)
            body = EMAIL_BODY_EN.replace("{company_name}", company_name).replace("{signature}", signature)
    except Exception as e:
        subject = f"Application – {company_name}"
        body = f"(Template error: {e})"
    return subject, body


def send_email(
    to_email: str,
    subject: str,
    body: str,
    attachment_path: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    msg = MIMEMultipart()
    msg["From"] = MY_EMAIL
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    if attachment_path and os.path.exists(attachment_path):
        try:
            with open(attachment_path, "rb") as f:
                part = MIMEApplication(f.read(), Name=os.path.basename(attachment_path))
            part["Content-Disposition"] = f'attachment; filename="{os.path.basename(attachment_path)}"'
            msg.attach(part)
        except Exception as e:
            return False, f"Attachment error: {e}"

    try:
        server = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
        server.starttls()
        # Prefer spaced password as stored; fall back to digits-only (16-char app password)
        try:
            server.login(MY_EMAIL, MY_APP_PASSWORD)
        except smtplib.SMTPAuthenticationError:
            if MY_APP_PASSWORD_NORM and MY_APP_PASSWORD_NORM != MY_APP_PASSWORD:
                server.login(MY_EMAIL, MY_APP_PASSWORD_NORM)
            else:
                raise
        server.sendmail(MY_EMAIL, to_email, msg.as_string())
        server.quit()
        return True, None
    except smtplib.SMTPAuthenticationError as e:
        return False, (
            f"Gmail authentication failed: {e}. "
            "Use a Google App Password (not your normal password), "
            "and ensure 2FA is enabled on the account."
        )
    except Exception as e:
        return False, str(e)


# ─── UI ───────────────────────────────────────────────────────────────────────

st.set_page_config(page_title="AutoApply", page_icon="🚀", layout="wide")
st.title("🚀 AutoApply – Smart Lead Finder")
st.caption("Find real company emails, draft with local LLM, and send personalised applications.")

send_batch_notice = st.session_state.pop("send_batch_notice", None)
if send_batch_notice:
    if send_batch_notice["sent_count"]:
        st.success(f"Batch complete: {send_batch_notice['sent_count']} email(s) sent.")
    if send_batch_notice["failed"]:
        st.warning(
            f"{len(send_batch_notice['failed'])} email(s) failed and returned to Ready to Send."
        )
        for failure in send_batch_notice["failed"]:
            st.error(
                f"{failure['company']} ({failure['email']}): {failure['error']}"
            )
    if send_batch_notice["remaining_count"]:
        st.warning(
            f"{send_batch_notice['remaining_count']} email(s) remain queued. "
            "The daily sending cap may have been reached; resume the queue later."
        )

# ══ 0. PROFILE ═══════════════════════════════════════════════════════════════

st.subheader("👤 Your Profile")
st.caption(
    "Name, phone, and bio are used by the outreach worker for drafting "
    "(exact name spelling matters; phone in the signature raises reply rates). "
    "CVs are PDF attachments — upload here or place them in `docs/`. "
    "Save before starting the worker."
)

profile = db.get_profile()
en_path, fr_path = resolve_cv_paths(profile)

# Prefill from .env when profile fields are still empty
_env_name = (APPLICANT_NAME or "").strip().split(None, 1)
_default_first = profile.get("first_name") or (_env_name[0] if _env_name else "")
_default_last = profile.get("last_name") or (_env_name[1] if len(_env_name) > 1 else "")
_default_phone = profile.get("phone") or (APPLICANT_PHONE or "")
_default_website = profile.get("website") or (APPLICANT_WEBSITE or "")
_default_linkedin = profile.get("linkedin") or (APPLICANT_LINKEDIN or "")

name_c1, name_c2 = st.columns(2)
with name_c1:
    first_name_input = st.text_input("First name", value=_default_first, placeholder="Wail")
with name_c2:
    last_name_input = st.text_input("Last name", value=_default_last, placeholder="Ameur")

contact_c1, contact_c2, contact_c3 = st.columns(3)
with contact_c1:
    phone_input = st.text_input("Phone", value=_default_phone, placeholder="+33 6 12 34 56 78")
with contact_c2:
    website_input = st.text_input("Website", value=_default_website, placeholder="www.example.com")
with contact_c3:
    linkedin_input = st.text_input("LinkedIn", value=_default_linkedin, placeholder="https://linkedin.com/in/…")

bio_input = st.text_area(
    "Bio",
    value=profile.get("bio", ""),
    height=120,
    placeholder="Short professional bio — background, skills, what you're looking for…",
)

cv_c1, cv_c2 = st.columns(2)
with cv_c1:
    st.markdown("**English CV** (attached for non-French leads)")
    st.caption(cv_file_status(en_path))
    cv_en_upload = st.file_uploader(
        "Upload English CV (PDF)",
        type=["pdf"],
        key="cv_en_upload",
        label_visibility="collapsed",
    )
with cv_c2:
    st.markdown("**French CV** (attached for France leads)")
    st.caption(cv_file_status(fr_path))
    cv_fr_upload = st.file_uploader(
        "Upload French CV (PDF)",
        type=["pdf"],
        key="cv_fr_upload",
        label_visibility="collapsed",
    )

if st.button("💾 Save Profile", type="primary"):
    saved_en = en_path
    saved_fr = fr_path
    if cv_en_upload is not None:
        saved_en = save_cv_upload(cv_en_upload.getvalue(), CV_FILE_EN)
    if cv_fr_upload is not None:
        saved_fr = save_cv_upload(cv_fr_upload.getvalue(), CV_FILE_FR)

    updated_profile = {
        **profile,
        "first_name": first_name_input.strip(),
        "last_name": last_name_input.strip(),
        "phone": phone_input.strip(),
        "website": website_input.strip(),
        "linkedin": linkedin_input.strip(),
        "bio": bio_input.strip(),
        "cv_file_en": saved_en,
        "cv_file_fr": saved_fr,
    }
    cv_text = build_cv_text_for_llm(updated_profile)
    db.save_profile(
        bio_input.strip(),
        first_name=first_name_input.strip(),
        last_name=last_name_input.strip(),
        phone=phone_input.strip(),
        website=website_input.strip(),
        linkedin=linkedin_input.strip(),
        cv_file_en=saved_en,
        cv_file_fr=saved_fr,
        cv_text=cv_text,
    )
    st.success("Profile saved.")
    st.rerun()

if profile.get("updated_at"):
    st.caption(f"Last saved: {profile['updated_at']}")
    preview_sig = db.profile_signature_block({
        **profile,
        "first_name": first_name_input.strip() or profile.get("first_name", ""),
        "last_name": last_name_input.strip() or profile.get("last_name", ""),
        "phone": phone_input.strip() or profile.get("phone", ""),
        "website": website_input.strip() or profile.get("website", ""),
        "linkedin": linkedin_input.strip() or profile.get("linkedin", ""),
    })
    if preview_sig:
        st.code(preview_sig, language=None)

# ══ 1. SCRAPING PANEL ════════════════════════════════════════════════════════

with st.expander("🔍 Auto-Scrape Leads from Web", expanded=False):
    st.info(
        "Enter your **field / domain** and a **city** — the bot searches for real company "
        "websites (not job boards) in that field, then scrapes their contact/team pages for "
        "personal emails you can actually talk to. "
        "Scores **≥ 60** = high quality · **≥ 40** = worth reviewing · **< 40** = speculative. "
        "For unattended drafting, use `python outreach_worker.py` instead."
    )

    row1_c1, row1_c2 = st.columns([2, 1])
    field = row1_c1.text_input(
        "Field / domain",
        "",
        placeholder="e.g. IT, FinTech, Machine Learning, Biotech",
        help="The industry/field companies work in — we look for companies in this field, not job titles.",
    )
    app_type = row1_c2.selectbox("Application type", list(APP_TYPE_TERMS.keys()), index=2)

    row2_c1, row2_c2, row2_c3 = st.columns([2, 2, 1])
    city = row2_c1.text_input("City", "", placeholder="e.g. Montreal, Paris, Toronto")
    remote = row2_c2.checkbox("Include remote / worldwide companies", value=False)
    max_results = row2_c3.number_input("Max URLs", min_value=5, max_value=40, value=10, step=5)

    debug_mode = st.checkbox("Show debug logs")

    preview_queries = build_company_discovery_queries(field, city)
    if preview_queries:
        st.caption("**Searches that will run (company discovery):**")
        for pq in preview_queries:
            st.code(pq, language=None)

    start_btn = st.button("🚀 Start Scraping", type="primary", disabled=not field.strip())

if start_btn:
    log_lines: List[str] = []
    status_box = st.status("Initialising…", expanded=True)
    log_box = st.empty()

    def ui_log(msg: str) -> None:
        log_lines.append(msg)
        if debug_mode:
            log_box.text("\n".join(log_lines[-40:]))

    region = "fr-fr" if city and any(
        w in city.lower() for w in ["paris", "france", "lyon", "marseille", "français", "fr "]
    ) else "wt-wt"
    queries = build_company_discovery_queries(field, city)

    with status_box as s:
        s.write(f"🔍 **Field:** {field} · **City:** {city or '(any)'} · **Type:** {app_type} · **Region:** {region}")
        found_leads = search_and_scrape(queries, max_results=max_results, region=region, debug_fn=ui_log)
        s.update(label=f"✅ Scraping done – {len(found_leads)} lead(s) found", state="complete", expanded=False)

    added = 0
    for raw in found_leads:
        lead_id = db.insert_lead({
            "company": raw.get("Company", ""),
            "website": normalize_domain(raw.get("Website") or ""),
            "email": raw.get("Email", "").lower().strip(),
            "email_type": raw.get("Email Type", ""),
            "score": int(raw.get("Score") or 0),
            "country": raw.get("Country", ""),
            "page_context": raw.get("page_context", ""),
            "draft_status": "none",
            "status": "pending",
        })
        if lead_id:
            added += 1

    if added:
        st.success(f"Added **{added}** new lead(s) to the database.")
        st.rerun()
    elif found_leads:
        st.info("All scraped leads were already in the database (duplicates skipped).")
    else:
        st.warning("No emails found. Try a different field, add a location, or increase Max URLs.")

# ══ 2. ADD LEAD MANUALLY ═════════════════════════════════════════════════════

with st.expander("➕ Add Lead Manually"):
    mc1, mc2, mc3, mc4 = st.columns([2, 2, 2, 1])
    new_company = mc1.text_input("Company Name")
    new_email = mc2.text_input("Email Address")
    new_website = mc3.text_input("Website (optional)")
    new_country = mc4.selectbox("Country", ["International", "France", "Germany", "United Kingdom", "Other"])
    if st.button("Add Lead"):
        if new_email and "@" in new_email:
            local = new_email.split("@")[0].lower()
            email = new_email.lower().strip()
            website = new_website or email.split("@")[1]
            lead_id = db.insert_lead({
                "company": new_company or domain_to_company_name(website),
                "website": normalize_domain(website),
                "email": email,
                "email_type": classify_email(local),
                "score": score_email(email),
                "country": new_country,
                "draft_status": "none",
                "status": "pending",
            })
            if lead_id:
                st.success(f"Lead added! (Score: {score_email(email)})")
                st.rerun()
            else:
                st.warning("Lead already exists (duplicate email).")
        else:
            st.error("Please enter a valid email address.")

# ══ 3. METRICS ═══════════════════════════════════════════════════════════════

st.markdown("---")
m1, m2, m3, m4, m5, m6 = st.columns(6)
m1.metric("Ready to Send", db.count_leads(draft_status="ready_to_send"))
m2.metric("Flagged", db.count_leads(draft_status="flagged"))
m3.metric(
    "Pending Send",
    sum(
        db.count_leads(draft_status="ready_to_send", status=status)
        for status in ("pending", "queued", "sending")
    ),
)
m4.metric("Sent Today", _today_sent_count())
m5.metric("Pending Drafts", db.count_leads(draft_status="none"))
m6.metric("Total in DB", db.count_leads())

# ══ 4. READY TO SEND ═════════════════════════════════════════════════════════

st.subheader("📋 Ready to Send")
st.info(
    "Drafts queued by the outreach worker (or added manually). "
    "Edit subject/body if you want — no mandatory review step. Check rows to send."
)

ready_df = load_ready_df()
edited_ready: Optional[pd.DataFrame] = None
if len(ready_df) == 0:
    st.caption("No drafts ready yet. Start the worker or scrape leads manually.")
else:
    display_ready = ready_df.drop(columns=["id"], errors="ignore")
    edited_ready = st.data_editor(
        display_ready,
        column_config={
            "Select": st.column_config.CheckboxColumn("Select", help="Select to send email"),
            "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%d"),
            "Status": st.column_config.TextColumn("Status", disabled=True),
            "Website": st.column_config.TextColumn("Website", disabled=True),
            "Email Type": st.column_config.TextColumn("Email Type", disabled=True),
            "Date Added": st.column_config.TextColumn("Date Added", disabled=True),
            "Draft Subject": st.column_config.TextColumn("Draft Subject"),
            "Draft Body": st.column_config.TextColumn("Draft Body", width="large"),
        },
        disabled=["Status", "Website", "Email Type", "Score", "Country", "Date Added"],
        hide_index=True,
        width="stretch",
        key="ready_editor",
    )

    if not edited_ready.equals(display_ready):
        content_changed = sync_ready_edits(
            pd.concat([edited_ready, ready_df[["id"]]], axis=1),
            ready_df,
        )
        # Only rerun for text edits — Select-only must not abort the Send click
        if content_changed:
            st.rerun()

# ══ 5. FLAGGED ════════════════════════════════════════════════════════════════

flagged_leads = db.get_leads(draft_status="flagged")
with st.expander(f"🚩 Flagged ({len(flagged_leads)})", expanded=len(flagged_leads) > 0 and len(ready_df) == 0):
    if not flagged_leads:
        st.caption("No flagged drafts — the worker only flags leads it couldn't self-review cleanly.")
    else:
        flagged_rows = []
        for lead in flagged_leads:
            flagged_rows.append({
                "Company": lead.get("company", ""),
                "Email": lead.get("email", ""),
                "Score": lead.get("score", 0),
                "Date Added": (lead.get("created_at") or "")[:10],
                "Review Notes": lead.get("self_review_notes") or "",
                "Draft Subject": lead.get("draft_subject") or "",
                "Draft Body": (lead.get("draft_body") or "")[:200] + "…"
                if len(lead.get("draft_body") or "") > 200
                else (lead.get("draft_body") or ""),
            })
        st.dataframe(pd.DataFrame(flagged_rows), hide_index=True, width="stretch")

pending_drafts = db.get_leads(draft_status="none")
with st.expander(f"Pending Drafts ({len(pending_drafts)})", expanded=bool(pending_drafts)):
    if not pending_drafts:
        st.caption("No saved leads are waiting for a draft.")
    else:
        st.caption(
            "These leads are already saved. If the worker was interrupted, "
            "it can resume drafting when it discovers the lead again."
        )
        st.dataframe(
            pd.DataFrame([
                {
                    "Company": lead.get("company", ""),
                    "Email": lead.get("email", ""),
                    "Website": lead.get("website", ""),
                    "Score": lead.get("score", 0),
                    "Date Added": (lead.get("created_at") or "")[:10],
                }
                for lead in pending_drafts
            ]),
            hide_index=True,
            width="stretch",
        )

# Export
all_leads = db.get_leads()
if all_leads:
    export_rows = []
    for lead in all_leads:
        export_rows.append({
            "Company": lead.get("company"),
            "Website": lead.get("website"),
            "Email": lead.get("email"),
            "Email Type": lead.get("email_type"),
            "Score": lead.get("score"),
            "Country": lead.get("country"),
            "Date Added": (lead.get("created_at") or "")[:10],
            "Draft Status": lead.get("draft_status"),
            "Draft Subject": lead.get("draft_subject"),
            "Draft Body": lead.get("draft_body"),
            "Send Status": lead.get("status"),
            "Review Notes": lead.get("self_review_notes"),
        })
    csv_bytes = pd.DataFrame(export_rows).to_csv(index=False).encode("utf-8")
    st.download_button(
        "⬇️ Export all leads to CSV",
        data=csv_bytes,
        file_name=f"leads_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
        mime="text/csv",
    )

# Maintenance buttons
ba1, ba2, ba3 = st.columns(3)
if ba1.button("✅ Select All Ready"):
    ready_leads = [
        L for L in db.get_leads(draft_status="ready_to_send")
        if (L.get("status") or "pending") in ("pending", "failed")
    ]
    selections = get_selection_state()
    for lead in ready_leads:
        selections[lead["id"]] = True
    st.session_state.selections = selections
    st.rerun()

if ba2.button("🔧 Fix Bad Company Names"):
    fixed = 0
    for lead in db.get_leads():
        name = str(lead.get("company") or "")
        website = str(lead.get("website") or "")
        if is_bad_company_name(name) and website:
            db.update_lead(lead["id"], company=domain_to_company_name(website))
            fixed += 1
    st.success(f"Fixed {fixed} company name(s).")
    st.rerun()

if ba3.button("🧹 Remove Blocked Domains"):
    removed = 0
    for lead in db.get_leads():
        website = str(lead.get("website") or "")
        email = str(lead.get("email") or "")
        email_dom = normalize_domain(email.rsplit("@", 1)[1]) if "@" in email else ""
        if is_blocked_domain(website) or is_blocked_domain(email_dom):
            db.delete_lead(lead["id"])
            removed += 1
    st.success(f"Removed {removed} blocked lead(s).")
    st.rerun()

# ══ 6. EMAIL OPERATIONS ══════════════════════════════════════════════════════

st.markdown("---")
st.subheader("📧 Email Operations")

# The queue is persisted in SQLite so it remains visible if the dashboard reruns.
queued_leads = email_queue.get_send_queue()
with st.expander(f"📨 To Be Sent ({len(queued_leads)})", expanded=bool(queued_leads)):
    queue_table_view = st.empty()

    def show_queue(rows: List[dict]) -> None:
        if rows:
            queue_table_view.dataframe(
                pd.DataFrame([
                    {
                        "Status": {
                            "queued": "To be sent",
                            "sending": "Sending",
                        }.get(lead.get("status", ""), lead.get("status", "")),
                        "Company": lead.get("company", ""),
                        "Email": lead.get("email", ""),
                        "Subject": lead.get("draft_subject", ""),
                    }
                    for lead in rows
                ]),
                hide_index=True,
                width="stretch",
            )
        else:
            queue_table_view.caption("No emails are waiting in the send queue.")

    show_queue(queued_leads)
    queued_only = [lead for lead in queued_leads if lead.get("status") == "queued"]
    interrupted = [lead for lead in queued_leads if lead.get("status") == "sending"]
    queue_action_cols = st.columns(2)
    if queue_action_cols[0].button(
        "Cancel queued emails",
        disabled=not queued_only,
        key="cancel_send_queue",
    ):
        cancelled = email_queue.cancel_queued_leads()
        st.success(f"Returned {cancelled} email(s) to Ready to Send.")
        st.rerun()

    if interrupted:
        st.warning(
            "A send was interrupted while in progress. Check your email Sent folder "
            "before retrying it; the delivery result may be unknown."
        )
        confirm_recovery = st.checkbox(
            "I checked Sent and want interrupted sends returned to Ready to Send",
            key="confirm_interrupted_send_recovery",
        )
        if queue_action_cols[1].button(
            "Recover interrupted sends",
            disabled=not confirm_recovery,
            key="recover_interrupted_sends",
        ):
            recovered = email_queue.recover_interrupted_sends()
            st.warning(
                f"Returned {recovered} interrupted email(s) as Failed. "
                "Select them again only if they were not delivered."
            )
            st.rerun()

# Use live editor checkboxes when available (avoids lost selection on Send click)
selected_rows = selected_ready_rows(ready_df, edited_ready)
selected_count = len(selected_rows)

delay_sec = st.slider(
    "Delay between emails (seconds)",
    min_value=30,
    max_value=300,
    value=60,
    step=10,
    help="Wait exactly this long between queued send attempts. "
         "Minimum 30s — safer for Gmail rate limits when sending a batch.",
)
st.caption(
    f"{selected_count} selected · Daily cap: {DAILY_EMAIL_CAP} · Sent today: {_today_sent_count()} · "
    f"Batch wait ≈ {delay_sec}s between each send"
)

creds_ok = bool(MY_EMAIL and MY_APP_PASSWORD)
if not creds_ok:
    st.warning(
        "⚠️ Email sending not configured. Add `MY_EMAIL` and `MY_APP_PASSWORD` to your `.env` file "
        "(Google **App Password**, not your normal Gmail password), then restart Streamlit."
    )
else:
    st.caption(f"Sending as `{MY_EMAIL}`")

btn_c1, btn_c2, _ = st.columns([1, 1, 2])
preview_clicked = btn_c1.button(
    f"👁️ Preview {selected_count} selected",
    disabled=selected_count == 0,
    use_container_width=True,
)
queued_count = len(email_queue.get_send_queue(include_sending=False))
send_selected_clicked = btn_c2.button(
    f"📤 Queue & Send {selected_count} selected",
    type="primary",
    disabled=selected_count == 0 or not creds_ok,
    use_container_width=True,
)
resume_queue_clicked = st.button(
    f"Send remaining queued ({queued_count})",
    disabled=queued_count == 0 or not creds_ok,
)

if preview_clicked and selected_count > 0:
    for _, row in selected_rows.iterrows():
        subj = str(row.get("Draft Subject") or "")
        body = str(row.get("Draft Body") or "")
        if not subj or not body:
            subj, body = get_email_content(str(row["Company"]), str(row["Country"]))
        with st.expander(f"📬 Preview: {row['Email']}", expanded=True):
            st.text(f"To: {row['Email']}\nSubject: {subj}\n\n{body}")

if send_selected_clicked or resume_queue_clicked:
    if not creds_ok:
        st.error("Cannot send — email credentials missing in `.env`.")
    else:
        if send_selected_clicked:
            selected_ids = [
                int(row["id"])
                for _, row in selected_rows.iterrows()
                if row.get("id")
            ]
            newly_queued = email_queue.enqueue_ready_leads(selected_ids)
            selections = get_selection_state()
            for lead_id in selected_ids:
                selections[lead_id] = False
            st.session_state.selections = selections
            if not newly_queued and not queued_count:
                st.warning("No selected rows were eligible to queue.")

        queue = email_queue.get_send_queue(include_sending=False)
        if queue:
            total_queued = len(queue)
            progress = st.progress(0)
            status_line = st.empty()

            def send_queued_lead(lead: dict) -> Tuple[bool, Optional[str]]:
                subject = str(lead.get("draft_subject") or "")
                body = str(lead.get("draft_body") or "")
                if not subject or not body:
                    subject, body = get_email_content(
                        str(lead.get("company") or ""),
                        str(lead.get("country") or ""),
                    )
                attachment = cv_for_country(profile, str(lead.get("country") or ""))
                return send_email(
                    str(lead.get("email") or ""),
                    subject,
                    body,
                    attachment_path=attachment,
                )

            def update_queue_progress(message: str, remaining: List[dict]) -> None:
                status_line.info(message)
                show_queue(remaining)
                progress.progress(max(0.0, min(1.0, (total_queued - len(remaining)) / total_queued)))

            result = email_queue.process_send_queue(
                send_queued_lead,
                delay_seconds=delay_sec,
                sent_today=_today_sent_count(),
                daily_cap=DAILY_EMAIL_CAP,
                on_progress=update_queue_progress,
            )
            st.session_state.send_batch_notice = {
                "sent_count": len(result["sent"]),
                "failed": [
                    {
                        "company": failure["lead"].get("company", ""),
                        "email": failure["lead"].get("email", ""),
                        "error": failure["error"],
                    }
                    for failure in result["failed"]
                ],
                "remaining_count": len(result["remaining"]),
            }
            st.rerun()

# ══ 7. TEMPLATE PREVIEW (read-only) ═══════════════════════════════════════════

st.markdown("---")
with st.expander("✉️ Legacy Template Preview (read-only)", expanded=False):
    st.markdown(
        "Fallback templates from `.env` — used only when a lead has no draft. "
        "The worker generates per-lead drafts instead."
    )
    prev_c1, prev_c2 = st.columns(2)
    lang = prev_c1.radio("Language", ["International (English)", "France (French)"], horizontal=True)
    sample_company = prev_c2.text_input("Preview company name", "Acme Corp")
    country_preview = "France" if "France" in lang else "International"
    p_subj, p_body = get_email_content(sample_company, country_preview)
    st.text_input("Subject", p_subj, disabled=True)
    st.text_area("Body", p_body, height=260, disabled=True)
