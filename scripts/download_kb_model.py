"""
Download the local embedding model once (BAAI/bge-small-en-v1.5, ~67 MB, ONNX)
into .cache/fastembed/. After this, the local embedder and its tests run offline.

Usage: python scripts/download_kb_model.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell.kb.embedder import MODEL_CACHE, LocalEmbedder, local_model_available  # noqa: E402

if local_model_available():
    print(f"Already downloaded in {MODEL_CACHE}")
else:
    print(f"Downloading {LocalEmbedder.MODEL} into {MODEL_CACHE} ...")
    LocalEmbedder()  # constructing it downloads the model
    print("Done." if local_model_available() else "Download did not produce the model file.")
