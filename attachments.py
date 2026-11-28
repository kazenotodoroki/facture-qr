"""Pièces jointes des factures et devis : justificatifs, tickets, plans… (images ou PDF).

Chaque pièce a un mode :
  - "pdf"     : ajoutée en annexe à la fin du PDF de la facture (image mise en page sur A4, PDF ajouté tel quel)
  - "mail"    : envoyée comme fichier séparé avec l'e-mail
  - "interne" : conservée avec la facture, jamais envoyée au client
"""
import io
import shutil
import uuid
from pathlib import Path

from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from db import DATA_DIR

ATT_DIR = DATA_DIR / "pieces"
MAX_BYTES = 20 * 1024 * 1024          # 20 Mo par fichier
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"}
ALLOWED_EXT = IMAGE_EXT | {".pdf"}
MODES = {"pdf": "Annexe du PDF", "mail": "Fichier séparé dans l'e-mail", "interne": "Interne (non envoyé)"}

try:  # photos iPhone (HEIC) : prises en charge si pillow-heif est installé
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIC_OK = True
except Exception:  # pragma: no cover - dépend de l'installation
    HEIC_OK = False


def _stored_name(name, ext):
    """Nom de fichier lisible et unique : 3f9a1c2b_ticket-essence.jpg"""
    import re
    import unicodedata
    stem = unicodedata.normalize("NFKD", Path(name).stem).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^A-Za-z0-9]+", "-", stem).strip("-")[:50] or "piece"
    return f"{uuid.uuid4().hex[:8]}_{stem}{ext}"


def _dir(invoice_id):
    return ATT_DIR / str(int(invoice_id))


def path_of(row):
    return _dir(row["invoice_id"]) / row["stored"]


def is_image(row):
    return Path(row["filename"]).suffix.lower() in IMAGE_EXT or (row.get("mime") or "").startswith("image/")


def list_for(conn, invoice_id):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM attachments WHERE invoice_id=? ORDER BY position, id", (invoice_id,))]


def save_upload(conn, invoice_id, storage, mode="pdf", label=""):
    """Enregistre un fichier envoyé par le formulaire. Lève ValueError avec un message lisible."""
    name = Path(storage.filename or "").name
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_EXT:
        raise ValueError(f"« {name} » : format non accepté (PDF, JPG, PNG, WEBP, GIF ou HEIC).")
    data = storage.read()
    if not data:
        raise ValueError(f"« {name} » est vide.")
    if len(data) > MAX_BYTES:
        raise ValueError(f"« {name} » dépasse 20 Mo.")
    mime = "application/pdf"
    if ext == ".pdf":
        try:
            r = PdfReader(io.BytesIO(data))
            if r.is_encrypted and not r.decrypt(""):
                raise ValueError(f"« {name} » est protégé par un mot de passe : il ne peut pas être joint.")
            if not r.pages:
                raise ValueError(f"« {name} » ne contient aucune page.")
        except ValueError:
            raise
        except Exception:
            raise ValueError(f"« {name} » n'est pas un PDF lisible.")
    else:
        if ext in (".heic", ".heif") and not HEIC_OK:
            raise ValueError(f"« {name} » : les photos HEIC (iPhone) ne sont pas prises en charge sur cet ordinateur. "
                             "Exportez-la en JPG, ou installez le module pillow-heif.")
        try:
            with Image.open(io.BytesIO(data)) as im:
                im.verify()
                fmt = (im.format or "").lower()
        except Exception:
            raise ValueError(f"« {name} » n'est pas une image lisible.")
        if ext in (".heic", ".heif"):     # converti en JPG pour l'affichage dans le navigateur et le PDF
            with Image.open(io.BytesIO(data)) as im:
                buf = io.BytesIO()
                ImageOps.exif_transpose(im).convert("RGB").save(buf, "JPEG", quality=90)
            data, ext, fmt = buf.getvalue(), ".jpg", "jpeg"
            name = Path(name).stem + ".jpg"
        mime = f"image/{'jpeg' if fmt in ('jpeg', 'jpg', 'mpo') else fmt or 'jpeg'}"
    if mode not in MODES:
        mode = "pdf"
    stored = _stored_name(name, ext)
    d = _dir(invoice_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / stored).write_bytes(data)
    pos = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM attachments WHERE invoice_id=?",
                       (invoice_id,)).fetchone()[0]
    label = (label or Path(name).stem.replace("_", " ").replace("-", " ")).strip()[:120]
    conn.execute("""INSERT INTO attachments(invoice_id, position, label, filename, stored, mime, size, mode)
                    VALUES (?,?,?,?,?,?,?,?)""", (invoice_id, pos, label, name, stored, mime, len(data), mode))
    return name


