import re

import cv2
import numpy as np
from PIL import Image

_ocr = None
OCR_DET_MAXPX = 1_400_000


def ocr_available():
    try:
        import rapidocr_onnxruntime
        return True
    except Exception:
        return False


def run_ocr(rgb):
    global _ocr
    from rapidocr_onnxruntime import RapidOCR
    if _ocr is None:
        import onnxruntime
        import rapidocr_onnxruntime.utils as ortutils

        class OneThread(onnxruntime.SessionOptions):  # small hosts cap CPU: extra threads only add overhead
            def __init__(self):
                super().__init__()
                self.intra_op_num_threads = self.inter_op_num_threads = 1

        ortutils.SessionOptions = OneThread
        _ocr = RapidOCR()
    arr = np.asarray(rgb)[:, :, ::-1].copy()
    h, w = arr.shape[:2]
    resize = _ocr.text_detector.preprocess_op[0]
    if min(h, w) < 736 or h * w <= OCR_DET_MAXPX:
        resize.limit_type, resize.limit_side_len = "min", 736
    else:
        resize.limit_type, resize.limit_side_len = "max", int(max(h, w) * (OCR_DET_MAXPX / (h * w)) ** 0.5)
    result, _ = _ocr(arr)
    lines = []
    for box, text, conf in result or []:
        pts = np.array(box, dtype=np.float32)
        x0, y0 = pts.min(axis=0)
        x1, y1 = pts.max(axis=0)
        lines.append({"box": (int(x0), int(y0), int(np.ceil(x1)), int(np.ceil(y1))), "poly": pts, "text": text, "conf": float(conf)})
    return lines


