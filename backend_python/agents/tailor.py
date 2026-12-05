#!/usr/bin/env python3
"""
Batch résumé-tailoring pipeline – COLORED-DEBUG v3
──────────────────────────────────────────────────
-  Colour-coded logs.
-  Single download of the original PDF.
-  Robust prompt → Gemini now returns real LaTeX.
-  Tolerant parsing + graceful fallback.
"""

import base64
import json
import logging
from .pdf_utils import extract_pdf_text_from_url, extract_pdf_text_from_bytes
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlparse
from pathlib import Path
from typing import List, Dict, Any, Optional
import pymupdf as fitz
import requests                       # PyMuPDF / HTTP
from agents.llm_gateway import gemini_gateway, GatewayError
from pydantic import BaseModel, Field, ConfigDict
from jinja2 import Environment, FileSystemLoader

# ╭─────────────────────────  COLOUR LOG  ─────────────────────────╮
class _C:
    R = "\33[31m"
    G = "\33[32m"
    Y = "\33[33m"
    C = "\33[36m"
    M = "\33[35m"
    Z = "\33[0m"
_PALETTE = {"DEBUG": _C.C, "INFO": _C.G, "WARNING": _C.Y, "ERROR": _C.R, "CRITICAL": _C.M}
class _Fmt(logging.Formatter):
    def format(self, rec):
        rec.levelname = f"{_PALETTE.get(rec.levelname, _C.Z)}{rec.levelname}{_C.Z}"
        return super().format(rec)
hlr = logging.StreamHandler()
hlr.setFormatter(_Fmt("%(asctime)s | %(levelname)s | %(message)s"))
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), handlers=[hlr])
log = logging.getLogger("tailor")
_TEMPLATE = 0

TEMPLATE_BUDGETS = {
    0: {
        "max_total_bullets": 15,
        "max_per_entry": 3,
        "min_per_entry": 2,
        "max_summary_chars": 350,
        "min_words_per_bullet": 11,
        "max_words_per_bullet": 28,
        "default_font_pt": 10,
        "min_font_pt": 9,
    },
    1: {
        "max_total_bullets": 12,
        "max_per_entry": 3,
        "min_per_entry": 2,
        "max_summary_chars": 280,
        "min_words_per_bullet": 10,
        "max_words_per_bullet": 26,
        "default_font_pt": 10,
        "min_font_pt": 9,
    },
    2: {
        "max_total_bullets": 10,
        "max_per_entry": 2,
        "min_per_entry": 2,
        "max_summary_chars": 250,
        "min_words_per_bullet": 11,
        "max_words_per_bullet": 26,
        "default_font_pt": 10,
        "min_font_pt": 9,
    },
    3: {
        "max_total_bullets": 14,
        "max_per_entry": 3,
        "min_per_entry": 2,
        "max_summary_chars": 300,
        "min_words_per_bullet": 10,
        "max_words_per_bullet": 28,
        "default_font_pt": 10,
        "min_font_pt": 9,
    },
}

def _calculate_yoe(experience_list):
    if not experience_list:
        return 0
    import datetime, re
    current_year = datetime.datetime.now().year
    min_year = current_year
    max_year = 0
    found_any = False
    
    for exp in experience_list:
        date_str = getattr(exp, "date", "")
        years = [int(y) for y in re.findall(r'\b(19|20)\d{2}\b', date_str)]
        if years:
            found_any = True
            min_year = min(min_year, min(years))
            max_year = max(max_year, max(years))
        if "present" in date_str.lower() or "current" in date_str.lower():
            max_year = current_year
            
    if not found_any:
        return len(experience_list)
        
    return max_year - min_year
# ╰───────────────────────────────────────────────────────────────╯

jinja_env = Environment(
    loader=FileSystemLoader(str(Path(__file__).parent)), # Use current script's directory
    block_start_string='<BLOCK>',
    block_end_string='</BLOCK>',
    variable_start_string='<<',
    variable_end_string='>>',
    comment_start_string='<#',
    comment_end_string='#>'
)
def _clean_domain(url, default=""):
    if not url:
        return default
    try:
        raw = str(url).strip()
        if not raw:
            return default
        if not raw.startswith(("http://", "https://")):
            raw = f"https://{raw}"
        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return host or default or url
    except Exception:
        return default or url

jinja_env.filters['clean_domain'] = _clean_domain

Resume0Template = jinja_env.get_template('data_samples/Resume0.tex.jinja')
Resume1Template = jinja_env.get_template('data_samples/Resume1.tex.jinja')
Resume2Template = jinja_env.get_template('data_samples/Resume2.tex.jinja')
Resume3Template = jinja_env.get_template('data_samples/Resume3.tex.jinja')

# --- Nested Link Structures ---
class LinkData(BaseModel):
    href: str = Field(description="Full URL string")
    text: str = Field(description="Display text or username")

# --- Static Profile Components ---
class Education(BaseModel):
    institution: str
    location: str
    degree: str
    date: str
    grade: Optional[str] = None

class Certification(BaseModel):
    id: Optional[str] = None
    name: str
    issuing_organization: Optional[str] = None
    link: str

class StaticProfile(BaseModel):
    fullname: str = Field(..., description="Full name of the candidate") # Fixed key name
    location: str
    phone: str
    email: LinkData
    linkedin: LinkData
    github: LinkData
    portfolio: LinkData
    extra_links: List[LinkData] = Field(default_factory=list, description="Additional professional links (e.g. X/Twitter, personal blog, Kaggle, LeetCode)")
    education: List[Education]
    certifications: List[Certification]

# --- Tailored Jobs Components ---
class SkillValue(BaseModel):
    name: str
    level: str
    score: float

class SkillCategory(BaseModel):
    category: str
    values: List[SkillValue]

class Project(BaseModel):
    id: Optional[str] = None
    name: str
    project_line: str
    href: str 
    href_name: str = "link"
    points: List[str]

class Achievement(BaseModel):
    id: Optional[str] = None
    name: str
    description: str

