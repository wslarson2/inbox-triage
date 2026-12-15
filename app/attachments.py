"""Pull readable text out of attachments: PDF text, and OCR for images
(screenshots, photographed bills, MMS pictures). Everything runs locally."""
import io
import re

MAX_BYTES = 8 * 1024 * 1024
MAX_TEXT = 3000


def _clean(t: str) -> str:
    t = re.sub(r"[ \t]+", " ", t or "")
    t = re.sub(r"\n\s*\n+", "\n", t)
    return t.strip()[:MAX_TEXT]


def pdf_text(data: bytes) -> str:
    from pypdf import PdfReader
    r = PdfReader(io.BytesIO(data))
    out = []
    for page in r.pages[:6]:
        try:
            out.append(page.extract_text() or "")
        except Exception:
            continue
        if sum(map(len, out)) > MAX_TEXT:
            break
    return _clean("\n".join(out))


def image_text(data: bytes) -> str:
    import pytesseract
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    img.thumbnail((2000, 2000))
    text = _clean(pytesseract.image_to_string(img.convert("L"), timeout=30))
    # Photos of people/places OCR to noise; keep only text-like output.
    words = re.findall(r"[A-Za-z]{3,}", text)
    return text if len(words) >= 3 else ""


def extract(name: str, mime: str, data: bytes) -> str:
    """Text found in one attachment, or '' (never raises)."""
    if not data or len(data) > MAX_BYTES:
        return ""
    mime = (mime or "").lower()
    name = name or ""
    try:
        if mime == "application/pdf" or name.lower().endswith(".pdf"):
            return pdf_text(data)
        if mime.startswith("image/") and len(data) > 4_000:      # skip icons/logos
            return image_text(data)
    except Exception as e:
        print(f"[attachments] {name}: {type(e).__name__}: {e}", flush=True)
    return ""


def render(name: str, text: str) -> str:
    return f"\n[{name or 'attachment'}]\n{text}" if text else ""
