"""
Versioned prompts (prompts/<domain>/vN.md).

- A version is never edited after release: the changelog records its hash.
- The default version is in code (reviewed); PROMPT_VERSION overrides it for a
  quick rollback. A version that doesn't exist stops the server at startup.

Run: python -m unittest discover -s tests
"""
import os
import subprocess
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from retell import config  # noqa: E402
from retell.prompts import PROMPTS_DIR, load_prompt, prompt_hash, versions  # noqa: E402


def start(**env):
    """What a fresh server process would use, with these settings."""
    code = ("from retell import config; print(config.PROMPT_VERSIONS['fmcg']); print(config.get_greeting()); "
            "print(config.get_system_prompt()[:40])")
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8", "PROMPT_VERSION": "", "DOMAIN": "fmcg", **env})


class PromptFilesTest(unittest.TestCase):
    def test_every_version_loads_and_is_in_the_changelog_unchanged(self):
        for domain in os.listdir(PROMPTS_DIR):
            if not os.path.isdir(os.path.join(PROMPTS_DIR, domain)):
                continue
            with open(os.path.join(PROMPTS_DIR, domain, "CHANGELOG.md"), encoding="utf-8") as fh:
                changelog = fh.read()
            self.assertTrue(versions(domain))
            for version in versions(domain):
                with self.subTest(domain=domain, version=version):
                    prompt = load_prompt(domain, version)
                    self.assertTrue(prompt.text and prompt.greeting)
                    # Fails if a released version was edited: add a new version instead
                    self.assertIn(f"## {version} (`{prompt_hash(domain, version)}`)", changelog)

    def test_bad_versions_are_refused(self):
        for version in ("v99", "2", "../fmcg/v1", "", "V1"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                load_prompt("fmcg", version)

    def test_the_hash_ignores_windows_line_endings(self):
        self.assertEqual(prompt_hash("fmcg", "v1", b"a\r\nb"), prompt_hash("fmcg", "v1", b"a\nb"))


class ChoosingAVersionTest(unittest.TestCase):
    def test_default_is_the_latest(self):
        self.assertEqual(config.DEFAULT_PROMPT_VERSION["fmcg"], versions("fmcg")[-1])

    def test_rollback_changes_prompt_and_greeting_together(self):
        new, old = start().stdout.splitlines(), start(PROMPT_VERSION="v1").stdout.splitlines()
        self.assertEqual((new[-3], old[-3]), ("v2", "v1"))
        self.assertIn("virtual assistant", new[-2])
        self.assertIn("global FMCG", old[-2])
        self.assertNotEqual(new[-1], old[-1])

    def test_unknown_version_stops_the_server(self):
        result = start(PROMPT_VERSION="v99")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("v99", result.stderr)
        self.assertIn("v1, v2", result.stderr)  # says what exists

    def test_setting_is_ignored_by_domains_without_prompt_files(self):
        self.assertEqual(start(DOMAIN="ecommerce", PROMPT_VERSION="v99").returncode, 0)


if __name__ == "__main__":
    unittest.main()
