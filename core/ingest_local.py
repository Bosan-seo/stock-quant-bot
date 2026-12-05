r"""
Batch Local Ingestion Script for Personal Financial Knowledge Base.
Usage:
    python -m core.ingest_local "C:\path\to\folder" [--no-images]
"""
import os
import sys
import argparse

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from core.database import init_db, export_knowledge_seed, db_list_knowledge_docs
from core.rag_engine import ingest_document_bytes, rebuild_trading_playbook


def ingest_folder(folder_path: str, analyze_images: bool = True, export_seed: bool = True) -> None:
    init_db()
    if not os.path.isdir(folder_path):
        print(f"Error: Folder not found: {folder_path}")
        return

    files = sorted(os.listdir(folder_path))
    supported = [f for f in files if os.path.splitext(f)[1].lower() in (".mhtml", ".pdf", ".md", ".txt")]
    print(f"Found {len(supported)} supported files in {folder_path} (analyze_images={analyze_images})")

    for idx, fname in enumerate(supported, 1):
        fpath = os.path.join(folder_path, fname)
        with open(fpath, "rb") as f:
            raw = f.read()
        res = ingest_document_bytes(fname, raw, analyze_images=analyze_images)
        print(f"[{idx}/{len(supported)}] {fname}: {res}")

    print("\nSynthesizing Master Trading Playbook...")
    pb = rebuild_trading_playbook()
    print(f"Playbook generated ({len(pb)} chars).")

    if export_seed:
        seed_path = export_knowledge_seed()
        size_kb = os.path.getsize(seed_path) / 1024
        print(f"Exported compressed knowledge seed to {seed_path} ({size_kb:.1f} KB).")

    docs = db_list_knowledge_docs()
    print(f"\nTotal Knowledge Base Docs: {len(docs)}, Total Chunks: {sum(d.get('chunk_count', 0) for d in docs)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ingest local financial docs into Quant Bot RAG DB")
    parser.add_argument("folder", help="Path to local folder containing .mhtml/.pdf/.md/.txt files")
    parser.add_argument("--no-images", action="store_true", help="Skip Gemini Vision image analysis")
    args = parser.parse_args()
    ingest_folder(args.folder, analyze_images=not args.no_images, export_seed=True)
