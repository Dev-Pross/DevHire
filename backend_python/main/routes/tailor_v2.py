import base64
import json
import logging
import requests
import pymupdf as fitz
from typing import Dict, Any, Optional
from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import HttpUrl
import hashlib
from config import redis_client

from agents.tailor import (
    tailor_jobs,
    sanitize_tailored_job,
    escape_pydantic,
    render_resume,
    Format,
    extract_resume_text_from_bytes,
    extract_facts,
    format_from_facts,
    build_raw_fallback_format,
    rerank_sections_by_jd,
    TEMPLATE_BUDGETS
)
from agents.resume_grounding import ground_format, length_plan, years_of_experience
from agents.tailor_v2_models import (
    TailorV2GenerateRequest,
    TailorV2GenerateResponse,
    TailorV2ReviseRequest,
    TailorV2ReviseResponse,
    TailorV2SessionResponse,
    TailorV2ExportRequest,
    validate_section_key
)
from agents.tailor_v2_redis import (
    acquire_lock,
    release_lock,
    save_new_session,
    get_session,
    consume_revision_credit,
    refund_revision_credit,
    update_session_json,
    compute_session_id
)
from agents.tailor_chat_agent import revise_resume

log = logging.getLogger("tailor_v2_routes")
router = APIRouter(prefix="/tailor/v2", tags=["Tailor V2"])


@router.post("/generate", response_model=TailorV2GenerateResponse)
def generate_v2_resume(request: TailorV2GenerateRequest):
    """
    Step 1: Generates initial tailored JSON without compiling to PDF.
    Checks Redis for an existing session with the same user + JD + resume first.
    If cached, returns immediately. Otherwise, extracts text, calls model, and saves to Redis.
    """
    log.info("Tailor v2 generate requested by user: %s (template: %d)", request.user_id, request.template)
    norm_jd = request.job_desc.strip()
    session_id = compute_session_id(request.user_id, norm_jd, str(request.resume_url))

    # 0. Redis Cache Check for identical Job Description
    existing_session = get_session(session_id)
    if existing_session and existing_session.get("tailored_json"):
        log.info("⚡ [Redis Cache Hit] Reusing active session %s for user %s", session_id, request.user_id)
        return TailorV2GenerateResponse(
            success=True,
            session_id=existing_session["session_id"],
            tailored_json=Format(**existing_session["tailored_json"]),
            revisions_remaining=existing_session["revisions_remaining"],
            expires_at=existing_session["expires_at"],
            version=existing_session["version"]
        )

    # 1. Check Redis for cached raw resume text or download & extract
    original_txt = None
    resume_cache_key = None
    if redis_client and request.resume_url:
        resume_cache_key = f"resume_raw_text:{request.user_id}:{hashlib.md5(str(request.resume_url).encode()).hexdigest()}"
        try:
            cached_txt = redis_client.get(resume_cache_key)
            if cached_txt:
                original_txt = cached_txt.decode("utf-8") if isinstance(cached_txt, bytes) else str(cached_txt)
                log.info("⚡ [Resume Text Cache Hit] Loaded cached text for user %s", request.user_id)
        except Exception as e:
            log.warning("Redis error fetching cached resume text: %s", e)

    if not original_txt:
        try:
            pdf_bytes = requests.get(str(request.resume_url), timeout=60).content
            original_txt = extract_resume_text_from_bytes(pdf_bytes)
            if redis_client and resume_cache_key and original_txt:
                redis_client.setex(resume_cache_key, 604800, original_txt)
                log.info("💾 Cached extracted resume text in Redis for user %s", request.user_id)
        except Exception as e:
            log.error("Failed to download or extract resume text: %s", e)
            raise HTTPException(status_code=400, detail=f"Failed to extract resume from URL: {e}")

    # 2. Run tailor_jobs to generate structured Format (no LaTeX escaping here!)
    banner_message = None
    try:
        tailored_format = tailor_jobs(original_txt, [norm_jd], template=request.template, is_pro=request.is_pro)
        budget = TEMPLATE_BUDGETS[request.template]
        ground_format(tailored_format, original_txt, [norm_jd], budget["max_per_entry"], budget["max_total_bullets"])
        if hasattr(tailored_format, "tailored_jobs"):
            for tj in (tailored_format.tailored_jobs or []):
                sanitize_tailored_job(getattr(tailored_format, "static_profile", None), tj)
            rerank_sections_by_jd(tailored_format, norm_jd)
    except Exception as e:
        log.warning("Tailor model generation failed: %s", e)
        is_free_limit = (not request.is_pro) or ("FREE_TIER_RATE_LIMIT" in str(e)) or ("429" in str(e))
        if is_free_limit:
            log.info("Free user fallback: mapping original resume into template %d for user %s", request.template, request.user_id)
            banner_message = "Our AI services are receiving constant pressure and unable to tailor. Loaded your verified original resume content. Upgrade to Pro for high-speed dedicated AI."
            try:
                facts = extract_facts(original_txt)
                tailored_format = format_from_facts(facts)
            except Exception as fb_err:
                log.warning("Facts extraction failed on fallback, using raw parser: %s", fb_err)
                tailored_format = build_raw_fallback_format(original_txt)
        else:
            raise HTTPException(status_code=502, detail=f"AI model tailoring failed: {e}")

    # 3. Edits are checked against the base resume itself, never against the tailored output,
    #    which may already have lost facts.
    resume_facts = {"resume_text": original_txt}

    # 4. Save unescaped session to Redis with 3-hour TTL
    session_data = save_new_session(
        user_id=request.user_id,
        job_desc=norm_jd,
        resume_url=str(request.resume_url),
        tailored_json=tailored_format.model_dump(),
        resume_facts=resume_facts,
        template=request.template
    )

    return TailorV2GenerateResponse(
        success=True,
        session_id=session_data["session_id"],
        tailored_json=Format(**session_data["tailored_json"]),
        revisions_remaining=session_data["revisions_remaining"],
        expires_at=session_data["expires_at"],
        version=session_data["version"],
        banner_message=banner_message
    )


