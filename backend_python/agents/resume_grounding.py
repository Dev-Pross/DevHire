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
from datetime import date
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
    r"\badoption\b", r"\bcustomers\b", r"\benterprises?\b", r"\bstakeholders?\b", r"\brevenue\b",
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
        if m and not re.search(r"\b" + re.escape(m.group(0).lower().rstrip("s")) + r"s?\b", source):
            reasons.append(f"claim '{m.group(0)}'")
    return reasons


# ── Reading the base resume ────────────────────────────────────────────────

_SECTION_HEADER_RE = re.compile(
    r"^\W*(?:(?:key|personal|academic|selected|notable|technical|professional|work|core)\s+)?"
    r"(?:projects?|experience|employment|internships?|education|certifications?|certificates|skills|"
    r"achievements|awards|honou?rs|publications|summary|languages|interests|hobbies|extracurricular.*)\W*$", re.I)


_BULLET_RE = re.compile(r"^[\u2022\u25cf\u25aa\u25e6\u2023\u00b7*]\s*|^-\s+")
_DATE_RE = re.compile(r"\b(?:19|20)\d{2}\b")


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

        def heading(i: int, anywhere: bool) -> bool:
            line = lines[i].strip()
            if i in starts or not line or line.endswith(".") or _BULLET_RE.match(line) or len(without_urls(line)) >= 140:
                return False
            norm_line = _norm(re.sub(r"^\W+", "", line))
            if anywhere:  # "Data Analyst - Finbridge, Chennai (2021 - 2024)"
                dated = any(_DATE_RE.search(l) for l in lines[i:i + 2])
                return dated and _has_phrase(key, norm_line)
            return norm_line.startswith(key) and not re.match(r"[a-z0-9]", norm_line[len(key):] or " ")

        found = next((i for anywhere in (False, True) for i in range(len(lines)) if heading(i, anywhere)), None)
        if found is not None:
            starts[found] = name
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
        body.append(_BULLET_RE.sub("\x00", line))
    chunks = " ".join(body).split("\x00")
    if len(chunks) > 1:
        chunks = chunks[1:]  # text above the first bullet is the job title, dates or location
    out = []
    for chunk in chunks:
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


# ── Size limits ────────────────────────────────────────────────────────────
# The prompt states these too, but models overshoot, and that spills onto a second page.

MAX_SKILLS = 30


_JD_FILLER = {"and", "the", "with", "for", "from", "that", "this", "you", "your", "our", "are", "will", "have", "who",
              "work", "working", "team", "teams", "experience", "years", "role", "build", "building", "using", "across"}


def _jd_words(text: str) -> Set[str]:
    words = re.findall(r"[a-z][a-z0-9+#]{2,}", re.sub(r"\.js\b", "", text.lower()))
    return {w.rstrip("s") for w in words} - {w.rstrip("s") for w in _JD_FILLER}


_CHANGE = re.compile(r"\b(cut|reduc|lower|decreas|shorten|sav|rais|increas|grew|grow|improv|boost|doubl|tripl|speed|sped|accelerat|recover|"
                     r"exceed|won|win|clos|hir|recruit|led|lead|manag|direct|mentor|coach|supervis|train|retain|kept)\w*\b", re.I)
_SCALE = re.compile(r"\b(?:used (?:by|in|for|across|daily|weekly)|relied on|depended on|adopted|serving|serves|served|handl\w+|process\w+)\b[^.]*\d|\d[\d,.]*\s*(?:thousand|million|billion|lakh|crore)\b"
                    r"|\d[\d,.]*[km]?\+?\s+(?:[a-z-]+\s+){1,4}?(?:(?:per|an?|each|every)\s+(?:hour|shift|day|week|month|quarter|term|season|year)|daily|weekly|monthly)\b"
                    r"|\b(?:deliver|complet|publish|audit|organi[sz]|represent|treat|teach|taught)\w*\s+\d[\d,]*\+?\s+(?:[a-z-]+\s+){0,2}?"
                    r"(?:projects|papers|articles|accounts|events|campaigns|cases|patients|classes|workshops|audits)\b|\branked\b|\bpercentile\b", re.I)
_MULTIPLIED = re.compile(r"\b(?:doubled|tripled|quadrupled|halved)\b", re.I)   # a result without a digit


