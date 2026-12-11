import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field, create_model

from agents.llm_gateway import gemini_gateway
from agents.resume_grounding import (
    KNOWN_TECH,
    _norm,
    add_skill,
    ensure_ai_skills,
    entry_sections,
    find_resume_skill,
    headline_results,
    is_grounded,
    restore_headline_results,
    tidy,
    unsupported_numbers,
    unsupported_reasons,
    without_urls,
)
from agents.tailor import (
    Achievement, Certification, Education, Format, SkillCategory, SkillCategorySimple, SkillValue,
)
from agents.tailor_v2_models import ReviseComment

log = logging.getLogger("tailor_chat_agent")

REVISE_SYSTEM_PROMPT = """
You edit specific sections of a candidate's tailored resume, following the user's instructions.

<BASE_RESUME> is the only source of truth. The current sections may have lost facts; take them back from <BASE_RESUME> when asked.

1. Do what the instruction asks, using facts from <BASE_RESUME>. When asked for results, metrics or users, use every result the base resume gives for that project or job, with the exact numbers.
2. If the user asks for something <BASE_RESUME> does not contain (a skill, tool, number, user count, company, award), do NOT add it and do NOT write a substitute or a note about it. List it in `not_in_resume`, in the user's own words. Otherwise `not_in_resume` is [].
3. Never invent numbers, customers, teams, adoption or outcomes.
4. Return the COMPLETE new content of each requested section, including the parts you did not change. Keep all existing items unless the user asks to remove or replace them.
5. Edit only the requested sections. Project names, employers, job titles and dates cannot be changed.
6. Bullets: one sentence each, at most 2 lines (about 190 characters). Put a requested result in the first bullet, rewriting that bullet rather than repeating its content. Summary: 2-3 sentences.
7. Plain text only. No Markdown, LaTeX, HTML or emoji.
"""

_RESULTS_REQUEST = re.compile(
    r"\b(results?|metrics?|numbers?|impact|users?|outcomes?|offers?|stats?|statistics|quantif\w+|countries|success rate)\b", re.I)
_REMOVAL_REQUEST = re.compile(
    r"\b(remove|delete|drop|only|replace|prune|trim|shorten|shorter|fewer|reduce|hide|cut|without|instead)\b", re.I)


# ── What the model returns ─────────────────────────────────────────────────
# Real typed fields per section. The old contract put JSON inside a string, which the
# model often broke, and a broken string was silently skipped.

class EntryEdit(BaseModel):
    name: str = Field(description="Project name or company, exactly as given")
    bullets: List[str]


class HeaderEdit(BaseModel):
    """Empty string means unchanged."""
    fullname: str
    location: str
    phone: str
    email: str
    linkedin_url: str
    github_url: str
    portfolio_url: str


_SECTION_TYPES = {
    "summary": str,
    "skills": List[SkillCategorySimple],
    "projects": List[EntryEdit],
    "experience": List[EntryEdit],
    "education": List[Education],
    "certifications": List[Certification],
    "achievements": List[Achievement],
    "header": HeaderEdit,
}


def _field(key: str) -> str:
    return key.replace(".", "_")


def _edit_schema(keys: List[str]):
    fields: Dict[str, Any] = {"not_in_resume": (List[str], ...)}
    for key in keys:
        fields[_field(key)] = (List[str] if "." in key else _SECTION_TYPES[key], ...)
    return create_model("ResumeEdit", **fields)


# ── Reading the current resume ─────────────────────────────────────────────

def _entries(fmt: Format, kind: str) -> list:
    return getattr(fmt.tailored_jobs[0], kind)


def _entry_name(entry) -> str:
    return getattr(entry, "name", None) or getattr(entry, "company", "")


def _section_content(fmt: Format, key: str) -> Any:
    job, static = fmt.tailored_jobs[0], fmt.static_profile
    if "." in key:
        kind, idx = key.split(".")
        entry = _entries(fmt, kind)[int(idx)]
        return {"name": _entry_name(entry), "bullets": list(entry.points)}
    if key == "summary":
        return job.professional_summary
    if key == "skills":
        return [{"category": c.category, "skills": [v.name for v in c.values]} for c in job.skills]
    if key in ("projects", "experience"):
        return [{"name": _entry_name(e), "bullets": list(e.points)} for e in _entries(fmt, key)]
    if key == "achievements":
        return [a.model_dump(exclude={"id"}) for a in job.achievements]
    if key == "header":
        return {"fullname": static.fullname, "location": static.location, "phone": static.phone,
                "email": static.email.text, "linkedin_url": static.linkedin.href,
                "github_url": static.github.href, "portfolio_url": static.portfolio.href}
    return [x.model_dump(exclude={"id"}) for x in getattr(static, key)]


