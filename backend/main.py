import logging
import os
import threading
import uuid
from contextlib import contextmanager
import shutil
import tempfile
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from groq import RateLimitError
from pydantic import BaseModel
import guardrails
from guardrails import GuardrailError, RateLimiter, check_text
from rag import build_chain, create_study_brain, generate_assessment, invoke_chain, load_file, release_store

log = logging.getLogger("studybuddy")
app = FastAPI()

llm_limit = RateLimiter(guardrails.LLM_CALLS_PER_MINUTE, guardrails.LLM_CALLS_PER_MINUTE_PER_SESSION)
upload_limit = RateLimiter(guardrails.UPLOADS_PER_MINUTE)


@app.exception_handler(GuardrailError)
def refuse(_, error: GuardrailError):
    return JSONResponse(status_code=error.status, content={"detail": error.message})


# The details go to the server log only: Groq's errors name the account, others show file paths.
@app.exception_handler(RateLimitError)
def llm_busy(_, error: RateLimitError):
    log.warning("Groq rate limit: %s", error)
    return JSONResponse(status_code=503, content={"detail": "The AI service is busy. Please try again in a minute."})


@contextmanager
def hide_errors(message: str):
    """Log an unexpected error and show `message` instead. (A handler for Exception would run
    outside the CORS middleware, so the browser would report "could not reach the server".)"""
    try:
        yield
    except (HTTPException, GuardrailError, RateLimitError):
        raise
    except Exception:
        log.exception(message)
        raise HTTPException(status_code=500, detail=message)

DEFAULT_ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:5174",
    "https://study-buddy-five-gamma.vercel.app"
]


def _allowed_origins_from_env() -> list[str]:
    raw = os.getenv("CORS_ORIGINS", "").strip()
    if not raw:
        return DEFAULT_ALLOWED_ORIGINS
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    return origins or DEFAULT_ALLOWED_ORIGINS


ALLOWED_ORIGINS = _allowed_origins_from_env()

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

CHROMA_RUNS_DIR = "./chroma_runs"
ACTIVE_CHROMA_FILE = os.path.join(CHROMA_RUNS_DIR, "active.txt")


def _read_active_persist_dir() -> str | None:
    if not os.path.isfile(ACTIVE_CHROMA_FILE):
        return None
    try:
        with open(ACTIVE_CHROMA_FILE, encoding="utf-8") as f:
            path = f.read().strip()
        if path and os.path.isdir(path) and os.listdir(path):
            return path
    except OSError:
        pass
    return None


def _startup_persist_dir() -> str:
    """Prefer last good versioned store; fall back to legacy ./chroma_db."""
    active = _read_active_persist_dir()
    if active:
        return active
    legacy = "./chroma_db"
    if os.path.isdir(legacy) and os.listdir(legacy):
        return legacy
    return legacy


def _prune_stale_chroma_runs(keep_dir: str | None) -> None:
    """Remove old chroma_runs/* folders (nothing should hold them at process start)."""
    if not os.path.isdir(CHROMA_RUNS_DIR):
        return
    keep_abs = os.path.abspath(keep_dir) if keep_dir else None
    for name in os.listdir(CHROMA_RUNS_DIR):
        if name == "active.txt":
            continue
        full = os.path.join(CHROMA_RUNS_DIR, name)
        if not os.path.isdir(full):
            continue
        if keep_abs and os.path.abspath(full) == keep_abs:
            continue
        try:
            shutil.rmtree(full)
        except OSError as e:
            print(f"Could not remove stale index {full}: {e}")


def _persist_dir_for_new_index() -> str:
    os.makedirs(CHROMA_RUNS_DIR, exist_ok=True)
    new_dir = os.path.join(CHROMA_RUNS_DIR, uuid.uuid4().hex)
    os.makedirs(new_dir, exist_ok=True)
    return new_dir


def _write_active_persist_dir(path: str) -> None:
    os.makedirs(CHROMA_RUNS_DIR, exist_ok=True)
    with open(ACTIVE_CHROMA_FILE, "w", encoding="utf-8") as f:
        f.write(path)


# ---------- Startup ----------

_persist = _startup_persist_dir()
_prune_stale_chroma_runs(_persist if os.path.isdir(_persist) and os.listdir(_persist) else None)

