"""The date a candidate can join: their own date if they gave one, otherwise worked out from today."""
import re
from datetime import date, timedelta

DEFAULT_JOINING_DAYS = 7   # used when the candidate gave neither a date nor a notice period

_JOIN = r"(?:join(?:ing)?|start(?:ing)?|onboard(?:ing)?|availab(?:le|ility)|commence(?:ment)?)"
_ASKS_DATE = re.compile(rf"\b(?:date|when|earliest)\b.*\b{_JOIN}\b|\b{_JOIN}\b.*\bdate\b", re.I)
# About the past, the present job, an interview or a document, not about joining this company
_NOT_THIS_JOB = re.compile(r"\b(?:did|joined|birth|graduat\w*|degree|education|course|college|university|school|certificat\w*|project|visa|passport"
                           r"|previous|last|(?:most )?recent|(?:current|present|existing) (?:job|role|position|company|employer|employment|organi[sz]ation)"
                           r"|internship|work (?:experience|history)|employment (?:history|start)|end date"
                           r"|shifts?|weekends?|overtime|travel|interview|call|discussion|meeting|assessment|why|how long (?:have|did|were)|years of|experience (?:with|in))\b"
                           r"|\b(?:high|system|service) availability\b", re.I)
# Wants yes/no or a number of days
_NOT_A_DATE = re.compile(r"\b(?:(?:in|of|many) (?:days|weeks|months)|days|weeks)\b|^\s*(?:are|do|would|will|can) you\b", re.I)
_NUMBER_WORDS = {w: str(n) for n, w in enumerate("one two three four five six".split(), 1)}


_ASKS_AVAILABILITY = re.compile(
    rf"notice|joiner|how soon|{_JOIN[:-1]}) (?:date|immediate|within|timeline)|date of joining|^\W*availability\W*$|your availability"
    r"|immediate(?:ly)? (?:start|availab)|days to start|earliest (?:start|join)"
    r"|(?:when|how long|how many|days|weeks|able|ready|available|availability|can you|time|takes?)\b.*\b(?:join|joining|start|begin)\b"
    r"|availab\w* (?:from|immediate)|when\b.*\bavailable", re.I)


def asks_availability(question: str) -> bool:
    """Notice period or when they can join. "Available" alone isn't enough: "Is a laptop available with you?"."""
    return bool(_ASKS_AVAILABILITY.search(question or "")) and not about_something_else(question)


def about_something_else(question: str) -> bool:
    """Mentions a date, a duration or availability, but not when the candidate can join."""
    return "notice" not in (question or "").lower() and bool(_NOT_THIS_JOB.search(question or ""))


def asks_joining_date(question: str) -> bool:
    question = question or ""
    return bool(_ASKS_DATE.search(question)) and not (_NOT_THIS_JOB.search(question) or _NOT_A_DATE.search(question))


def notice_days(availability: dict | None, default=0) -> int:
    """Notice period in days. Reads every form it is saved in: 30, "30 days", "30_days", "Immediate".
    A range counts as its longer end, so the answer never promises too much."""
    availability = availability or {}
    for value in (availability.get("notice_period"), availability.get("notice_period_days"), default):
        text = str(value if value is not None else "").strip().lower()
        if text.startswith("immediate"):
            return 0
        numbers = re.findall(r"\d+(?:\.\d+)?", re.sub(r"[a-z]+", lambda m: _NUMBER_WORDS.get(m[0], m[0]), text))
        if numbers:
            return round(max(map(float, numbers)) * (30 if "month" in text else 7 if "week" in text else 1))
    return 0


def joining_date(availability: dict | None, default_notice=0, today: date | None = None) -> date:
    """The candidate's own date while it is still ahead; else the end of their notice period,
    and never sooner than DEFAULT_JOINING_DAYS from the day of the application."""
    today = today or date.today()
    try:
        own = date.fromisoformat(str((availability or {}).get("earliest_start_date") or "")[:10])
        if own >= today:
            return own
    except ValueError:
        pass
    return today + timedelta(days=max(DEFAULT_JOINING_DAYS, notice_days(availability, default_notice)))


_PART = r"(d{1,2}|m{1,3}|y{4}|y{2})"
_HINT = re.compile(rf"\b{_PART}\s*([/. -])\s*{_PART}\s*\2\s*{_PART}\b", re.I)   # dd/mm/yyyy, MM-DD-YY, DD MMM YYYY
_CODES = {"d": "%d", "dd": "%d", "m": "%m", "mm": "%m", "mmm": "%b", "yy": "%y", "yyyy": "%Y"}


def date_texts(day: date, input_type: str = "", hint: str = "") -> list[str]:
    """Ways to write the date, best first. `hint` is the field's placeholder and label."""
    if input_type == "date":
        return [day.isoformat()]  # the browser accepts nothing else here
    m = _HINT.search(hint or "")
    parts = [p.lower() for p in (m[1], m[3], m[4])] if m else []
    formats = [m[2].join(_CODES[p] for p in parts)] if {p[0] for p in parts} == set("dmy") else []
    # Without a hint, "22 Dec 2026" can't be misread; LinkedIn's own date picker wants month first.
    formats += ["%d %b %Y", "%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%d"]
    return list(dict.fromkeys(day.strftime(f) for f in formats))