def background_model(crop):
    h, w, _ = crop.shape
    edge = max(1, min(3, h // 6))
    top = np.median(crop[:edge], axis=0)
    bottom = np.median(crop[-edge:], axis=0)
    t = np.linspace(0, 1, h)[:, None, None]
    return top[None] * (1 - t) + bottom[None] * t


def glyph_mask(crop):
    bg = background_model(crop)
    dist = np.sqrt(((crop - bg) ** 2).sum(axis=2))
    hi = np.percentile(dist, 99)
    if hi < 20:
        return None, dist, bg
    mask = dist > max(18.0, 0.3 * hi)
    core = dist > max(18.0, 0.55 * hi)
    return (mask, core), dist, bg


def segment_glyphs(masks):
    mask, core = masks
    n, lab, stats, _ = cv2.connectedComponentsWithStats(core.astype(np.uint8), 8)
    comps = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if area < 4:
            continue
        comps.append([x, y, x + w, y + h, [i]])
    comps.sort(key=lambda c: c[0])
    merged = []
    for c in comps:
        if merged:
            p = merged[-1]
            overlap = min(p[2], c[2]) - max(p[0], c[0])
            if overlap > 0.5 * min(p[2] - p[0], c[2] - c[0]):
                p[0], p[1], p[2], p[3] = min(p[0], c[0]), min(p[1], c[1]), max(p[2], c[2]), max(p[3], c[3])
                p[4] += c[4]
                continue
        merged.append(c)
    full = cv2.dilate(lab.astype(np.float32), np.ones((5, 5), np.uint8)).astype(np.int32)
    full[~mask] = 0
    full[lab > 0] = lab[lab > 0]
    h, w = mask.shape
    for c in merged:
        c[0], c[1], c[2], c[3] = max(0, c[0] - 2), max(0, c[1] - 2), min(w, c[2] + 2), min(h, c[3] + 2)
    return full, merged


def map_chars(text, glyphs):
    chars = [c for c in text if not c.isspace()]
    if len(chars) == len(glyphs):
        return chars
    m = re.search(r"[\d.,]+$", text.strip())
    if m:
        tail = [c for c in m.group(0)]
        if len(glyphs) >= len(tail):
            return [None] * (len(glyphs) - len(tail)) + tail
    return [None] * len(glyphs)


def glyph_features(crop, dist, mask, lab, g, line_h):
    x0, y0, x1, y1, ids = g
    gm = np.isin(lab[y0:y1, x0:x1], ids)
    d = dist[y0:y1, x0:x1]
    px = crop[y0:y1, x0:x1]
    contrast = float(d[gm].max()) if gm.any() else 0.0
    if contrast <= 0:
        return None
    strong = gm & (d >= 0.8 * contrast)
    core = np.median(px[strong], axis=0) if strong.any() else np.median(px[gm], axis=0)
    dil = cv2.dilate(gm.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
    zone = dil & ~strong
    soft = zone & (d > 0.15 * contrast) & (d < 0.8 * contrast)
    aa = float(soft.sum() / max(strong.sum(), 1))
    gx = cv2.Sobel(d.astype(np.float32), cv2.CV_32F, 1, 0)
    gy = cv2.Sobel(d.astype(np.float32), cv2.CV_32F, 0, 1)
    grad = np.sqrt(gx ** 2 + gy ** 2)
    edge = dil & ~cv2.erode(gm.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
    sharp = float(np.percentile(grad[edge], 90) / contrast) if edge.any() else 0.0
    dt = cv2.distanceTransform(strong.astype(np.uint8), cv2.DIST_L2, 3)
    stroke = float(np.median(dt[dt > 0]) * 2) if (dt > 0).any() else 0.0
    norm = np.clip(d / contrast, 0, 1).astype(np.float32)
    rows = (d * gm).sum(axis=1)
    level = 0.5 * np.median(rows[rows > 0])
    on = np.where(rows >= level)[0]
    last = int(on[-1])
    frac = 0.0
    if last + 1 < len(rows) and rows[last] > rows[last + 1]:
        frac = (rows[last] - level) / (rows[last] - rows[last + 1])
    return {
        "bottom_f": y0 + last + 1 + min(max(frac, 0.0), 1.0) - 0.5,
        "box": (x0, y0, x1, y1),
        "h": y1 - y0,
        "w": x1 - x0,
        "top": y0,
        "bottom": y1,
        "core": core,
        "contrast": contrast,
        "aa": aa,
        "sharp": sharp,
        "stroke": stroke,
        "patch": norm,
        "line_h": line_h,
    }


def scaled_similarity(a, b, height=32):
    def norm(p):
        w = max(4, round(p.shape[1] * height / p.shape[0]))
        return cv2.resize(p, (w, height), interpolation=cv2.INTER_AREA)
    na, nb = norm(a), norm(b)
    if abs(na.shape[1] - nb.shape[1]) > 0.2 * max(na.shape[1], nb.shape[1]):
        return None
    pad = 3
    big = np.zeros((height + 2 * pad, max(na.shape[1], nb.shape[1]) + 2 * pad), np.float32)
    big[pad:pad + height, pad:pad + na.shape[1]] = na
    if nb.std() < 1e-3:
        return None
    return float(cv2.matchTemplate(big, nb, cv2.TM_CCOEFF_NORMED).max())


def patch_similarity(a, b):
    ha, wa = a.shape
    hb, wb = b.shape
    if abs(ha - hb) > max(2, 0.12 * max(ha, hb)) or abs(wa - wb) > max(2, 0.2 * max(wa, wb)):
        return None
    pad = 3
    big = np.zeros((max(ha, hb) + 2 * pad, max(wa, wb) + 2 * pad), np.float32)
    big[pad:pad + ha, pad:pad + wa] = a
    small = b if hb <= big.shape[0] and wb <= big.shape[1] else b[:big.shape[0], :big.shape[1]]
    if small.std() < 1e-3 or big.std() < 1e-3:
        return None
    res = cv2.matchTemplate(big, small, cv2.TM_CCOEFF_NORMED)
    return float(res.max())


def background_checks(crop, dist, mask, glyphs, chars, is_jpeg):
    h, w, _ = crop.shape
    keep = ~cv2.dilate(mask.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    if keep.sum() < 50:
        return []
    bgm = background_model(crop)
    resid = (crop - bgm).mean(axis=2)
    resid[~keep] = np.nan
    digit_idx = [i for i, c in enumerate(chars) if c is not None and c.isdigit()]
    findings = []
    if digit_idx and len(glyphs) - len(digit_idx) >= 3:
        nx0 = glyphs[digit_idx[0]][0] - 2
        nx1 = glyphs[digit_idx[-1]][2] + 2
        num = resid[:, max(nx0, 0):min(nx1, w)]
        rest = np.concatenate([resid[:, :max(nx0, 0)], resid[:, min(nx1, w):]], axis=1)
        if np.isfinite(num).sum() > 200 and np.isfinite(rest).sum() > 200 and nx1 - nx0 < 0.8 * w:
            dm = abs(np.nanmedian(num) - np.nanmedian(rest))
            sn = np.nanstd(num) + 0.3
            sr = np.nanstd(rest) + 0.3
            limit = 6 if is_jpeg else 2.5
            if dm > limit:
                findings.append((min(dm / limit, 3) * 0.35, f"background behind the number is {dm:.1f} levels different from the rest of the line"))
            ratio = max(sn / sr, sr / sn)
            if ratio > (2.2 if is_jpeg else 1.8):
                findings.append((min(ratio / 2, 3) * 0.3, f"background noise behind the number is {ratio:.1f}x different (smudged, painted or AI-filled)"))
    col = np.nanmean(resid, axis=0)
    col = np.where(np.isfinite(col), col, np.nan)
    good = np.isfinite(col)
    if good.sum() > 12:
        c = np.interp(np.arange(w), np.where(good)[0], col[good])
        k = 3
        jumps = np.array([abs(c[i:i + k].mean() - c[i - k:i].mean()) for i in range(k, w - k)])
        noise = np.median(np.abs(np.diff(c))) * 1.4826 + 0.25
        if len(jumps):
            j = int(jumps.argmax())
            score = jumps[j] / noise
            if jumps[j] > (5 if is_jpeg else 2) and score > 8:
                findings.append((min(score / 16, 1.5) * 0.5, f"straight vertical edge in the background at x+{j + k} (painted box?)"))
    return findings


def analyse_text(rgb, is_jpeg):
    arr = np.asarray(rgb, dtype=np.float32)
    H, W, _ = arr.shape
    lines = run_ocr(rgb)
    all_glyphs = []
    out_lines = []
    for li, line in enumerate(lines):
        x0, y0, x1, y1 = line["box"]
        mx, my = 4, max(3, (y1 - y0) // 4)
        X0, Y0, X1, Y1 = max(0, x0 - mx), max(0, y0 - my), min(W, x1 + mx), min(H, y1 + my)
        crop = arr[Y0:Y1, X0:X1]
        if crop.shape[0] < 8 or crop.shape[1] < 8:
            continue
        mask, dist, _ = glyph_mask(crop)
        if mask is None:
            continue
        lab, glyphs = segment_glyphs(mask)
        if not glyphs:
            continue
        chars = map_chars(line["text"], glyphs)
        feats = []
        for g, ch in zip(glyphs, chars):
            f = glyph_features(crop, dist, mask, lab, g, Y1 - Y0)
            if f is None:
                continue
            f["char"] = ch
            f["line"] = li
            f["abs_box"] = (X0 + f["box"][0], Y0 + f["box"][1], X0 + f["box"][2], Y0 + f["box"][3])
            f["flags"] = []
            feats.append(f)
            all_glyphs.append(f)
        rec = {"text": line["text"], "conf": line["conf"], "box": (X0, Y0, X1, Y1), "glyphs": feats,
               "bg_findings": background_checks(crop, dist, mask[0], glyphs, chars, is_jpeg), "has_digits": bool(re.search(r"\d", line["text"]))}
        out_lines.append(rec)

    for rec in out_lines:
        gl = rec["glyphs"]
        digits = [g for g in gl if g["char"] and g["char"].isdigit()]
        others = [g for g in gl if g not in digits and g["h"] >= 0.5 * max((x["h"] for x in gl), default=1)]
        if len(digits) >= 2:
            hs = np.array([g["h"] for g in digits])
            bs = np.array([g["bottom"] for g in digits])
            for g in digits:
                if abs(g["h"] - np.median(hs)) >= 2:
                    g["flags"].append((0.5, f"'{g['char']}' is {g['h'] - np.median(hs):+.0f}px taller/shorter than the other digits"))
                if abs(g["bottom"] - np.median(bs)) >= 2:
                    g["flags"].append((0.5, f"'{g['char']}' sits {g['bottom'] - np.median(bs):+.0f}px off the baseline"))
        baseline_letters = [g for g in others if g["char"] and g["char"] in "acemnorsuvwxzABCDEFGHIKLMNORSTUVWXZ"]
        if len(digits) >= 2 and len(baseline_letters) >= 2:
            db = np.median([g["bottom_f"] for g in digits])
            lb = np.median([g["bottom_f"] for g in baseline_letters])
            off = db - lb
            if abs(off) >= 0.6:
                for g in digits:
                    g["flags"].append((min(abs(off), 3) * 0.35, f"number sits {off:+.1f}px off the text's baseline"))
        if len(digits) >= 3:
            cores = np.array([g["core"] for g in digits])
            med = np.median(cores, axis=0)
            limit = 25 if is_jpeg else 8
            for g in digits:
                cd = float(np.sqrt(((g["core"] - med) ** 2).sum()))
                if cd > limit:
                    g["flags"].append((min(cd / limit, 3) * 0.4, f"'{g['char']}' colour is {cd:.0f} levels off the other digits"))
        if digits and len(others) >= 3:
            dcore = np.median([g["core"] for g in digits], axis=0)
            ocore = np.median([g["core"] for g in others], axis=0)
            cd = float(np.sqrt(((dcore - ocore) ** 2).sum()))
            if not is_jpeg and 3 < cd < 40:
                for g in digits:
                    g["flags"].append((0.3, f"number colour is almost, but not exactly, the label colour ({cd:.0f} levels apart)"))
            sharp = np.median([g["sharp"] for g in others])
            aa = np.median([g["aa"] for g in others])
            stroke_o = np.median([g["stroke"] / max(g["h"], 1) for g in others])
            for g in digits:
                if sharp > 0 and (g["sharp"] / sharp > 1.45 or g["sharp"] / sharp < 0.65):
                    g["flags"].append((0.35, f"'{g['char']}' edge sharpness {g['sharp'] / sharp:.2f}x the label's"))
                if aa > 0.05 and (g["aa"] / aa > 1.8 or g["aa"] / aa < 0.5):
                    g["flags"].append((0.3, f"'{g['char']}' anti-aliasing {g['aa'] / aa:.2f}x the label's"))
            stroke_d = np.median([g["stroke"] / max(g["h"], 1) for g in digits])
            if stroke_o > 0 and (stroke_d / stroke_o > 1.35 or stroke_d / stroke_o < 0.72):
                for g in digits:
                    g["flags"].append((0.3, f"digit strokes are {stroke_d / stroke_o:.2f}x as thick as the label's (different font weight?)"))

    by_char = {}
    for g in all_glyphs:
        if g["char"] and g["char"].isdigit():
            by_char.setdefault(g["char"], []).append(g)
    compared = 0
    for ch, gl in by_char.items():
        if len(gl) < 2:
            continue
        sims = {}
        scaled = {}
        for i in range(len(gl)):
            for j in range(i + 1, len(gl)):
                same_line = gl[i]["line"] == gl[j]["line"]
                s = patch_similarity(gl[i]["patch"], gl[j]["patch"])
                if s is not None and not same_line:
                    sims.setdefault(i, []).append(s)
                    sims.setdefault(j, []).append(s)
                elif s is None:
                    t = scaled_similarity(gl[i]["patch"], gl[j]["patch"])
                    if t is not None:
                        scaled.setdefault(i, []).append(t)
                        scaled.setdefault(j, []).append(t)
        for i, ss in scaled.items():
            gl[i]["scaled_match"] = max(ss)
        svals = [gl[i]["scaled_match"] for i in scaled]
        if len(svals) >= 3:
            styp = float(np.median(svals))
            for i in scaled:
                b = gl[i]["scaled_match"]
                if i not in sims and styp > 0.85 and b < styp - 0.08:
                    gl[i]["flags"].append((min((styp - b) * 6, 1.2), f"this '{ch}' is shaped differently from the '{ch}'s in other sizes on screen ({b:.2f} vs normal {styp:.2f}): different font?"))
        for i, ss in sims.items():
            compared += 1
            best = max(ss)
            gl[i]["best_match"] = best
        values = [gl[i]["best_match"] for i in sims]
        if len(values) >= 3:
            typical = float(np.median(values))
            for i in sims:
                b = gl[i]["best_match"]
                if typical > 0.93 and b < typical - 0.06:
                    gl[i]["flags"].append((min((typical - b) * 10, 2.0), f"this '{ch}' does not match the other '{ch}'s on screen (best {b:.2f} vs normal {typical:.2f}): different font or redrawn"))

    for rec in out_lines:
        gscore = sum(w for g in rec["glyphs"] for w, _ in g["flags"])
        bscore = sum(w for w, _ in rec["bg_findings"])
        rec["score"] = float(gscore + bscore)
    return out_lines, compared


def summarise(lines):
    scored = sorted(lines, key=lambda r: -r["score"])
    top = scored[0]["score"] if scored else 0.0
    evidence = []
    for rec in scored[:3]:
        if rec["score"] < 0.6:
            break
        reasons = [t for g in rec["glyphs"] for _, t in g["flags"]] + [t for _, t in rec["bg_findings"]]
        evidence.append(f"Text \"{rec['text']}\" looks altered: " + "; ".join(dict.fromkeys(reasons))[:400])
    return top, evidence


def draw_overlay(rgb, lines):
    img = np.asarray(rgb).copy()
    for rec in lines:
        x0, y0, x1, y1 = rec["box"]
        col = (60, 200, 90) if rec["score"] < 0.6 else ((240, 180, 40) if rec["score"] < 1.5 else (230, 50, 50))
        cv2.rectangle(img, (x0, y0), (x1 - 1, y1 - 1), col, 2)
    return img


def line_zoom(rgb, rec, scale=None):
    x0, y0, x1, y1 = rec["box"]
    crop = np.asarray(rgb)[y0:y1, x0:x1].copy()
    h = crop.shape[0]
    scale = scale or max(2, min(8, 120 // max(h, 1)))
    big = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
    for g in rec["glyphs"]:
        gx0, gy0, gx1, gy1 = g["box"]
        w = sum(s for s, _ in g["flags"])
        col = (60, 200, 90) if w < 0.3 else ((240, 180, 40) if w < 0.8 else (230, 50, 50))
        cv2.rectangle(big, (gx0 * scale, gy0 * scale), (gx1 * scale - 1, gy1 * scale - 1), col, max(1, scale // 3))
    return big


REAL_CLEARS = {
    "brightness": (1.10, 1.38, "number is {:.2f}x as bright as the label; in real screenshots it is 1.18-1.31x"),
    "sharpness": (0.85, 1.12, "number edges are {:.2f}x as sharp as the label's; in real screenshots they match (0.96-1.04x)"),
    "baseline": (-0.075, 0.085, "number sits {:+.2f} letter-heights off the label's baseline; in real screenshots -0.05 to +0.05"),
    "height": (0.85, 1.18, "digits are {:.2f}x the height of the label's tall letters; in real screenshots 0.92-1.11x"),
    "saturation": (120, 185, "number colour saturation is {:.0f}; real gold numbers are 138-173"),
    "gap": (0.25, 0.95, "space after the colon is {:.2f} letter-heights; in real screenshots 0.42-0.75"),
}
SMALL_TEXT_PX = 8
SMALL_TEXT_SKIP = ("sharpness", "baseline", "height")
CLEARS_WEIGHT = {"brightness": 1.3, "sharpness": 1.2, "baseline": 1.2, "height": 1.3, "saturation": 0.9, "gap": 0.8}
THOUSANDS = re.compile(r"^\d{1,3}(?:[,.]\d{3})+$")


def parse_number(s):
    digits = re.sub(r"[^\d]", "", s or "")
    return int(digits) if digits else None


def find_clears(lines):
    from difflib import SequenceMatcher
    best = None
    for rec in lines:
        m = re.search(r"(\d[\d,.\s]*?\d|\d)\s*(?:[^\d#]{0,3}#\s*\d+)?\s*$", rec["text"])
        if not m:
            continue
        label = re.sub(r"[^a-z]", "", rec["text"][:m.start()].lower())
        score = SequenceMatcher(None, "yourclears", label).ratio()
        if score >= 0.6 and (best is None or score > best[0]):
            best = (score, rec, m.group(1).strip())
    return (best[1], best[2]) if best else (None, None)


def _components(mask, box, poly=None):
    n, lab, stats, cen = cv2.connectedComponentsWithStats(mask.astype(np.uint8), 8)
    bx0, by0, bx1, by1 = box
    out = []
    for i in range(1, n):
        x, y, w, h, a = stats[i]
        cx, cy = cen[i]
        if a < 6 or not (bx0 - 2 <= cx <= bx1 + 2 and by0 - 2 <= cy <= by1 + 2) or (w > 4 * h and w > 12):
            continue
        if poly is not None and cv2.pointPolygonTest(poly, (float(cx), float(cy)), True) < -0.25 * (by1 - by0):
            continue
        out.append({"x0": x, "y0": y, "x1": x + w, "y1": y + h, "h": h, "cx": cx, "i": i})
    return out, lab


def clears_features(rgb, rec):
    arr = np.asarray(rgb, np.float32)
    H, W, _ = arr.shape
    x0, y0, x1, y1 = rec["box"]
    lh = y1 - y0
    X0, Y0, X1, Y1 = max(0, x0 - 6), max(0, y0 - lh // 2), min(W, x1 + lh), min(H, y1 + lh // 2)
    crop = arr[Y0:Y1, X0:X1]
    bg = cv2.medianBlur(crop.astype(np.uint8), max(3, (lh // 2) | 1)).astype(np.float32)
    bg = np.minimum(bg, cv2.GaussianBlur(crop, (0, 0), lh / 2))
    ink = np.sqrt(((crop - bg) ** 2).sum(axis=2))
    hsv = cv2.cvtColor(crop.astype(np.uint8), cv2.COLOR_RGB2HSV).astype(np.float32)
    strong = ink > 0.35 * np.percentile(ink, 99.5)
    box = (x0 - X0, y0 - Y0, x1 - X0, y1 - Y0)
    poly = rec.get("poly")
    if poly is not None:
        centre = poly.mean(axis=0)
        poly = (centre + (poly - centre) * [1.0, 1.25] - [X0, Y0]).astype(np.float32)
    label, llab = _components(strong & (hsv[..., 1] < 90), box, poly)
    number, nlab = _components(strong & (hsv[..., 1] >= 90) & (hsv[..., 0] < 35), box, poly)
    if len(label) < 5 or not number:
        return None
    mid = np.median([c["cx"] for c in label])
    number = [c for c in number if c["cx"] > mid]
    if not number:
        return None
    number.sort(key=lambda c: c["x0"])
    merged = []
    for c in number:
        p = merged[-1] if merged else None
        if p and min(p["x1"], c["x1"]) - max(p["x0"], c["x0"]) > 0.5 * min(p["x1"] - p["x0"], c["x1"] - c["x0"]):
            p.update(x0=min(p["x0"], c["x0"]), y0=min(p["y0"], c["y0"]), x1=max(p["x1"], c["x1"]), y1=max(p["y1"], c["y1"]), ids=p["ids"] + [c["i"]])
            p["h"], p["cx"] = p["y1"] - p["y0"], (p["x0"] + p["x1"]) / 2
        else:
            merged.append(dict(c, ids=[c["i"]]))
    number = merged
    label = [c for c in label if c["cx"] < number[0]["x0"]]
    if len(label) < 5:
        return None
    asc = float(np.mean(sorted(c["h"] for c in label)[-2:]))
    for i in range(1, len(number)):
        if number[i]["x0"] - number[i - 1]["x1"] > 0.3 * asc:  # "Your clears: 3,535 • #60": keep the number, drop the rank
            number = number[:i]
            break
    digits = [c for c in number if c["h"] > 0.5 * max(c["h"] for c in number)]
    xh = [c for c in label if 0.45 * asc < c["h"] < 0.8 * asc] or label
    xs = np.array([c["cx"] for c in xh])
    bs = np.array([c["y1"] for c in xh], np.float32)
    k, c0 = np.polyfit(xs, bs, 1) if len(xh) >= 2 else (0.0, float(bs.mean()))
    res = bs - (k * xs + c0)
    keep = np.abs(res) <= max(1.5, 2 * np.median(np.abs(res)))
    if keep.sum() >= 2:
        k, c0 = np.polyfit(xs[keep], bs[keep], 1)
    lmask = np.isin(llab, [c["i"] for c in label])
    nmask = np.isin(nlab, [i for c in digits for i in c["ids"]])
    lc, nc = ink[lmask].max(), ink[nmask].max()
    gx = cv2.Sobel(ink, cv2.CV_32F, 1, 0)
    gy = cv2.Sobel(ink, cv2.CV_32F, 0, 1)
    grad = np.hypot(gx, gy)

    def edge(m, c):
        return np.percentile(grad[cv2.dilate(m.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0], 90) / c

    nv = np.median(hsv[nmask & (ink > 0.7 * nc)], axis=0)
    lv = np.median(hsv[lmask & (ink > 0.7 * lc)], axis=0)
    return {
        "brightness": float(nv[2] / max(lv[2], 1)),
        "sharpness": float(edge(nmask, nc) / edge(lmask, lc)),
        "baseline": float(np.median([c["y1"] - (k * c["cx"] + c0) for c in digits]) / asc),
        "height": float(np.median([c["h"] for c in digits]) / asc),
        "saturation": float(nv[1]),
        "gap": float((min(c["x0"] for c in digits) - max(c["x1"] for c in label)) / asc),
        "text_px": asc,
        "_crop": (X0, Y0, X1, Y1),
        "_digits": [(c["x0"] + X0, c["y0"] + Y0, c["x1"] + X0, c["y1"] + Y0) for c in digits],
    }


def board_logic(lines, clears_rec, number):
    vals = [parse_number(r["text"]) for r in lines if r is not clears_rec and THOUSANDS.match(r["text"].replace(" ", ""))]
    header = any(re.search(r"total\s*clears|player|most\s*raids", r["text"], re.I) for r in lines)
    findings, notes = [], []
    if number is None or not vals:
        return findings, notes
    notes.append("Leaderboard values read: " + ", ".join(f"{v:,}" for v in sorted(vals, reverse=True)))
    if number in vals:
        return findings, notes
    top = max(vals)
    if header and len(vals) >= 5 and number > top * 1.02:
        findings.append((3.0, f"Your clears ({number:,}) beats every player on the top-10 board (highest {top:,}), so you would be #1 on it"))
    elif number > min(vals):
        findings.append((1.0, f"Your clears ({number:,}) beats a top-10 entry ({min(vals):,}), so your name and number should be on the board"))
    return findings, notes


def text_integrity(lines, width):
    from difflib import SequenceMatcher
    findings = []
    words = [r for r in lines if re.search(r"[A-Za-z]{3,}", r["text"]) and r["box"][3] - r["box"][1] >= 12]
    if len(words) >= 8:
        conf = float(np.mean([r["conf"] for r in words]))
        if conf < 0.72:
            findings.append((min((0.72 - conf) * 25, 3.0), f"Text on the board is hard to read as real words (OCR confidence {conf:.2f}, real screenshots about 0.8): typical of AI-made images"))
    for phrase in ("tower of hell most raids cleared",):
        p = re.sub(r"[^a-z]", "", phrase)
        best, txt = 0.0, ""
        for r in lines:
            if r["box"][0] <= 2 or r["box"][2] >= width - 3:  # cut off by the screen edge, not mangled
                continue
            t = re.sub(r"[^a-z]", "", r["text"].lower())
            if len(t) >= 0.6 * len(p):
                ratio = SequenceMatcher(None, p, t[:len(p) + 4]).ratio()
                if ratio > best:
                    best, txt = ratio, r["text"]
        if 0.45 <= best < 0.78:
            findings.append((1.5, f"Fixed game text \"{phrase}\" reads as \"{txt}\": mangled letters, typical of AI-made images"))
    return findings


def check_clears(rgb, lines=None):
    lines = lines if lines is not None else run_ocr(rgb)
    rec, raw = find_clears(lines)
    out = {"found": rec is not None, "number": parse_number(raw), "raw": raw, "edit": [], "ai": text_integrity(lines, rgb.width), "notes": [], "features": None, "digits": []}
    if rec is None:
        out["notes"].append("No \"Your clears: N\" line found")
        return out
    out["box"] = rec["box"]
    feats = clears_features(rgb, rec)
    if feats is None:
        out["notes"].append("Could not separate the number from the label")
    else:
        out["digits"] = feats.pop("_digits")
        out["crop"] = feats.pop("_crop")
        out["features"] = feats
        small = feats["text_px"] < SMALL_TEXT_PX
        if small:
            out["notes"].append(f"Text is only {feats['text_px']:.0f} px tall, too small to judge sharpness, baseline and height; ask for a closer screenshot")
        for key, (lo, hi, text) in REAL_CLEARS.items():
            if small and key in SMALL_TEXT_SKIP:
                continue
            v = feats[key]
            if not lo <= v <= hi:
                span = hi - lo
                over = (lo - v if v < lo else v - hi) / span
                out["edit"].append((CLEARS_WEIGHT[key] * min(0.6 + over * 2, 1.6), text.format(v)))
    found, notes = board_logic(lines, rec, out["number"])
    out["edit"].extend(found)
    out["notes"].extend(notes)
    return out


if __name__ == "__main__":
    import sys
    for p in sys.argv[1:]:
        r = check_clears(Image.open(p).convert("RGB"))
        print(p, r["number"], {k: round(v, 3) for k, v in (r["features"] or {}).items()})
        for w, t in r["edit"] + r["ai"]:
            print(f"   {w:.2f} {t}")
        for t in r["notes"]:
            print("   note:", t)