@router.post("/revise", response_model=TailorV2ReviseResponse)
def revise_v2_resume(request: TailorV2ReviseRequest):
    """
    Step 2: Section-level chat editing.
    Runs the edit under a per-session lock, checks it against the base resume, and charges
    one revision only if the resume actually changed.
    """
    session_id = request.session_id

    if not acquire_lock(session_id):
        log.warning("Lock contention: revision already running for %s", session_id)
        raise HTTPException(status_code=409, detail="A revision is currently in progress. Please wait.")

    try:
        session = get_session(session_id)
        resume_text = (session or {}).get("resume_facts", {}).get("resume_text")
        if not session or not resume_text:
            raise HTTPException(status_code=410, detail="Tailor session expired or not found. Please regenerate.")
        if session.get("user_id") != request.user_id:
            raise HTTPException(status_code=403, detail="Unauthorized access to this tailoring session.")

        current_format = Format(**session["tailored_json"])
        for comment in request.comments:
            is_valid, err_msg = validate_section_key(comment.section_key, current_format)
            if not is_valid:
                raise HTTPException(status_code=400, detail=f"Invalid section tag '{comment.section_key}': {err_msg}")

        remaining = session["revisions_remaining"]
        if remaining <= 0:
            raise HTTPException(status_code=429, detail="Revision limit reached (3/3 used). Upgrade or start new session.")

        try:
            budget = TEMPLATE_BUDGETS[session.get("template", 0)]
            years = years_of_experience(current_format.tailored_jobs[0].experience) if current_format.tailored_jobs else 0
            result = revise_resume(
                current=current_format,
                resume_text=resume_text,
                job_description=session.get("job_description", ""),
                comments=request.comments,
                max_points=length_plan(years, budget["max_per_entry"], budget["max_total_bullets"])["recent"],
                is_pro=request.is_pro
            )
        except Exception as model_err:
            log.error("Revision failed for %s: %s", session_id, model_err)
            if "FREE_TIER_RATE_LIMIT" in str(model_err) or (not request.is_pro and "429" in str(model_err)):
                raise HTTPException(
                    status_code=429,
                    detail="Our AI services are receiving constant pressure and unable to tailor right now. This attempt was not counted. Upgrade to Pro for high-speed dedicated AI."
                )
            raise HTTPException(status_code=502, detail="The AI couldn't make this edit. Please try again. This attempt was not counted.")

        version = session["version"]
        if result.changed:
            ok, remaining = consume_revision_credit(session_id)
            if not ok:
                raise HTTPException(status_code=429, detail="Revision limit reached (3/3 used). Upgrade or start new session.")
            try:
                _, version = update_session_json(session_id, result.format.model_dump())
            except Exception:
                refund_revision_credit(session_id)
                raise

        return TailorV2ReviseResponse(
            session_id=session_id,
            changed=result.changed,
            message=result.message,
            warnings=result.warnings,
            tailored_json=result.format,
            updated_sections=result.updated_sections,
            revisions_remaining=remaining,
            version=version
        )

    finally:
        release_lock(session_id)