# ── What the user asked for ────────────────────────────────────────────────

_ADD_RE = re.compile(r"\b(?:add|include|insert|mention|put|list)\b\s+(.*)", re.I | re.S)
_FILLER = re.compile(r"^(?:(?:my|the|a|an|some|also|please|more|new|skills?|tools?|like|such|experience|knowledge|of|and|with)\s+)+"
                     r"|\s+(?:skills?|too|also|please|there|here|now)$", re.I)


def requested_terms(instruction: str) -> List[str]:
    """Tool and skill names in 'add X, Y and Z to ...'."""
    m = _ADD_RE.search(instruction)
    if not m:
        return []
    rest = re.split(r"\b(?:like|such as|namely)\b|:", m.group(1))[-1]
    rest = re.split(r"\b(?:in|into|to|under|for|from|because|since|section|category|that|which)\b|[.!?](?:\s|$)|\n", rest, flags=re.I)[0]
    terms = []
    for part in re.split(r",|;|\s+(?:and|or|plus)\s+|\s&\s", rest):
        term = _FILLER.sub("", _FILLER.sub("", part.strip())).strip(" .\"'")
        if not term or len(term.split()) > 4:
            continue
        looks_like_tool = _norm(term) in KNOWN_TECH or re.search(r"[A-Z0-9+#]", term[0] + term[1:])
        if looks_like_tool and re.search(r"[A-Za-z]", term) and not re.match(r"\d", term):
            terms.append(term)
    return terms


def _unsupported_requests(instruction: str, resume_text: str) -> List[str]:
    """Numbers and tools the user asked to add that the base resume doesn't have."""
    missing = [t for t in requested_terms(instruction) if not is_grounded(t, resume_text)]
    if _ADD_RE.search(instruction):
        for number in unsupported_numbers(_ADD_RE.search(instruction).group(1), resume_text):
            m = re.search(re.escape(number.rstrip("%x")) + r"[\d,]*\S*(?:\s+[A-Za-z]+)?", instruction.replace(",", ""))
            missing.append(m.group(0) if m else number)
    return missing


# ── Applying an edit ───────────────────────────────────────────────────────

@dataclass
class RevisionResult:
    format: Format
    changed: bool
    message: str
    warnings: List[str] = field(default_factory=list)
    updated_sections: Dict[str, Any] = field(default_factory=dict)


@dataclass
class _Notes:
    missing: List[str] = field(default_factory=list)
    dropped_lines: int = 0

    def add_missing(self, terms: List[str]) -> None:
        for term in terms:
            term = re.sub(r"\s+", " ", term).strip(" .\"'")[:60]
            words = set(_norm(term).split())
            if term and not any(words <= set(_norm(m).split()) or set(_norm(m).split()) <= words for m in self.missing):
                self.missing.append(term)


def _apply_bullets(entry, bullets: List[str], section: Optional[str], resume_text: str, notes: _Notes,
                   max_points: int) -> None:
    old = {_norm(p) for p in entry.points}
    kept = []
    for b in bullets:
        b = tidy(b)
        prefix = _entry_name(entry) + ":"  # some models label the bullet with the project's name
        if b.lower().startswith(prefix.lower()):
            b = b[len(prefix):].strip()
        reasons = [] if _norm(b) in old else unsupported_reasons(b, resume_text, section)
        if reasons:
            log.warning("Edit dropped a bullet for '%s': %s not in the resume", _entry_name(entry), ", ".join(reasons))
            notes.dropped_lines += 1
        elif b:
            kept.append(b)
    if len(kept) < len(bullets):  # keep the old wording rather than leave a gap
        for p in entry.points:
            if len(kept) >= min(len(bullets), len(entry.points)):
                break
            if p not in kept:
                kept.append(p)
    limit = max(max_points, len(entry.points)) + 1  # room for one added bullet, not a pasted-in resume
    while len(kept) > limit:
        spare = [i for i, b in enumerate(kept) if not headline_results(b)]
        kept.pop(spare[-1] if spare else -1)
    if kept:
        entry.points = kept


def _apply_skills(job, categories: List[SkillCategorySimple], instruction: str, resume_text: str, notes: _Notes) -> None:
    old = {_norm(v.name): v for c in job.skills for v in c.values}
    new, seen = [], set()
    for c in categories:
        values = []
        for name in map(tidy, c.skills):
            key = _norm(name)
            if not key or key in seen:
                continue
            if key not in old and not is_grounded(name, resume_text):
                if key in _norm(instruction):
                    notes.add_missing([name])
                else:
                    log.warning("Edit dropped a skill not in the resume: %s", name)
                continue
            seen.add(key)
            values.append(old.get(key) or SkillValue(name=name, level="Advanced", score=0.8))
        if values:
            new.append(SkillCategory(category=c.category, values=values))
    if not new:
        return
    previous, job.skills = job.skills, new
    if not _REMOVAL_REQUEST.search(instruction):  # "add X" must never lose what was there
        for c in previous:
            for v in c.values:
                if _norm(v.name) not in seen:
                    add_skill(job, c.category, v.name)