try:
    print("Loading existing vector store on startup...")
    retriever = create_study_brain("./data", persist_dir=_persist)
    chain = build_chain(retriever)
    print("Chain ready.")
except ValueError:
    print("No documents found on startup. Waiting for upload.")
    retriever = None
    chain = None

# ---------- Request Models ----------

class AskRequest(BaseModel):
    question: str
    session_id: str

class AskResponse(BaseModel):
    answer: str
    session_id: str
    notices: list[str] = []


class AssessmentRequest(BaseModel):
    session_id: str
    kind: str = "mcq"
    num_questions: int = 8
    topic: str = ""

# ---------- Endpoints ----------

@app.get("/session")
def new_session():
    return {"session_id": str(uuid.uuid4())}


@app.post("/ask", response_model=AskResponse)
def ask(request: AskRequest):
    if chain is None:
        raise HTTPException(
            status_code=400,
            detail="No documents uploaded yet. Please upload a file first."
        )
    question = check_text(request.question)
    llm_limit.check(request.session_id)
    with hide_errors("Could not answer this time. Please try again."):
        answer, notices = invoke_chain(chain, question, request.session_id)
    return AskResponse(answer=answer, session_id=request.session_id, notices=notices)


upload_lock = threading.Lock()


# Plain `def`, so FastAPI runs the slow parts in a worker thread. As `async def` they
# blocked the event loop, freezing the API for everyone while one request ran.
@app.post("/upload")
def upload_file(file: UploadFile = File(...)):
    global chain, retriever

    # Keep only the file name: "../x.pdf" must not be able to leave ./data.
    name = os.path.basename((file.filename or "").replace("\\", "/"))
    ext = os.path.splitext(name)[1].lower()
    if ext not in [".pdf", ".pptx"]:
        raise HTTPException(status_code=400, detail="Only PDF and PPTX files are allowed.")
    guardrails.check_upload_size(file.size or 0)
    upload_limit.check()

    os.makedirs("./data", exist_ok=True)
    with upload_lock, tempfile.TemporaryDirectory() as tmp:
        # Check the file before it joins ./data, so a bad one can't break later uploads.
        tmp_path = os.path.join(tmp, name)
        with open(tmp_path, "wb") as f:
            shutil.copyfileobj(file.file, f)
        guardrails.check_unzipped_size(tmp_path)
        try:
            pages = len(load_file(tmp_path))
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        if pages > guardrails.MAX_PAGES_PER_FILE:
            raise GuardrailError(413, f"{name} has {pages} pages (limit: {guardrails.MAX_PAGES_PER_FILE}).")
        library = [f for f in os.listdir("./data") if f.lower().endswith((".pdf", ".pptx"))]
        if name not in library and len(library) >= guardrails.MAX_FILES:
            raise GuardrailError(409, f"The library is full (limit: {guardrails.MAX_FILES} files).")
        shutil.move(tmp_path, os.path.join("./data", name))

        new_persist = _persist_dir_for_new_index()
        with hide_errors(f"Could not index {name}. Please try again."):
            new_retriever = create_study_brain("./data", persist_dir=new_persist)
            new_chain = build_chain(new_retriever)
        # Swap only once the new index works; the old one answers until then.
        old = retriever
        retriever, chain = new_retriever, new_chain
        if old is not None:
            release_store(old.vectorstore)
        _write_active_persist_dir(new_persist)

    return {"message": f"{name} uploaded and indexed successfully."}


@app.post("/assessment")
def create_assessment(request: AssessmentRequest):
    if chain is None or retriever is None:
        raise HTTPException(
            status_code=400,
            detail="No documents uploaded yet. Please upload a file first."
        )
    kind = request.kind.lower().strip()
    if kind not in ["mcq", "exam"]:
        raise HTTPException(status_code=400, detail="kind must be 'mcq' or 'exam'")

    topic = check_text(request.topic, "topic", required=False)
    llm_limit.check(request.session_id)
    with hide_errors("Could not make a quiz this time. Please try again."):
        payload = generate_assessment(
            retriever,
            assessment_type=kind,
            num_questions=request.num_questions,
            topic=topic,
        )
    payload["session_id"] = request.session_id
    return payload
