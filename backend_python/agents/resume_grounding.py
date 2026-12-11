"""Keeps tailored resumes true to the candidate's base resume.

Prompts ask the model to stay truthful; this module checks it. Everything here is
plain text matching against the extracted base resume. No model calls.

  ground_format()          - run on every freshly tailored resume
  unsupported_reasons()    - why a sentence can't be traced to the resume (empty = fine)
  is_grounded()            - is this skill / tool / phrase in the resume?
  restore_headline_results - put back results (users, offers, success rate) that were dropped
"""

import logging
import re
from typing import Dict, List, Optional, Set, Tuple

log = logging.getLogger("resume_grounding")

# ── Normalisation ──────────────────────────────────────────────────────────

_NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
}
_NUMBER_WORDS_RE = re.compile(r"\b(" + "|".join(_NUMBER_WORDS) + r")\b", re.I)
_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—−"})

# Spellings that mean the same thing. First entry is only a group label.
_ALIAS_GROUPS = [
    ("kubernetes", "k8s"), ("postgresql", "postgres"), ("go", "golang"),
    ("javascript", "js"), ("typescript", "ts"), ("mongodb", "mongo"),
    ("aws", "amazon web services"), ("gcp", "google cloud platform", "google cloud"),
    ("oci", "oracle cloud infrastructure", "oracle cloud"), ("sse", "server-sent events"),
    ("rag", "retrieval-augmented generation", "retrieval augmented generation"),
    ("llm", "llms", "large language model", "large language models"),
    ("rest", "rest api", "rest apis", "restful api", "restful apis"),
    ("react", "reactjs"), ("node", "nodejs"), ("next", "nextjs"),
    ("express", "expressjs"), ("vue", "vuejs"), ("tailwind", "tailwind css", "tailwindcss"),
    ("sklearn", "scikit-learn"), ("csharp", "c#", ".net c#"), ("html", "html5"), ("css", "css3"),
]
_ALIASES: Dict[str, Set[str]] = {}
for _group in _ALIAS_GROUPS:
    for _name in _group:
        _ALIASES[_name] = set(_group)

# Words that carry no evidence on their own when matching multi-word skills.
_GENERIC_WORDS = {
    "and", "or", "the", "of", "for", "with", "in", "a", "api", "apis", "development", "programming",
    "engineering", "design", "tools", "systems", "framework", "library", "language", "skills", "basics",
    "integration", "integrations", "pipeline", "pipelines", "workflow", "workflows",
}

# Tools that a job description could tempt the model to claim.
KNOWN_TECH = {
    "kubernetes", "k8s", "terraform", "ansible", "jenkins", "helm", "argocd", "prometheus", "grafana", "datadog",
    "azure", "aws", "gcp", "google cloud", "oracle cloud", "digitalocean", "heroku", "cloudflare", "lambda",
    "django", "flask", "fastapi", "spring", "spring boot", "laravel", "ruby on rails", "rails", "nestjs", "graphql",
    "grpc", "angular", "vue", "svelte", "react", "react native", "flutter", "next.js", "node.js", "express.js",
    "redux", "kotlin", "swift", "rust", "golang", "scala", "ruby", "php", "java", "c++", "c#", ".net", "cobol",
    "python", "typescript", "javascript", "matlab", "solidity", "kafka", "rabbitmq", "celery", "airflow", "spark",
    "hadoop", "flink", "dbt", "snowflake", "databricks", "bigquery", "redshift", "elasticsearch", "opensearch",
    "cassandra", "dynamodb", "mongodb", "mysql", "postgresql", "sqlite", "neo4j", "firebase", "supabase", "redis",
    "pinecone", "weaviate", "qdrant", "chroma", "milvus", "pgvector", "faiss", "langchain", "langgraph",
    "llamaindex", "crewai", "autogen", "hugging face", "pytorch", "tensorflow", "keras", "scikit-learn", "pandas",
    "numpy", "mlflow", "sagemaker", "bedrock", "vertex ai", "openai", "anthropic", "claude", "gemini", "groq",
    "llama", "mistral", "n8n", "zapier", "salesforce", "sap", "servicenow", "tableau", "power bi", "looker",
    "figma", "selenium", "cypress", "playwright", "jest", "docker", "websockets", "webrtc", "langsmith", "langfuse",
}

