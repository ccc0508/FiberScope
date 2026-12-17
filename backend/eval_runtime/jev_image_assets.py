"""Normalize and attach verified PDF/figure PNG assets for multimodal Jev Decisions requests."""
from __future__ import annotations

import base64
from hashlib import sha256
from pathlib import Path
from typing import Iterable

# Empirically verified against OpenRouter /api/alpha/decisions (typesafe/jev-1.14):
# sides <= 256 or >= 1600 return HTTP 400 "Invalid image dimensions.", while 300..1500 succeed.
MIN_IMAGE_SIDE = 320
MAX_IMAGE_SIDE = 1440
MAX_ASSETS_PER_REQUEST = 8
ALLOWED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def normalize_image_png(raw_bytes: bytes) -> bytes:
    """Return an RGB PNG whose width and height both lie within [MIN_IMAGE_SIDE, MAX_IMAGE_SIDE]."""
    import fitz

    pix = fitz.Pixmap(raw_bytes)
    w, h = pix.width, pix.height
    if w <= 0 or h <= 0:
        raise ValueError("Image has empty dimensions")

    if max(w, h) > MAX_IMAGE_SIDE:
        scale = MAX_IMAGE_SIDE / max(w, h)
    elif min(w, h) < MIN_IMAGE_SIDE:
        scale = min(MIN_IMAGE_SIDE / min(w, h), MAX_IMAGE_SIDE / max(w, h))
    else:
        scale = 1.0

    tw = max(1, min(MAX_IMAGE_SIDE, round(w * scale)))
    th = max(1, min(MAX_IMAGE_SIDE, round(h * scale)))
    cw = max(tw, MIN_IMAGE_SIDE)
    ch = max(th, MIN_IMAGE_SIDE)

    if (
        scale == 1.0
        and cw == w
        and ch == h
        and not pix.alpha
        and pix.n == 3
        and raw_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    ):
        return raw_bytes

    with fitz.open() as out:
        page = out.new_page(width=cw, height=ch)
        ox = (cw - tw) / 2.0
        oy = (ch - th) / 2.0
        page.insert_image(fitz.Rect(ox, oy, ox + tw, oy + th), stream=raw_bytes)
        return page.get_pixmap(dpi=72, alpha=False).tobytes("png")


def encode_png_asset(raw_bytes: bytes) -> dict[str, str]:
    normalized = normalize_image_png(raw_bytes)
    return {
        "format": "png",
        "data_base64": base64.b64encode(normalized).decode("ascii"),
    }


def resolve_visual_asset_path(library: Path | None, asset: dict) -> Path | None:
    if library is None or not isinstance(asset, dict):
        return None
    rel = asset.get("image_path")
    if not isinstance(rel, str) or not rel.strip():
        return None
    root = (library / "visual-assets").resolve()
    candidate = (library / rel.replace("\\", "/")).resolve()
    if not candidate.is_relative_to(root):
        return None
    if candidate.suffix.lower() not in ALLOWED_IMAGE_SUFFIXES or not candidate.is_file():
        return None
    return candidate


def load_visual_asset(library: Path | None, asset: dict) -> tuple[Path, str, dict[str, str]] | None:
    path = resolve_visual_asset_path(library, asset)
    if path is None:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    actual_sha = sha256(raw).hexdigest()
    expected_sha = asset.get("sha256")
    if isinstance(expected_sha, str) and expected_sha and actual_sha != expected_sha:
        return None
    try:
        return path, actual_sha, encode_png_asset(raw)
    except Exception:
        return None


def render_reference_pdf_pages(
    library: Path | None,
    source: dict,
    pages: Iterable[int],
    *,
    max_pages: int | None = None,
) -> list[tuple[int, dict[str, str]]]:
    """Render verified reference PDF page(s) to normalized PNG assets."""
    if library is None or not isinstance(source, dict):
        return []
    rel = source.get("library_relative_path")
    expected_sha = source.get("sha256")
    if not isinstance(rel, str) or not rel.strip():
        return []
    pdf_path = (library / rel.replace("\\", "/")).resolve()
    if not pdf_path.is_relative_to(library.resolve()) or not pdf_path.is_file():
        return []
    original = pdf_path.read_bytes()
    if isinstance(expected_sha, str) and expected_sha and sha256(original).hexdigest() != expected_sha:
        raise ValueError("Reference PDF differs from the benchmark source")

    import fitz

    rendered: list[tuple[int, dict[str, str]]] = []
    with fitz.open(stream=original, filetype="pdf") as pdf:
        for pno in sorted(set(pages)):
            if max_pages is not None and len(rendered) >= max_pages:
                break
            if not (1 <= pno <= len(pdf)):
                continue
            page = pdf[pno - 1]
            longest = max(page.rect.width, page.rect.height, 1.0)
            scale = min(2.0, MAX_IMAGE_SIDE / longest)
            raw = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes("png")
            rendered.append((pno, encode_png_asset(raw)))
    return rendered


def attach_evidence_images(
    evidence: list[dict],
    library: Path | None,
    assets: dict[str, dict[str, str]],
    *,
    key_prefix: str = "evidence_image",
    max_assets: int = MAX_ASSETS_PER_REQUEST,
) -> tuple[list[dict], int]:
    """Attach delivered source_image files into `assets` and annotate shallow copies with `image_asset_ref`."""
    attached_by_path: dict[Path, tuple[str, str]] = {}
    attached_count = 0
    updated: list[dict] = []
    for index, item in enumerate(evidence, 1):
        copy_item = dict(item)
        if item.get("kind") == "source_image" and library is not None:
            asset_meta = (item.get("content") or {}).get("asset") or {}
            path = resolve_visual_asset_path(library, asset_meta)
            expected_sha = asset_meta.get("sha256")
            cached = attached_by_path.get(path) if path is not None else None
            if cached is not None and (not isinstance(expected_sha, str) or not expected_sha or cached[1] == expected_sha):
                copy_item["image_asset_ref"] = cached[0]
            elif len(assets) < max_assets:
                loaded = load_visual_asset(library, asset_meta)
                if loaded is not None:
                    resolved, file_sha, encoded = loaded
                    ref_token = str(item.get("ref") or index).strip("[]") or str(index)
                    key = f"{key_prefix}_{index}_{ref_token}"
                    while key in assets:
                        key += "_dup"
                    assets[key] = encoded
                    attached_by_path[resolved] = (key, file_sha)
                    copy_item["image_asset_ref"] = key
                    attached_count += 1
        updated.append(copy_item)
    return updated, attached_count
