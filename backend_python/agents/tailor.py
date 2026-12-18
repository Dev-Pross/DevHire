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
from agents.resume_grounding import (
    ground_format, is_result, bullet_value, newest_first, length_plan, years_of_experience, years_in_resume, RECENT_JOBS,
)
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
        "max_total_bullets": 14,
        "max_per_entry": 3,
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

# ── Tailoring prompt: base resume text + JDs → tailored resume (per JD) ──
# Input is the raw text of the base resume. Output is `Format`. The rules on truth,
# results and skills are also enforced in code by agents/resume_grounding.py.
SYNTHESIZE_INSTRUCTIONS = r"""

    You are an expert resume writer. <CANDIDATE_RESUME> is the full text of one candidate's resume. For each target Job Description (JD), write a tailored {page_goal} resume using ONLY facts from it. Return one JSON object matching the response schema.

    --- OUTPUT ---
    1. Plain text in every field. No LaTeX, Markdown or HTML escaping; downstream code does that.
    2. Return exactly one `tailored_jobs` entry per <JOB_DESCRIPTION>, with `job_index` equal to its JOB number (1-indexed).

    --- TRUTH ---
    3. Every bullet, summary phrase, skill, number and achievement must be stated in the resume. Never add a technology, number, customer, team, adoption claim or outcome that is not there, even if the JD asks for it. If a fact has no number, write it without one.
       - Keep each number with the thing it measures, and within the same project or job.
       - Say only what a mechanism really does (e.g. caching cuts repeat calls; schemas validate data).
       - A missing contact detail or link stays "" or null. No placeholders.

    --- HEADLINE RESULTS (override every other rule) ---
    4. A headline result is a number showing real-world outcome, adoption or reliability: users, customers, countries, offers, items generated or processed, success rate, time or cost saved. Counts of stages, services, models, endpoints or chunks are not headline results.
       - ALL headline results of EVERY project and job must appear in its bullets, for every JD. The JD decides which technology sits beside a result, never whether it appears.
       - Put them in Bullet 1 and, if needed, Bullet 2. Results joined in one resume sentence (users AND countries) stay together.
       - Copy numbers exactly, as digits, with "+" and "%" and what they count.

    --- BULLETS ---
    5. Include each project and each job from the resume exactly once. Projects go only in `projects`, jobs only in `experience`; with no formal employment, `experience` is []. Never duplicate an entry.
    6. Write fresh bullets that lead with what this JD values:
       - Bullet 1: 22-28 words (two lines). The headline result plus the system, in this JD's stack, that produced it.
       - Other bullets: 11-14 words (one line) on architecture, data, reliability or deployment.
       - Name the JD's required skills and tools in the bullets of projects that really used them, not only in the skills list. For full stack or frontend roles, at least half the bullets should show frontend work.
       - {bullet_rule}
       - Order jobs newest first and projects by relevance to the JD. A bullet with neither a result nor anything this JD asks for is weak: leave it out rather than fill space.
       - Vary sentence structure, start each bullet with a different verb, and end each with one period. Never start with the job title.
       - Never use: Leveraged, Utilized, Spearheaded, Orchestrated, Harnessed, Pioneered, Championed, Results-driven, Proven track record, Passionate.
       - Describe scrapers as data extraction pipelines and bots as automation services, without changing what they do or who used them.
    7. `professional_summary`: 2-3 natural sentences, max {max_summary_chars} characters. First who the candidate is for this JD's stack, then concrete proof from the resume.

    --- SKILLS ---
    8. Choose up to 30 skills from the resume: first every one the JD asks for, then those that support it. List real skills and tools only. If the resume has fewer, list fewer; never pad with phrases lifted from bullets.
       - Category names must suit the candidate's profession. Outside software, use the resume's own skill headings (e.g. "Sales", "Clinical Skills", "Analytics", "Tools", "Languages").
       - For software roles use 4-5 of: "Languages", "Frontend Development", "Backend & Distributed Systems", "Databases & Cloud", "AI & LLM". Skip any that would be empty or a poor fit; data roles may use "Data & Analytics" and "Visualization".
       - If the JD involves AI, LLMs, agents, RAG or machine learning and the resume has such skills, "AI & LLM" is REQUIRED, comes directly after "Languages", and lists all of them. Otherwise include it only if useful.
       - Never place testing or API tools under Frontend.
       - If the resume has the skill under another spelling (React / React.js, Postgres / PostgreSQL), use the JD's spelling.
       - `level` is one of "Beginner", "Intermediate", "Advanced", "Expert" and `score` is 0.1-1.0; both reflect proficiency shown in the resume, not relevance.
    9. `achievements`: only awards, hackathon wins, ranks or scholarships in the resume, as {{ "name", "description" }}. Never certifications. Otherwise [].

    --- COPY AS WRITTEN ---
    10. `Role`: the JD's job title. If the JD is generic or names none, use the candidate's own title from the resume, never "General".
    11. Copy without rewording: name, contact details, links, education, certifications, job title/company/location/date, and project name/href. `href_name` is the link's root domain; prefer a project's own domain over a hosting subdomain. `project_line` is one neutral sentence describing the project.

    Before returning, check each entry against the resume and restore any missing headline result.
"""