@router.get("/session", response_model=TailorV2SessionResponse)
def get_v2_session(
    user_id: str = Query(..., description="User ID"),
    session_id: str = Query(..., description="Session ID")
):
    """
    Step 3: Session recovery on page refresh or reconnection.
    """
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found or expired.")

    if session.get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="Unauthorized access to this session.")

    return TailorV2SessionResponse(
        success=True,
        session_id=session_id,
        tailored_json=Format(**session["tailored_json"]),
        revisions_remaining=session["revisions_remaining"],
        expires_at=session["expires_at"],
        version=session["version"]
    )


@router.post("/export/pdf")
def export_v2_pdf(request: TailorV2ExportRequest):
    """
    Step 4: Primary (Option 1) LaTeX Vector PDF Export.
    Renders Format JSON through Jinja template and compiles via the proven compilation cascade.
    """
    format_data: Optional[Format] = None

    if request.tailored_json:
        format_data = request.tailored_json
    elif request.session_id:
        session = get_session(request.session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session expired or not found.")
        if session.get("user_id") != request.user_id:
            raise HTTPException(status_code=403, detail="Unauthorized.")
        format_data = Format(**session["tailored_json"])
    else:
        raise HTTPException(status_code=400, detail="Either session_id or tailored_json must be provided.")

    if not format_data.tailored_jobs:
        raise HTTPException(status_code=400, detail="Invalid resume: no tailored jobs found.")

    tj = format_data.tailored_jobs[0]
    template = request.template

    try:
        # Clone format and escape LaTeX special characters only at export time
        escaped_format = Format(**format_data.model_dump())
        escape_pydantic(escaped_format)
        escaped_tj = escaped_format.tailored_jobs[0]

        session = get_session(request.session_id) if request.session_id else None
        jd = session.get("job_description", "") if session and session.get("user_id") == request.user_id else ""

        # Compile through render_resume (which uses the ENGINES cascade)
        pdf_bytes = render_resume(
            escaped_format.static_profile,
            escaped_tj,
            template,
            jd
        )

        if not pdf_bytes:
            raise HTTPException(status_code=500, detail="LaTeX compilation failed across all compile engines.")

        def bullet_count(job): return sum(len(e.points) for e in job.projects + job.experience)
        trimmed = bullet_count(tj) - bullet_count(escaped_tj)

        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            pages = "one page" if doc.page_count == 1 else f"{doc.page_count} pages"

        base64_pdf = base64.b64encode(pdf_bytes).decode("utf-8")
        return {
            "notice": f"Left out {trimmed} lower-priority bullet{'s' if trimmed > 1 else ''} to keep your resume to {pages}." if trimmed > 0 else None,
            "success": True,
            "payload": [base64_pdf],
            "media": "application/pdf"
        }
    except Exception as e:
        log.error("PDF export compilation failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Export failed: {e}")