def is_result(text: str) -> bool:
    """Does the bullet show an outcome or scale: a headline result, a measured change, people led, real usage?"""
    text = text.replace("\\", "")
    return bool(headline_results(text) or _MULTIPLIED.search(text) or (_numbers(text) and (_CHANGE.search(text) or _SCALE.search(text))))


def bullet_value(text: str, jd: str = "") -> int:
    """How much a reader would miss this bullet: results first, then what the JD asks for, then any number."""
    text = text.replace("\\", "")
    return 4 * is_result(text) + min(3, len(_jd_words(text) & _jd_words(jd))) + bool(_numbers(text))


def weakest_bullet(points: List[str], jd: str = "") -> Optional[int]:
    """Index of the bullet to lose first (the last one if several are equal). None if every bullet is a result."""
    spare = [i for i, b in enumerate(points) if not is_result(b)]
    return min(spare, key=lambda i: (bullet_value(points[i], jd), -i)) if spare else None


def least_valuable(points: List[str], jd: str = "") -> int:
    """Like weakest_bullet, but picks among results when there is nothing else."""
    return min(range(len(points)), key=lambda i: (bullet_value(points[i], jd), -i))


# ── Length by experience ───────────────────────────────────────────────────

_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_WHEN = r"(?:([a-z]{3,9})\.?,?\s*|(\d{1,2})\s*[/.]\s*)?((?:19|20)\d{2}|['\u2019]\d{2})"
_RANGE = re.compile(rf"(?:\b|(?<=['\u2019])){_WHEN}\s*(?:[-\u2013\u2014]+|to|until|till)\s*(?:{_WHEN}|((?:till\s+)?(?:present|current|now|ongoing|today|date)))", re.I)
_NOT_A_JOB = re.compile(r"\b(intern|internship|trainee|apprentice)\b", re.I)
_STUDY = re.compile(r"\b(university|college|school|institute|b\.?\s?tech|m\.?\s?tech|b\.?e|b\.?sc|m\.?sc|mba|bachelor|master|diploma|degree|ph\.?d)\b", re.I)


def _month_index(month: Optional[str], number: Optional[str], year: str) -> int:
    y = int(year) if len(year) == 4 else 2000 + int(year[1:])
    m = _MONTHS.get((month or "")[:3].lower()) or (int(number) if number and 1 <= int(number) <= 12 else 1)
    return y * 12 + m - 1


def _plain_dates(text: str) -> str:
    """Dates with a day or written year first, as _RANGE reads them: "1st Jan 2020" -> "Jan 2020", "2020-01" -> "01/2020"."""
    text = re.sub(r"\b\d{1,2}(?:st|nd|rd|th)?[\s-]+(?=[a-z]{3,9}\.?,?[\s-]*(?:19|20)\d\d\b)", "", text, flags=re.I)
    text = re.sub(r"\b([a-z]{3,9})-((?:19|20)\d\d)\b", r"\1 \2", text, flags=re.I)
    text = re.sub(r"\b(\d{1,2})[/.-](\d{1,2})[/.-]((?:19|20)\d\d)\b",
                  lambda m: f"{m[2] if int(m[2]) <= 12 else m[1]}/{m[3]}", text)
    # "2010-12" alone may mean 2010 to 2012, so a year-month needs a second date beside it
    iso = r"((?:19|20)\d\d)[-/.](0[1-9]|1[0-2])(?:[-/.]\d\d)?"
    return re.sub(rf"\b{iso}(\s*(?:[-\u2013\u2014]+|to|until|till)\s*)(?:{iso}\b|(?=[a-z]))",
                  lambda m: f"{m[2]}/{m[1]}{m[3]}" + (f"{m[5]}/{m[4]}" if m[4] else ""), text, flags=re.I)


def _job_ranges(text: str) -> List[Tuple[int, int]]:
    """_work_ranges of a job's own date field, where "Since 2016" and "2016 -" mean it goes on today."""
    short = re.fullmatch(r"\s*((?:19|20)(\d\d))\s*[-\u2013\u2014]\s*(\d\d)\s*", text or "")
    if short and int(short[3]) > int(short[2]):  # "2010-12"
        text = f"{short[1]} - {short[1][:2]}{short[3]}"
    text = re.sub(r"^\s*(?:since|from)\s+([^-\u2013\u2014]*?\d{4})\s*$", r"\1 - present", text or "", flags=re.I)
    return _work_ranges(re.sub(r"[-\u2013\u2014]\s*$", "- present", text))


