# Prompt changelog: fmcg

Newest first. The code after each version is its fingerprint: a test fails if a released file is edited.

To release a version: add `vN.md`, add an entry here, and set it in `DEFAULT_PROMPT_VERSION` (`retell/config.py`).
To roll back quickly: set `PROMPT_VERSION=v1` and restart. The greeting rolls back too.

## v2 (`c736cb67b6a5`)

- **Date:** 2026-12-12
- **Why:** follow [PERSONA.md](../../docs/PERSONA.md). v1 used adjectives that can't be checked, such as "high-end".
- **What:** rules for length, upset and confused customers, off-topic messages and promises; says it is a virtual assistant; shorter greeting. Product and website facts removed: they belong in the knowledge base, so run it with `KB_ENABLED=1`.
- **Tested:** unit tests only. Not scored with a real model yet.

## v1 (`95d0e48aeb1d`)

- The original prompt, moved here from `retell/config.py` unchanged.
- **Note:** it works without the knowledge base, but has no rules for upset customers or promises.
