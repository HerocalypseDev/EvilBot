import argparse
import base64
import html
import io
import json
import math
import re
import sys
from pathlib import Path

import cv2
cv2.setNumThreads(1)
import numpy as np
from PIL import Image, ImageChops, ExifTags
from scipy import ndimage
from scipy.fft import dct

AI_MARKERS = {
    b"trainedAlgorithmicMedia": "IPTC source type: made by AI",
    b"Midjourney": "Midjourney",
    b"DALL-E": "DALL-E",
    b"DALL\xc2\xb7E": "DALL-E",
    b"Firefly": "Adobe Firefly",
    b"Stable Diffusion": "Stable Diffusion",
    b"NovelAI": "NovelAI",
    b"ComfyUI": "ComfyUI",
    b"InvokeAI": "InvokeAI",
    b"OpenAI": "OpenAI",
    b"ChatGPT": "ChatGPT",
    b"Imagen": "Google Imagen",
    b"Gemini": "Google Gemini",
    b"Leonardo.Ai": "Leonardo.Ai",
    b"Ideogram": "Ideogram",
    b"Bing Image Creator": "Bing Image Creator",
    b"Generative Fill": "Photoshop Generative Fill",
}
AI_COMPOSITE = b"compositeWithTrainedAlgorithmicMedia"
AI_PNG_KEYS = {"parameters", "prompt", "workflow", "Dream", "sd-metadata", "invokeai_metadata"}
EDIT_MARKERS = {
    b"Photoshop": "Adobe Photoshop",
    b"Lightroom": "Adobe Lightroom",
    b"GIMP": "GIMP",
    b"Snapseed": "Snapseed",
    b"Canva": "Canva",
    b"PicsArt": "PicsArt",
    b"Affinity Photo": "Affinity Photo",
    b"Pixelmator": "Pixelmator",
    b"Paint.NET": "Paint.NET",
    b"Facetune": "Facetune",
    b"Meitu": "Meitu",
    b"Fotor": "Fotor",
    b"Luminar": "Luminar",
    b"Photopea": "Photopea",
    b"PhotoScape": "PhotoScape",
}
IJG_LUMA = np.array([
    16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56, 14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99])
IJG_CHROMA = np.array([
    17, 18, 24, 47, 99, 99, 99, 99, 18, 21, 26, 66, 99, 99, 99, 99,
    24, 26, 56, 99, 99, 99, 99, 99, 47, 66, 99, 99, 99, 99, 99, 99] + [99] * 32)
ML_MODEL = "umm-maybe/AI-image-detector"


def logistic(x):
    return 1 / (1 + math.exp(-x))


