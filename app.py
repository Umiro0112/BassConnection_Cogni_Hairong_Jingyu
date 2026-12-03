from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import unicodedata
import uuid
from pathlib import Path

import cv2
import numpy as np
import qrcode
from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, url_for
from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
UPLOADS = DATA / "uploads"
DB = DATA / "postcards.json"
PUBLIC_URL = DATA / "public_url.txt"
MAX_VISIBLE = 20
ALLOWED = {"jpg", "jpeg", "png", "webp", "heic", "heif"}

# The filter intentionally focuses on clear profanity, threats, hate, and
# self-harm language. OCR text is checked in memory and is never stored.
BLOCKED_TEXT_PATTERNS = {
    "profanity": [
        r"\bf[\W_]*u[\W_]*c[\W_]*k(?:ing|er|ed|s)?\b",
        # Handwritten lowercase k is commonly recognized as R, X, or omitted.
        # Keep these variants scoped to the complete word so harmless words such
        # as "luck" and "duck" remain allowed.
        r"\bf[\W_]*u[\W_]*c[\W_]*(?:r|x)(?:ing|er|ed|s)?\b",
        r"\bf[\W_]*u[\W_]*k(?:ing|er|ed|s)?\b",
        r"\bs[\W_]*h[\W_]*i[\W_]*t(?:ty|s)?\b",
        r"\bb[\W_]*i[\W_]*t[\W_]*c[\W_]*h(?:es|y)?\b",
        r"\ba[\W_]*s[\W_]*s[\W_]*h[\W_]*o[\W_]*l[\W_]*e(?:s)?\b",
        r"\bc[\W_]*u[\W_]*n[\W_]*t(?:s)?\b",
        r"\bwhore(?:s)?\b",
        r"\bslut(?:s|ty)?\b",
    ],
    "threatening or harmful language": [
        r"\b(?:i(?:'ll| will| am going to)?\s+)?kill\s+(?:you|him|her|them|everyone)\b",
        r"\b(?:i(?:'ll| will| am going to)?\s+)?hurt\s+(?:you|him|her|them|everyone)\b",
        r"\b(?:shoot|stab|bomb)\s+(?:you|him|her|them|everyone|the school|the campus)\b",
        r"\bkill\s+(?:all|every)\s+\w+\b",
        r"\b(?:kill myself|end my life|commit suicide)\b",
    ],
    "hateful language": [
        r"\b(?:all|every)\s+\w+\s+(?:are|should be)\s+(?:killed|dead|exterminated)\b",
        r"\b(?:go back to|we do not want)\s+your\s+(?:country|people|kind)\b",
    ],
}

BLOCKED_COMPACT_PHRASES = {
    "操你妈",
    "草你妈",
    "草泥马",
    "傻逼",
    "煞笔",
    "妈的",
    "婊子",
    "去死",
    "杀了你",
    "我要杀你",
    "弄死你",
    "自杀",
}

DATA.mkdir(exist_ok=True)
UPLOADS.mkdir(exist_ok=True)
if not DB.exists():
    DB.write_text("[]\n", encoding="utf-8")

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
db_lock = threading.Lock()
rapid_ocr_lock = threading.Lock()
rapid_ocr_engine = None


