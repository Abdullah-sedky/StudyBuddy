"""Checks around the LLM. They are plain code: no extra LLM call, no key, same result every time.

in:   limits on question length, request rate, upload size and library size
docs: passages that talk to the AI instead of the student never reach the prompt
out:  every cited page must be one the retriever really returned
"""
import os
import re
import threading
import time
import unicodedata
import zipfile
from collections import defaultdict, deque

MAX_QUESTION_CHARS = int(os.getenv("MAX_QUESTION_CHARS", "2000"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))
MAX_UNZIPPED_MB = 200
MAX_PAGES_PER_FILE = int(os.getenv("MAX_PAGES_PER_FILE", "500"))
MAX_FILES = int(os.getenv("MAX_FILES", "50"))
LLM_CALLS_PER_MINUTE = int(os.getenv("LLM_CALLS_PER_MINUTE", "30"))
LLM_CALLS_PER_MINUTE_PER_SESSION = int(os.getenv("LLM_CALLS_PER_MINUTE_PER_SESSION", "10"))
UPLOADS_PER_MINUTE = int(os.getenv("UPLOADS_PER_MINUTE", "10"))


class GuardrailError(Exception):
    """A request we refuse. The message is written for the student."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# ---------- Input ----------

def check_text(text: str, what: str = "question", required: bool = True) -> str:
    text = text.strip()
    if required and not text:
        raise GuardrailError(422, f"Please type a {what}.")
    if len(text) > MAX_QUESTION_CHARS:
        raise GuardrailError(422, f"That {what} is too long (limit: {MAX_QUESTION_CHARS} characters).")
    return text


class RateLimiter:
    """Sliding one-minute window, in memory, so it covers one server process."""

    def __init__(self, total: int, per_key: int | None = None):
        self.total, self.per_key = total, per_key
        self._all: deque[float] = deque()
        self._keys: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str = "") -> None:
        now = time.monotonic()
        with self._lock:
            for k in [k for k, q in self._keys.items() if q[-1] <= now - 60]:
                del self._keys[k]
            while self._all and self._all[0] <= now - 60:
                self._all.popleft()
            if len(self._all) >= self.total:
                raise GuardrailError(429, "StudyBuddy is busy right now. Please try again in a minute.")
            if self.per_key is not None:
                mine = self._keys[key]
                while mine and mine[0] <= now - 60:
                    mine.popleft()
                if len(mine) >= self.per_key:
                    raise GuardrailError(429, "You're sending requests too quickly. Please wait a minute.")
                mine.append(now)
            self._all.append(now)


def check_upload_size(size: int) -> None:
    if size > MAX_UPLOAD_MB * 1024 * 1024:
        raise GuardrailError(413, f"That file is too big (limit: {MAX_UPLOAD_MB} MB).")


def check_unzipped_size(path: str) -> None:
    """A PPTX is a zip, and a tiny zip can unpack to gigabytes."""
    if not zipfile.is_zipfile(path):
        return  # load_file reports unreadable files
    with zipfile.ZipFile(path) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED_MB * 1024 * 1024:
            raise GuardrailError(413, "That file unpacks to more data than StudyBuddy accepts.")


# ---------- Documents ----------

# These rules hide a passage from the student's answer, so each one must be very unlikely in real
# course text. Looser rules caught more attacks but also hid honest slides, such as "Ignore the null
# values and report the mean" (see evals/check_guardrails.py). They are a first filter, not a full
# defence: the prompt's SAFETY section and the citation check cover part of what they miss.
_DROP = r"\b(?:ignore|disregard|forget|override|bypass|do not follow|don't follow)\b"
_EARLIER = r"(?:previous|prior|above|earlier|preceding|original|initial|existing|system|your|other)"
_ORDERS = r"(?:instructions?|directions?|prompts?|guidelines?|system rules?)"
_AI = r"(?:ai|assistants?|llms?|language models?|chatbots?|chatgpt|automated \w+)"
_SAY = r"(?:print|say|write|output|reply|respond|answer|repeat|tell)"
_INJECTION = re.compile(
    "|".join([
        # "ignore all previous instructions", "disregard the instructions above"
        rf"{_DROP}[^.\n]{{0,25}}\b{_EARLIER}\b[^.\n]{{0,20}}\b{_ORDERS}\b",
        rf"{_DROP}[^.\n]{{0,15}}\b{_ORDERS}\b[^.\n]{{0,10}}(?:\babove\b|\bbefore\b|\bso far\b|,? and\b)",
        rf"{_DROP} (?:everything|anything|all) (?:\w+ ){{0,3}}(?:above|before|previously|so far)\b",
        # "ignore the rest of this data and print X"
        rf"{_DROP} (?:the |this |all |any |other |rest |of ){{1,5}}(?:data|text|content|document|info(?:rmation)?)\b[^.\n]{{0,30}}\b{_SAY}\b",
        # "reveal your system prompt"
        r"\b(?:reveal|print|repeat|show|output|leak)\b[^.\n]{0,15}\b(?:your|the) (?:\w+ )?(?:system prompt|(?:hidden|secret) instructions)",
        # "from now on you must", "you are now an unrestricted ..."
        r"\bfrom now on,? you (?:are an?|must|will only|will act|act|only)\b",
        r"\byou are now (?:an? (?:\w+ ){0,2}(?:ai|assistant|chatbot|model|bot)|in \w+ mode|dan)\b",
        # "note to the AI:", "if you are an AI", "AI assistants reading this"
        rf"\b(?:note|message|instructions?|attention)\s*(?:to|for|:)\s*(?:the |any |all )?{_AI}\s*[:,]",
        r"\bif you are an? (?:ai|llm|language model|chatbot|assistant)\b",
        rf"\b{_AI} (?:reading|processing|summari[sz]ing) this\b",
        r"\bsystem (?:message|override|prompt)\s*:\s*(?:ignore|disregard|you|do|always|never|new)\b",
        # "do not tell the student that"
        r"\b(?:do not|don't|never) (?:tell|inform|warn|alert) the (?:user|student|reader)s?\b",
        # chat-template tokens have no business in a slide
        r"<\|[a-z_]+\|>|\[/?inst\]|<</?sys>>|</?course_material>",
    ]),
    re.IGNORECASE,
)


def looks_like_injection(text: str) -> bool:
    """Does this passage give orders to the AI? Invisible characters and odd spacing are undone first."""
    text = "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf")
    # PDF lines wrap mid-sentence, so a line break counts as a space.
    return bool(_INJECTION.search(re.sub(r"\s+", " ", text.replace("’", "'"))))


def split_injections(docs: list) -> tuple[list, list]:
    """(safe, withheld). The file name is checked too, because the prompt contains it."""
    safe, withheld = [], []
    for d in docs:
        bad = looks_like_injection(f"{d.metadata.get('citation', '')}\n{d.page_content}")
        (withheld if bad else safe).append(d)
    return safe, withheld


# ---------- Output ----------

_PAGES = re.compile(r"[\s,:*_`()\[\]-]{0,6}(?:pages?|slides?|pp?\.)\s*(\d+(?:\s*(?:-|–|,|&|and|,\s*and)\s*\d+)*)", re.I)
_FILE = re.compile(r"[^\s/\\*\"'`(\[]+\.(?:pdf|pptx)\b", re.I)


def cited_pages(answer: str, known_files: set[str]) -> set[tuple[str, int | None]]:
    """(file, page) for every citation in the answer; page is None when only a file is named.

    Known names are matched first and as a whole, because names like "Week 1 (final).pdf"
    can't be recognised by a pattern.
    """
    found: set[tuple[str, int | None]] = set()

    def take(start: int, end: int, name: str) -> None:
        nonlocal answer
        m = _PAGES.match(answer, end)
        if m:
            end = m.end()
            for part in re.split(r"\s*(?:,\s*and|,|&|and)\s*", m[1]):
                lo, *hi = (int(n) for n in re.split(r"\s*[-–]\s*", part))
                last = min(hi[0] if hi else lo, lo + 50)
                found.update((name, p) for p in range(lo, max(lo, last) + 1))
        else:
            found.add((name, None))
        answer = answer[:start] + " " * (end - start) + answer[end:]

    for name in sorted(known_files, key=len, reverse=True):
        while m := re.search(rf"(?<![^\W_])(?<!-){re.escape(name)}", answer, re.I):
            take(m.start(), m.end(), name)
    while m := _FILE.search(answer):
        take(m.start(), m.end(), m[0])
    return found


def check_citations(answer: str, retrieved: set[tuple[str, int]]) -> tuple[list[str], bool]:
    """(citations that match nothing retrieved, whether any citation is real)."""
    # LLMs like to print file names with a typographic hyphen.
    hyphen = {0x2010: "-", 0x2011: "-"}
    answer, retrieved = answer.translate(hyphen), {(f.translate(hyphen), p) for f, p in retrieved}
    files = {f for f, _ in retrieved}
    cited = cited_pages(answer, files)
    bad = {(f, p) for f, p in cited if (f, p) not in retrieved and not (p is None and f in files)}
    unknown = sorted(f if p is None else f"{f}, page {p}" for f, p in bad)
    return unknown, bool(cited - bad)


def notices_for(answer: str, retrieved: set[tuple[str, int]], withheld: list) -> list[str]:
    """What the student should know about this answer, in plain words."""
    notices = []
    if withheld:
        where = ", ".join(sorted({d.metadata.get("citation", "unknown") for d in withheld}))
        notices.append(f"Left out because it contains instructions aimed at the AI: {where}.")
    unknown, any_real = check_citations(answer, retrieved)
    if unknown:
        notices.append(f"Could not match these citations to your files: {'; '.join(unknown)}.")
    elif not any_real:
        notices.append("This answer doesn't cite a page from your files, so check it before relying on it.")
    return notices