def _apply_entry_list(fmt: Format, kind: str, edits: List[EntryEdit], instruction: str, sections, resume_text, notes,
                      max_points: int) -> None:
    current = _entries(fmt, kind)
    by_name = {_norm(_entry_name(e)): e for e in current}
    ordered = []
    for edit in edits:
        key = _norm(edit.name)
        entry = by_name.get(key) or next((e for n, e in by_name.items() if key and (n.startswith(key) or key.startswith(n))), None)
        if entry is None:
            notes.add_missing([edit.name])
        elif not any(entry is e for e in ordered):
            _apply_bullets(entry, edit.bullets, sections.get(_entry_name(entry)), resume_text, notes, max_points)
            ordered.append(entry)
    if not ordered:
        return
    if not _REMOVAL_REQUEST.search(instruction):
        ordered += [e for e in current if not any(e is o for o in ordered)]
    setattr(fmt.tailored_jobs[0], kind, ordered)


def _apply_header(static, edit: HeaderEdit) -> None:
    for name in ("fullname", "location", "phone"):
        if getattr(edit, name).strip():
            setattr(static, name, getattr(edit, name).strip())
    if edit.email.strip():
        static.email.text = edit.email.strip()
        static.email.href = f"mailto:{edit.email.strip()}"
    for name in ("linkedin", "github", "portfolio"):
        url = getattr(edit, f"{name}_url").strip()
        if url:
            link = getattr(static, name)
            link.href, link.text = url, link.text or name.capitalize()


def _apply_records(current: list, edited: list, resume_text: str, label, notes: _Notes) -> list:
    """Education, certifications, achievements: anything new must be in the base resume."""
    known = {_norm(label(x)): x for x in current}
    out = []
    for item in edited:
        name = label(item)
        existing = known.get(_norm(name))
        text = " ".join(str(v) for k, v in item.model_dump().items() if v and k not in ("id", "link"))
        if existing is None and not is_grounded(name, resume_text):
            notes.add_missing([name])
            continue
        if existing is not None and unsupported_reasons(text, resume_text):
            item = existing
        if existing is not None:
            for k in ("id", "link"):  # links come from the PDF, never from the model
                if hasattr(item, k):
                    setattr(item, k, getattr(existing, k))
        out.append(item)
    return out or current


def _apply(current: Format, edit: Any, comments: List[ReviseComment], resume_text: str,
           max_points: int, notes: _Notes) -> Format:
    """Applies the model's edit, then the parts that don't need a model. `edit` may be None."""
    fmt = current.model_copy(deep=True)
    job, static = fmt.tailored_jobs[0], fmt.static_profile
    names = [_entry_name(e) for e in job.projects + job.experience]
    sections = entry_sections(names, resume_text)
    # Resolve targets first: editing the whole list can reorder it.
    targets = {c.section_key: _entries(fmt, c.section_key.split(".")[0])[int(c.section_key.split(".")[1])]
               for c in comments if "." in c.section_key}

    for c in comments:
        key, instruction = c.section_key, c.instruction
        unsupported = _unsupported_requests(instruction, resume_text) if key != "header" else []
        notes.add_missing(unsupported)
        value = getattr(edit, _field(key), None) if edit is not None else None

        if value is not None:
            if "." in key:
                _apply_bullets(targets[key], value, sections.get(_entry_name(targets[key])), resume_text, notes, max_points)
            elif key == "summary":
                sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", tidy(value))
                good = [s for s in sentences if s in job.professional_summary or not unsupported_reasons(s, resume_text)]
                notes.dropped_lines += len(sentences) - len(good)
                job.professional_summary = " ".join(good) or job.professional_summary
            elif key == "skills":
                _apply_skills(job, value, instruction, resume_text, notes)
            elif key in ("projects", "experience"):
                _apply_entry_list(fmt, key, value, instruction, sections, resume_text, notes, max_points)
            elif key == "header":
                _apply_header(static, value)
            elif key == "education":
                static.education = _apply_records(static.education, value, resume_text, lambda e: e.institution, notes)
            elif key == "certifications":
                static.certifications = _apply_records(static.certifications, value, resume_text, lambda x: x.name, notes)
            elif key == "achievements":
                job.achievements = _apply_records(job.achievements, value, resume_text, lambda a: a.name, notes)

        # Requests we can fulfil straight from the base resume, even if the model didn't.
        if key == "skills" and not _REMOVAL_REQUEST.search(instruction):
            for term in requested_terms(instruction):
                found = find_resume_skill(term, resume_text)
                if found:
                    add_skill(job, *found)
            if re.search(r"\b(AI|LLMs?)\b", instruction, re.I):
                ensure_ai_skills(job, resume_text, "AI")
        if (key.split(".")[0] in ("projects", "experience") and not unsupported
                and _ADD_RE.search(instruction) and _RESULTS_REQUEST.search(instruction)):
            chosen = [targets[key]] if "." in key else _entries(fmt, key)
            if "." not in key:  # "add users for CodePlay" on the whole list means CodePlay only
                named = [e for e in chosen if _norm(_entry_name(e)).split(" - ")[0] in _norm(instruction)]
                chosen = named or chosen
            for entry in chosen:
                section = sections.get(_entry_name(entry))
                if section:
                    entry.points = restore_headline_results(entry.points, section, resume_text,
                                                            max(max_points, len(entry.points)))
    return fmt