def build_prompt(payload: str, jobs: List[str], mode: str = "synthesize", template: int = 0) -> str:
    """Build the prompt for either pass.

    mode="extract"  : `payload` is the raw resume text; `jobs` is ignored (Pass 1 is
                      JD-independent). Produces a ResumeFacts request.
    mode="synthesize": `payload` is the raw resume text; one JD block is appended per job.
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
    plan = length_plan(years_in_resume(payload), budget["max_per_entry"], budget["max_total_bullets"])
    if plan["pages"] == 1:
        page_goal = "one-page"
        bullet_rule = (f"{budget['min_per_entry']} to {plan['recent']} bullets per entry, at most {plan['total']} in total, "
                       "with the most relevant entries getting the most.")
    else:
        page_goal = "experienced-professional (one to two page)"
        bullet_rule = (f"Up to {plan['recent']} bullets for each of the {RECENT_JOBS} most recent jobs, up to {plan['older']} for each older job, "
                       f"2 to {plan['project']} per project, at most {plan['total']} in total. Show scope, ownership and results; keep early jobs brief.")
    instructions = SYNTHESIZE_INSTRUCTIONS.format(
        page_goal=page_goal,
        bullet_rule=bullet_rule,
        max_summary_chars=budget["max_summary_chars"],
    )

    prompt_parts = [
        instructions,
        "\n## Candidate Resume and Job Descriptions",
        "<CANDIDATE_RESUME>",
        payload,
        "</CANDIDATE_RESUME>",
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
    # LaTeX stops on a list with nothing in it, e.g. a job whose bullets were all dropped
    return re.sub(r"\\begin\{itemize\}(\[[^\]]*\])?\s*(\\small)?\s*\\end\{itemize\}", "", rendered)


def _trim_one(tj, jd: str = "", keep_results: bool = False):
    """Remove the one bullet a reader would miss least, wherever it is.

    Results are only touched once nothing else is left, and never with keep_results. Entries with
    more bullets give way first, so the resume stays balanced, and recent jobs give way last.
    Returns (entry, index, text), True if a whole project had to go, or None if there is nothing left to trim.
    """
    projects, jobs = tj.projects or [], tj.experience or []
    recent = {id(e) for e in newest_first(jobs)[:RECENT_JOBS]}

    def cheapest(allow_results: bool, floor: int):
        choices = []
        for place, e in enumerate([*jobs, *projects]):
            for i, text in enumerate(e.points):
                if len(e.points) > max(floor, 2 if id(e) in recent and not allow_results else 1) and (allow_results or not is_result(text)):
                    cost = bullet_value(text, jd) + 2 * (len(e.points) <= 2) + (id(e) in recent)
                    choices.append((cost, -place, -i, e))
        if not choices:
            return None
        _, _, i, e = min(choices, key=lambda c: c[:3])
        text = e.points[-i]
        e.points = e.points[:-i] + e.points[-i + 1:] if i else e.points[1:]
        return e, -i, text

    cut = cheapest(False, 1)
    if cut or keep_results:
        return cut
    cut = cheapest(True, 2)
    if cut:
        return cut
    if projects and len(projects) + len(jobs) > 1:
        tj.projects = projects[:-1]
        return True
    return cheapest(True, 1)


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



MIN_LAST_PAGE_FILL = 1 / 3   # a second page with less on it than this looks unfinished


def render_resume(static_profile, tj, template: int = 0, jd: str = "") -> bytes | None:
    """Render, compile and fit the resume to the length the candidate's experience calls for.

    Under 5 years: one page. From 5 years: a second page only if it is at least a third full,
    otherwise up to a fifth of the bullets are trimmed to get back to one. Two-page resumes are never squeezed. On one
    page the order is: normal layout, slightly tighter bullets, fewer bullets, and only as a
    last resort tighter sections and a smaller font. The least valuable bullet always goes first,
    and where two pages are allowed no result is ever dropped to save one.
    """
    # Without the JD itself, the role and skills chosen for it say what matters
    jd = jd or " ".join([tj.role or "", *(v.name for c in tj.skills for v in c.values)])
    sanitize_tailored_job(static_profile, tj)
    budget = TEMPLATE_BUDGETS.get(template, TEMPLATE_BUDGETS[0])
    max_pages = length_plan(years_of_experience(tj.experience), budget["max_per_entry"], budget["max_total_bullets"])["pages"]

    def attempt(tier: int, pages: int) -> tuple[bytes | None, int, int, float]:
        """Returns (pdf, page count, lines past the allowed pages, how full the last page is)."""
        pdf = compile_tex(_tighten_latex(_render_tex(static_profile, tj, template), tier, template))
        if not pdf:
            return None, 0, 0, 0.0
        try:
            with fitz.open(stream=pdf, filetype="pdf") as doc:
                spilled = sum(len(page.get_text().split("\n")) for page in list(doc)[pages:])
                last = doc[-1]
                bottom = max((b[3] for b in last.get_text("blocks") if b[4].strip()), default=0)
                return pdf, doc.page_count, spilled, bottom / last.rect.height
        except Exception as e:
            log.warning("Page-count check failed (%s); accepting compiled PDF as-is", e)
            return pdf, pages, 0, 1.0

    def fit(pages: int, pdf: bytes, spilled: int, squeeze: bool, max_cuts: int | None = None) -> tuple[bytes, int]:
        """Trim until nothing spills past `pages`, or max_cuts is used up. Keeps the last good PDF if the compiler fails."""
        def retry(tier: int) -> None:
            nonlocal pdf, spilled
            for _ in range(2):
                new, _count, over, _fill = attempt(tier, pages)
                if new:
                    pdf, spilled = new, over
                    return

        cut = []
        if spilled:
            retry(1)
        for round_no in range(1, 8):
            if not spilled:
                break
            # A bullet is about two lines. Compiling is slow, so trim in proportion to the overflow,
            # and by more each round in case that estimate was low.
            # With a limit on cuts, go one at a time so that nothing is lost needlessly.
            cuts = min(4, max(round_no, spilled // 5))
            if max_cuts is not None:
                cuts = 1 if round_no <= max_cuts else 0
            removed = [c for c in (_trim_one(tj, jd, keep_results=max_cuts is not None) for _ in range(cuts)) if c]
            if not removed:
                break
            cut += removed
            log.info("Resume overflowed by about %d lines; trimmed the weakest bullets", spilled)
            retry(1)
        # Several went at once, so there may be room again: give the best of them their place back.
        if not spilled and len(cut) > 1:
            back = sorted((c for c in cut if c is not True and (c[0] in tj.projects or c[0] in tj.experience)),
                          key=lambda c: -bullet_value(c[2], jd))
            for entry, i, text in back[:3]:
                before = entry.points
                entry.points = [*before[:i], text, *before[i:]]
                new, _count, over, _fill = attempt(1, pages)
                if new and not over:
                    pdf = new
                else:
                    entry.points = before
        for tier in (2, 3) if squeeze else ():
            if spilled:
                retry(tier)
        return pdf, spilled

    pdf, count, spilled, fill = attempt(0, 1)
    if not pdf or not spilled:
        return pdf
    if max_pages == 1:
        pdf, spilled = fit(1, pdf, spilled, squeeze=True)
        if spilled:
            log.warning("Resume still overflows after trimming and tightening")
        return pdf

    if count == 2 and fill < MIN_LAST_PAGE_FILL:
        full = [(e, list(e.points)) for e in [*tj.projects, *tj.experience]]
        projects = list(tj.projects)
        # Saving a page is worth a few bullets, not the substance of a long career.
        max_cuts = max(2, sum(len(points) for _, points in full) // 5)
        one_page, over = fit(1, pdf, spilled, squeeze=False, max_cuts=max_cuts)
        if not over:
            return one_page
        tj.projects = projects  # doesn't fit one page readably, so keep everything on two
        for entry, points in full:
            entry.points = points
        return pdf
    if count > 2:
        pdf, spilled = fit(2, pdf, spilled, squeeze=False)
    log.info("Resume runs to two pages (%d%% of the last one used)", round(fill * 100))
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
        jds = [j["job_description"] for j in jobs]
        gemini_ans = tailor_jobs(original_txt, jds, template=t_val)
        budget = TEMPLATE_BUDGETS.get(t_val, TEMPLATE_BUDGETS[0])
        ground_format(gemini_ans, original_txt, jds, budget["max_per_entry"], budget["max_total_bullets"])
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
                    # Render, compile and fit to the page length this candidate's experience allows.
                    pdf = render_resume(gemini_ans.static_profile, tj, t_val, job.get("job_description") or "")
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

