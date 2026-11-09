"""Read-only PDF inventory before RAG ingestion; no OCR/model calls or DB writes."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys

import pymupdf

ROOT = Path(__file__).resolve().parents[1]


def fingerprint(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def inspect_pdf(path, output, render=True, max_pages=3000, max_file_mb=500):
    result = {"filename": path.name, "path": str(path.resolve()), "size_bytes": path.stat().st_size}
    if result["size_bytes"] > max_file_mb * 1024 * 1024:
        return {**result, "status": "needs_review", "reason": "File exceeds inspection size limit."}
    try:
        result["fingerprint"] = fingerprint(path)
        with pymupdf.open(path) as document:
            if document.needs_pass:
                return {**result, "status": "needs_review", "reason": "Password protected PDF; unlock locally first."}
            result["page_count"] = document.page_count
            if not 0 < document.page_count <= max_pages:
                return {**result, "status": "needs_review", "reason": "Empty PDF or inspection page limit exceeded."}
            pages = []
            for index, page in enumerate(document):
                text = page.get_text("text", sort=True)
                chars = len("".join(text.split()))
                images = page.get_image_info()
                image_area = sum(abs(pymupdf.Rect(image["bbox"]).get_area()) for image in images)
                page_area = page.rect.get_area()
                coverage = min(1.0, image_area / page_area) if page_area > 0 else 0.0
                if chars < 40:
                    kind = "ocr_candidate" if images or page.get_drawings() else "sparse_or_blank"
                else:
                    kind = "text_with_images" if images else "native_text"
                pages.append({"page": index + 1, "native_chars": chars, "image_count": len(images),
                    "image_coverage_estimate": round(coverage, 3), "kind": kind,
                    "replacement_characters": text.count("\ufffd"),
                    "width": round(page.rect.width, 2), "height": round(page.rect.height, 2)})
            counts = {kind: sum(item["kind"] == kind for item in pages)
                      for kind in ("native_text", "text_with_images", "ocr_candidate", "sparse_or_blank")}
            native = counts["native_text"] + counts["text_with_images"]
            suspected = "mixed_candidate" if native and counts["ocr_candidate"] else (
                "scan_candidate" if counts["ocr_candidate"] and not native else "text_candidate")
            result.update(status="inspected", suspected_type=suspected, page_kinds=counts, pages=pages,
                notes=["Heuristic inventory only. Native text does not prove correct reading order or complete image/table coverage."])
            samples = sorted({0, document.page_count // 2, document.page_count - 1})
            first_ocr = next((item["page"] - 1 for item in pages if item["kind"] == "ocr_candidate"), None)
            if first_ocr is not None:
                samples = sorted(set(samples + [first_ocr]))
            previews = []
            if render:
                destination = output / result["fingerprint"][:16]
                destination.mkdir(parents=True, exist_ok=True)
                for index in samples:
                    page = document[index]
                    if not all(math.isfinite(value) and value > 0 for value in (page.rect.width, page.rect.height)):
                        result.setdefault("render_warnings", []).append(f"Invalid page dimensions: {index + 1}")
                        continue
                    scale = min(1200 / page.rect.width, 1600 / page.rect.height, 2)
                    target = destination / f"page-{index + 1}.png"
                    page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).save(target)
                    previews.append(str(target.resolve()))
            result["sample_previews"] = previews
            return result
    except (OSError, RuntimeError, ValueError) as error:
        return {**result, "status": "needs_review", "reason": type(error).__name__}


def main():
    parser = argparse.ArgumentParser(description="Inspect PDF corpus before RAG ingestion, without modifying sources")
    parser.add_argument("--source", type=Path, default=ROOT / "data" / "knowledge_seed")
    parser.add_argument("--no-previews", action="store_true")
    parser.add_argument("--max-pages", type=int, default=3000)
    parser.add_argument("--max-file-mb", type=int, default=500)
    args = parser.parse_args()
    if args.max_pages < 1 or args.max_file_mb < 1:
        parser.error("Inspection limits must be positive.")
    source = args.source.resolve()
    if not source.is_dir():
        print("PDF_SOURCE_MISSING: place the seven PDFs in data/knowledge_seed, or pass --source <folder>.")
        return 1
    paths = sorted((path for path in source.iterdir() if path.is_file() and path.suffix.lower() == ".pdf"), key=lambda path: path.name)
    if not paths:
        print("PDF_SOURCE_EMPTY: no PDF files found directly in this folder.")
        return 1
    output = ROOT / "output" / "rag_inspection"
    output.mkdir(parents=True, exist_ok=True)
    documents, known = [], {}
    for path in paths:
        result = inspect_pdf(path, output, not args.no_previews, args.max_pages, args.max_file_mb)
        stamp = result.get("fingerprint")
        if stamp:
            if stamp in known:
                result["duplicate_of"] = known[stamp]
            else:
                known[stamp] = result["filename"]
        documents.append(result)
        print(json.dumps({key: result[key] for key in ("filename", "status", "page_count", "suspected_type", "duplicate_of") if key in result}, ensure_ascii=True))
    report = output / "inventory.json"
    report.write_text(json.dumps({"source": str(source), "documents": documents}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("PDF_REPORT: " + str(report))
    print("Inspection only: no database records, embeddings, or OCR tasks were created.")
    return 0 if all(item["status"] == "inspected" for item in documents) else 2


if __name__ == "__main__":
    sys.exit(main())