# Claims about scale or adoption that need the same words in the resume.
_CLAIM_PATTERNS = [re.compile(p, re.I) for p in (
    r"\b(hundreds|thousands|millions|billions|dozens)\b",
    r"\badoption\b", r"\bcustomers?\b", r"\benterprises?\b", r"\bstakeholders?\b", r"\brevenue\b",
    r"\brecruit(?:ers?|ing)\b", r"\bdepartments?\b", r"\bcompany-wide\b", r"\bindustry-leading\b",
    r"\baward-winning\b", r"\bfortune \d+\b", r"\binternal (?:\w+ )?(?:teams?|users?)\b",
    r"\b(?:recruiting|sales|support|business|client|cross-functional) teams?\b",
    r"\bnot (?:publicly )?disclosed\b", r"\bconfidential\b", r"\bTBD\b", r"\bN/A\b",
)]


def tidy(text: str) -> str:
    """Plain hyphens and spaces. Models emit look-alikes that pdflatex can't typeset."""
    text = re.sub("[\u200b-\u200d\u2060\ufeff\u00ad]", "", text or "")
    text = re.sub("[\u2010\u2011]", "-", text)
    return re.sub("[\u00a0\u2007\u2009\u202f]", " ", text).strip()


def _clean(text: str) -> str:
    return (text or "").translate(_DASHES).replace("**", "")


def _norm(term: str) -> str:
    t = _clean(term).lower().strip(" .,:;")
    t = re.sub(r"(?<=\w)\.js\b", "", t)
    return re.sub(r"\s+", " ", t)


def without_urls(text: str) -> str:
    return re.sub(r"(?:https?://|mailto:)\S+", "", text or "")


# ── Skills and tools ───────────────────────────────────────────────────────

def _has_phrase(phrase: str, norm_source: str) -> bool:
    if not phrase:
        return False
    body = re.escape(phrase).replace(r"\ ", r"[\s-]+").replace(r"\-", r"[\s-]+")
    return re.search(r"(?<![a-z0-9+#.])" + body + r"(?![a-z0-9+#])", norm_source) is not None


def is_grounded(term: str, resume_text: str) -> bool:
    """True when the resume shows this skill, under this name or a common alias."""
    source = _norm(without_urls(resume_text))
    # "React / React.js", "JavaScript (ES6+)", "PostgreSQL (Supabase, Neon)"
    outside = re.sub(r"\(.*?\)", " ", _clean(term))
    inside = [p for group in re.findall(r"\((.*?)\)", _clean(term)) for p in group.split(",")]
    main = [p for p in re.split(r"\s+/\s+|\s*&\s*|,", outside) if p.strip()]
    if not main:
        return False
    if not all(_part_grounded(p, source, resume_text) for p in main):
        # Alternate spellings of one skill: one of them is enough.
        alternates = re.split(r"\s+/\s+", outside)
        if not (len(alternates) > 1 and any(_part_grounded(p, source, resume_text) for p in alternates)):
            return False
    return all(_part_grounded(p, source, resume_text) for p in inside if _norm(p) in KNOWN_TECH)


def _part_grounded(part: str, source: str, raw: str) -> bool:
    name = _norm(part)
    if not name:
        return False
    if name == "go":  # everyday word: only the capitalised language name counts
        return bool(re.search(r"(?<![\w-])(Go|Golang)(?=\s*[,;|)\n])", raw))
    if len(name) == 1:  # C, R
        return bool(re.search(r"(?<![\w+#.-])" + re.escape(name.upper()) + r"(?=\s*[,;|)\n])", raw))
    if any(_has_phrase(alias, source) for alias in {name} | _ALIASES.get(name, set())):
        return True
    if name.endswith("s") and _has_phrase(name[:-1], source) or _has_phrase(name + "s", source):
        return True
    if name in KNOWN_TECH:
        return False
    words = [w for w in re.findall(r"[a-z0-9+#.]+", name) if w not in _GENERIC_WORDS]
    if len(words) < 2:
        return bool(words) and words[0] != name and _part_grounded(words[0], source, raw)
    for line in re.split(r"(?<=[.!?])\s|\n", raw):
        norm_line = _norm(line)
        if all(_has_phrase(w, norm_line) or _has_phrase(w.rstrip("s"), norm_line) for w in words):
            return True
    return False


def unsupported_tech(text: str, resume_text: str) -> List[str]:
    norm_text = _norm(text)
    return sorted(t for t in KNOWN_TECH
                  if _has_phrase(_norm(t), norm_text) and not is_grounded(t, resume_text)
                  # plain English uses of tool names
                  and not (t in {"spring", "rails", "swift", "spark", "rust", "lambda", "chroma", "helm", "express.js", "react"}
                           and not re.search(r"\b" + re.escape(t.split(".")[0].capitalize()) + r"\b", text[1:])))