def _changed_sections(before: Format, after: Format, keys: List[str]) -> Dict[str, Any]:
    def plain(value):
        return re.sub(r"\s+", " ", json.dumps(value, ensure_ascii=False)).replace(" .", ".")
    return {k: _section_content(after, k) for k in dict.fromkeys(keys)
            if plain(_section_content(before, k)) != plain(_section_content(after, k))}


def _join(items: List[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _ask_model(current: Format, comments: List[ReviseComment], resume_text: str, jd: str, is_pro: bool, note: str = ""):
    keys = list(dict.fromkeys(c.section_key for c in comments))
    prompt = f"""<BASE_RESUME>
{without_urls(resume_text)}
</BASE_RESUME>

TARGET JOB DESCRIPTION:
{jd[:3000]}

CURRENT SECTIONS:
{json.dumps({_field(k): _section_content(current, k) for k in keys}, ensure_ascii=False)}

USER INSTRUCTIONS:
{json.dumps([{"section": _field(c.section_key), "instruction": c.instruction} for c in comments], ensure_ascii=False)}
{note}"""
    result = gemini_gateway.generate(
        contents=prompt,
        system_instruction=REVISE_SYSTEM_PROMPT,
        task="tailor_chat",
        schema=_edit_schema(keys),
        temperature=0.25,
        max_output_tokens=8192,
        is_pro=is_pro,
    )
    if result is None:
        raise RuntimeError("The model returned no usable edit.")
    return result


def revise_resume(current: Format, resume_text: str, job_description: str, comments: List[ReviseComment],
                  max_points: int = 3, is_pro: bool = False) -> RevisionResult:
    """Edits the tagged sections and reports truthfully what changed. Raises only if nothing could be done."""
    keys = [c.section_key for c in comments]

    def attempt(note: str = "") -> Tuple[Format, _Notes, Optional[Exception]]:
        notes, edit, error = _Notes(), None, None
        try:
            edit = _ask_model(current, comments, resume_text, job_description, is_pro, note)
            asked = " ".join(c.instruction for c in comments).lower()
            notes.add_missing([t for t in edit.not_in_resume
                               if not is_grounded(t, resume_text)
                               and any(w in asked for w in re.findall(r"[a-z0-9+#.]{2,}", t.lower()))])
        except Exception as e:
            log.warning("Edit model call failed: %s", e)
            error = e
        return _apply(current, edit, comments, resume_text, max_points, notes), notes, error

    fmt, notes, error = attempt()
    updated = _changed_sections(current, fmt, keys)
    if not updated and not notes.missing:
        if error:
            raise error
        fmt, notes, error = attempt("\nYour previous answer changed nothing or used facts that are not in <BASE_RESUME>. "
                                    "Apply the instruction using only <BASE_RESUME>.")
        updated = _changed_sections(current, fmt, keys)

    warnings = []
    if notes.missing:
        them = "it" if len(notes.missing) == 1 else "them"
        warnings.append(f"I don't see {_join(notes.missing)} in your resume, so I didn't add {them}. "
                        f"If you have {them}, please update your base resume.")
    if notes.dropped_lines:
        warnings.append("I left out wording that your resume doesn't support.")

    if updated:
        message = "Updated."
    elif warnings:
        message = "Nothing was changed, so this didn't use a revision."
    else:
        message = "I couldn't find anything to change for that request, so this didn't use a revision. Try being more specific."
    return RevisionResult(fmt, bool(updated), message, warnings, updated)