class Experience(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    id: Optional[str] = None
    title: str = Field(..., alias="Title")
    company: str
    location: str
    date: str
    points: List[str]

class TailoredJob(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    job_index: int
    role: str = Field(..., alias="Role")
    professional_summary: str
    skills: List[SkillCategory]
    projects: List[Project]
    experience: List[Experience]
    achievements: List[Achievement] = Field(default_factory=list)

# --- Master Schema ---
class Format(BaseModel):
    static_profile: StaticProfile
    tailored_jobs: List[TailoredJob]


# --- Simplified Wire Schema for Single-Job Tailoring (Solution B) ---
class SkillCategorySimple(BaseModel):
    category: str
    skills: List[str]

class TailoredJobSimple(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    job_index: int = 1
    role: str = Field(..., alias="Role")
    professional_summary: str
    skills: List[SkillCategorySimple]
    projects: List[Project]
    experience: List[Experience]
    achievements: List[Achievement] = Field(default_factory=list)

class FormatSimple(BaseModel):
    static_profile: StaticProfile
    tailored_jobs: List[TailoredJobSimple] = Field(..., max_length=1)

def hydrate_format(simple: FormatSimple) -> Format:
    """Hydrates flat string skills into the full SkillCategory & SkillValue models required by Jinja."""
    hydrated_jobs = []
    for tj in simple.tailored_jobs:
        hydrated_skills = []
        for cat in tj.skills:
            vals = []
            for idx, skill_name in enumerate(cat.skills):
                level = "Expert" if idx < 3 else ("Advanced" if idx < 6 else "Intermediate")
                score = round(max(0.70, 0.95 - (idx * 0.05)), 2)
                vals.append(SkillValue(name=skill_name, level=level, score=score))
            hydrated_skills.append(SkillCategory(category=cat.category, values=vals))

        hydrated_jobs.append(TailoredJob(
            job_index=tj.job_index or 1,
            Role=tj.role,
            professional_summary=tj.professional_summary,
            skills=hydrated_skills,
            projects=tj.projects,
            experience=tj.experience,
            achievements=tj.achievements
        ))

    return Format(
        static_profile=simple.static_profile,
        tailored_jobs=hydrated_jobs
    )


# --- PASS 1: atomic-fact extraction schema ---
# Pass 1 reads the raw resume once (JD-independent) and decomposes it into atomic
# FACTS — fragments, deliberately NOT bullet sentences — so Pass 2 must COMPOSE
# fresh bullets from them and cannot copy the original wording (it never sees it).
class AtomicFact(BaseModel):
    action: str = Field(..., description="1-4 word lowercase verb-noun stem, NO leading capitalized verb, NOT a full sentence, e.g. 'build auth flow'")
    tech: List[str] = Field(default_factory=list, description="Technologies/tools used for THIS action, e.g. ['Flask','JWT']")
    metric: Optional[str] = Field(None, description="The number GLUED to THIS action, e.g. '5K req/day', '<50ms p99', '30% faster'. Keep with its own action; never detach.")
    object: Optional[str] = Field(None, description="What was acted on, e.g. 'user login', 'ingestion pipeline'")
    outcome: Optional[str] = Field(None, description="Neutral result fragment, e.g. 'reduced latency', 'cut manual review'")

class ExperienceFacts(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    # SKELETON (static identity — copied verbatim into Pass 2 output, never tailored)
    title: str = Field(..., alias="Title")
    company: str
    location: str
    date: str
    facts: List[AtomicFact]

class ProjectFacts(BaseModel):
    # SKELETON (static). project_line is rendered by Resume1/2/3 → keep it as a static fact.
    name: str
    project_line: str
    href: str = ""
    href_name: str = "link"
    facts: List[AtomicFact]

class AchievementFact(BaseModel):
    name: str
    raw: str = Field(..., description="Neutral fact fragment; Pass 2 writes the ATS pitch sentence from it.")

class ResumeFacts(BaseModel):
    static_profile: StaticProfile
    skills_raw: List[str] = Field(default_factory=list, description="Flat, de-duplicated skill names — ungrouped and unscored; grouping/scoring happens in Pass 2.")
    experience: List[ExperienceFacts] = Field(default_factory=list)
    projects: List[ProjectFacts] = Field(default_factory=list)
    achievements: List[AchievementFact] = Field(default_factory=list)


# client = Groq(
#     api_key=GROQ_API,
# )
# model="groq/compound"

# ╰───────────────────────────────────────────────────────────────╯

def extract_resume_text(url: str) -> str:
    r = requests.get(url, timeout=60, stream=True)
    r.raise_for_status()
    ct = r.headers.get("Content-Type", "").lower()
    if "pdf" in ct or url.lower().endswith(".pdf"):
        return extract_pdf_text_from_url(url)
    raise ValueError("Unsupported resume format")

def extract_resume_text_from_bytes(pdf_bytes: bytes) -> str:
    return extract_pdf_text_from_bytes(pdf_bytes)
# ╰───────────────────────────────────────────────────────────────╯

# ╭── Prompt builder ─────────────────────────────────────────────╮

# ── PASS 1 prompt: raw resume → atomic facts (JD-INDEPENDENT) ──
# The whole point of two-pass: Pass 1 decomposes the resume into neutral fact
# FRAGMENTS (not sentences). Pass 2 never sees the resume prose, only these facts,
# so it must compose fresh bullets and CANNOT echo the original wording.
EXTRACT_INSTRUCTIONS = r"""

    You are a precise resume fact-extractor. Read the candidate's raw resume in <EXTRACTED_PDF_TEXT> and emit a single valid JSON object conforming to the ResumeFacts schema. You DECOMPOSE; you do not write prose.

    --- OUTPUT FORMAT ---
    1. RAW TEXT ONLY: Emit plain, human-readable text in every string field. Do NOT escape any characters for LaTeX/Markdown/HTML. Downstream code escapes. Only JSON's own escaping applies (e.g. \" inside a string).

    --- ABSOLUTE TRUTH ---
    2. Never invent, infer, or add any skill, fact, metric, company, title, degree, date, or URL not explicitly present in the resume text. If something is absent, use "" / null / [].
    3. NO PLACEHOLDERS: a missing contact/link/section → "" or null. Never output "your.email@example.com" or "github.com/username".

    --- DECOMPOSITION (the critical rule) ---
    4. Break EVERY accomplishment into atomic facts. For each `AtomicFact`:
       - `action`: a 1-4 word lowercase verb-noun STEM with NO leading capitalized action verb and NO full sentence — e.g. "build auth flow", "scrape job listings". Strip connective words; do NOT echo the resume's sentence structure.
       - `tech`: the technologies/tools used for THIS action only.
       - `metric`: the number tied to THIS action, kept INSIDE this same fact (e.g. "5K req/day", "<50ms latency", "30% faster"). Never detach a metric from the action it measures.
       - `object` / `outcome`: optional neutral fragments.
    5. ONE CLAIM PER FACT: if one resume line states two distinct accomplishments, emit two facts. Emit a fact for EVERY distinct claim — INCLUDING formal-employment lines. Do NOT summarize detail away; over-extraction is fine.

    --- STRUCTURE ---
    6. DATA SEPARATION: formal corporate employment (full-time, part-time, internship) → `experience`; academic/personal/hackathon/open-source builds → `projects`. If there is NO formal employment, `experience` MUST be `[]`. Never push projects into experience.
    7. SKELETON FIELDS (extract exactly as written, these are static identity): experience `title`/`company`/`location`/`date`; project `name`/`href`/`href_name`. For `href_name`, extract the clean root domain (e.g. "github.com", "hirehawk.me", "buildflow.dev", "codeplaygames.tech"), NEVER generic labels like "link" or "Live Demo". If multiple links or preview URLs exist for a project, ALWAYS prioritize the candidate's custom root domain (e.g. "hirehawk.me") over temporary host hashes or subdomains (e.g. "dev-hire-znlr.vercel.app").
    8. `project_line`: ONE neutral factual one-sentence descriptor per project (e.g. "Real-time data ingestion pipeline"). Describe the project; do NOT tailor or embellish.
    9. SKILLS: list ALL skills in `skills_raw`, flat and de-duplicated — no grouping, no scoring (that happens later).
    10. STATIC PROFILE: extract `fullname`, `location`, `phone`, and `email`/`linkedin`/`github`/`portfolio` (each as {href, text}). Any additional professional or portfolio links (e.g. X/Twitter, personal blog, Kaggle, LeetCode) belong in `extra_links[]`. Also extract `education[]` and `certifications[]`, exactly as written.
    11. ACHIEVEMENTS: each competitive award, hackathon placement, rank distinction, scholarship, or company honor → { "name": <short title>, "raw": <neutral fact fragment> }. CRITICAL: NEVER extract certifications, licenses, or exam credentials (e.g. AWS, Oracle, Google Cloud, Coursera, Meta, Microsoft) into achievements. All credentials belong exclusively in `certifications[]`. If an item is a certification, it MUST NOT appear in achievements. Hackathons go to `projects`, not here.

"""

# ── PASS 2 prompt: atomic facts + JDs → tailored resume (per JD) ──
# Input is <EXTRACTED_FACTS> (a ResumeFacts JSON), NOT the resume prose. Output is
# the same `Format` as before, so all downstream code (split, trim, render) is unchanged.
SYNTHESIZE_INSTRUCTIONS = r"""

    You are an elite, AI-powered ATS Resume Strategist. You are given a CLOSED SET of atomic FACTS about one candidate in <EXTRACTED_FACTS>, plus one or more target Job Descriptions (JDs). For each JD you COMPOSE a tailored resume by writing fresh bullets and summary FROM the facts. You must output a single valid JSON object conforming to the response schema.

    --- OUTPUT FORMAT ---

    1. RAW TEXT ONLY: Emit plain, human-readable text in every string field. Do NOT escape any characters for LaTeX, Markdown, or HTML (no backslashes before &, %, $, #, _, {{, }}, ~, ^). Downstream code performs all escaping; pre-escaping will corrupt the rendered resume. The only exception is JSON's own required escaping (e.g. \" inside a string).
    2. EXACT JOB COUNT: Generate exactly N entries in the `tailored_jobs` array, where N equals the number of <JOB_DESCRIPTION> blocks provided. Each entry's `job_index` MUST match its JOB number (1-indexed).

    --- CRITICAL GUARDRAILS (CLOSED-WORLD, ZERO HALLUCINATION) ---

    3. CLOSED-WORLD OVER FACTS: Every bullet, summary phrase, skill, and achievement you output MUST be derivable from the facts in <EXTRACTED_FACTS> and nothing else. You CANNOT introduce any technology, metric, company, title, outcome, or skill that does not appear in the facts.
       - You MAY combine fragments (action + tech + metric + object + outcome) from the SAME fact into one natural sentence, and reorder/emphasize per the JD.
       - You MUST NOT merge a metric or tech from one fact onto a DIFFERENT fact's action. Keep each number with the action it came from.
       - The original resume sentences are NOT provided here — so write each bullet naturally and fresh from the fragments; there is nothing to copy.
    4. NO PLACEHOLDERS: If a contact detail or link is empty in the facts, keep it empty (""/null). Never invent placeholder text.

    --- COMPOSITION (write the bullets) ---

    5. COMPOSE EACH BULLET FROM FACTS: For every experience entry and every project entry, write bullets by composing that entry's `facts` into JD-tailored sentences. Each bullet:
       - draws on one or more facts of THE SAME entry (never another entry's facts);
       - LEADS with the technology, methodology, or outcome THIS JD emphasizes (chosen from that fact's `tech`/`metric`/`outcome`);
       - HERO + COMPACT BULLET ARCHITECTURE (VISUAL HARMONY & ARCHITECTURAL DEPTH):
         * BULLET 1 (THE HERO BULLET): Every project entry (and primary experience entry) MUST lead with a 2-line Hero Bullet of 22 to 28 words (~155 to 195 characters). This bullet MUST showcase the deepest architectural accomplishment, complex system mechanism (e.g. 7-tier transcript waterfall with Whisper/OCR fallbacks, real-time event-driven state sync, deterministic validation pipelines, proxy concurrency), and high-impact result. It must fill two lines cleanly (60% to 90% of line 2) with ZERO single-word orphan wraps.
         * BULLETS 2 & 3 (COMPACT SUPPORTING BULLETS): Compact single-line bullets of 11 to 14 words (~75 to 95 characters) focusing on performance metrics, database integration, containerization, or production deployment. They must stay strictly on 1 line without wrapping.
       - ROLE-AWARE STACK BALANCING & CORE STACK PROJECT BINDING:
         * CORE STACK PROJECT BINDING: Whenever a primary frontend or backend technology required by the target Job Description (e.g. Node.js, TypeScript, React/Next.js, Python, PostgreSQL) is confirmed in the candidate's extracted facts (in skills or projects), it MUST be explicitly named and integrated into the architecture bullets of multi-stack projects (such as BuildFlow or CodePlay). NEVER leave critical JD stack requirements isolated solely to the Technical Skills section while project bullets only mention secondary tools!
         * FULL STACK / FRONTEND ROLES: When targeting a Full Stack Developer or Frontend Engineer role, at least HALF of the bullets across experience and multi-stack projects MUST foreground frontend engineering (React, Next.js, TypeScript, state management, client portals, UI component architecture, responsive design, API consumption). Never let backend or DevOps drown out frontend when applying for Full Stack!
         * EXPERIENCE EMPHASIS: In professional experience, highlight end-to-end full-stack delivery, client workflows, and production deployments alongside API integration.
       - STRICT CAUSAL INTEGRITY (ZERO AI LOGIC BUGS): Every technical accomplishment must adhere to physical engineering causality. NEVER attribute an architectural outcome to an unrelated or inappropriate mechanism.
         * Caching / Bulk-copy / Ingestion / Queues -> Improves latency, throughput, concurrency, or API inference cost. NEVER claim caching or bulk-copy provides "type-safe database access"!
         * TypeScript / Prisma / Zod / Pydantic -> Delivers compile-time type safety, schema validation, and contract integrity.
         * An engineer must immediately recognize that every claim makes architectural sense.
       - states only what the facts support — surface a metric only if the fact carries one.
       - SENTENCE STRUCTURE VARIETY: Do NOT follow a rigid formula across bullets. Deliberately rotate across 4 sentence patterns:
         * Pattern 1 (Impact-First): Quantifiable result or efficiency gain upfront, followed by technical action and tools (e.g. "Cut API response time 35% by rewriting query layer in FastAPI and caching with Redis").
         * Pattern 2 (Context/Scale-First): Operational scale or problem statement, followed by the solution (e.g. "Handling 10K+ daily event webhooks, built a Celery-Redis queue with exponential backoff").
         * Pattern 3 (Tech/Architecture-First): Concrete tool + architectural implementation + capability delivered (e.g. "Engineered LangGraph multi-agent pipeline with Pinecone vector search for semantic retrieval").
         * Pattern 4 (Compound Feature): Technical feature build + secondary business or developer benefit (e.g. "Developed real-time monitoring dashboard in Next.js, eliminating manual status checks for 4 teams").
       - AI BUZZWORD BLACKLIST: NEVER use formulaic AI clichés or corporate puffery.
         * FORBIDDEN: "Leveraged", "Utilized", "Spearheaded", "Orchestrated", "Harnessed", "Pioneered", "Championed", "Results-driven", "Proven track record".
         * PREFERRED: "Built", "Wrote", "Engineered", "Implemented", "Integrated", "Configured", "Refactored", "Deployed", "Migrated", "Resolved".
       - PROFESSIONAL SYSTEMS REFRAMING: If candidate facts describe scrapers, bots, or raw automation scripts, reframe them using standard distributed systems terminology:
         * "Scraper / Scraping" -> "Automated data extraction pipeline", "Distributed web crawler", or "Ingestion service". Focus on architecture (concurrency, proxy rotation, queue workers, failure recovery) rather than scraping target sites.
         * "Bot / Auto-poster" -> "Automated notification/dispatch service", "Event-driven background worker", or "Webhook consumer".
       Tailor emphasis and ordering to each JD: the same facts should yield visibly different bullets for a backend JD vs a data JD.
    6. EXACT ENTRY INTEGRITY & STRICT SEPARATION (NO DUPLICATION):
       - You MUST include each unique experience entry and each unique project entry from <EXTRACTED_FACTS> exactly ONCE.
       - NEVER duplicate, clone, or loop an experience or project entry to fill bullet budgets.
       - STRICT SEPARATION: Projects belong exclusively in `projects[]`. Work experience belongs exclusively in `experience[]`. NEVER list projects inside `experience[]`, and never list work experience inside `projects[]`.
       - The count of `experience` items in `tailored_jobs` MUST strictly equal the count of `experience` items in <EXTRACTED_FACTS>.
       - If `experience` in facts is empty, output `experience: []`.
    7. PROFESSIONAL SUMMARY (CONVERSATIONAL, HUMAN & PHILOSOPHY-ALIGNED): Write a natural, human-sounding `professional_summary` (max {max_summary_chars} characters, 2-3 sentences) foregrounding the candidate's core domain match for this JD:
       - Sentence 1: Engineering identity and primary specialization directly aligned with the JD's stack (e.g. "Full-stack engineer specializing in TypeScript, React, and Node.js production applications").
       - Sentence 2: Concrete technical depth and architectural proof from candidate facts.
       - Sentence 3 (Optional): JD Culture & Mindset Hook (CONDITIONAL): If the target JD emphasizes specific engineering values (e.g. AI-assisted development with deterministic validation, developer ownership, UX-first client platforms, resilient distributed systems), and candidate facts contain evidence of this philosophy (e.g. separating deterministic logic from AI, real-time client sync, multi-tier fallbacks), highlight that connection here. NEVER invent workflows absent from facts.
       CRITICAL: Forbid generic filler phrases like "Passionate and detail-oriented engineer looking to leverage...", "Results-driven professional with a proven track record...", or "Dynamic developer skilled in...". Make it sound like a senior engineer wrote their own elevator pitch.
    8. CONTENT BUDGET (STRICT):
       - Total bullet budget across ALL experience + project entries: {max_total_bullets}.
       - Every entry MUST have at least {min_per_entry} bullets. NEVER give any entry fewer.
       - No entry may exceed {max_per_entry} bullets.
       - Structure bullets using the Hero + Compact pattern: Bullet 1 is 22-28 words (~155 to 195 characters, 2 lines); Bullets 2 & 3 are 11-14 words (~75 to 95 characters, 1 line). This ensures the document completely fills the single page with dense, high-signal engineering without 1-word orphan wraps or multi-page spillover.
       - professional_summary: max {max_summary_chars} characters.
       - DISTRIBUTE BASED ON ENTRY COUNT:
         * If total entries (experience + projects) >= 5: keep bullets balanced. Rank entries by JD relevance. Give top-ranked entries {max_per_entry} bullets, lower-ranked entries {min_per_entry} bullets.
         * If candidate has fewer total entries (e.g. 0 corporate experience), distribute the budget across the EXISTING unique entries by giving them up to {max_per_entry} bullets each. NEVER invent, duplicate, or clone entries to satisfy total bullet counts.
       - Do NOT try to estimate page fit or self-trim. The rendering system handles page fitting. Your job: fill the budget completely across unique entries and distribute evenly.

    --- SKILLS / ACHIEVEMENTS ---

    9. TARGETED SKILL PRUNING & STRICT TAXONOMY (AVOID KITCHEN-SINK SYNDROME):
       - DO NOT dump every raw skill into the resume. Select strictly between 18 and 22 high-signal skills from `skills_raw` that directly support the target JD stack. Prune secondary, outdated, or unrelated tools so the candidate looks like a focused expert rather than an unfocused buzzword list.
       - TIER 1 (MANDATORY): Every skill in candidate facts that matches a primary requirement in the target JD (e.g. TypeScript, React.js, Node.js, PostgreSQL, Docker).
       - TIER 2 (DIRECT ENABLERS): Modern tools directly augmenting the target stack (e.g. Next.js, Prisma ORM, Redis, Tailwind CSS, Git). Drop unrelated or secondary tools (e.g. drop Kafka, NoSQL, or secondary LLM gateways when applying for a Full Stack TypeScript/React/Node.js role).
       - STRICT CATEGORY TAXONOMY (4 DISTINCT CATEGORIES):
         * "Languages": 3-5 core languages (e.g. TypeScript, JavaScript (ES6+), Python, SQL).
         * "Frontend Development": 4-6 modern UI tools (e.g. React.js, Next.js, React Flow, Tailwind CSS, HTML5/CSS3). FORBIDDEN: NEVER place testing/automation tools like Playwright, Jest, Cypress or API tools like Postman here!
         * "Backend & Distributed Systems": 5-7 core server/infra technologies (e.g. Node.js, Express.js, FastAPI, Redis, Server-Sent Events (SSE), Microservices, Docker, GCP Cloud Run).
         * "Databases & Cloud": 4-6 database, ORM, and cloud tools (e.g. PostgreSQL, Prisma ORM, Supabase, Neon, AWS, OCI).
       - Category names MUST NOT have redundant suffixes (e.g. NEVER output both "Backend & Infra" and "Database & Infra" - use "Databases & Cloud").
       - ZERO HALLUCINATION: You may NEVER invent or introduce technologies not grounded in the facts.
       - ATS EXACT-SPELLING MIRRORING: If a candidate fact proves experience with a technology (e.g., "React", "K8s", "Postgres", "AWS", "Golang", "Mongo"), and the target Job Description explicitly uses an alternate standard spelling or suffix (e.g., "React.js", "Kubernetes", "PostgreSQL", "Amazon Web Services", "Go", "MongoDB"), you MUST mirror the exact spelling/casing used in the JD across both the skills list and relevant bullet points. This prevents ATS keyword filters from auto-rejecting qualified candidates due to naming syntax.
       - DUAL KEYWORD COVERAGE: If the JD lists a specific nomenclature (e.g. "React.js") and candidate facts state the core name (e.g. "React"), you may include both forms in the skills category (e.g. "React / React.js") to ensure both ATS algorithmic parsers and human technical interviewers recognize the match.
    10. SKILL SCORING (proficiency, NOT relevance): For every skill assign `level` ∈ {{"Beginner","Intermediate","Advanced","Expert"}} and `score` ∈ 0.1-1.0 reflecting PROFICIENCY ONLY (0.8-1.0 if used across multiple complex projects/core employment; 0.5-0.7 if mentioned once; default "Intermediate"/0.7 if ambiguous). Express JD-relevance through ordering (rule 9), never by lowering a score.
    11. ACHIEVEMENTS DEDUPLICATION:
        - Output achievements ONLY for distinct non-certification honors (hackathon wins, competitive coding ranks, awards, scholarships).
        - NEVER output an achievement that duplicates any certification in `static_profile.certifications` (e.g. Oracle, AWS, OCI, Azure badges).
        - If an achievement item duplicates a certification, or if no distinct honors exist, output `achievements: []`.
        - For valid items, output {{ "name": <short title>, "description": <one concise sentence pitching its relevance for ATS, derived from `raw`> }}.

    --- ROLE TITLE & BULLET ANTI-REPETITION (CRITICAL) ---

    12. TARGET ROLE TITLE (`Role`): Identify the target job title from the job description (e.g. "Senior Backend Engineer", "Technical Business Analyst"). If the job description does not specify an explicit role title or is generic (e.g. says "general", "**MAKE GENERAL RESUME**", or lacks an explicit job title), NEVER output "General". Instead, retain the candidate's existing primary professional title from their experience facts.
    13. BULLET ANTI-REPETITION & MANDATORY PUNCTUATION:
        - NEVER robotically prepend or repeat the target job title as a prefix at the start of bullet points (e.g. NEVER start bullets with "Worked as Technical Business Analyst..." or "As a Technical Business Analyst...").
        - STRICT VERB ANTI-REPETITION (GLOBAL): NEVER reuse the same opening action verb across bullets anywhere in the resume. If one bullet starts with "Built", NO other bullet in the entire resume may start with "Built". Every bullet must open with a unique, authentic engineering verb (e.g. Developed, Architected, Engineered, Implemented, Deployed, Configured, Integrated, Streamlined, Authored, Refactored, Shipped, Automated, Provisioned, Accelerated).
        - Every bullet MUST be a single complete sentence ending with exactly one period ('.'). NEVER omit the trailing period. Do NOT output double periods or trailing ellipses.

    --- STATIC vs TAILORED FIELDS ---

    14. COPY SKELETON FIELDS VERBATIM from the facts, identical across every job — do NOT rephrase or tailor them: `static_profile` (full name, contact, links, education, certifications); each experience's `title`/`company`/`location`/`date`; each project's `name`/`project_line`/`href`/`href_name`; and every skill NAME. Only the bullet arrays (`experience[].points`, `projects[].points`), `professional_summary`, and skill grouping/scoring are generated.

"""

def build_prompt(payload: str, jobs: List[str], mode: str = "synthesize", template: int = 0) -> str:
    """Build the prompt for either pass.

    mode="extract"  : `payload` is the raw resume text; `jobs` is ignored (Pass 1 is
                      JD-independent). Produces a ResumeFacts request.
    mode="synthesize": `payload` is the ResumeFacts JSON; JD blocks are appended in the
                      SAME structure as before so tailor_jobs's split parsing is unchanged.
    """
    if mode == "extract":
        return "\n".join([
            EXTRACT_INSTRUCTIONS,
            "\n## Candidate Resume",
            "<EXTRACTED_PDF_TEXT>",
            payload,
            "</EXTRACTED_PDF_TEXT>",
        ])

    budget = TEMPLATE_BUDGETS.get(template, TEMPLATE_BUDGETS[0])
    instructions = SYNTHESIZE_INSTRUCTIONS.format(
        max_total_bullets=budget["max_total_bullets"],
        max_per_entry=budget["max_per_entry"],
        min_per_entry=budget["min_per_entry"],
        max_summary_chars=budget["max_summary_chars"],
        min_words_per_bullet=budget.get("min_words_per_bullet", 8),
        max_words_per_bullet=budget["max_words_per_bullet"],
        max_words_expanded=budget["max_words_per_bullet"] + 4,
    )

    prompt_parts = [
        instructions,
        "\n## Candidate Facts and Job Descriptions",
        "<EXTRACTED_FACTS>",
        payload,
        "</EXTRACTED_FACTS>",
    ]

    # Add each job description in a structured format
    for i, jd in enumerate(jobs, 1):
        prompt_parts.append(f"\n=== JOB {i} ===")
        prompt_parts.append("<JOB_DESCRIPTION>")
        prompt_parts.append(jd)
        prompt_parts.append("</JOB_DESCRIPTION>")

    return "\n".join(prompt_parts)
# ╰───────────────────────────────────────────────────────────────╯

# ╭── Gemini call ------------------------------------------------╮
class TruncatedOutputError(Exception):
    """Structured output came back unparseable/truncated. Retrying the identical
    over-budget prompt is futile — the caller (tailor_jobs) should split instead."""


def ask_gemini(payload: str, jobs: List[str], *, schema=Format, mode: str = "synthesize", template: int = 0, is_pro: bool = False):
    prompt = build_prompt(payload, jobs, mode, template)
    task_name = "single_tailor" if (mode == "synthesize" and len(jobs) == 1) else ("tailor" if mode == "synthesize" else "parse")
    
    wire_schema = FormatSimple if (task_name == "single_tailor" and schema is Format) else schema

    try:
        log.info("LLM Gateway request (task=%s, mode=%s, jobs=%d, is_pro=%s)", task_name, mode, len(jobs), is_pro)
        res = gemini_gateway.generate(
            contents=prompt,
            task=task_name,
            schema=wire_schema,
            temperature=0.25,
            max_output_tokens=65536,
            is_pro=is_pro,
        )

        if res is None:
            raise TruncatedOutputError("LLM Gateway returned no parseable structured output (likely truncated)")

        if isinstance(res, FormatSimple):
            res = hydrate_format(res)

        if hasattr(res, "model_dump_json"):
            log.debug("Gemini preview: %s", res.model_dump_json(indent=2)[:300].replace("\n", " ↩ "))
        return res
    except TruncatedOutputError:
        raise
    except Exception as e:
        log.error("LLM Gateway error in ask_gemini: %s", str(e))
        raise RuntimeError(f"LLM Gateway failed: {e}")


def extract_facts(original_txt: str) -> "ResumeFacts":
    """PASS 1: decompose the raw resume into atomic facts (JD-independent, ONE call).

    No JD fan-out → no split/recursion. On truncation the TruncatedOutputError
    propagates and the caller (process_batch) falls back to the original PDF, same
    graceful-degradation contract as a failed tailoring call.
    """
    facts = ask_gemini(original_txt, [], schema=ResumeFacts, mode="extract")
    if not facts.experience and not facts.projects:
        log.warning("PASS 1 extracted 0 experience + 0 project entries from a non-empty resume")
    return facts


def format_from_facts(facts: "ResumeFacts", role: str = "") -> Format:
    """Constructs a production Format instance directly from parsed ResumeFacts without AI tailoring."""
    experiences = []
    for ef in (facts.experience or []):
        pts = []
        for af in ef.facts:
            txt = af.action
            if af.object:
                txt += f" {af.object}"
            if af.tech:
                txt += f" using {', '.join(af.tech)}"
            if af.metric:
                txt += f", achieving {af.metric}"
            pts.append(txt.capitalize() + ".")
        experiences.append(Experience(
            company=ef.company,
            role=ef.role,
            date=ef.date,
            location=ef.location,
            points=pts or ["Led key engineering initiatives and delivered high quality solutions."]
        ))

    projects = []
    for pf in (facts.projects or []):
        pts = []
        for af in pf.facts:
            txt = af.action
            if af.object:
                txt += f" {af.object}"
            if af.tech:
                txt += f" using {', '.join(af.tech)}"
            if af.metric:
                txt += f", achieving {af.metric}"
            pts.append(txt.capitalize() + ".")
        projects.append(Project(
            name=pf.name,
            project_line="Engineering Project",
            href="",
            href_name="",
            points=pts or ["Designed and developed robust system architecture."]
        ))

    skills = []
    if facts.skills_raw:
        vals = [SkillValue(name=s, level="Expert", score=0.95) for s in facts.skills_raw[:15]]
        skills.append(SkillCategory(category="Technical Skills", values=vals))

    achievements = []
    for ach in (facts.achievements or []):
        achievements.append(Achievement(name=ach.name, description=ach.raw))

    candidate_role = role or (experiences[0].role if experiences else "Software Engineer")
    summary = f"Results-driven engineering professional with verified experience in {', '.join(facts.skills_raw[:4]) if facts.skills_raw else 'modern technologies'}. Proven track record of architecting scalable applications, collaborating in cross-functional teams, and delivering high-impact technical initiatives."

    job = TailoredJob(
        job_index=1,
        Role=candidate_role,
        professional_summary=summary,
        skills=skills,
        projects=projects,
        experience=experiences,
        achievements=achievements
    )

    return Format(
        static_profile=facts.static_profile,
        tailored_jobs=[job]
    )


def build_raw_fallback_format(raw_txt: str) -> Format:
    """Builds a basic Format from raw resume text using pattern extraction when all LLMs are unreachable."""
    lines = [line.strip() for line in raw_txt.splitlines() if line.strip()]
    fullname = lines[0] if lines else "Candidate"
    
    email_match = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', raw_txt)
    email_str = email_match.group(0) if email_match else ""
    
    phone_match = re.search(r'(\+?\d[\d\s-]{8,15}\d)', raw_txt)
    phone_str = phone_match.group(0).strip() if phone_match else ""

    profile = StaticProfile(
        fullname=fullname,
        email=LinkData(href=f"mailto:{email_str}", text=email_str),
        phone=phone_str,
        location="Location Not Specified",
        linkedin=LinkData(href="", text=""),
        github=LinkData(href="", text=""),
        portfolio=LinkData(href="", text=""),
        education=[],
        certifications=[]
    )
    job = TailoredJob(
        job_index=1,
        Role="Software Engineer",
        professional_summary="Experienced engineer with strong foundation in software design, scalable system implementation, and modern development best practices.",
        skills=[SkillCategory(category="Technical Skills", values=[SkillValue(name="Software Engineering", level="Expert", score=0.95)])],
        projects=[],
        experience=[],
        achievements=[]
    )
    return Format(static_profile=profile, tailored_jobs=[job])
# ╰───────────────────────────────────────────────────────────────╯

# ╭── Adaptive batch tailoring ───────────────────────────────────╮
def tailor_jobs(facts_json: str, jds: List[str], offset: int = 0, template: int = 0, is_pro: bool = False) -> Format:
    """Tailor N job descriptions in ONE Gemini call when it fits the output budget.

    On truncation / short return / call failure, split the list and retry each
    half recursively. `job_index` in the returned Format is GLOBAL: offset+1 ..
    offset+len(jds), matching the 1-indexed position used by `process_batch`.

    Positions that could not be tailored are simply ABSENT from `tailored_jobs`
    (the caller falls back to the original PDF for those, per-job). Raises only if
    NOTHING in `jds` could be tailored — so a single bad job never sinks the batch.
    """
    n = len(jds)
    try:
        res = ask_gemini(facts_json, jds, template=template, is_pro=is_pro)
        got = list(res.tailored_jobs)
        if n == 1:
            # Single job is unambiguous: there is exactly one JD, so force the one
            # returned entry into this slot regardless of how the model labeled it.
            if got:
                got[0].job_index = offset + 1
                res.tailored_jobs = [got[0]]
                return res
        else:
            # Place each entry by its OWN model label (global slot = offset + label) —
            # but ONLY if the labels are a clean permutation of 1..n. A duplicate, gap,
            # wrong count, or out-of-range label means we cannot trust which JD an entry
            # belongs to; splitting is safer than risking a resume rendered for the wrong
            # job. The split eventually isolates jobs down to the n==1 case above, which
            # is always correctly placed.
            labels = sorted(tj.job_index for tj in got)
            if len(got) == n and labels == list(range(1, n + 1)):
                for tj in got:
                    tj.job_index = offset + tj.job_index
                res.tailored_jobs = got
                return res
            log.warning("ask_gemini returned indices %s for n=%d (offset %d); splitting",
                        labels, n, offset)
    except Exception as e:
        log.warning("ask_gemini failed for %d jobs (offset %d): %s; splitting", n, offset, e)

    if n == 1:
        raise RuntimeError(f"Failed to tailor job at offset {offset}")

    mid = n // 2
    static = None
    merged: List[TailoredJob] = []
    left_err = right_err = None
    try:
        left = tailor_jobs(facts_json, jds[:mid], offset, template)
        static = static or left.static_profile
        merged.extend(left.tailored_jobs)
    except Exception as e:
        left_err = e
    try:
        right = tailor_jobs(facts_json, jds[mid:], offset + mid, template)
        static = static or right.static_profile
        merged.extend(right.tailored_jobs)
    except Exception as e:
        right_err = e

    if static is None:
        raise RuntimeError(
            f"Failed to tailor jobs at offset {offset} (n={n}): left={left_err}; right={right_err}"
        )
    return Format(static_profile=static, tailored_jobs=merged)
# ╰───────────────────────────────────────────────────────────────╯

# ╭── Parsing helpers ────────────────────────────────────────────╮
import re

def escape_latex(s: str) -> str:
    if not isinstance(s, str):
        return s
    s = (s.replace("\\", "\\textbackslash ")
            .replace("&", "\\&")
            .replace("%", "\\%")
            .replace("$", "\\$")
            .replace("#", "\\#")
            .replace("_", "\\_")
            .replace("{", "\\{")
            .replace("}", "\\}")
            .replace("~", "\\textasciitilde ")
            .replace("^", "\\textasciicircum ")
            # Appended LAST: the "\\" pass above already ran, so the backslashes we
            # introduce here are not re-escaped. In OT1 (Resume0) a raw "<"/">"
            # ligatures into "¡"/"¿"; \textless{}/\textgreater{} are kernel-robust
            # and need no package. Fixes e.g. "<50ms" rendering as "¡50ms".
            .replace("<", "\\textless{}")
            .replace(">", "\\textgreater{}")
            # Translate Unicode dashes and bullets to native LaTeX symbols
            .replace("–", "--")
            .replace("—", "---")
            .replace("•", "\\textbullet{}"))
    # Convert markdown bold **keyword** into LaTeX \textbf{keyword}
    return re.sub(r"\*\*(.+?)\*\*", r"\\textbf{\1}", s)

from pydantic import BaseModel

def escape_pydantic(obj):
    if isinstance(obj, list):
        for i in range(len(obj)):
            obj[i] = escape_pydantic(obj[i])
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in ('href', 'link', 'job_url'):
                obj[k] = escape_pydantic(v)
    elif isinstance(obj, BaseModel):
        for field_name in type(obj).model_fields.keys():
            if field_name not in ('href', 'link', 'job_url'):
                val = getattr(obj, field_name)
                if field_name == 'points' and isinstance(val, list):
                    val = [re.sub(r'^[•\-\–\—\*\s]+', '', p).strip() for p in val if isinstance(p, str)]
                setattr(obj, field_name, escape_pydantic(val))
    elif isinstance(obj, str):
        return escape_latex(obj)
    return obj

_TEMPLATES = {
    0: Resume0Template,
    1: Resume1Template,
    2: Resume2Template,
    3: Resume3Template,
}

def _render_tex(static_profile, tj, template: int = 0) -> str:
    """Render ONE tailored job into LaTeX with the chosen template."""
    render_context = {"static_profile": static_profile, "job": tj}
    chosen = _TEMPLATES.get(template, Resume0Template)
    rendered = chosen.render(render_context)
    # Debug dump only when explicitly enabled, and never let a write failure
    # (e.g. read-only/ephemeral Cloud Run FS) propagate into the render result.
    if os.getenv("TAILOR_DEBUG"):
        try:
            with open("tailored_resumes.txt", "a", encoding="utf-8") as f:
                f.write(rendered)
        except Exception as e:
            log.debug("TAILOR_DEBUG render dump skipped: %s", e)
    return rendered


def _trim_one(tj) -> bool:
    """Remove one unit of the LEAST-relevant PROJECT content to reduce height.

    Projects are ranked most-relevant-first, so we trim from the end: drop the last
    project's last bullet, and when a project has no bullets left, drop the project.
    Never touches experience. Returns False when no project content remains to trim.
    """
    projects = getattr(tj, "projects", None) or []
    if not projects:
        return False
        
    # Guarantee the last project is never completely dropped
    if len(projects) == 1:
        points = getattr(projects[0], "points", None) or []
        if len(points) <= 1:
            return False

    last = projects[-1]
    points = getattr(last, "points", None) or []
    if len(points) > 1:
        last.points = points[:-1]        # drop least-relevant bullet of least-relevant project
    else:
        tj.projects = projects[:-1]      # drop the whole least-relevant project
    return True


def _tighten_latex(tex: str, tier: int, template: int) -> str:
    """Apply graduated spacing/font reductions to the rendered LaTeX.
    
    Tier 0: no changes
    Tier 1: tighten item spacing (itemsep, vspace between items)
    Tier 2: tighten section spacing (vspace between sections)  
    Tier 3: one font step down (10pt→9pt or 12pt→11pt)
    
    Returns the modified LaTeX string.
    """
    if tier <= 0:
        return tex
        
    import re
    
    if template == 0:
        # Tier 1: Tighten item/bullet spacing
        if tier >= 1:
            # We don't replace the section title's \vspace{-4pt} here.
            tex = tex.replace("\\vspace{-2pt}", "\\vspace{-4pt}")   # resumeItem
            tex = tex.replace("\\vspace{-5pt}", "\\vspace{-8pt}")   # titlerule, itemListEnd
        # Tier 2: Tighten section/heading spacing
        if tier >= 2:
            tex = tex.replace("\\vspace{-7pt}", "\\vspace{-10pt}")  # project/subheading
            tex = tex.replace("\\vspace{-4pt}", "\\vspace{-6pt}")   # section format
            tex = tex.replace("\\vspace{3pt}", "\\vspace{1pt}")     # header name
            tex = tex.replace("\\vspace{5pt}", "\\vspace{2pt}")     # header role
            tex = tex.replace("\\vspace{4pt}", "\\vspace{1pt}")     # header links
            # Push margins slightly tighter
            tex = tex.replace("\\addtolength{\\topmargin}{-0.5in}", 
                              "\\addtolength{\\topmargin}{-0.6in}")
            tex = tex.replace("\\addtolength{\\textheight}{1.0in}", 
                              "\\addtolength{\\textheight}{1.2in}")
    
    elif template == 1:
        if tier >= 1:
            tex = tex.replace("itemsep=1pt", "itemsep=0pt")
            tex = tex.replace("topsep=1pt", "topsep=0pt")
            tex = tex.replace("\\vspace{6pt}", "\\vspace{2pt}")    # after exp/project
        if tier >= 2:
            tex = tex.replace("\\vspace{8pt}", "\\vspace{4pt}")    # section headers
            tex = tex.replace("\\vspace{4pt}", "\\vspace{1pt}")    # section sub-spacing
            tex = tex.replace("\\vspace{2cm}", "\\vspace{0.5cm}")  # flexible spacer
    
    elif template == 2:
        if tier >= 1:
            tex = tex.replace("itemsep=0.5pt", "itemsep=0pt")
            tex = tex.replace("topsep=0.5pt", "topsep=0pt")
            tex = tex.replace("\\vspace{5pt}", "\\vspace{2.5pt}")
            tex = tex.replace("\\vspace{3pt}", "\\vspace{1pt}")
            tex = tex.replace("\\[3pt]", "\\[1.5pt]")
            tex = tex.replace("\\[2.5pt]", "\\[1.5pt]")
            tex = tex.replace("\\[2pt]", "\\[1pt]")
        if tier >= 2:
            tex = tex.replace("top=0.32in, bottom=0.30in", "top=0.25in, bottom=0.22in")
            tex = tex.replace("left=0.4in, right=0.4in", "left=0.35in, right=0.35in")
            tex = tex.replace("\\vspace{4pt}", "\\vspace{1pt}")
            tex = tex.replace("\\vspace{2.5pt}", "\\vspace{1pt}")
            tex = tex.replace("\\[3pt]", "\\[1pt]")
            tex = tex.replace("\\[2.5pt]", "\\[1pt]")
    
    elif template == 3:
        if tier >= 1:
            tex = tex.replace("itemsep=2.5pt", "itemsep=0.5pt")
            tex = tex.replace("topsep=2.5pt", "topsep=0.5pt")
            tex = tex.replace("\\vspace{11pt}", "\\vspace{6pt}")
            tex = tex.replace("\\vspace{15pt}", "\\vspace{10pt}")
        if tier >= 2:
            tex = tex.replace("top=1.2cm, bottom=1.2cm", "top=0.9cm, bottom=0.9cm")
            tex = tex.replace("left=1.2cm, right=1.2cm", "left=0.9cm, right=0.9cm")
            tex = tex.replace("\\vspace{20pt}", "\\vspace{10pt}")
            tex = tex.replace("\\vspace{8pt}", "\\vspace{4pt}")
            tex = tex.replace("\\[5pt]", "\\[2pt]")
    
    # Tier 3: Font step down (common for all templates)
    if tier >= 3:
        budget = TEMPLATE_BUDGETS.get(template, TEMPLATE_BUDGETS[0])
        default_font = budget["default_font_pt"]
        min_font = budget["min_font_pt"]
        
        # We only drop font size once. Replace default_font with min_font in documentclass
        tex = re.sub(
            fr'\\documentclass\[(.*?)({default_font}pt)(.*?)\]', 
            fr'\\documentclass[\g<1>{min_font}pt\g<3>]', 
            tex
        )
        if template == 2:
             tex = tex.replace("\\fontsize{20pt}{24pt}", "\\fontsize{17pt}{20pt}")
             tex = tex.replace("\\fontsize{9.5pt}{12pt}", "\\fontsize{8.5pt}{10.5pt}")
             tex = tex.replace("\\fontsize{9pt}{12pt}", "\\fontsize{8pt}{10pt}")
             tex = tex.replace("\\fontsize{8.5pt}{11pt}", "\\fontsize{7.5pt}{9.5pt}")
             
    return tex



def _slugify_id(prefix: str, text: str, index: int) -> str:
    slug = re.sub(r'[^a-zA-Z0-9]+', '_', (text or '').strip().lower()).strip('_')
    if not slug:
        slug = f"item_{index}"
    return f"{prefix}_{slug[:24]}"


def rerank_sections_by_jd(format_obj: Format, jd_text: str) -> Format:
    """Re-ranks projects, achievements, and certifications based on target JD keyword relevance scores."""
    if not jd_text or not format_obj:
        return format_obj

    stop_words = {
        'and', 'the', 'with', 'for', 'this', 'that', 'from', 'have', 'will', 'your', 'are', 'you',
        'our', 'all', 'can', 'has', 'was', 'were', 'been', 'which', 'their', 'work', 'working',
        'team', 'experience', 'knowledge', 'years', 'using', 'skills', 'role', 'candidate'
    }
    tokens = set(re.findall(r'[a-zA-Z0-9_+#.-]{3,}', jd_text.lower())) - stop_words

    def score_text(txt: str) -> int:
        if not txt:
            return 0
        txt_lower = txt.lower()
        return sum(1 for tok in tokens if tok in txt_lower)

    if hasattr(format_obj, "tailored_jobs") and format_obj.tailored_jobs:
        job = format_obj.tailored_jobs[0]
        # 1. Re-rank projects descending by relevance
        if getattr(job, "projects", None):
            job.projects.sort(
                key=lambda p: (
                    score_text(getattr(p, "name", "")) * 4 +
                    score_text(getattr(p, "project_line", "")) * 2 +
                    sum(score_text(pt) for pt in (getattr(p, "points", []) or []))
                ),
                reverse=True
            )
        # 2. Re-rank achievements descending by relevance
        if getattr(job, "achievements", None):
            job.achievements.sort(
                key=lambda a: score_text(getattr(a, "name", "")) * 3 + score_text(getattr(a, "description", "")),
                reverse=True
            )

    # 3. Re-rank static certifications descending by relevance
    if hasattr(format_obj, "static_profile") and getattr(format_obj.static_profile, "certifications", None):
        format_obj.static_profile.certifications.sort(
            key=lambda c: score_text(getattr(c, "name", "")) * 3,
            reverse=True
        )

    return format_obj


def sanitize_tailored_job(static_profile, tj):
    """Sanitizes tailored job fields:
    1. Deduplicates experience entries so no job is repeated.
    2. Deduplicates project entries by name.
    3. Normalizes punctuation on experience & project bullets (ensures exactly one trailing period).
    4. Strictly deduplicates achievements against certifications.
    5. Prevents role from being 'General' or empty.
    6. Ensures clean root domain for project href_name instead of generic 'link'.
    """
    # 1. Deduplicate & normalize project entries first
    seen_proj_keys = set()
    clean_projs = []
    for proj in (getattr(tj, "projects", None) or []):
        name = (getattr(proj, "name", "") or "").strip().lower()
        if not name or name in seen_proj_keys:
            continue
        seen_proj_keys.add(name)

        # Smart href_name: replace generic "link", full URL, or overly long path with clean root domain (e.g., "buildflow.dev")
        curr_href = (getattr(proj, "href", "") or "").strip()
        curr_name = (getattr(proj, "href_name", "") or "").strip()
        if curr_href and (not curr_name or curr_name.lower() in ("link", "url", "demo", "project link", "website", "live") or len(curr_name) > 25 or "/" in curr_name or curr_name.startswith("http")):
            try:
                parsed = urlparse(curr_href)
                domain = (parsed.netloc or "").strip().lower()
                if domain.startswith("www."):
                    domain = domain[4:]
                proj.href_name = domain if domain else "demo"
            except Exception:
                proj.href_name = "demo"

        cleaned_pts = []
        for pt in (getattr(proj, "points", None) or []):
            if isinstance(pt, str):
                s = pt.rstrip(" \t\r\n.,;:-")
                if s:
                    cleaned_pts.append(s + ".")
        proj.points = cleaned_pts
        if not getattr(proj, "id", None):
            proj.id = _slugify_id("proj", getattr(proj, "name", ""), len(clean_projs))
        clean_projs.append(proj)
    tj.projects = clean_projs

    # 2. Deduplicate & normalize experience entries (and remove any project leaked into experience)
    seen_exp_keys = set()
    clean_exps = []
    for exp in (getattr(tj, "experience", None) or []):
        company = (getattr(exp, "company", "") or "").strip().lower()
        title = (getattr(exp, "title", "") or "").strip().lower()
        date = (getattr(exp, "date", "") or "").strip().lower()

        # Guard against cross-contamination: skip if this entry is actually a project
        if (company and company in seen_proj_keys) or (title and title in seen_proj_keys):
            continue

        exp_key = (company, title, date)
        if exp_key in seen_exp_keys:
            continue
        seen_exp_keys.add(exp_key)

        cleaned_pts = []
        for pt in (getattr(exp, "points", None) or []):
            if isinstance(pt, str):
                s = pt.rstrip(" \t\r\n.,;:-")
                if s:
                    cleaned_pts.append(s + ".")
        exp.points = cleaned_pts
        if not getattr(exp, "id", None):
            exp.id = _slugify_id("exp", f"{getattr(exp, 'company', '')}_{getattr(exp, 'title', '')}", len(clean_exps))
        clean_exps.append(exp)
    tj.experience = clean_exps

    # 3. Deduplicate achievements against static certifications
    cert_names = [
        getattr(c, "name", "").strip().lower()
        for c in (getattr(static_profile, "certifications", None) or [])
        if getattr(c, "name", None)
    ]
    if cert_names and getattr(tj, "achievements", None):
        clean_achs = []
        for ach in tj.achievements:
            ach_name = getattr(ach, "name", "").strip().lower()
            is_dup = any(ach_name in c or c in ach_name for c in cert_names)
            if not is_dup:
                if not getattr(ach, "id", None):
                    ach.id = _slugify_id("ach", getattr(ach, "name", ""), len(clean_achs))
                clean_achs.append(ach)
        tj.achievements = clean_achs

    if static_profile and getattr(static_profile, "certifications", None):
        for idx, cert in enumerate(static_profile.certifications):
            if not getattr(cert, "id", None):
                cert.id = _slugify_id("cert", getattr(cert, "name", ""), idx)

    # 4. Fallback for role title
    curr_role = getattr(tj, "role", "").strip()
    if not curr_role or curr_role.lower() in ("general", "**make general resume**"):
        exps = getattr(tj, "experience", None) or []
        if exps and getattr(exps[0], "title", None):
            tj.role = exps[0].title
        else:
            tj.role = "Software Engineer"

    # 5. Deduplicate static_profile extra_links against primary contact links and self
    if static_profile and hasattr(static_profile, "extra_links"):
        existing_urls = set()
        existing_texts = {"portfolio", "github", "linkedin", "email"}
        
        for primary in (getattr(static_profile, "email", None),
                        getattr(static_profile, "linkedin", None),
                        getattr(static_profile, "github", None),
                        getattr(static_profile, "portfolio", None)):
            if primary and getattr(primary, "href", None):
                existing_urls.add(primary.href.strip().lower().rstrip("/"))
            if primary and getattr(primary, "text", None):
                existing_texts.add(primary.text.strip().lower())
                
        clean_extra = []
        for el in (getattr(static_profile, "extra_links", None) or []):
            url = (getattr(el, "href", "") or "").strip().lower().rstrip("/")
            txt = (getattr(el, "text", "") or "").strip().lower()
            if not url and not txt:
                continue
            if url in existing_urls or txt in existing_texts:
                continue
            existing_urls.add(url)
            existing_texts.add(txt)
            clean_extra.append(el)
        static_profile.extra_links = clean_extra



def render_one_page(static_profile, tj, template: int = 0, has_experience: bool = False) -> bytes | None:
    """Render -> compile -> guarantee a SINGLE page (or 2 for experienced).
    
    Uses graduated spacing and font reductions instead of trimming content.
    """
    sanitize_tailored_job(static_profile, tj)
    max_pages = 2 if has_experience and _calculate_yoe(getattr(tj, "experience", [])) >= 5 else 1
    
    pdf = None
    MAX_TIGHTEN_TIERS = 3
    
    for tier in range(MAX_TIGHTEN_TIERS + 1):
        tex = _render_tex(static_profile, tj, template)
        tex = _tighten_latex(tex, tier, template)
        
        pdf = compile_tex(tex)
        if not pdf:
            return None
            
        try:
            doc = fitz.open(stream=pdf, filetype="pdf")
            pages = doc.page_count
            doc.close()
        except Exception as e:
            log.warning("Page-count check failed (%s); accepting compiled PDF as-is", e)
            return pdf
            
        if pages <= max_pages:
            return pdf
            
        log.info("Resume is %d pages (max %d); tightening to tier %d",
                 pages, max_pages, tier + 1)
                 
    log.warning("All spacing tiers exhausted; returning best-effort %d-page PDF", pages)
    return pdf

# ╰───────────────────────────────────────────────────────────────╯

# ╭── LaTeX handling ─────────────────────────────────────────────╮
_PDFLATEX_SEMAPHORE = threading.Semaphore(max(1, int(os.getenv("PDFLATEX_MAX_CONCURRENCY") or "2")))

# Keep ytotech only as a remote fallback (e.g. local dev without TeX installed).
ENGINES = [
    ("ytotech", "https://latex.ytotech.com/builds/sync"),
]


def _compile_with_local_pdflatex(tex: str, timeout_s: int = 30) -> bytes | None:
    """Compile a LaTeX string to PDF bytes via local pdflatex inside an ephemeral tmpdir."""
    pdflatex_bin = shutil.which("pdflatex")
    if not pdflatex_bin:
        return None

    with _PDFLATEX_SEMAPHORE:
        try:
            with tempfile.TemporaryDirectory(prefix="devhire_tex_") as tmpdir:
                tmp_path = Path(tmpdir)
                tex_file = tmp_path / "main.tex"
                tex_file.write_text(tex, encoding="utf-8")

                proc = subprocess.run(
                    [
                        pdflatex_bin,
                        "-interaction=nonstopmode",
                        "-halt-on-error",
                        "-no-shell-escape",
                        "main.tex",
                    ],
                    cwd=tmpdir,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=timeout_s,
                )

                pdf_file = tmp_path / "main.pdf"
                if proc.returncode == 0 and pdf_file.is_file():
                    pdf_bytes = pdf_file.read_bytes()
                    if pdf_bytes.startswith(b"%PDF"):
                        log.info("✅ Compiled successfully via local pdflatex")
                        return pdf_bytes

                tail = (proc.stdout or proc.stderr or "").strip()[-300:]
                log.warning("❌ local pdflatex failed (rc=%d): %s", proc.returncode, tail)
        except subprocess.TimeoutExpired:
            log.error("❌ local pdflatex timed out after %ds", timeout_s)
        except Exception as e:
            log.error("❌ local pdflatex unexpected error: %s", e)
    return None


def compile_tex(tex: str) -> bytes | None:
    """Compile LaTeX source to PDF bytes, preferring local pdflatex before remote fallback."""
    local_pdf = _compile_with_local_pdflatex(tex)
    if local_pdf:
        return local_pdf

    for name, url in ENGINES:
        try:
            log.info("Trying %s...", name)
            r = requests.post(
                url,
                files={"texfile": ("main.tex", tex)},
                data={"command": "pdflatex"},
                timeout=60,
            )
            log.info("%s returned HTTP %d", name, r.status_code)

            if 200 <= r.status_code < 300 and r.content.startswith(b"%PDF"):
                log.info("✅ Compiled successfully via %s", name)
                return r.content

            if r.status_code == 429:
                log.warning("❌ %s: Rate-limited (HTTP 429); skipping remote compile", name)
            elif not r.content.startswith(b"%PDF"):
                log.warning("❌ %s: Not a valid PDF response", name)
                try:
                    log.warning("Response preview: %s", r.text[:200])
                except Exception:
                    log.warning("Response preview: <binary or decode error>")
            else:
                log.warning("❌ %s: HTTP error %d", name, r.status_code)

        except requests.exceptions.Timeout:
            log.error("❌ %s: Request timed out", name)
        except requests.exceptions.ConnectionError as e:
            log.error("❌ %s: Connection error - %s", name, str(e))
        except Exception as e:
            log.error("❌ %s: Unexpected error - %s", name, str(e))

    log.error("🚫 All LaTeX services failed")
    return None

# ╰───────────────────────────────────────────────────────────────╯

# ╭── Batch processor ────────────────────────────────────────────╮
def process_batch(
    resume_url: str | None = None,
    jobs: List[Dict[str, str]] | None = None,
    user_data: str | None = None,
    template: int | None = 0,
    facts: "ResumeFacts | None" = None,
    cancel_event: Optional[threading.Event] = None,
) -> List[Dict[str, Any]]:
    global _TEMPLATE
    t_val = template if (template is not None and isinstance(template, int)) else 0
    log.info("template from request - %d ", t_val)
    log.info("Processing %d jobs", len(jobs) if jobs else 0)
    if t_val >= 0:
        _TEMPLATE = t_val
    original_txt = ""
    original_pdf = b""
    if resume_url:
        try:
            original_pdf = requests.get(resume_url, timeout=60).content
        except Exception as e:
            log.error("Failed to download original PDF: %s", str(e))
            raise
        try:
            original_txt = extract_resume_text_from_bytes(original_pdf)
        except Exception as e:
            log.error("Failed to extract resume text: %s", str(e))
            if user_data:
                log.warning("PDF extract failed; falling back to user_data profile")
                original_txt = user_data
            else:
                raise
    else:
        original_txt = user_data or ""

    fallback_message: Optional[str] = None
    try:
        # Single-pass tailoring directly from raw PDF text:
        # 1 job (from /tailor) -> routes to Groq (single_tailor) with strict structured outputs
        # 2-20 jobs (from apply batch) -> routes to Gemini (tailor) with structured outputs
        gemini_ans = tailor_jobs(original_txt, [j["job_description"] for j in jobs], template=t_val)
        if hasattr(gemini_ans, "tailored_jobs"):
            for t_item in (gemini_ans.tailored_jobs or []):
                sanitize_tailored_job(getattr(gemini_ans, "static_profile", None), t_item)
        escape_pydantic(gemini_ans)
    except Exception as e:
        log.error("Tailoring LLM call failed: %s", str(e))
        user_msg = getattr(e, "user_message", None)
        if not user_msg and hasattr(e, "__cause__") and hasattr(e.__cause__, "user_message"):
            user_msg = e.__cause__.user_message
        fallback_message = user_msg or "AI service is busy. Loaded your original resume."
        gemini_ans = "NO_CHANGES_NEEDED"
    out = []
    for i, job in enumerate(jobs):
        if cancel_event and cancel_event.is_set():
            log.info("Tailoring cancelled at job %d/%d", i, len(jobs))
            break
        try:
            pdf = b""
            if gemini_ans == "NO_CHANGES_NEEDED":
                if original_pdf: 
                    pdf = original_pdf
                    log.debug("Job %d: no changes", i)
            else:
                # job_index is 1-indexed and matches batch position i+1.
                tj = next((t for t in gemini_ans.tailored_jobs if t.job_index == i + 1), None)
                if tj is None:
                    log.error("Job %d: job_index %d not in Gemini response (got %s)",
                              i, i + 1, [t.job_index for t in gemini_ans.tailored_jobs])
                    pdf = None
                else:
                    # Render + compile + GUARANTEE one page (trim least-relevant project
                    # content and recompile on overflow).
                    pdf = render_one_page(gemini_ans.static_profile, tj, t_val, has_experience=bool(tj.experience))
                if not pdf:
                    if original_pdf:
                        pdf = original_pdf
                    else:
                        pdf = b""
                        log.warning("Failed to generate PDF")
                    log.warning("Job %d: fallback to original PDF", i)
                    if not fallback_message:
                        fallback_message = "Couldn't tailor this role. Loaded your original resume."

            is_fb = bool(not pdf or gemini_ans == "NO_CHANGES_NEEDED" or (original_pdf and pdf == original_pdf))
            out.append({
                "job_url": job["job_url"],
                "resume_binary": base64.b64encode(pdf).decode(),
                "company_name": job.get("company_name"),
                "is_fallback": is_fb,
                "message": fallback_message if is_fb else None,
            })
        except Exception as e:
            import traceback
            log.error("Job %d error %s – using original", i, e)
            traceback.print_exc()
            out.append({
                "job_url": job["job_url"],
                "resume_binary": base64.b64encode(original_pdf).decode(),
                "company_name": job.get("company_name"),
                "is_fallback": True,
                "message": fallback_message or "AI service is busy. Loaded your original resume.",
            })
    return out
# ╰───────────────────────────────────────────────────────────────╯

# ╭── File helpers & main ────────────────────────────────────────╮
def load_jobs(p: str):
    with open(p, encoding="utf-8") as f:
        data = json.load(f)
    jobs = []
    for j in data:
        job_url = j.get("job_url") or j.get("jobUrl")
        job_description = j.get("job_description") or j.get("description")
        if job_url and job_description:
            jobs.append({"job_url": job_url, "job_description": job_description})
    return jobs

def run_all(jfile: str, resume_url: str, batch: int = 15):
    jobs = load_jobs(jfile)
    res = []
    for i in range(0, len(jobs), batch):
        res += process_batch(resume_url, jobs[i:i + batch])
        if i + batch < len(jobs):
            log.debug("Pause 30 s")
            time.sleep(30)
    return res

if __name__ == "__main__":
 #   RESUME_URL = "https://uunldfxygooitgmgtcis.supabase.co/storage/v1/object/sign/user-resume/1780978571731_SRINIVAS_SAI_SARAN_TEJA_.pdf?token=eyJraWQiOiJzdG9yYWdlLXVybC1zaWduaW5nLWtleV9iZjI4OTBiZS0wYmYxLTRmNTUtOTI3Mi0xZGNiNTRmNzNhYzAiLCJhbGciOiJIUzI1NiJ9.eyJ1cmwiOiJ1c2VyLXJlc3VtZS8xNzgwOTc4NTcxNzMxX1NSSU5JVkFTX1NBSV9TQVJBTl9URUpBXy5wZGYiLCJpYXQiOjE3ODA5Nzg1NzQsImV4cCI6MTc4OTYxODU3NH0.4WukzYj6IZpF49_4E4S4buq06_beMn3Cz_JojgJbhxM"
    RESUME_URL = "https://uunldfxygooitgmgtcis.supabase.co/storage/v1/object/sign/user-resume/1781886631924_SRINIVAS_SAI_SARAN_TEJA%20(2).pdf?token=eyJraWQiOiJzdG9yYWdlLXVybC1zaWduaW5nLWtleV9iZjI4OTBiZS0wYmYxLTRmNTUtOTI3Mi0xZGNiNTRmNzNhYzAiLCJhbGciOiJIUzI1NiJ9.eyJ1cmwiOiJ1c2VyLXJlc3VtZS8xNzgxODg2NjMxOTI0X1NSSU5JVkFTX1NBSV9TQVJBTl9URUpBICgyKS5wZGYiLCJzY29wZSI6ImRvd25sb2FkIiwiaWF0IjoxNzgxODg2NjMyLCJleHAiOjE3OTA1MjY2MzJ9.87ixL2b30Bb-Gm44SvmRgfNnaOi178XjelkUKRgIoBA"
    JOBS_JSON = "agents/test_data.json"
    OUT = "tailored_resumes_batch_kv.json"
    Path(OUT).write_text(json.dumps(run_all(JOBS_JSON, RESUME_URL), indent=2), encoding="utf-8")
    log.info("Done → %s", OUT)