def delete_one(conn, att_id):
    row = conn.execute("SELECT * FROM attachments WHERE id=?", (att_id,)).fetchone()
    if row:
        path_of(dict(row)).unlink(missing_ok=True)
        conn.execute("DELETE FROM attachments WHERE id=?", (att_id,))


def delete_all(conn, invoice_id):
    conn.execute("DELETE FROM attachments WHERE invoice_id=?", (invoice_id,))
    shutil.rmtree(_dir(invoice_id), ignore_errors=True)


def copy_all(conn, src_id, dst_id):
    """Copie les pièces d'un document vers un autre (devis → facture)."""
    rows = list_for(conn, src_id)
    if not rows:
        return 0
    d = _dir(dst_id)
    d.mkdir(parents=True, exist_ok=True)
    for r in rows:
        src = path_of(r)
        if not src.exists():
            continue
        stored = _stored_name(r["filename"], src.suffix)
        shutil.copy2(src, d / stored)
        conn.execute("""INSERT INTO attachments(invoice_id, position, label, filename, stored, mime, size, mode)
                        VALUES (?,?,?,?,?,?,?,?)""",
                     (dst_id, r["position"], r["label"], r["filename"], stored, r["mime"], r["size"], r["mode"]))
    return len(rows)


def annex_list(rows):
    """Texte ajouté à la remarque de la facture pour signaler les annexes."""
    pdf = [r for r in rows if r["mode"] == "pdf"]
    if not pdf:
        return ""
    names = ", ".join(f"{i}. {r['label'] or r['filename']}" for i, r in enumerate(pdf, 1))
    return f"Annexe{'s' if len(pdf) > 1 else ''} : {names}"


def _image_page(row, idx, total, settings, invoice):
    """Une page A4 avec l'image ajustée, sous un petit en-tête « Annexe x / n »."""
    from pdfgen import INK, MUTED, _register_fonts, _ellipsis  # import tardif : polices déjà enregistrées
    _register_fonts()
    with Image.open(path_of(row)) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, "white")
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        im.thumbnail((2400, 2400))                       # garde le PDF léger
        w, h = im.size
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85, optimize=True)
    buf.seek(0)
    size = landscape(A4) if w > h * 1.15 else A4
    pw, ph = size
    out = io.BytesIO()
    c = canvas.Canvas(out, pagesize=size)
    acc = HexColor(settings.get("pdf_accent") or "#1F3A5F")
    c.setFillColor(acc)
    c.rect(0, ph - 2.5 * mm, pw, 2.5 * mm, stroke=0, fill=1)
    word = "Devis" if invoice.get("doc_type") == "quote" else "Facture"
    c.setFont("Inter-Medium", 7.5)
    c.setFillColor(acc)
    c.drawString(15 * mm, ph - 11 * mm, f"ANNEXE {idx} / {total}")
    c.setFont("Inter-SemiBold", 11)
    c.setFillColor(INK)
    c.drawString(15 * mm, ph - 17 * mm, _ellipsis(row["label"] or row["filename"], "Inter-SemiBold", 11, pw - 90 * mm))
    c.setFont("Inter-Regular", 8.5)
    c.setFillColor(MUTED)
    c.drawRightString(pw - 15 * mm, ph - 11 * mm, f"{word} N° {invoice['number']}")
    c.drawRightString(pw - 15 * mm, ph - 17 * mm, _ellipsis(row["filename"], "Inter-Regular", 8.5, 70 * mm))
    top, bottom, side = ph - 23 * mm, 12 * mm, 15 * mm
    bw, bh = pw - 2 * side, top - bottom
    scale = min(bw / w, bh / h)
    dw, dh = w * scale, h * scale
    c.drawImage(ImageReader(buf), side + (bw - dw) / 2, top - dh, dw, dh)
    c.showPage()
    c.save()
    out.seek(0)
    return PdfReader(out)


def append_to_pdf(pdf_path, rows, settings, invoice):
    """Ajoute à la fin du PDF les pièces en mode « pdf ». Retourne la liste des avertissements."""
    annex = [r for r in rows if r["mode"] == "pdf"]
    if not annex:
        return []
    warnings = []
    writer = PdfWriter()
    writer.append(PdfReader(str(pdf_path)))
    for i, r in enumerate(annex, 1):
        p = path_of(r)
        if not p.exists():
            warnings.append(f"Pièce introuvable : {r['filename']}")
            continue
        try:
            if is_image(r):
                writer.append(_image_page(r, i, len(annex), settings, invoice))
            else:
                reader = PdfReader(str(p))
                if reader.is_encrypted:
                    reader.decrypt("")
                writer.append(reader)
        except Exception as exc:
            warnings.append(f"« {r['filename']} » n'a pas pu être ajouté au PDF ({exc}).")
    tmp = Path(str(pdf_path) + ".tmp")
    with open(tmp, "wb") as fh:
        writer.write(fh)
    tmp.replace(pdf_path)
    return warnings