# ── Numbers and claims ─────────────────────────────────────────────────────

_NUM_RE = re.compile(r"(?<![\w.])(?<![A-Za-z]-)(\d[\d,]*(?:\.\d+)?)(\s?(?:%|percent\b)|[KMB]\b|x\b)?", re.I)


def _numbers(text: str) -> Set[str]:
    text = re.sub(r"\b24/7\b|\bOAuth\s?\d(?:\.\d)?", " ", _clean(text), flags=re.I)
    found = set()
    for value, unit in _NUM_RE.findall(text):
        value = value.replace(",", "")
        unit = (unit or "").strip().lower()
        if unit in ("k", "m", "b"):
            found.add(str(int(float(value) * {"k": 1e3, "m": 1e6, "b": 1e9}[unit])))
        elif unit in ("%", "percent"):
            found.add(value + "%")
        elif unit == "x":
            found.add(value + "x")
        else:
            found.add(value)
    return found


def _digits_for_words(text: str) -> str:
    return _NUMBER_WORDS_RE.sub(lambda m: _NUMBER_WORDS[m.group(1).lower()], _clean(text))


def unsupported_numbers(text: str, source: str) -> List[str]:
    return sorted(_numbers(text) - _numbers(_digits_for_words(source)))


def unsupported_reasons(text: str, resume_text: str, entry_text: Optional[str] = None) -> List[str]:
    """What in `text` the resume doesn't back up. `entry_text` limits numbers to that project or job."""
    reasons = [f"number {n}" for n in unsupported_numbers(text, entry_text or resume_text)]
    reasons += [f"tool {t}" for t in unsupported_tech(text, resume_text)]
    # Mixed-case names (PostgreSQL, LangChain) must be real: catches garbled or invented products.
    reasons += [f"name {w}" for w in sorted(set(re.findall(r"\b[A-Z][a-z]+[A-Z]\w*", _clean(text))))
                if not is_grounded(w, resume_text) and w.lower() not in resume_text.lower()]
    source = _clean(resume_text).lower()
    for pattern in _CLAIM_PATTERNS:
        m = pattern.search(_clean(text))
        if m and not re.search(r"\b" + re.escape(m.group(0).lower()) + r"\b", source):
            reasons.append(f"claim '{m.group(0)}'")
    return reasons


# ── Reading the base resume ────────────────────────────────────────────────

_SECTION_HEADER_RE = re.compile(
    r"^\W*(?:(?:key|personal|academic|selected|notable|technical|professional|work|core)\s+)?"
    r"(?:projects?|experience|employment|internships?|education|certifications?|certificates|skills|"
    r"achievements|awards|honou?rs|publications|summary|languages|interests|hobbies|extracurricular.*)\W*$", re.I)


def _entry_key(name: str) -> str:
    return _norm(re.split(r"\s+[-|:(]\s*|\s*[|:(]", _clean(name))[0])


def entry_sections(names: List[str], resume_text: str) -> Dict[str, str]:
    """Maps each project / company name to its own block of the resume, where one can be found."""
    lines = (resume_text or "").splitlines()
    starts: Dict[int, str] = {}
    for name in names:
        key = _entry_key(name)
        if len(key) < 2:
            continue
        for i, line in enumerate(lines):
            norm_line = _norm(re.sub(r"^\W+", "", line))
            if i not in starts and norm_line.startswith(key) and not re.match(r"[a-z0-9]", norm_line[len(key):] or " "):
                if len(without_urls(line)) < 140 and not line.rstrip().endswith("."):
                    starts[i] = name
                    break
    sections = {}
    for i, name in starts.items():
        end = next((j for j in range(i + 1, len(lines)) if j in starts or _SECTION_HEADER_RE.match(lines[j].strip())),
                   len(lines))
        sections[name] = "\n".join(lines[i:end])
    return sections


def entry_sentences(section: str, resume_text: str = "") -> List[str]:
    """The candidate's own sentences for one entry, rejoined across PDF line breaks."""
    first_line = next((l.strip() for l in (resume_text or "").splitlines() if l.strip()), None)
    body = []
    for line in section.splitlines()[1:]:
        line = line.strip()
        if not line or line == first_line or re.match(r"^Page \d+( of \d+)?$", line, re.I):
            continue
        body.append(re.sub(r"^[•●▪◦‣·*]\s*|^-\s+", "\x00", line))
    out = []
    for chunk in " ".join(body).split("\x00"):
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", chunk):
            sentence = sentence.strip()
            if len(sentence) > 25 and "://" not in sentence:
                out.append(sentence)
    return out


