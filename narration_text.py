"""Prepare source Markdown for synthesis and the Android reference corpus."""

from dataclasses import dataclass
import re


OPENAI_CHUNK_LIMIT = 3600   # OpenAI input ceiling per request
KOKORO_CHUNK_LIMIT = 1000   # Bound memory and latency for the local model.


@dataclass
class NarrationText:
    cleaned: str
    chunks: list[str]
    words: int


def prepare_narration_text(markdown: str, limit: int) -> NarrationText:
    """Group cleaned paragraphs up to the target, keeping long sentences intact."""
    cleaned = _clean_markdown(markdown)
    return NarrationText(cleaned, _chunk(cleaned, limit), len(cleaned.split()))


def _clean_markdown(md):
    out = []
    for raw in md.split("\n"):
        line = raw.rstrip()
        if re.match(r"^\s*(---+|```)\s*$", line):
            out.append("")
            continue
        if line.lstrip().startswith("|"):
            if re.match(r"^\s*\|[\s\|:\-]+\|?\s*$", line):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|") if c.strip()]
            line = ". ".join(cells)
        for _ in range(3):
            line = re.sub(r"\[([^\]]*)\]\((?:[^)]*)\)", r"\1", line)
        line = re.sub(r"https?://\S+", "", line)
        line = re.sub(r"^\s{0,3}#{1,6}\s*", "", line)
        line = re.sub(r"^\s*>\s?", "", line)
        line = re.sub(r"^\s*[-*]\s+", "", line)
        line = line.replace("`", "").replace("**", "").replace("__", "")
        line = re.sub(r"(?<!\w)[*_](?=\w)", "", line)
        line = re.sub(r"(?<=\w)[*_](?!\w)", "", line)
        line = line.replace("*", "")
        out.append(line)
    text = "\n".join(out)
    text = re.sub(r"[①-⑨]", lambda m: " item " + str(ord(m.group()) - 0x245F), text)
    text = re.sub(r"\b([\w-]+)\.md\b", r"\1", text)
    text = text.replace("§", "section ").replace("→", " to ").replace("↔", " and ")
    text = text.replace("≤", "at most ").replace("≥", "at least ")
    text = text.replace("×", " times ").replace("%", " percent")
    text = text.replace("·", ". ").replace("&middot;", ". ").replace("&nbsp;", " ")
    text = text.replace("&amp;", "and").replace("&emsp;", " ")
    text = re.sub(r"(\d)\s*[–—\-]\s*(\d)", r"\1 to \2", text)
    text = text.replace("—", ", ").replace("–", ", ")
    text = re.sub(r"(\d)K\b", r"\1 thousand", text)
    text = re.sub(r"\$\s?(\d[\d,\.]*)", r"\1 dollars", text)
    text = re.sub(r"(\d)\+", r"\1 plus", text)
    for pat, val in {r"\bADRs\b": "architecture decision records",
                     r"\bADR\b": "architecture decision record",
                     r"\bhr/wk\b": "hours per week", r"\bK8s\b": "Kubernetes",
                     r"\bIaC\b": "infrastructure as code", r"\bJDs\b": "job descriptions",
                     r"\bJD\b": "job description", r"\bPR #148\b": "pull request 148"}.items():
        text = re.sub(pat, val, text)
    fixed = []
    for ln in text.split("\n"):
        s = ln.strip()
        if s and not re.search(r"[.!?:;,]$", s) and len(s) < 120:
            s += "."
        fixed.append(s)
    text = re.sub(r"[ \t]+", " ", "\n".join(fixed))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _chunk(text, limit):
    chunks, buf = [], ""
    for p in [p.strip() for p in text.split("\n\n") if p.strip()]:
        parts = re.split(r"(?<=[.!?])\s+", p) if len(p) > limit else [p]
        for part in parts:
            add = ("\n\n" if buf else "") + part
            if len(buf) + len(add) > limit and buf:
                chunks.append(buf)
                buf = part
            else:
                buf += add
    if buf:
        chunks.append(buf)
    return chunks
