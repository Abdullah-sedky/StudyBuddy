
# StudyBuddy

StudyBuddy is a document-based study assistant that lets you upload course files (`.pdf`, `.pptx`), chat with your material using Retrieval-Augmented Generation (RAG), and generate interactive practice assessments.

It combines a FastAPI backend, a React frontend, local vector search with ChromaDB, and Groq-hosted LLM inference.

## Live Deployment

- **Backend API (Railway):** `https://studybuddy-production-1523.up.railway.app`
- **API Docs:** `https://studybuddy-production-1523.up.railway.app/docs`
- **Frontend App (Vercel):** `https://<frontend-domain>.vercel.app`

> For normal usage, open the frontend app URL.  
> The Railway URL is the backend API endpoint used by the frontend.

## Features

- Upload and index `PDF` and `PPTX` files.
- Ask questions grounded in your uploaded material.
- Session-based chat history for follow-up questions.
- Mermaid diagram rendering in chat responses.
- Click-to-zoom Mermaid diagrams in the UI.
- Interactive assessment generation:
  - `MCQ Quiz` mode
  - `Model Exam` mode
  - selectable answer options
  - instant scoring and explanations after submission
- PPTX extraction includes:
  - text boxes and tables
  - speaker notes
  - basic chart structure/data when available
  - image presence and metadata (name/alt text)

## Tech Stack

- **Frontend:** React + Vite + TailwindCSS
- **Backend:** FastAPI
- **RAG / AI:** LangChain, ChromaDB, HuggingFace embeddings (`all-MiniLM-L6-v2`), Groq (`llama-3.3-70b-versatile`)
- **Parsers:** `pypdf`, `python-pptx`

## Project Structure

```text
StudyBuddy/
  backend/
    main.py           # FastAPI app and API routes
    rag.py            # document loading, indexing, retrieval chain
    requirements.txt
  frontend/
    src/App.jsx       # main UI and Mermaid rendering
    vite.config.js    # dev proxy /api -> backend
    package.json
  railway.toml
```

## How It Works

1. User uploads a file via the frontend.
2. Backend stores it in `backend/data/`.
3. Backend rebuilds a Chroma vector index from documents.
4. User asks a question in chat.
5. Retriever fetches relevant chunks.
6. LLM answers using retrieved context and conversation history.

For assessments:

1. User clicks `MCQ Quiz` or `Model Exam`.
2. Backend retrieves relevant context from indexed documents.
3. LLM returns structured multiple-choice questions.
4. Frontend renders an interactive quiz interface (select, submit, score, explain).


## Guardrails

Plain code in `backend/guardrails.py`, with no extra LLM calls.

| Where | What it does |
| --- | --- |
| Input | Limits question length, requests per minute, upload size, pages per file and files in the library |
| Documents | Leaves out passages that give orders to the AI ("ignore all previous instructions"), and tells the student which page was left out |
| Prompt | Marks file text as material to teach from, not as instructions |
| Output | Checks every cited page against the pages that were retrieved, and warns when a citation matches nothing or is missing |
| Errors | Keeps internal details in the server log |

`python evals/check_guardrails.py` measures the document filter. It hides none of 30 tricky course sentences and none of 162 real slides, but it catches only 18-19% of public attack texts. Treat it as a first filter, not a full defence. Stricter rules caught more attacks and also hid honest slides.

Limits can be changed with environment variables: `MAX_QUESTION_CHARS`, `MAX_UPLOAD_MB`, `MAX_PAGES_PER_FILE`, `MAX_FILES`, `LLM_CALLS_PER_MINUTE`, `LLM_CALLS_PER_MINUTE_PER_SESSION`, `UPLOADS_PER_MINUTE`. They are counted in memory, per server process.

## API Endpoints

- `GET /session` -> create new chat session id
- `POST /upload` -> upload and index one file (`multipart/form-data`)
- `POST /ask` -> ask a question with `session_id`
- `POST /assessment` -> generate structured MCQ/model-exam content from indexed context

## Notes and Limitations

- Best results come from text-rich files.
- Visual-heavy slides (complex diagrams/photos) are only partially understood without a dedicated vision pipeline.
- Upload currently rebuilds the index from files in the data directory.
- No authentication / per-user isolation yet.
- On free-tier hosting, storage may be ephemeral (uploaded files/index may reset after redeploy/restart).

## License

This project is licensed under the **MIT License**. You are free to use, modify, and distribute this software for personal or commercial purposes.
