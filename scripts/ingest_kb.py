"""
Load docs/kb/<domain>/*.md into Supabase (table kb_chunks). Safe to re-run:
only new or changed sections are embedded; removed sections are deleted.

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in .env, and migration 003.

Usage:
  python scripts/ingest_kb.py --domain fmcg --dry-run      # show the plan only
  python scripts/ingest_kb.py --domain fmcg                # local model (free)
  python scripts/ingest_kb.py --domain fmcg --embedder openai
"""
import argparse
import asyncio
import os
import sys

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

import retell.config  # noqa: E402,F401  (loads .env into os.environ)
from retell.kb.embedder import get_embedder  # noqa: E402
from retell.kb.ingest import IngestError, ingest  # noqa: E402
from retell.kb.store import store_from_env  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--kb-dir", help="default: docs/kb/<domain>")
    parser.add_argument("--embedder", choices=["local", "openai"], default=None,
                        help="default: KB_EMBEDDER env, else local")
    parser.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    args = parser.parse_args()

    kb_dir = args.kb_dir or os.path.join(REPO, "docs", "kb", args.domain)
    embedder = get_embedder(args.embedder)
    try:
        store = store_from_env()
        report = await ingest(args.domain, kb_dir, embedder, store, dry_run=args.dry_run)
    except (IngestError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    prefix = "DRY RUN, nothing written: " if args.dry_run else ""
    print(f"{prefix}{args.domain} with {embedder.name}: {report}")
    for source in report.deleted_sources:
        print(f"  {'would delete' if args.dry_run else 'deleted'}: {source}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