def _work_ranges(text: str) -> List[Tuple[int, int]]:
    """(first month, month after the last) of every date range in the text."""
    today = date.today().year * 12 + date.today().month - 1
    found = []
    for m in _RANGE.finditer(_plain_dates(text or "")):
        start = _month_index(m[1], m[2], m[3])
        if m[7]:
            end = today + 1
        else:  # "2018 - 2021" is about three years, "Jan 2018 - Dec 2018" is twelve months
            end = _month_index(m[4], m[5], m[6]) + bool(m[4] or m[5])
        end = min(end, today + 1)
        if start < end:
            found.append((start, end))
    return found


def _years(ranges: List[Tuple[int, int]]) -> float:
    months, reached = 0, 0
    for start, end in sorted(ranges):  # overlapping jobs count once
        months += max(0, end - max(start, reached))
        reached = max(reached, end)
    return months / 12


def years_of_experience(jobs) -> float:
    """Years in work from the job dates. Internships don't count."""
    return _years([r for e in jobs or [] if not _NOT_A_JOB.search(e.title or "") for r in _job_ranges(e.date)])


def years_in_resume(text: str) -> float:
    """The same from raw resume text, before the jobs have been read out of it."""
    lines = (text or "").split("\n")
    ranges = []
    for i, line in enumerate(lines):
        if not _STUDY.search(" ".join(lines[max(0, i - 1):i + 1])) and not _NOT_A_JOB.search(line):
            ranges += _work_ranges(line)
    return _years(ranges)


def length_plan(years: float, per_entry: int, total: int) -> dict:
    """How long this candidate's resume may be. per_entry and total are the template's one-page limits.

    Two pages are only allowed here; render_resume decides whether the content deserves them.
    """
    if years >= 10:
        return {"pages": 2, "recent": per_entry + 2, "older": 2, "project": per_entry, "total": round(total * 1.8)}
    if years >= 5:
        return {"pages": 2, "recent": per_entry + 1, "older": per_entry, "project": per_entry, "total": round(total * 1.3)}
    return {"pages": 1, "recent": per_entry, "older": per_entry, "project": per_entry, "total": total}


RECENT_JOBS = 2


def newest_first(jobs) -> list:
    last = {id(e): max((r[1] for r in _job_ranges(e.date)), default=0) for e in jobs}
    return sorted(jobs, key=lambda e: -last[id(e)])


def limit_bullets(job, plan: dict, jd: str = "") -> None:
    # A long work history needs the space: side projects go first. Jobs are never removed (no gaps).
    while job.experience and job.projects and 2 * len(job.experience + job.projects) > plan["total"]:
        job.projects = job.projects[:-1]
    by_date = newest_first(job.experience)
    caps = {id(e): plan["recent"] if i < RECENT_JOBS else plan["older"] for i, e in enumerate(by_date)}
    wanted = _jd_words(jd)

    def cut(e) -> None:
        e.points.pop(least_valuable(e.points, jd))

    for e in job.experience + job.projects:
        while len(e.points) > caps.get(id(e), plan["project"]):
            cut(e)
        # A fourth or fifth bullet has to earn its place: a number, or something the JD asks for.
        while wanted and len(e.points) > 3:
            i = weakest_bullet(e.points, jd)
            if i is None or _numbers(e.points[i]) or _jd_words(e.points[i]) & wanted:
                break
            e.points.pop(i)

    # Over the total: thin out projects and the oldest jobs first, so recent work keeps its detail.
    recent, older = by_date[:RECENT_JOBS][::-1], by_date[RECENT_JOBS:][::-1]
    order = [(e, 2) for e in [*reversed(job.projects), *older]] + [(e, 3) for e in recent] \
        + [(e, 1) for e in older] + [(e, 2) for e in recent]
    for e, floor in order:
        while len(e.points) > floor and sum(len(x.points) for x in job.experience + job.projects) > plan["total"]:
            cut(e)


