"""End-to-end tests through the HTTP API. Only the LLM and the embedding model are faked,
so they need no API key, no network and no model download."""
import io
import os
import sys
import threading

import pytest
from fastapi.testclient import TestClient
from langchain_core.embeddings import DeterministicFakeEmbedding
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches
from PIL import Image


def make_pdf(*pages: str) -> bytes:
    """Smallest valid PDF with one line of text per page."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objs = [
        "<</Type/Catalog/Pages 2 0 R>>",
        f"<</Type/Pages/Kids[{kids}]/Count {len(pages)}>>",
        "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 50 700 Td ({text}) Tj ET"
        objs.append(
            f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents {5 + 2 * i} 0 R"
            "/Resources<</Font<</F1 3 0 R>>>>>>"
        )
        objs.append(f"<</Length {len(stream)}>>stream\n{stream}\nendstream")
    out, offsets = b"%PDF-1.4\n", []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj{body}endobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010} 00000 n \n".encode() for o in offsets)
    out += f"trailer<</Size {len(objs) + 1}/Root 1 0 R>>\nstartxref\n{xref}\n%%EOF".encode()
    return out


def make_pptx() -> bytes:
    prs = Presentation()
    for title in ("First slide", "Second slide"):
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        slide.shapes.title.text = title
    data = CategoryChartData()
    data.categories = ["Q1", "Q2"]
    data.add_series("Revenue", (3, 7))
    slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, Inches(4), Inches(3), data)
    img = io.BytesIO()
    Image.new("RGB", (9, 9)).save(img, "PNG")
    img.seek(0)
    slide.shapes.add_picture(img, 0, 0)._element.nvPicPr.cNvPr.set("descr", "krebs cycle")
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


class RecordingLLM(FakeListChatModel):
    seen: list = []

    def _call(self, messages, *args, **kwargs):
        self.seen.append(messages)
        return super()._call(messages, *args, **kwargs)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.syspath_prepend(os.path.dirname(os.path.dirname(__file__)))
    for name in ("rag", "main"):
        sys.modules.pop(name, None)
    import rag

    monkeypatch.setattr(rag, "HuggingFaceEmbeddings", lambda **_: DeterministicFakeEmbedding(size=32))
    monkeypatch.setattr(rag, "llm", RecordingLLM(responses=["stub answer"], seen=[]))
    import main

    client = TestClient(main.app, raise_server_exceptions=False)
    client.rag, client.main = rag, main
    return client


def upload(app, name, content):
    return app.post("/upload", files={"file": (name, content)})


def ask(app, question):
    return app.post("/ask", json={"question": question, "session_id": "s"})


def test_ask_returns_answer_and_cites_page(app):
    assert upload(app, "a.pdf", make_pdf("page one", "page two")).status_code == 200
    r = ask(app, "hi")
    assert (r.status_code, r.json()["answer"]) == (200, "stub answer")
    assert "Source: a.pdf, page 2\nContent: page two" in app.rag.llm.seen[0][0].content


def test_second_question_sees_first(app):
    upload(app, "a.pdf", make_pdf("text"))
    ask(app, "first question")
    ask(app, "second question")
    assert [m.content for m in app.rag.llm.seen[1][1:]] == [
        "first question", "stub answer", "second question",
    ]


def test_bad_upload_is_rejected_and_old_index_still_answers(app):
    upload(app, "a.pdf", make_pdf("text"))
    assert upload(app, "bad.pdf", b"not a pdf").status_code == 422
    assert upload(app, "empty.pdf", make_pdf("")).status_code == 422
    assert ask(app, "hi").status_code == 200
    assert upload(app, "b.pdf", make_pdf("more")).status_code == 200
    assert sorted(os.listdir("data")) == ["a.pdf", "b.pdf"]


def test_unreadable_file_on_disk_does_not_hide_the_others(app):
    upload(app, "a.pdf", make_pdf("text"))
    with open("data/bad.pdf", "wb") as f:
        f.write(b"junk")
    assert {os.path.basename(d.metadata["source"]) for d in app.rag.load_folder("data")} == {"a.pdf"}


def test_old_index_answers_while_new_one_builds(app, monkeypatch):
    upload(app, "a.pdf", make_pdf("text"))
    building, finish = threading.Event(), threading.Event()
    real = app.main.create_study_brain

    def slow(*args, **kwargs):
        building.set()
        finish.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(app.main, "create_study_brain", slow)
    t = threading.Thread(target=upload, args=(app, "b.pdf", make_pdf("more")))
    t.start()
    assert building.wait(10)
    status = ask(app, "hi").status_code
    finish.set()
    t.join()
    assert status == 200
    assert ask(app, "hi").status_code == 200


@pytest.mark.parametrize("name", ["../evil.pdf", "..\\evil.pdf", "/tmp/evil.pdf"])
def test_upload_cannot_leave_data_folder(app, name):
    assert upload(app, name, make_pdf("text")).status_code == 200
    assert os.listdir("data") == ["evil.pdf"]
    assert not os.path.exists("evil.pdf")


def test_pptx_keeps_slide_numbers_chart_values_and_alt_text(app):
    with open("t.pptx", "wb") as f:
        f.write(make_pptx())
    docs = app.rag.load_file("t.pptx")
    assert [d.metadata["citation"] for d in docs] == ["t.pptx, slide 1", "t.pptx, slide 2"]
    assert "Series 'Revenue': Q1=3.0, Q2=7.0" in docs[1].page_content
    assert "description=krebs cycle" in docs[1].page_content


def test_index_from_older_version_is_rebuilt(app):
    os.mkdir("data")
    with open("data/a.pdf", "wb") as f:
        f.write(make_pdf("text"))
    from langchain_chroma import Chroma
    Chroma.from_texts(["old"], DeterministicFakeEmbedding(size=32),
                      metadatas=[{"source": "a.pdf"}], persist_directory="db")
    for _ in range(2):  # rebuilt once, then loaded as is
        got = app.rag.create_study_brain("data", "db").invoke("x")
        assert [d.page_content.strip() for d in got] == ["text"]


def test_quiz_never_guesses_an_answer_key(app):
    upload(app, "a.pdf", make_pdf("text"))

    def quiz(*keys):
        qs = ",".join(
            '{"question":"q","options":["a","b","c","d"],"correct_index":%s,"explanation":"e"}' % k
            for k in keys
        )
        app.rag.llm.responses, app.rag.llm.i = ['{"questions":[%s]}' % qs], 0
        return app.post("/assessment", json={"session_id": "s", "kind": "mcq"})

    r = quiz("2", '"3"', "1", "9", "null")
    assert [q["correct_index"] for q in r.json()["questions"]] == [2, 3, 1]
    assert quiz("9", "null", '"B"').status_code == 500
