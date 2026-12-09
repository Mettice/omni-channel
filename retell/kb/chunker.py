"""
Split markdown documents into chunks for retrieval.

Rules (design 3, section 2):
- One chunk per heading section. A section's text excludes its subsections,
  so each chunk answers one thing.
- Each chunk's content starts with its heading path ("Shipping › Sea freight"),
  so the embedding knows the context even when the body doesn't repeat it.
- Sections longer than max_words are split at paragraph boundaries; a single
  paragraph that is still too long is cut into word windows that overlap,
  so a sentence cut in half still appears whole in one of the chunks.
- Every chunk gets a citation source "file.md#anchor" (GitHub-style anchors).

Sizes are counted in words, not model tokens: no tokenizer dependency, and
English text is roughly 1.3 tokens per word, so 300 words ≈ 400 tokens.
"""
import hashlib
import os
import re
from dataclasses import dataclass

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_FENCE = ("```", "~~~")


@dataclass(frozen=True)
class Chunk:
    source: str        # "shipping.md#sea-freight": what the bot cites
    title: str         # "Shipping › Sea freight"
    chunk_index: int   # order within the file
    content: str       # title + "\n\n" + body: this is what gets embedded
    content_hash: str  # sha256 of content: re-embed only when it changes


def _slug(heading: str) -> str:
    """GitHub-style anchor: lowercase, drop punctuation, spaces to hyphens."""
    slug = re.sub(r"[^\w\s-]", "", heading.lower(), flags=re.UNICODE)
    return re.sub(r"\s", "-", slug.strip())


def _sections(text: str) -> list[tuple[list[str], str]]:
    """[(heading path, body text)] in document order. Ignores '#' inside code fences."""
    sections, path, body, in_fence = [], [], [], False

    def flush():
        sections.append(([title for _, title in path], "\n".join(body).strip()))

    for line in text.splitlines():
        if line.lstrip().startswith(_FENCE):
            in_fence = not in_fence
            body.append(line)
            continue
        match = None if in_fence else _HEADING.match(line)
        if match:
            flush()
            body = []
            level = len(match.group(1))
            path = [p for p in path if p[0] < level] + [(level, match.group(2).strip())]
        else:
            body.append(line)
    flush()
    return sections


def _split(body: str, max_words: int, overlap_words: int) -> list[str]:
    """Pack paragraphs into pieces of at most max_words; window very long paragraphs."""
    pieces, current, current_words = [], [], 0

    def flush():
        nonlocal current, current_words
        if current:
            pieces.append("\n\n".join(current))
        current, current_words = [], 0

    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if not para:
            continue
        n = len(para.split())
        if n > max_words:
            flush()
            words = para.split()
            step = max_words - overlap_words
            start = 0
            while True:
                pieces.append(" ".join(words[start:start + max_words]))
                if start + max_words >= len(words):
                    break
                start += step
        elif current_words + n > max_words:
            flush()
            current, current_words = [para], n
        else:
            current.append(para)
            current_words += n
    flush()
    return pieces


def chunk_markdown(text: str, source_file: str, max_words: int = 300,
                   overlap_words: int = 40) -> list[Chunk]:
    """Chunk one markdown document. source_file is used in citations ("shipping.md")."""
    if not 0 <= overlap_words < max_words:
        raise ValueError("overlap_words must be >= 0 and smaller than max_words")

    chunks, seen_anchors = [], {}
    for path, body in _sections(_COMMENT.sub("", text)):
        if not body:
            continue
        if path:
            anchor = _slug(path[-1])
            count = seen_anchors.get(anchor, 0)
            seen_anchors[anchor] = count + 1
            base = f"{source_file}#{anchor}" + (f"-{count}" if count else "")
            title = " › ".join(path)
        else:  # text before the first heading
            base, title = source_file, os.path.splitext(os.path.basename(source_file))[0]

        for i, piece in enumerate(_split(body, max_words, overlap_words)):
            if i == 0:
                source = base
            else:
                source = f"{base}-part-{i + 1}" if "#" in base else f"{base}#part-{i + 1}"
            content = f"{title}\n\n{piece}"
            chunks.append(Chunk(
                source=source,
                title=title,
                chunk_index=len(chunks),
                content=content,
                content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            ))
    return chunks
