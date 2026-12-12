"""
Versioned prompts: prompts/<domain>/vN.md, one file per released version.

    ---
    greeting: What the agent says first on a call
    ---
    The system prompt

Never edit a released version: add vN+1 and a changelog entry. A conversation
can then always be traced to the exact words the model was given, and rolling
back means choosing an older file.
"""
import hashlib
import os
import re
from typing import NamedTuple, Optional

PROMPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "prompts"))
_FILE = re.compile(r"v(\d+)\.md")


class Prompt(NamedTuple):
    text: str
    greeting: str


def versions(domain: str) -> list[str]:
    """["v1", "v2", ...], oldest first; empty if the domain has no prompt files."""
    folder = os.path.join(PROMPTS_DIR, domain)
    names = os.listdir(folder) if os.path.isdir(folder) else []
    return [f"v{n}" for n in sorted(int(m[1]) for m in map(_FILE.fullmatch, names) if m)]


def _read(domain: str, version: str) -> bytes:
    if version not in versions(domain):  # also keeps "../" out of the path
        raise ValueError(f"No prompt version {version!r} for {domain}. Available: {', '.join(versions(domain))}")
    with open(os.path.join(PROMPTS_DIR, domain, f"{version}.md"), "rb") as fh:
        return fh.read()


def load_prompt(domain: str, version: str) -> Prompt:
    raw = _read(domain, version).decode("utf-8").replace("\r\n", "\n")
    match = re.fullmatch(r"---\ngreeting: (.+)\n---\n(.+)", raw, re.DOTALL)
    if not match or "\n" in match[1]:
        raise ValueError(f"prompts/{domain}/{version}.md must start with --- / greeting: ... / ---")
    return Prompt(text=match[2].strip(), greeting=match[1].strip())


def prompt_hash(domain: str, version: str, raw: Optional[bytes] = None) -> str:
    """Short fingerprint for the changelog. Line endings don't count: git changes them on Windows."""
    raw = _read(domain, version) if raw is None else raw
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()[:12]