def read_cards() -> list[dict]:
    with db_lock:
        try:
            return json.loads(DB.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []


def write_cards(cards: list[dict]) -> None:
    with db_lock:
        temp = DB.with_suffix(".tmp")
        temp.write_text(json.dumps(cards, indent=2), encoding="utf-8")
        temp.replace(DB)


def order_points(points: np.ndarray) -> np.ndarray:
    ordered = np.zeros((4, 2), dtype=np.float32)
    sums = points.sum(axis=1)
    diffs = np.diff(points, axis=1).ravel()
    ordered[0] = points[np.argmin(sums)]
    ordered[2] = points[np.argmax(sums)]
    ordered[1] = points[np.argmin(diffs)]
    ordered[3] = points[np.argmax(diffs)]
    return ordered


def extract_postcard(source: Path, destination: Path) -> tuple[bool, str]:
    raw = np.fromfile(str(source), dtype=np.uint8)
    image = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("This image format could not be read. Please use JPG, PNG, or WebP.")

    height, width = image.shape[:2]
    scale = min(1.0, 1400 / max(height, width))
    small = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(gray, 45, 140)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8), iterations=2)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

    candidate = None
    image_area = small.shape[0] * small.shape[1]
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        area = cv2.contourArea(contour)
        if area < image_area * 0.12 or area > image_area * 0.98:
            continue
        perimeter = cv2.arcLength(contour, True)
        polygon = cv2.approxPolyDP(contour, 0.025 * perimeter, True)
        if len(polygon) != 4 or not cv2.isContourConvex(polygon):
            continue
        candidate = polygon.reshape(4, 2).astype(np.float32) / scale
        break

    detected = candidate is not None
    if detected:
        rect = order_points(candidate)
        tl, tr, br, bl = rect
        target_w = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
        target_h = int(max(np.linalg.norm(tr - br), np.linalg.norm(tl - bl)))
        target_w = max(320, min(target_w, 1800))
        target_h = max(220, min(target_h, 1400))
        target = np.array([[0, 0], [target_w - 1, 0], [target_w - 1, target_h - 1], [0, target_h - 1]], dtype=np.float32)
        matrix = cv2.getPerspectiveTransform(rect, target)
        output = cv2.warpPerspective(image, matrix, (target_w, target_h))
        detail = "Postcard detected and straightened."
    else:
        output = image
        detail = "Rectangle was not detected, so the full photo was used."

    if output.shape[1] > 1600:
        ratio = 1600 / output.shape[1]
        output = cv2.resize(output, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", output, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        raise ValueError("The processed image could not be saved.")
    encoded.tofile(str(destination))
    return detected, detail


def extract_postcard_text(image_path: Path) -> str:
    """Extract printed and handwritten text with two independent OCR engines."""
    global rapid_ocr_engine
    try:
        import pytesseract
        from pytesseract import TesseractError, TesseractNotFoundError
    except ImportError as exc:
        raise RuntimeError("OCR is not installed.") from exc

    image = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
    if image is None:
        raise RuntimeError("The processed postcard could not be checked.")
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
    threshold = cv2.adaptiveThreshold(
        gray,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY,
        41,
        13,
    )
    configured_languages = os.environ.get("OCR_LANGS", "eng+chi_sim")
    texts: list[str] = []
    for candidate in (gray, threshold):
        try:
            texts.append(
                pytesseract.image_to_string(
                    candidate,
                    lang=configured_languages,
                    config="--oem 3 --psm 6",
                )
            )
        except TesseractError:
            if configured_languages == "eng":
                raise RuntimeError("OCR could not read this postcard.")
            try:
                texts.append(
                    pytesseract.image_to_string(candidate, lang="eng", config="--oem 3 --psm 6")
                )
            except (TesseractError, TesseractNotFoundError) as exc:
                raise RuntimeError("OCR could not read this postcard.") from exc
        except TesseractNotFoundError as exc:
            raise RuntimeError("OCR is temporarily unavailable.") from exc

    # Tesseract is useful for printed text but regularly misses small handwriting.
    # RapidOCR first locates text regions and then recognizes each region, giving
    # the upload an independent check at the original image resolution.
    try:
        from rapidocr import RapidOCR

        with rapid_ocr_lock:
            if rapid_ocr_engine is None:
                rapid_ocr_engine = RapidOCR()
            rapid_result = rapid_ocr_engine(str(image_path))
        rapid_texts = getattr(rapid_result, "txts", None) or []
        texts.extend(str(text) for text in rapid_texts if text)
    except Exception as exc:
        # Fail closed: do not accept a postcard if the handwriting check failed.
        raise RuntimeError("The handwriting safety check is temporarily unavailable.") from exc
    return "\n".join(texts).strip()


def find_blocked_content(text: str) -> str | None:
    """Return a moderation category for clearly disallowed text."""
    normalized = unicodedata.normalize("NFKC", text).lower()
    normalized = normalized.translate(
        str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t"})
    )
    for category, patterns in BLOCKED_TEXT_PATTERNS.items():
        if any(re.search(pattern, normalized, flags=re.IGNORECASE) for pattern in patterns):
            return category
    compact = re.sub(r"[^\w\u3400-\u9fff]", "", normalized)
    if any(phrase in compact for phrase in BLOCKED_COMPACT_PHRASES):
        return "profanity or harmful language"
    return None


@app.get("/")
def index():
    return render_template("kiosk.html")


@app.get("/upload")
def upload_page():
    return render_template("upload.html")


@app.post("/upload")
def upload_without_javascript():
    response = upload_card()
    status = 200
    if isinstance(response, tuple):
        response, status = response
    payload = response.get_json() or {}
    message = payload.get("detail") if payload.get("ok") else payload.get("error", "Upload failed.")
    return render_template(
        "upload_result.html",
        ok=bool(payload.get("ok")),
        blocked=payload.get("code") == "content_not_allowed",
        message=message,
    ), status


@app.post("/api/upload")
def upload_card():
    photo = request.files.get("photo")
    if not photo or not photo.filename:
        return jsonify(error="Choose or take a photo first."), 400
    extension = secure_filename(photo.filename).rsplit(".", 1)[-1].lower() if "." in photo.filename else "jpg"
    if extension not in ALLOWED:
        return jsonify(error="Please upload a JPG, PNG, WebP, or HEIC photo."), 400

    card_id = uuid.uuid4().hex[:12]
    original = UPLOADS / f"{card_id}-original.{extension}"
    processed = UPLOADS / f"{card_id}.jpg"
    photo.save(original)
    try:
        detected, detail = extract_postcard(original, processed)
    except ValueError as exc:
        original.unlink(missing_ok=True)
        return jsonify(error=str(exc)), 400
    finally:
        original.unlink(missing_ok=True)

    try:
        extracted_text = extract_postcard_text(processed)
    except RuntimeError:
        processed.unlink(missing_ok=True)
        return jsonify(
            error="The text safety check is temporarily unavailable. Please try again later.",
            code="moderation_unavailable",
        ), 503

    blocked_category = find_blocked_content(extracted_text)
    if blocked_category:
        processed.unlink(missing_ok=True)
        return jsonify(
            error=(
                "This postcard was not uploaded because it appears to contain profanity or harmful "
                "language. Please revise it and take a new photo."
            ),
            code="content_not_allowed",
        ), 422

    cards = read_cards()
    visible = [card for card in cards if not card.get("archived")]
    if len(visible) >= MAX_VISIBLE:
        oldest = min(visible, key=lambda card: card["created_at"])
        oldest["archived"] = True
        oldest["archived_at"] = time.time()

    occupied = {card.get("anchor") for card in cards if not card.get("archived")}
    available = [index for index in range(MAX_VISIBLE) if index not in occupied]
    anchor = available[0] if available else int(time.time()) % MAX_VISIBLE
    card = {
        "id": card_id,
        "created_at": time.time(),
        "archived": False,
        "anchor": anchor,
        "url": url_for("uploaded_file", filename=f"{card_id}.jpg"),
    }
    cards.append(card)
    write_cards(cards)
    return jsonify(ok=True, detected=detected, detail=detail, card=card)


@app.get("/api/postcards")
def postcards():
    cards = sorted(read_cards(), key=lambda card: card["created_at"])
    for card in cards:
        card["url"] = url_for("uploaded_file", filename=f"{card['id']}.jpg")
    return jsonify(
        version=max([card["created_at"] for card in cards], default=0),
        visible=[card for card in cards if not card.get("archived")],
        archived=[card for card in cards if card.get("archived")],
    )


@app.get("/uploads/<path:filename>")
def uploaded_file(filename: str):
    return send_from_directory(UPLOADS, filename)


@app.get("/qr.png")
def qr_code():
    public_base = PUBLIC_URL.read_text(encoding="utf-8").strip().rstrip("/") if PUBLIC_URL.exists() else ""
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    if public_base.startswith("https://"):
        upload_url = public_base + url_for("upload_page")
    elif request.is_secure or forwarded_proto == "https" or request.host.endswith(".colab.duke.edu"):
        upload_url = url_for("upload_page", _external=True, _scheme="https")
    else:
        host = request.host.split(":", 1)[0]
        port = request.host.rsplit(":", 1)[1] if ":" in request.host else "8000"
        if host in {"localhost", "127.0.0.1"}:
            try:
                probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                probe.connect(("8.8.8.8", 80))
                host = probe.getsockname()[0]
                probe.close()
            except OSError:
                pass
        upload_url = f"http://{host}:{port}{url_for('upload_page')}"
    qr = qrcode.make(upload_url)
    from io import BytesIO

    buffer = BytesIO()
    qr.save(buffer, format="PNG")
    response = app.response_class(buffer.getvalue(), mimetype="image/png")
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.get("/api/access")
def access_info():
    public_base = PUBLIC_URL.read_text(encoding="utf-8").strip().rstrip("/") if PUBLIC_URL.exists() else ""
    return jsonify(public_url=public_base or None)


@app.get("/health")
def health():
    return jsonify(ok=True)


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error="Photo is larger than 16 MB."), 413


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False)
