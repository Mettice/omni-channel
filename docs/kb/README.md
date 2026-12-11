# Knowledge base

The documents the bot retrieves answers from (retrieval with citations, code in `retell/kb/`).
One folder per domain; `scripts/ingest_kb.py` chunks and embeds them.

## ⚠️ Sample content

**Everything in `fmcg/` is invented** for a fictional demo company: prices, times, codes, addresses and policies. It exists so retrieval and its evals have ground truth. Replace it with real documents before using the bot for a real business.

## Writing documents that retrieve well

- One topic per file, and one question per `##` section. The chunker makes one chunk per section, and the heading path becomes part of the chunk.
- Put the answer in the section itself. Don't write "see above".
- Use the words customers use ("how long does delivery take"), not only internal terms.
- Keep sections under ~300 words. Longer ones get split.