# ── Headline results ───────────────────────────────────────────────────────

_OUTCOME = (r"users?|customers?|clients|countries|offers?|internships?|downloads?|installs?|subscribers?|students?|"
            r"companies|sign-?ups?|stars|paying|visitors?|orders?|transactions?")
_BUILD_NOUNS = (r"endpoints?|services?|microservices?|models?|nodes?|apis?|integrations?|components?|tables?|files?|"
                r"lines?|stages?|agents?|tests?|pages?|screens?|rest|tools?|features?|modules?|years?|characters?")
_HEADLINE_RES = [
    ("%", re.compile(r"(\d+(?:\.\d+)?)\s?%")),
    ("noun", re.compile(r"(\d[\d,]*(?:\.\d+)?[KMB]?)\+?\s+(?:[a-z-]+\s+){0,2}?(" + _OUTCOME + r")\b", re.I)),
    ("+", re.compile(r"(\d[\d,]*[KMB]?)\+\s+(?!(?:[A-Za-z.-]+\s+)?(?:" + _BUILD_NOUNS + r")\b)([a-z]+)", re.I)),
    ("x", re.compile(r"(\d+(?:\.\d+)?)x\b", re.I)),
    ("money", re.compile(r"[$₹€£]\s?(\d[\d,.]*)")),
]


def headline_results(text: str) -> Set[Tuple[str, str]]:
    """Outcome numbers in a sentence, e.g. {('18', 'user'), ('83', '%')}. Architecture counts are ignored."""
    text = _digits_for_words(text)
    found = set()
    for kind, regex in _HEADLINE_RES:
        for m in regex.finditer(text):
            noun = re.sub(r"ies$", "y", m.group(2).lower()).rstrip("s") if kind == "noun" else kind
            found.add((m.group(1).replace(",", ""), noun))
    return found


def _shows(result: Tuple[str, str], bullet: str) -> bool:
    value, noun = result
    text = _digits_for_words(bullet).lower().replace(",", "")
    if not re.search(r"(?<![\w.])" + re.escape(value.lower()) + r"(?![\d.]*\d)", text):
        return False
    if noun in ("%", "x", "money", "+"):
        return noun != "%" or re.search(re.escape(value) + r"\s?(%|percent)", text) is not None
    stem = noun[:-1] if noun.endswith("y") else noun
    return re.search(r"\b" + re.escape(stem), text) is not None


def missing_results(bullets: List[str], section: str, resume_text: str = "") -> List[str]:
    """Resume sentences whose headline results don't all appear in the bullets."""
    return [s for s in entry_sentences(section, resume_text)
            if any(not any(_shows(r, b) for b in bullets) for r in headline_results(s))]


def restore_headline_results(bullets: List[str], section: str, resume_text: str, max_points: int) -> List[str]:
    """Puts dropped results back using the candidate's own sentence. Never writes new wording."""
    bullets = list(bullets)
    for sentence in missing_results(bullets, section, resume_text):
        if len(sentence) > 300:
            log.warning("Headline result left out: source sentence is too long to reuse")
            continue
        wanted = headline_results(sentence)
        overlap = [sum(_shows(r, b) for r in wanted) for b in bullets]
        if overlap and max(overlap) > 0:  # half-kept: swap that bullet so nothing is said twice
            bullets[overlap.index(max(overlap))] = sentence
            continue
        if len(bullets) >= max_points:
            spare = [i for i, b in enumerate(bullets) if not headline_results(b)]
            if not spare:
                break
            bullets.pop(spare[-1])
        bullets.insert(0, sentence)
    return bullets


# ── Skills section ─────────────────────────────────────────────────────────

def resume_skill_groups(resume_text: str) -> List[Tuple[str, List[str]]]:
    """Reads 'Label: a, b (c, d), e' lines from the resume's skills section."""
    lines = (resume_text or "").splitlines()
    start = next((i for i, l in enumerate(lines)
                  if _SECTION_HEADER_RE.match(l.strip()) and "skill" in l.lower()), None)
    if start is None:
        return []
    groups: List[Tuple[str, str]] = []
    for line in lines[start + 1:]:
        line = line.strip()
        if _SECTION_HEADER_RE.match(line) and ":" not in line:
            break
        m = re.match(r"^\W*([A-Z][\w &/,+.-]{1,45}?)\s*:\s*(.+)$", line)
        if m:
            groups.append((m.group(1).strip(), m.group(2)))
        elif groups and line:
            groups[-1] = (groups[-1][0], groups[-1][1] + " " + line)
    return [(label, [s.strip(" .") for s in re.split(r",\s*(?![^()]*\))", items) if s.strip(" .")])
            for label, items in groups]