def ijg_table(base, quality):
    scale = 5000 / quality if quality < 50 else 200 - 2 * quality
    return np.clip((base * scale + 50) // 100, 1, 255)


def jpeg_tables(img):
    q = getattr(img, "quantization", None)
    if not q:
        return None
    luma = np.array(q.get(0, []))
    chroma = np.array(q.get(1, [])) if 1 in q else None
    match = None
    for quality in range(1, 101):
        if len(luma) == 64 and np.array_equal(luma, ijg_table(IJG_LUMA, quality)):
            if chroma is None or np.array_equal(chroma, ijg_table(IJG_CHROMA, quality)):
                match = quality
                break
    approx = int(np.clip(100 - (luma.mean() - 1) * 2.2, 1, 100)) if len(luma) else None
    return {"standard_quality": match, "approx_quality": approx, "luma_mean": float(luma.mean()) if len(luma) else None}


def exif_tags(img):
    exif = img.getexif()
    tags = {ExifTags.TAGS.get(k, k): v for k, v in exif.items()}
    for ifd in (0x8769, 0x8825):
        try:
            tags.update({ExifTags.TAGS.get(k, ExifTags.GPSTAGS.get(k, k)): v for k, v in exif.get_ifd(ifd).items()})
        except Exception:
            pass
    return tags


def exif_thumbnail(raw):
    start = raw.find(b"Exif\x00\x00")
    if start < 0 or start > 200000:
        return None
    seg_len = int.from_bytes(raw[start - 2:start], "big") if start >= 2 else 0
    seg = raw[start:start + max(seg_len, 0)] if seg_len else raw[start:start + 65536]
    soi = seg.find(b"\xff\xd8", 6)
    if soi < 0:
        return None
    eoi = seg.find(b"\xff\xd9", soi)
    if eoi < 0:
        return None
    try:
        thumb = Image.open(io.BytesIO(seg[soi:eoi + 2]))
        thumb.load()
        return thumb.convert("RGB")
    except Exception:
        return None


def xmp_text(img, raw):
    x = img.info.get("xmp") or img.info.get("XML:com.adobe.xmp")
    if isinstance(x, bytes):
        x = x.decode("utf-8", "ignore")
    if not x:
        m = re.search(rb"<x:xmpmeta.*?</x:xmpmeta>", raw, re.S)
        x = m.group(0).decode("utf-8", "ignore") if m else ""
    return x or ""


def c2pa_generator(raw):
    if b"c2pa" not in raw:
        return None
    def cbor_text(i):
        head = raw[i]
        if 0x60 <= head < 0x78:
            n, i = head - 0x60, i + 1
        elif head == 0x78:
            n, i = raw[i + 1], i + 2
        else:
            return None
        return raw[i:i + n].decode("utf-8", "ignore")

    for key in (b"claim_generator_info", b"claim_generator"):
        at = raw.find(key)
        if at < 0:
            continue
        if key.endswith(b"_info"):
            name = raw.find(b"name", at, at + 64)
            text = cbor_text(name + 4) if name > 0 else None
        else:
            text = cbor_text(at + len(key))
        if text and not text.startswith("_"):
            return text
    return "unknown"


def metadata_evidence(path, img):
    raw = Path(path).read_bytes()
    tags = exif_tags(img)
    xmp = xmp_text(img, raw)
    ai = sorted({name for marker, name in AI_MARKERS.items() if marker in raw})
    keys = {k for k in img.info if isinstance(k, str)} & AI_PNG_KEYS
    if keys:
        ai.append("AI generator settings in PNG text (" + ", ".join(sorted(keys)) + ")")
    edit = sorted({name for marker, name in EDIT_MARKERS.items() if marker in raw})
    notes = []
    software = str(tags.get("Software", "")).strip("\x00 ")
    if software:
        notes.append(f"Software tag: {software}")
    make = str(tags.get("Make", "")).strip("\x00 ")
    model = str(tags.get("Model", "")).strip("\x00 ")
    if make or model:
        notes.append(f"Camera: {make} {model}".strip())
    taken, saved = tags.get("DateTimeOriginal"), tags.get("DateTime")
    if taken:
        notes.append(f"Taken: {taken}")
    date_mismatch = bool(taken and saved and str(taken) != str(saved))
    if date_mismatch:
        notes.append(f"Last saved: {saved}")
    creator = re.search(r'CreatorTool[=>"]+([^"<]+)', xmp)
    if creator:
        notes.append(f"XMP creator tool: {creator.group(1).strip()}")
    history = re.findall(r'stEvt:action="(saved|converted|derived|edited|produced)"[^>]*?stEvt:softwareAgent="([^"]+)"', xmp)
    history += [(a, s) for s, a in re.findall(r'stEvt:softwareAgent="([^"]+)"[^>]*?stEvt:action="(saved|converted|derived|edited|produced)"', xmp)]
    if history:
        notes.append("XMP edit history: " + "; ".join(sorted({f"{a} by {s}" for a, s in history}))[:300])
    if "DocumentAncestors" in xmp:
        notes.append("XMP lists other files pasted into this one (DocumentAncestors)")
    c2pa = c2pa_generator(raw)
    if c2pa:
        notes.append(f"C2PA content credentials, made with: {c2pa}")
    if any(k in tags for k in ("GPSLatitude", "GPSInfo")):
        notes.append("Has GPS location")
    return raw, {
        "ai_tools": ai,
        "ai_composite": AI_COMPOSITE in raw,
        "edit_tools": edit,
        "camera": bool(make or model),
        "has_exif": bool(tags),
        "date_mismatch": date_mismatch,
        "xmp_history": bool(history),
        "ancestors": "DocumentAncestors" in xmp,
        "notes": notes,
    }


def block_reduce(arr, size, fn=np.mean):
    h, w = arr.shape[0] // size * size, arr.shape[1] // size * size
    if h == 0 or w == 0:
        return np.array([[float(arr.mean())]])
    return fn(arr[:h, :w].reshape(h // size, size, w // size, size), axis=(1, 3))


def robust_z(m):
    med = np.median(m)
    mad = np.median(np.abs(m - med)) * 1.4826 + 1e-6
    return (m - med) / mad


def largest_cluster(mask):
    if not mask.any():
        return 0.0
    lab, n = ndimage.label(mask)
    sizes = ndimage.sum(mask, lab, range(1, n + 1))
    return float(sizes.max() / mask.size)


def ela_analysis(rgb, quality=90):
    buf = io.BytesIO()
    rgb.save(buf, "JPEG", quality=quality)
    diff = np.asarray(ImageChops.difference(rgb, Image.open(buf))).max(axis=2)
    gray = np.asarray(rgb.convert("L"), dtype=np.float32)
    texture = block_reduce(np.abs(np.diff(gray, axis=1, append=gray[:, -1:])), 16) + 1.0
    level = block_reduce(diff, 16)
    rel = robust_z(np.log((level + 0.5) / texture))
    cluster = largest_cluster(ndimage.uniform_filter((rel > 3).astype(float), 3) > 0.55)
    return diff, rel, cluster


def noise_analysis(gray):
    blur = cv2.GaussianBlur(gray, (0, 0), 1.0)
    resid = gray - blur
    local = np.sqrt(block_reduce(resid ** 2, 32))
    edges = block_reduce(np.abs(cv2.Laplacian(blur, cv2.CV_32F)), 32)
    flat = edges < np.percentile(edges, 60)
    z = robust_z(np.log(local + 0.3))
    z_flat = np.where(flat, z, 0.0)
    low = largest_cluster(ndimage.uniform_filter((z_flat < -2.5).astype(float), 3) > 0.55)
    high = largest_cluster(ndimage.uniform_filter((z_flat > 2.5).astype(float), 3) > 0.55)
    flat_noise = float(np.percentile(local, 20))
    return local, max(low, high), flat_noise


def grid_analysis(gray, win=64):
    dx = np.abs(np.diff(gray, axis=1))
    dy = np.abs(np.diff(gray, axis=0))
    rows, cols = gray.shape[0] // win, gray.shape[1] // win
    if rows < 3 or cols < 3:
        return None, 0.0
    phase = np.zeros((rows, cols), int)
    strength = np.zeros((rows, cols))
    idx = np.arange(win - 1) % 8
    for r in range(rows):
        for c in range(cols):
            sx = dx[r * win:(r + 1) * win, c * win:(c + 1) * win - 1].mean(axis=0)
            sy = dy[r * win:(r + 1) * win - 1, c * win:(c + 1) * win].mean(axis=1)
            cx = np.array([sx[idx == p].mean() for p in range(8)])
            cy = np.array([sy[idx == p].mean() for p in range(8)])
            phase[r, c] = int(cx.argmax()) * 8 + int(cy.argmax())
            strength[r, c] = cx.max() / (np.median(cx) + 1e-6) + cy.max() / (np.median(cy) + 1e-6) - 2
    strong = strength > 0.3
    if strong.mean() < 0.2:
        return None, 0.0
    main = np.bincount(phase[strong].ravel()).argmax()
    off = (strong & (phase != main)).astype(float)
    dense = ndimage.uniform_filter(off, 3) > 0.6
    return off, largest_cluster(dense)


def copy_move_keypoints(gray8):
    sift = cv2.SIFT_create(nfeatures=10000)
    kp, des = sift.detectAndCompute(gray8, None)
    if des is None or len(kp) < 10:
        return []
    pairs = []
    for ms in cv2.BFMatcher(cv2.NORM_L2).knnMatch(des, des, k=3):
        ms = [m for m in ms if m.trainIdx != m.queryIdx]
        if len(ms) < 2 or ms[0].distance >= 0.5 * ms[1].distance:
            continue
        p, q = np.array(kp[ms[0].queryIdx].pt), np.array(kp[ms[0].trainIdx].pt)
        if np.linalg.norm(p - q) > 30:
            pairs.append((p, q))
    if len(pairs) < 6:
        return []
    src = np.float32([p for p, _ in pairs])
    dst = np.float32([q for _, q in pairs])
    _, inl = cv2.estimateAffinePartial2D(src, dst, ransacReprojThreshold=4)
    if inl is None or inl.sum() < 6:
        return []
    keep = inl.ravel().astype(bool)
    return [(tuple(a), tuple(b)) for a, b in zip(src[keep], dst[keep])]


def copy_move_blocks(gray, size=16, step=4):
    h, w = gray.shape
    if h <= size or w <= size:
        return []
    c = dct(np.eye(size, dtype=gray.dtype), norm="ortho", axis=0)[:4]
    wins = np.lib.stride_tricks.sliding_window_view(gray, (size, size))[:h - size:step, :w - size:step]
    xs = np.arange(0, w - size, step)
    feats, pos = [], []
    for r, y in enumerate(range(0, h - size, step)):
        row = wins[r]
        keep = row.std(axis=(1, 2)) >= 3
        d = (c @ row[keep] @ c.T).reshape(-1, 16)
        feats.append(np.round(d / 4))
        pos.append(np.column_stack([xs[keep], np.full(int(keep.sum()), y)]))
    feats = np.concatenate(feats)
    pos = np.concatenate(pos)
    if len(feats) < 50:
        return []
    order = np.lexsort(feats.T[::-1])
    feats, pos = feats[order], pos[order]
    n = len(feats)
    ok = np.ones(n, bool)
    pairs = []
    for k in range(1, 4):
        ok = ok[:n - k] & (np.abs(feats[:n - k] - feats[k:]).max(axis=1) <= 1)
        i = np.nonzero(ok)[0]
        pairs.append(np.column_stack([i, i + k, np.full(len(i), k)]))
    pairs = np.concatenate(pairs)
    pairs = pairs[np.lexsort((pairs[:, 2], pairs[:, 0]))]
    shifts = {}
    for i, j, _ in pairs:
        d = pos[j] - pos[i]
        if abs(d[0]) + abs(d[1]) < 32:
            continue
        if d[0] < 0 or (d[0] == 0 and d[1] < 0):
            d = -d
            a, b = pos[j], pos[i]
        else:
            a, b = pos[i], pos[j]
        key = (int(d[0]) // 2, int(d[1]) // 2)
        shifts.setdefault(key, []).append((a, b))
    best = max(shifts.values(), key=len, default=[])
    if len(best) < 25:
        return []
    return [(tuple(a + size // 2), tuple(b + size // 2)) for a, b in best]


def copy_move(rgb, maxdim=1200, maxpx=1_200_000):
    g = np.asarray(rgb.convert("L"))
    scale = min(1.0, maxdim / max(g.shape), math.sqrt(maxpx / g.size))
    small = cv2.resize(g, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else g
    kp = copy_move_keypoints(small)
    blk = copy_move_blocks(small.astype(np.float32))
    pairs = kp if len(kp) >= len(blk) / 3 else blk
    method = "keypoints" if pairs is kp else "blocks"
    return [((a[0] / scale, a[1] / scale), (b[0] / scale, b[1] / scale)) for a, b in pairs], method, len(kp), len(blk)


def trim_bars(thumb):
    a = np.asarray(thumb, dtype=np.float32).mean(axis=2)
    rows = np.where(a.mean(axis=1) > 10)[0]
    cols = np.where(a.mean(axis=0) > 10)[0]
    if len(rows) < 8 or len(cols) < 8:
        return thumb
    return thumb.crop((int(cols[0]), int(rows[0]), int(cols[-1]) + 1, int(rows[-1]) + 1))


def thumbnail_check(thumb, rgb):
    if thumb is None:
        return None
    thumb = trim_bars(thumb)
    tw, th = thumb.size
    iw, ih = rgb.size
    ratio_t, ratio_i = tw / th, iw / ih
    if abs(ratio_t - ratio_i) > 0.03 and abs(ratio_t - ih / iw) > 0.03:
        return {"mismatch": 1.0, "reason": f"thumbnail shape {tw}x{th} differs from image {iw}x{ih} (cropped after capture)"}
    small = np.asarray(rgb.resize((tw, th), Image.LANCZOS), dtype=np.float32)
    t = np.asarray(thumb, dtype=np.float32)
    if abs(ratio_t - ratio_i) > 0.03:
        small = np.asarray(rgb.rotate(90, expand=True).resize((tw, th), Image.LANCZOS), dtype=np.float32)
    diff = np.abs(small - t).mean(axis=2)
    blocks = block_reduce(diff, 8)
    base = np.median(blocks) + 1
    worst = float(blocks.max() / base)
    return {"mismatch": float(np.clip((worst - 4) / 6, 0, 1)), "reason": f"thumbnail differs from image by up to {worst:.1f}x the normal amount in one area", "worst": worst, "_map": diff / base}


def spectrum_peaks(gray):
    h, w = gray.shape
    n = min(h, w, 1024)
    if n < 128:
        return 0.0
    crop = gray[(h - n) // 2:(h - n) // 2 + n, (w - n) // 2:(w - n) // 2 + n]
    resid = crop - cv2.GaussianBlur(crop, (0, 0), 1.0)
    mag = np.log1p(np.abs(np.fft.fftshift(np.fft.fft2(resid))))
    c = n // 2
    yy, xx = np.ogrid[:n, :n]
    ring = (yy - c) ** 2 + (xx - c) ** 2 > (n // 16) ** 2
    grid8 = ((yy - c) % (n // 8) == 0) | ((xx - c) % (n // 8) == 0)
    vals = mag[ring & ~grid8]
    med = np.median(vals)
    mad = np.median(np.abs(vals - med)) + 1e-6
    return float((np.percentile(vals, 99.99) - med) / mad)


def ml_score(rgb):
    from transformers import pipeline
    clf = pipeline("image-classification", model=ML_MODEL)
    scores = {r["label"].lower(): r["score"] for r in clf(rgb)}
    return scores.get("artificial", 1 - scores.get("human", 0.5))


def analyse(path, use_ml=False, use_text=True):
    img = Image.open(path)
    fmt = (img.format or "").upper()
    img.load()
    raw, meta = metadata_evidence(path, img)
    rgb = img.convert("RGB")
    gray = np.asarray(rgb.convert("L"), dtype=np.float32)
    tables = jpeg_tables(img) if fmt == "JPEG" else None
    ela_img, ela_rel, ela_cluster = ela_analysis(rgb)
    noise_map, noise_cluster, flat_noise = noise_analysis(gray)
    grid_map, grid_cluster = grid_analysis(gray) if fmt == "JPEG" else (None, 0.0)
    cm_pairs, cm_method, cm_kp, cm_blk = copy_move(rgb)
    thumb = exif_thumbnail(raw) if fmt == "JPEG" else None
    thumb_res = thumbnail_check(thumb, rgb)
    thumb_map = thumb_res.pop("_map", None) if thumb_res else None
    peaks = spectrum_peaks(gray)
    size = list(img.size)
    del img, gray, raw

    edit, ai = [], []
    edit_logit, ai_logit = -2.0, -2.0

    def add(lst, weight, text):
        lst.append((weight, text))

    clears = None
    if use_text:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import screenshot_text
        if screenshot_text.ocr_available():
            clears = screenshot_text.check_clears(rgb)
            if clears["found"]:
                label = f"\"Your clears: {clears['raw']}\""
                for w, t in clears["edit"]:
                    add(edit, w, f"{label}: {t}")
            for w, t in clears["ai"]:
                add(ai, w, t)

    if meta["edit_tools"]:
        add(edit, 3.0, "Editing software named in file: " + ", ".join(meta["edit_tools"]))
    if meta["xmp_history"]:
        add(edit, 1.0, "XMP edit history present")
    if meta["ancestors"]:
        add(edit, 2.0, "Other images were pasted in (XMP DocumentAncestors)")
    if meta["date_mismatch"]:
        add(edit, 0.8, "Saved again after it was taken")
    if meta["ai_composite"]:
        add(edit, 4.0, "IPTC: AI used inside an edited image")
    if tables and tables["standard_quality"] and meta["camera"]:
        add(edit, 1.2, f"Camera photo re-saved with standard software settings (JPEG quality {tables['standard_quality']})")
    if thumb_res and thumb_res["mismatch"] > 0:
        add(edit, 4.0 * thumb_res["mismatch"], "Embedded camera thumbnail does not match: " + thumb_res["reason"])
    game_ui = use_text and clears is not None and clears["found"]
    if cm_pairs and game_ui:
        add(edit, 0.4, f"Copy-move: {len(cm_pairs)} matching points between two areas (game UI repeats rows and frames, so this counts little here)")
    elif cm_pairs:
        add(edit, 4.5 if len(cm_pairs) >= 15 else 2.5, f"Copy-move: {len(cm_pairs)} matching points between two areas (cloned region, {cm_method})")
    if ela_cluster > 0.006:
        add(edit, (0.4 if game_ui else 1.0) * min(0.6 + ela_cluster * 30, 1.5), f"Compression error level stands out in one area ({ela_cluster:.1%} of image)")
    if noise_cluster > 0.01:
        add(edit, (0.4 if game_ui else 1.0) * min(0.6 + noise_cluster * 25, 1.5), f"Noise level differs in one area ({noise_cluster:.1%} of image)")

    ml = None
    if meta["ai_tools"]:
        add(ai, 6.5, "AI tool named in file: " + ", ".join(meta["ai_tools"]))
    if meta["ai_composite"]:
        add(ai, 2.5, "IPTC: part of the image made by AI")
    if meta["camera"]:
        add(ai, -1.5, "Camera make/model present")
    elif not meta["has_exif"]:
        add(ai, 0.4, "No EXIF at all (also normal after social media or screenshots)")
    if thumb is not None:
        add(ai, -1.0, "Has an embedded camera thumbnail")
    if game_ui and cm_pairs and clears.get("digits"):
        hits = [q for a, b in cm_pairs for q in (a, b) if any(d[0] - 3 <= q[0] <= d[2] + 3 and d[1] - 3 <= q[1] <= d[3] + 3 for d in clears["digits"])]
        if hits:
            add(edit, 3.0, f"{len(hits)} copy-move points land on the clears number itself: digits copied from elsewhere in the image")
    if flat_noise < 0.6 and not meta["camera"] and not game_ui:
        add(ai, 1.0, f"Almost no sensor noise in flat areas ({flat_noise:.2f})")
    if peaks > 12 and fmt != "JPEG":
        add(ai, min((peaks - 12) * 0.15, 1.5), f"Repeating pattern in the noise spectrum (score {peaks:.1f}), seen in AI upscaling")
    if use_ml:
        ml = ml_score(rgb)
        add(ai, (ml - 0.5) * 7, f"ML detector ({ML_MODEL}) says {ml:.0%} AI")

    p_edit = logistic(edit_logit + sum(w for w, _ in edit))
    p_ai = logistic(ai_logit + sum(w for w, _ in ai))
    p_any = 1 - (1 - p_edit) * (1 - p_ai)

    return {
        "file": str(path),
        "format": fmt,
        "size": size,
        "edited_percent": round(p_edit * 100, 1),
        "ai_generated_percent": round(p_ai * 100, 1),
        "changed_in_any_way_percent": round(p_any * 100, 1),
        "edit_evidence": [t for _, t in edit],
        "ai_evidence": [t for _, t in ai],
        "metadata_notes": meta["notes"],
        "clears": None if clears is None else {k: clears[k] for k in ("found", "number", "raw", "features", "notes")},
        "measures": {
            "jpeg_tables": tables,
            "ela_cluster": ela_cluster,
            "noise_cluster": noise_cluster,
            "flat_noise": flat_noise,
            "grid_cluster": grid_cluster,
            "copy_move_points": len(cm_pairs),
            "copy_move_keypoints": cm_kp,
            "copy_move_blocks": cm_blk,
            "thumbnail": thumb_res,
            "spectrum_peaks": peaks,
            "ml_ai": ml,
        },
        "_maps": {"rgb": rgb, "ela": ela_img, "ela_rel": ela_rel, "noise": noise_map, "grid": grid_map, "pairs": cm_pairs, "thumb": thumb, "thumb_map": thumb_map, "clears": clears},
    }


def to_jpeg(arr_or_img, maxw=760):
    if isinstance(arr_or_img, np.ndarray):
        img = Image.fromarray(arr_or_img)
    else:
        img = arr_or_img
    if img.width > maxw:
        img = img.resize((maxw, round(img.height * maxw / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=82)
    return base64.b64encode(buf.getvalue()).decode()


def heat(values, size, lo=None, hi=None):
    v = values.astype(np.float32)
    lo = np.percentile(v, 2) if lo is None else lo
    hi = np.percentile(v, 99.5) if hi is None else hi
    norm = np.clip((v - lo) / (hi - lo + 1e-6) * 255, 0, 255).astype(np.uint8)
    col = cv2.applyColorMap(norm, cv2.COLORMAP_INFERNO)[:, :, ::-1]
    return cv2.resize(col, size, interpolation=cv2.INTER_NEAREST)


def overlay(rgb, mask_rgb, alpha=0.55):
    base = np.asarray(rgb.convert("L").convert("RGB"), dtype=np.float32) * 0.6
    return (base * (1 - alpha) + mask_rgb.astype(np.float32) * alpha).clip(0, 255).astype(np.uint8)


def write_report(r, out):
    m = r.pop("_maps")
    rgb = m["rgb"]
    size = rgb.size
    panels = [("Original", to_jpeg(rgb), "The image as given.")]
    ela = m["ela"]
    panels.append(("Error level (ELA)", to_jpeg(heat(ela, size, 0, max(np.percentile(ela, 99.7), 1))),
                   "How much each pixel changes when re-saved. Pasted or retouched areas often glow brighter or darker than similar surroundings. Edges and fine texture always glow."))
    panels.append(("Error level vs texture", to_jpeg(overlay(rgb, heat(m["ela_rel"], size, 0, 6))),
                   "Error level divided by how detailed the area is. Bright blobs in calm areas are suspicious."))
    panels.append(("Noise map", to_jpeg(heat(np.log(m["noise"] + 0.3), size)),
                   "Camera sensor noise should look similar everywhere. An area that is much cleaner or noisier than its surroundings may come from another picture."))
    if m["grid"] is not None:
        panels.append(("JPEG grid map", to_jpeg(overlay(rgb, heat(ndimage.uniform_filter(m["grid"], 3), size, 0, 1))),
                       "Areas whose 8x8 JPEG block grid is out of line with the rest. A solid bright patch suggests content pasted in from another file."))
    if m["pairs"]:
        cm = np.asarray(rgb).copy()
        thick = max(2, size[0] // 600)
        for a, b in m["pairs"][:400]:
            pa, pb = tuple(int(v) for v in a), tuple(int(v) for v in b)
            cv2.line(cm, pa, pb, (0, 255, 255), thick)
            cv2.circle(cm, pa, thick * 3, (255, 0, 0), -1)
            cv2.circle(cm, pb, thick * 3, (0, 255, 0), -1)
        panels.append(("Copy-move", to_jpeg(cm), "Lines join areas that are copies of each other inside this image (red = source, green = copy)."))
    if m["thumb"] is not None:
        panels.append(("Embedded thumbnail", to_jpeg(m["thumb"].resize((m["thumb"].width * 3, m["thumb"].height * 3), Image.NEAREST)),
                       "The small preview the camera stored when the photo was taken. If it shows something different, the photo was changed later."))
    if m.get("thumb_map") is not None and m["thumb_map"].shape[1] / m["thumb_map"].shape[0] - size[0] / size[1] < 0.05:
        panels.append(("Photo vs thumbnail", to_jpeg(overlay(rgb, heat(cv2.GaussianBlur(m["thumb_map"].astype(np.float32), (0, 0), 1.2), size, 1, 8))),
                       "Where the photo no longer matches the camera's own preview. A bright patch marks an area changed after the photo was taken."))

    c = m.get("clears")
    if c and c.get("crop"):
        x0, y0, x1, y1 = c["crop"]
        z = np.asarray(rgb)[y0:y1, x0:x1].copy()
        sc = max(2, min(10, 700 // max(z.shape[1], 1)))
        z = cv2.resize(z, None, fx=sc, fy=sc, interpolation=cv2.INTER_NEAREST)
        col = (230, 50, 50) if c["edit"] else (60, 200, 90)
        for a0, b0, a1, b1 in c["digits"]:
            cv2.rectangle(z, ((a0 - x0) * sc, (b0 - y0) * sc), ((a1 - x0) * sc - 1, (b1 - y0) * sc - 1), col, max(1, sc // 3))
        panels.insert(1, ("\"Your clears\" close-up", to_jpeg(z, 900),
                          "The number the tool read, with each digit boxed (red = number looks changed, green = matches real screenshots). It is compared with the label next to it: brightness, sharpness, height, baseline, colour and spacing."))

    def bar(label, pct, colour):
        return (f'<div class="score"><div class="label">{label}</div><div class="track"><div class="fill" style="width:{pct}%;background:{colour}"></div></div>'
                f'<div class="pct">{pct:.0f}%</div></div>')

    def items(lst):
        return "".join(f"<li>{html.escape(x)}</li>" for x in lst) or "<li class='none'>Nothing found</li>"

    measures = json.dumps(r["measures"], indent=2, default=float)
    doc = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Image forensics report</title><style>
:root{{--bg:#f6f6f4;--card:#fff;--text:#1c1c1c;--muted:#666;--line:#e2e2de}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141414;--card:#1e1e1e;--text:#eee;--muted:#9a9a9a;--line:#333}}}}
body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,Segoe UI,sans-serif}}
main{{max-width:1100px;margin:0 auto;padding:24px 16px}}
h1{{font-size:22px;margin:0 0 4px}} .sub{{color:var(--muted);margin-bottom:20px;word-break:break-all}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px;margin-bottom:16px}}
.score{{display:grid;grid-template-columns:170px 1fr 52px;gap:12px;align-items:center;margin:8px 0}}
.track{{height:12px;background:var(--line);border-radius:6px;overflow:hidden}} .fill{{height:100%}}
.pct{{font-weight:700;text-align:right}} .label{{font-weight:600}}
.cols{{display:grid;grid-template-columns:1fr 1fr;gap:16px}} h2{{font-size:16px;margin:0 0 8px}}
ul{{margin:0;padding-left:18px}} li.none{{color:var(--muted);list-style:none;margin-left:-18px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:16px}}
.panel img{{width:100%;border-radius:6px;display:block}} .panel p{{color:var(--muted);font-size:13px;margin:6px 0 0}}
pre{{font-size:12px;overflow:auto;color:var(--muted)}} .warn{{color:var(--muted);font-size:13px}}
@media (max-width:640px){{.cols{{grid-template-columns:1fr}}.score{{grid-template-columns:110px 1fr 44px}}}}
</style></head><body><main>
<h1>Image forensics report</h1><div class="sub">{html.escape(r['file'])} &middot; {r['format']} &middot; {r['size'][0]}&times;{r['size'][1]}</div>
<div class="card">{bar('Edited / manipulated', r['edited_percent'], '#d9822b')}{bar('AI-generated', r['ai_generated_percent'], '#8e5bd6')}{bar('Changed in any way', r['changed_in_any_way_percent'], '#c0392b')}
<p class="warn">Estimate from forensic signs, not proof. Screenshots, resizing and social-media uploads remove most traces, so a low score does not prove an image is real.</p></div>
<div class="cols"><div class="card"><h2>Signs of editing</h2><ul>{items(r['edit_evidence'])}</ul></div>
<div class="card"><h2>AI clues (for and against)</h2><ul>{items(r['ai_evidence'])}</ul></div></div>
{clears_card(r.get('clears'))}<div class="card"><h2>Metadata</h2><ul>{items(r['metadata_notes'])}</ul></div>
<div class="grid">{''.join(f'<div class="card panel"><h2>{t}</h2><img src="data:image/jpeg;base64,{b}" alt="{t}"><p>{d}</p></div>' for t, b, d in panels)}</div>
<div class="card"><h2>Raw measurements</h2><pre>{html.escape(measures)}</pre></div>
</main></body></html>"""
    Path(out).write_text(doc, encoding="utf-8")


def clears_card(c):
    if not c:
        return ""
    if not c["found"]:
        return '<div class="card"><h2>Your clears</h2><p class="warn">No "Your clears: N" line found in this image.</p></div>'
    f = c["features"] or {}
    rows = "".join(f"<li>{html.escape(k)}: {v:.2f}</li>" for k, v in f.items())
    notes = "".join(f"<li>{html.escape(n)}</li>" for n in c["notes"])
    return f'<div class="card"><h2>Your clears: {html.escape(c["raw"])}</h2><ul>{rows}{notes}</ul></div>'


def print_report(r):
    print(f"\n{r['file']}  ({r['format']}, {r['size'][0]}x{r['size'][1]})")
    c = r.get("clears")
    if c:
        print(f"  Your clears read as  : {c['raw'] if c['found'] else 'not found'}")
    print(f"  Edited / manipulated : {r['edited_percent']:5.1f}%")
    print(f"  AI-generated         : {r['ai_generated_percent']:5.1f}%")
    print(f"  Changed in any way   : {r['changed_in_any_way_percent']:5.1f}%")
    for line in r["edit_evidence"]:
        print(f"   [edit] {line}")
    for line in r["ai_evidence"]:
        print(f"   [ai]   {line}")
    for line in r["metadata_notes"]:
        print(f"          {line}")


def selftest(folder):
    from PIL import PngImagePlugin
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(1)
    y, x = np.mgrid[:768, :1024]
    scene = np.stack([128 + 60 * np.sin(x / 37) * np.cos(y / 53), x / 5, y / 4], axis=2)
    scene += rng.normal(0, 5, scene.shape)
    for _ in range(300):
        cx, cy, rad = rng.integers(0, 1024), rng.integers(0, 768), rng.integers(3, 14)
        scene[max(0, cy - rad):cy + rad, max(0, cx - rad):cx + rad] += rng.normal(0, 40, 3)
    photo = Image.fromarray(np.clip(scene, 0, 255).astype(np.uint8))
    exif = Image.Exif()
    exif[0x010F] = "Canon"
    exif[0x0110] = "EOS 80D"
    photo.save(folder / "photo.jpg", quality=92, exif=exif)

    ps = Image.Exif()
    ps[0x010F] = "Canon"
    ps[0x0131] = "Adobe Photoshop 25.0"
    photo.save(folder / "photoshopped.jpg", quality=92, exif=ps)

    cloned = photo.copy()
    cloned.paste(photo.crop((100, 100, 300, 300)), (650, 420))
    cloned.save(folder / "cloned.jpg", quality=92, exif=exif)

    info = PngImagePlugin.PngInfo()
    info.add_text("parameters", "a castle, Steps: 30, Sampler: Euler a, Model: sdxl")
    Image.fromarray(np.clip(scene - rng.normal(0, 5, scene.shape) * 0, 0, 255).astype(np.uint8)).save(folder / "sd.png", pnginfo=info)

    r = {n: analyse(folder / n) for n in ("photo.jpg", "photoshopped.jpg", "cloned.jpg", "sd.png")}
    for v in r.values():
        v.pop("_maps")
        print_report(v)
    assert r["sd.png"]["ai_generated_percent"] > 90
    assert r["photoshopped.jpg"]["edited_percent"] > 70
    assert r["cloned.jpg"]["edited_percent"] > 80 and r["cloned.jpg"]["measures"]["copy_move_points"] > 0
    assert r["photo.jpg"]["edited_percent"] < 40 and r["photo.jpg"]["ai_generated_percent"] < 20
    print("\nSELFTEST OK")


def main():
    ap = argparse.ArgumentParser(description="Estimate how likely an image was edited or made by AI, with a visual HTML report.")
    ap.add_argument("images", nargs="*")
    ap.add_argument("--no-report", action="store_true", help="skip the HTML report")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    ap.add_argument("--ml", action="store_true", help=f"also run the {ML_MODEL} AI detector (needs transformers + torch)")
    ap.add_argument("--no-text", action="store_true", help="skip the OCR \"Your clears\" check")
    ap.add_argument("--selftest", metavar="FOLDER")
    args = ap.parse_args()
    if args.selftest:
        selftest(args.selftest)
        return
    if not args.images:
        ap.error("give at least one image")
    results = []
    for p in args.images:
        try:
            r = analyse(p, use_ml=args.ml, use_text=not args.no_text)
        except Exception as e:
            print(f"{p}: could not read ({e})", file=sys.stderr)
            continue
        maps = r["_maps"]
        if not args.no_report:
            out = str(Path(p).with_suffix("")) + "_forensics.html"
            write_report(r, out)
            r["report"] = out
        else:
            r.pop("_maps")
        del maps
        results.append(r)
    if args.json:
        print(json.dumps(results, indent=2, default=float))
    else:
        for r in results:
            print_report(r)
            if r.get("report"):
                print(f"   report: {r['report']}")
        print("\nEstimate, not proof. Screenshots, resizing and re-uploads remove most traces.")


if __name__ == "__main__":
    sys.exit(main())
