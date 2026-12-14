"""Polices : police principale, et polices de secours pour les caractères qu'elle n'a pas.

La police principale (DejaVu, Arial ou Helvetica) ne contient ni le japonais, ni le chinois, ni
le coréen, ni les emojis. Pour chaque caractère absent, on cherche une police du système qui le
possède ; si aucune ne convient, le caractère est signalé (voir `missing_chars`).
"""
import html
import os
import re
import threading
import unicodedata

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

FONT_SETS = [
    ("DejaVu", [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf"]),
    ("ArialW", [
        r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\ariali.ttf", r"C:\Windows\Fonts\arialbi.ttf"]),
    ("ArialM", [
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Italic.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold Italic.ttf"]),
]

# (nom, fichier, n° de police dans un .ttc), par ordre de préférence. ReportLab ne lit que les
# polices TrueType : les polices Noto CJK (OpenType/CFF) ne sont donc pas utilisables.
FALLBACKS = [
    ("FbSymbol", r"C:\Windows\Fonts\seguisym.ttf", 0),
    ("FbMath", r"C:\Windows\Fonts\cambria.ttc", 1),
    ("FbJapanese", r"C:\Windows\Fonts\YuGothM.ttc", 0),
    ("FbJapanese2", r"C:\Windows\Fonts\msgothic.ttc", 0),
    ("FbChinese", r"C:\Windows\Fonts\msyh.ttc", 0),
    ("FbKorean", r"C:\Windows\Fonts\malgun.ttf", 0),
    ("FbEmoji", r"C:\Windows\Fonts\seguiemj.ttf", 0),
    ("FbThai", r"C:\Windows\Fonts\LeelawUI.ttf", 0),
    ("FbMacSymbol", "/System/Library/Fonts/Apple Symbols.ttf", 0),
    ("FbMacUnicode", "/System/Library/Fonts/Supplemental/Arial Unicode.ttf", 0),
    ("FbMacUnicode2", "/Library/Fonts/Arial Unicode.ttf", 0),
    ("FbWqy", "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
    ("FbWqyMicro", "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
    ("FbDroid", "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", 0),
    ("FbSymbola", "/usr/share/fonts/truetype/ancient-scripts/Symbola_hint.ttf", 0),
]

_lock = threading.RLock()
_main = None          # nom de la police principale, une fois chargée
_loaded = {}          # nom de police de secours -> caractères disponibles ({} si inutilisable)


def setup_font():
    """Enregistre la police principale (une seule fois) et renvoie son nom."""
    global _main
    with _lock:
        if _main is None:
            _main = _register_main()
        return _main


def _register_main():
    for name, paths in FONT_SETS:
        if all(os.path.exists(p) for p in paths):
            try:
                for tag, p in zip(("", "-B", "-I", "-BI"), paths):
                    pdfmetrics.registerFont(TTFont(name + tag, p))
                pdfmetrics.registerFontFamily(
                    name, normal=name, bold=name + "-B",
                    italic=name + "-I", boldItalic=name + "-BI")
                return name
            except Exception:  # noqa: BLE001
                continue
    return "Helvetica"


def _fallback_chars(name, path, index):
    """Caractères d'une police de secours, chargée seulement au premier besoin."""
    with _lock:
        if name not in _loaded:
            chars = {}
            if os.path.exists(path):
                try:
                    font = TTFont(name, path, subfontIndex=index)
                    pdfmetrics.registerFont(font)
                    pdfmetrics.registerFontFamily(name, normal=name, bold=name, italic=name,
                                                  boldItalic=name)
                    chars = font.face.charToGlyph
                except Exception:  # noqa: BLE001  (police illisible : on passe à la suivante)
                    chars = {}
            _loaded[name] = chars
        return _loaded[name]


def _in_font(ch, font):
    """Vrai si la police principale `font` sait dessiner `ch`."""
    face = getattr(pdfmetrics.getFont(font), "face", None)
    glyphs = getattr(face, "charToGlyph", None)
    if glyphs is not None:
        return ord(ch) in glyphs
    try:  # Helvetica et autres polices standard du PDF
        ch.encode("cp1252")
        return True
    except UnicodeEncodeError:
        return False


def _invisible(ch):
    """Caractères sans dessin propre (espaces, sélecteurs de variante, liants…)."""
    return (ch.isspace() or "\ufe00" <= ch <= "\ufe0f"
            or unicodedata.category(ch) in ("Cc", "Cf"))


def _assign(text, font):
    """caractère -> police de secours (None si aucune ne l'a), pour les caractères que `font`
    n'a pas. Une même police est préférée pour tout le texte : un mot chinois n'est ainsi pas
    dessiné moitié dans une police japonaise, moitié dans une autre."""
    need = {ch for ch in set(text) if not _invisible(ch) and not _in_font(ch, font)}
    if not need:
        return {}
    out = {ch: None for ch in need}
    ideographs = {ch for ch in need if unicodedata.category(ch) == "Lo"}
    for group in (ideographs, need - ideographs):
        left = set(group)
        if not left:
            continue
        for entry in FALLBACKS:  # une police qui a tout
            chars = _fallback_chars(*entry)
            if all(ord(ch) in chars for ch in left):
                out.update(dict.fromkeys(left, entry[0]))
                left = set()
                break
        for entry in FALLBACKS if left else ():  # sinon, caractère par caractère
            chars = _fallback_chars(*entry)
            for ch in [c for c in left if ord(c) in chars]:
                out[ch] = entry[0]
                left.discard(ch)
    return out


def runs(text, font):
    """Découpe `text` en [(police, morceau)] ; les caractères invisibles inconnus sont retirés."""
    table = _assign(text, font)
    out = []
    for ch in text:
        if _invisible(ch) and not ch.isspace() and not _in_font(ch, font):
            continue
        face = table.get(ch) or font
        if out and out[-1][0] == face:
            out[-1][1].append(ch)
        else:
            out.append((face, [ch]))
    return [(face, "".join(chars)) for face, chars in out]


_MARKUP = re.compile(r"(<[^>]*>)")


def markup(text, font):
    """Ajoute les polices de secours à un texte balisé pour ReportLab (Paragraph)."""
    if text.isascii():
        return text
    parts = _MARKUP.split(text)
    out = []
    for i, part in enumerate(parts):
        if i % 2 or part.isascii():
            out.append(part)
            continue
        for face, chunk in runs(html.unescape(part), font):
            chunk = html.escape(chunk, quote=False)
            out.append(chunk if face == font else f'<font name="{face}">{chunk}</font>')
    return "".join(out)


def missing_chars(text, font):
    """Caractères de `text` qu'aucune police disponible ne sait dessiner."""
    if text.isascii():
        return set()
    return {ch for ch, face in _assign(text, font).items() if face is None}


def needs_shaping(text):
    """Vrai pour les écritures de droite à gauche (arabe, hébreu) ou à ligatures obligatoires
    (devanagari, tamoul…) : leurs lettres existent mais seraient imprimées dans le mauvais
    ordre ou mal assemblées."""
    return any(unicodedata.bidirectional(ch) in ("R", "AL") or "\u0900" <= ch <= "\u0dff"
               for ch in text if ord(ch) > 0x58f)


def text_width(c, text, face, size, font=None):
    """Largeur de `text`. `face` : police voulue (grasse ou non) ; `font` : police de base."""
    return sum(c.stringWidth(chunk, face if f == (font or face) else f, size)
               for f, chunk in runs(text, font or face))


def draw_text(c, x, y, text, face, size, font=None):
    """Comme canvas.drawString, avec les polices de secours."""
    for f, chunk in runs(text, font or face):
        f = face if f == (font or face) else f
        c.setFont(f, size)
        c.drawString(x, y, chunk)
        x += c.stringWidth(chunk, f, size)