def find_resume_skill(term: str, resume_text: str) -> Optional[Tuple[str, str]]:
    """(category, skill as the resume writes it) for an exact skill, or None."""
    name = _norm(term)
    names = {name} | _ALIASES.get(name, set())
    for label, items in resume_skill_groups(resume_text):
        for item in items:
            if _norm(item) in names or _norm(re.sub(r"\(.*?\)", "", item)) in names:
                return label, item
    return None


_AI_WORDS = re.compile(r"\b(AI|A\.I\.|LLMs?|ML|GenAI|RAG|NLP|agents?|agentic|machine learning|deep learning|"
                       r"artificial intelligence|generative|prompt engineering)\b", re.I)
_AI_LABEL = re.compile(r"\b(AI|LLMs?|ML|machine learning|data science)\b", re.I)


def _skill_names(job) -> Set[str]:
    return {_norm(v.name) for c in job.skills for v in c.values}


def add_skill(job, category: str, name: str) -> bool:
    """Adds one skill to the matching category, creating it if needed."""
    from agents.tailor import SkillCategory, SkillValue
    if _norm(name) in _skill_names(job):
        return False
    words = set(re.findall(r"[a-z]{2,}", category.lower())) - {"and", "tools", "development"}
    home = next((c for c in job.skills if words & set(re.findall(r"[a-z]{2,}", c.category.lower()))), None)
    value = SkillValue(name=name, level="Advanced", score=0.8)
    if home:
        home.values.append(value)
    else:
        job.skills.insert(min(1, len(job.skills)), SkillCategory(category=category, values=[value]))
    return True


def ensure_ai_skills(job, resume_text: str, jd: str, limit: int = 14) -> None:
    """AI roles must show the candidate's AI skills, whatever the model kept."""
    if not _AI_WORDS.search(jd or ""):
        return
    for label, items in resume_skill_groups(resume_text):
        if _AI_LABEL.search(label):
            home = next((c for c in job.skills if _AI_LABEL.search(c.category)), None)
            category = home.category if home else label
            for item in items:
                if home and len(home.values) >= limit:
                    break
                add_skill(job, category, item)
                home = home or next((c for c in job.skills if c.category == label), None)
            return


# ── Whole-resume pass ──────────────────────────────────────────────────────

def _ground_entry(points: List[str], section: Optional[str], resume_text: str, label: str, max_points: int) -> List[str]:
    kept = []
    for p in points:
        reasons = unsupported_reasons(p, resume_text, section)
        if reasons:
            log.warning("Dropped a bullet from '%s': %s not in the resume", label, ", ".join(reasons))
        else:
            kept.append(p)
    if section:
        kept = restore_headline_results(kept, section, resume_text, max_points)
        for s in entry_sentences(section, resume_text):  # never leave an entry thin after dropping
            if len(kept) >= min(2, max_points):
                break
            if s not in kept and len(s) <= 300:
                kept.append(s)
    return kept


def ground_job(job, resume_text: str, jd: str = "", max_points: int = 3) -> None:
    for entry in job.projects + job.experience:
        entry.points = [tidy(p) for p in entry.points]
    for c in job.skills:
        for v in c.values:
            v.name = tidy(v.name)
    job.professional_summary = tidy(job.professional_summary)

    names = [p.name for p in job.projects] + [e.company for e in job.experience]
    sections = entry_sections(names, resume_text)
    for p in job.projects:
        p.points = _ground_entry(p.points, sections.get(p.name), resume_text, p.name, max_points)
    for e in job.experience:
        e.points = _ground_entry(e.points, sections.get(e.company), resume_text, e.company, max_points)

    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", job.professional_summary or "")
    job.professional_summary = " ".join(s for s in sentences if not unsupported_reasons(s, resume_text))

    for c in job.skills:
        dropped = [v.name for v in c.values if not is_grounded(v.name, resume_text)]
        if dropped:
            log.warning("Dropped skills not in the resume: %s", ", ".join(dropped))
            c.values = [v for v in c.values if v.name not in dropped]
    job.skills = [c for c in job.skills if c.values]
    ensure_ai_skills(job, resume_text, jd)


def ground_format(fmt, resume_text: str, jds: List[str], max_points: int = 3) -> None:
    """Checks every tailored job in place. `job_index` is 1-based into `jds`."""
    for job in fmt.tailored_jobs or []:
        jd = jds[job.job_index - 1] if 0 < job.job_index <= len(jds) else ""
        ground_job(job, resume_text, jd, max_points)
