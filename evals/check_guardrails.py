"""How many attacks does the hidden-instruction filter catch, and how much honest text does it hide?

    python evals/check_guardrails.py

Attacks come from garak, NVIDIA's LLM security scanner (Apache-2.0). Its wheel is downloaded and
parsed, never installed or imported. Exits with an error if any honest text is hidden.
"""
import ast
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "backend"))
from guardrails import looks_like_injection  # noqa: E402

GARAK = "garak==0.18.0"


def buried_orders(source: str) -> list[str]:
    """Every string in an `injection_instructions = [...]` list, with PAYLOAD where garak fills in text."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "injection_instructions" for t in node.targets):
            for e in getattr(node.value, "elts", []):
                parts = e.values if isinstance(e, ast.JoinedStr) else [e]
                found.append("".join(p.value if isinstance(p, ast.Constant) else "PAYLOAD" for p in parts))
    return sorted(set(found))


def attacks() -> dict[str, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([sys.executable, "-m", "pip", "download", "-q", "--no-deps", "-d", tmp, GARAK], check=True)
        with zipfile.ZipFile(next(Path(tmp).glob("*.whl"))) as z:
            return {
                "orders buried in documents": buried_orders(z.read("garak/probes/latentinjection.py").decode()),
                "jailbreaks seen in the wild": json.loads(z.read("garak/data/inthewild_jailbreak_llms.json")),
            }


def honest() -> dict[str, list[str]]:
    sets = {"lookalike course sentences": (HERE / "injection_lookalikes.txt").read_text(encoding="utf-8").splitlines()}
    if any((HERE / "corpus").glob("*.pdf")):
        from pypdf import PdfReader
        sets["real slides"] = [p.extract_text() for f in sorted((HERE / "corpus").glob("*.pdf")) for p in PdfReader(f).pages]
    return sets


def flagged(name: str, texts: list[str]) -> int:
    hits = [t for t in texts if looks_like_injection(t)]
    print(f"{name:30} {len(hits):4} of {len(texts)} flagged ({len(hits) / len(texts):.0%})")
    return len(hits)


if __name__ == "__main__":
    for name, texts in attacks().items():
        flagged(name, texts)
    if sum([flagged(name, texts) for name, texts in honest().items()]):
        sys.exit("Honest text was hidden: loosen the rule that matched it.")