def limit_skills(job, jd: str, limit: int = MAX_SKILLS) -> None:
    """Drops skills the JD doesn't mention, from the longest categories first."""
    ai_role = bool(_AI_WORDS.search(jd or ""))

    def spare(c) -> List[int]:
        if c.category.lower().startswith("languages") or (ai_role and _AI_LABEL.search(c.category)):
            return []
        return [i for i, v in enumerate(c.values) if not is_grounded(v.name, jd or "")]

    while sum(len(c.values) for c in job.skills) > limit:
        choices = [(len(c.values), c, spare(c)) for c in job.skills]
        choices = [x for x in choices if x[2]]
        if not choices:
            break
        _, category, indexes = max(choices, key=lambda x: x[0])
        category.values.pop(indexes[-1])
    job.skills = [c for c in job.skills if c.values]


# ── Whole-resume pass ──────────────────────────────────────────────────────

def _same_fact(a: str, b: str) -> bool:
    """Do two bullets describe the same thing in different words?"""
    wa, wb = _jd_words(a), _jd_words(b)
    return len(wa & wb) >= 0.4 * max(1, min(len(wa), len(wb)))


def _ground_entry(points: List[str], section: Optional[str], resume_text: str, label: str, max_points: int, jd: str = "") -> List[str]:
    kept = []
    for p in points:
        reasons = unsupported_reasons(p, resume_text, section)
        if reasons:
            log.warning("Dropped a bullet from '%s': %s not in the resume", label, ", ".join(reasons))
        else:
            kept.append(p)
    if section:
        kept = restore_headline_results(kept, section, resume_text, max_points)
        own = [s for s in entry_sentences(section, resume_text) if len(s) <= 300]
        # Any other result the AI left out: it takes a free place, or that of a bullet that isn't a result
        for s in own:
            if is_result(s) and not _numbers(s) <= _numbers(" ".join(kept)) and not any(_same_fact(s, k) and is_result(k) for k in kept):
                if len(kept) >= max_points:
                    i = weakest_bullet(kept, jd)
                    if i is None:
                        break
                    kept.pop(i)
                kept.append(s)
        # Refill dropped bullets with the candidate's own, the most valuable first
        for s in sorted(own, key=lambda s: -bullet_value(s, jd)):
            if len(kept) >= min(max(2, len(points)), max_points):
                break
            if not any(_same_fact(s, k) for k in kept):
                kept.append(s)
    return kept


def ground_job(job, resume_text: str, jd: str = "", max_points: int = 3, max_total: int = 15) -> None:
    for entry in job.projects + job.experience:
        entry.points = [tidy(p) for p in entry.points]
    for c in job.skills:
        for v in c.values:
            v.name = tidy(v.name)
    job.professional_summary = tidy(job.professional_summary)

    names = [p.name for p in job.projects] + [e.company for e in job.experience]
    sections = entry_sections(names, resume_text)
    plan = length_plan(years_of_experience(job.experience), max_points, max_total)
    for p in job.projects:
        p.points = _ground_entry(p.points, sections.get(p.name), resume_text, p.name, plan["project"], jd)
    for e in job.experience:
        e.points = _ground_entry(e.points, sections.get(e.company), resume_text, e.company, plan["recent"], jd)

    limit_bullets(job, plan, jd)

    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", job.professional_summary or "")
    job.professional_summary = " ".join(s for s in sentences if not unsupported_reasons(s, resume_text))

    for c in job.skills:
        dropped = [v.name for v in c.values if not is_grounded(v.name, resume_text)]
        if dropped:
            log.warning("Dropped skills not in the resume: %s", ", ".join(dropped))
            c.values = [v for v in c.values if v.name not in dropped]
    job.skills = [c for c in job.skills if c.values]
    ensure_ai_skills(job, resume_text, jd)
    limit_skills(job, jd)


def ground_format(fmt, resume_text: str, jds: List[str], max_points: int = 3, max_total: int = 15) -> None:
    """Checks every tailored job in place. `job_index` is 1-based into `jds`."""
    for job in fmt.tailored_jobs or []:
        jd = jds[job.job_index - 1] if 0 < job.job_index <= len(jds) else ""
        ground_job(job, resume_text, jd, max_points, max_total)
