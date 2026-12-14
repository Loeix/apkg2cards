"""Logique de conversion .apkg -> PDF de cartes recto-verso."""
import html
import io
import json
import os
import re
import sqlite3
import tempfile
import threading
import zipfile
from html.parser import HTMLParser
from urllib.parse import unquote

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import Image, Paragraph

from . import fonts, formats, package
from .fonts import setup_font
from .i18n import get_language, t, t_in


class ApkgError(Exception):
    """Erreur lisible par l'utilisateur. Le message est une clé de traduction (voir locales/),
    traduite dans la langue courante au moment de l'affichage."""

    def __init__(self, key, **params):
        super().__init__(key)
        self.key, self.params = key, params

    def __str__(self):
        return t(self.key, **self.params)


# --------------------------------------------------------------------------
# Couleurs
# --------------------------------------------------------------------------
DEFAULT_COLOR = "#2563eb"
TEXT_COLOR = colors.HexColor("#1f2937")


def parse_color(value):
    try:
        return colors.toColor(value)
    except Exception:
        raise ApkgError("err.bad_color", value=str(value))


def _luminance(c):
    return 0.299 * c.red + 0.587 * c.green + 0.114 * c.blue


def _mix(c, other, t):
    return colors.Color(c.red * (1 - t) + other.red * t,
                        c.green * (1 - t) + other.green * t,
                        c.blue * (1 - t) + other.blue * t)


def _hex(c):
    return "#%02x%02x%02x" % (round(c.red * 255), round(c.green * 255), round(c.blue * 255))


def make_theme(color):
    main = parse_color(color)
    lum = _luminance(main)
    return {
        "main": main,
        "tint": _mix(main, colors.white, 0.90),          # fond du verso
        "on": colors.white if lum < 0.65 else TEXT_COLOR,  # texte du bandeau
        # couleur du texte des trous (cloze), assez foncée pour rester lisible
        "accent": _hex(_mix(main, colors.black, 0.15 if lum <= 0.6 else 0.5)),
    }


# --------------------------------------------------------------------------
# Lecture du .apkg
# --------------------------------------------------------------------------
def _read_collection(dbpath):
    con = sqlite3.connect(dbpath)
    try:
        if package.has_new_schema(con):
            models, decks = package.read_models_and_decks(con)
        else:
            models, decks = map(json.loads,
                                con.execute("select models, decks from col").fetchone())
        notes = {nid: (mid, flds.split("\x1f"))
                 for nid, mid, flds in con.execute("select id, mid, flds from notes")}
        rows = con.execute(
            "select nid, did, odid, ord from cards order by did, nid, ord").fetchall()
    except (sqlite3.Error, ValueError, TypeError) as e:
        raise ApkgError("err.collection", detail=str(e))
    finally:
        con.close()
    return models, decks, notes, rows


def _read_tags(dbpath):
    """nid -> étiquettes (texte séparé par des espaces). Vide si la colonne n'existe pas."""
    con = sqlite3.connect(dbpath)
    try:
        return {nid: tags or "" for nid, tags in con.execute("select id, tags from notes")}
    except sqlite3.Error:
        return {}
    finally:
        con.close()


class LazyMedia:
    """Médias du .apkg, extraits seulement quand une carte en a besoin."""

    def __init__(self, zf, mapping, tmpdir, compressed=False):
        names = set(zf.namelist())
        self._zf, self._tmp, self._compressed = zf, tmpdir, compressed
        self._num = {fname: num for num, fname in mapping.items() if num in names}
        self._done = {}
        self._lock = threading.Lock()

    def get(self, name, default=None):
        num = self._num.get(name)
        if num is None:
            return default
        with self._lock:
            if name not in self._done:
                try:
                    self._done[name] = self._extract(num)
                except Exception:  # média abîmé : traité (et signalé) comme absent
                    self._done[name] = None
            return self._done[name] or default

    def _extract(self, num):
        if not self._compressed:
            return self._zf.extract(num, self._tmp)
        path = os.path.join(self._tmp, f"media-{len(self._done)}")
        with self._zf.open(num) as src:
            package.decompress_to(src, path)
        return path


class Collection:
    """Un .apkg ouvert : paquets, notes et cartes. À fermer avec close() (ou `with`)."""

    def __init__(self, apkg):
        self.path = apkg
        self._tmp = tempfile.TemporaryDirectory()
        self._zf = None
        try:
            self._open(apkg)
        except Exception:
            self.close()
            raise

    def _open(self, apkg):
        try:
            self._zf = zipfile.ZipFile(apkg)
        except (zipfile.BadZipFile, OSError) as e:
            raise ApkgError("err.open", detail=str(e))
        names = self._zf.namelist()
        # Un paquet récent contient aussi un collection.anki2 factice (« mets Anki à jour »),
        # d'où l'ordre : du plus récent au plus ancien.
        dbname = next((n for n in ("collection.anki21b", "collection.anki21", "collection.anki2")
                       if n in names), None)
        if dbname is None:
            raise ApkgError("err.invalid_apkg")
        recent = dbname == "collection.anki21b"
        if recent and "meta" in names and package.package_version(
                self._zf.read("meta")) > package.LATEST_VERSION:
            raise ApkgError("err.new_format")
        dbpath = os.path.join(self._tmp.name, dbname)
        try:
            if recent:
                with self._zf.open(dbname) as src:
                    package.decompress_to(src, dbpath)
            else:
                self._zf.extract(dbname, self._tmp.name)
        except Exception as e:
            raise ApkgError("err.collection", detail=str(e))
        mapping = {}
        if "media" in names:
            try:
                raw = self._zf.read("media")
                mapping = (package.read_media_map(raw) if recent
                           else json.loads(raw.decode("utf-8")))
            except Exception:
                mapping = {}
        self.media = LazyMedia(self._zf, mapping, self._tmp.name, compressed=recent)
        self.models, self.decks, self.notes, self._rows = _read_collection(dbpath)
        self.tags = _read_tags(dbpath)

    def deck_names(self):
        return sorted(d["name"] for d in self.decks.values())

    def note_types(self):
        """Types de notes utilisés : [{"name", "fields", "notes", "type"}], triés par nom."""
        counts = {}
        for mid, _ in self.notes.values():
            counts[str(mid)] = counts.get(str(mid), 0) + 1
        out = []
        for mid, n in counts.items():
            model = self.models.get(mid)
            if model:
                out.append({"name": model.get("name", mid), "notes": n,
                            "fields": formats.field_names(model), "type": model.get("type", 0),
                            "model": model})
        return sorted(out, key=lambda m: m["name"].lower())

    def cards(self, deck=None, include_reversed=False, accent="#1a5fb4", limit=None,
              formats_book=None, theme=None, lang=None, model_name=None):
        """Liste de (recto, verso, nom_du_paquet).

        Recto et verso sont des listes d'éléments (rendu d'après les modèles Anki) ou des
        `RichSide` (rendu d'après un format de note : voir formats.py). `model_name` ne garde
        que les cartes de ce type de note (aperçu de l'éditeur de format)."""
        from .cssstyle import Skin
        from .richcard import RichSide

        book = formats_book if formats_book is not None else formats.FormatBook()
        lang = lang or get_language()
        main = (theme or make_theme(DEFAULT_COLOR))["main"]
        skins, out, seen = {}, [], set()
        for nid, did, odid, ord_ in self._rows:
            deck_name = self.decks.get(str(odid or did), {}).get("name", "")
            if deck and deck.lower() not in deck_name.lower():
                continue
            if nid not in self.notes:
                continue
            mid, flds = self.notes[nid]
            model = self.models.get(str(mid))
            if not model:
                continue
            if model_name is not None and model.get("name") != model_name:
                continue
            short = deck_name.split("::")[-1]
            fmt = book.for_model(model)
            if fmt is not None:
                if model.get("type") != 1:  # un format décrit la note entière : une seule carte
                    if nid in seen:         # (sauf les trous : un trou = une carte)
                        continue
                    seen.add(nid)
                names = formats.field_names(model)
                fields = {n: (flds[i] if i < len(flds) else "") for i, n in enumerate(names)}
                key = (model.get("name"), fmt.get("css", True))
                if key not in skins:
                    skins[key] = (Skin.from_css(model.get("css", "")) if fmt.get("css", True)
                                  else Skin.from_color(main))
                cloze = (lambda rev: (ord_ + 1, rev)) if model.get("type") == 1 else None
                tags = self.tags.get(nid, "")
                sides = [RichSide(formats.resolve_side(
                    fmt, side, fields, tags, short, lang,
                    cloze=cloze(side == "back") if cloze else None), skins[key])
                    for side in ("front", "back")]
                if sides[0] or sides[1]:
                    out.append((sides[0], sides[1], short))
                    if limit and len(out) >= limit:
                        break
                continue
            if model.get("type") != 1 and not include_reversed:
                if nid in seen:
                    continue
                seen.add(nid)
            sides = build_card_sides(model, flds, ord_, extra={
                "Tags": self.tags.get(nid, ""), "Deck": short, "Subdeck": short})
            if not sides:
                continue
            fi, bi = to_items(sides[0], accent), to_items(sides[1], accent)
            if fi or bi:
                out.append((fi, bi, short))
                if limit and len(out) >= limit:
                    break
        return out

    def close(self):
        if self._zf is not None:
            try:
                self._zf.close()
            except Exception:
                pass
            self._zf = None
        try:
            self._tmp.cleanup()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def list_decks(apkg):
    """Noms des paquets contenus dans le .apkg."""
    with Collection(apkg) as col:
        return col.deck_names()


# --------------------------------------------------------------------------
# Rendu des templates Anki
# --------------------------------------------------------------------------
_CLOZE_TOKEN = re.compile(r"\{\{c(\d+(?:,\d+)*)::|\}\}")
HR_RE = re.compile(r"<hr\s+id=[\"']?answer[\"']?\s*/?>", re.I)


def _parse_cloze(text):
    """Texte à trous -> arbre : liste de textes et de trous {"nums", "raw", "nodes", "hint"}."""
    root = {"nodes": []}
    stack, pos = [root], 0

    def add(chunk):
        if chunk:
            stack[-1]["nodes"].append(chunk)

    for m in _CLOZE_TOKEN.finditer(text):
        if m.group(1):
            add(text[pos:m.start()])
            stack.append({"nums": {int(n) for n in m.group(1).split(",")}, "raw": m.group(0),
                          "nodes": [], "hint": None})
        elif len(stack) > 1:
            add(text[pos:m.start()])
            done = stack.pop()
            for i, node in enumerate(done["nodes"]):  # l'indice suit le premier « :: »
                if isinstance(node, str) and "::" in node:
                    done["nodes"][i], done["hint"] = node.split("::", 1)
                    break
            stack[-1]["nodes"].append(done)
        else:
            continue  # « }} » hors d'un trou : simple texte
        pos = m.end()
    add(text[pos:])
    while len(stack) > 1:  # trou jamais refermé : on rend le texte tel qu'il est écrit
        open_ = stack.pop()
        stack[-1]["nodes"] += [open_["raw"], *open_["nodes"]]
    return root["nodes"]


def apply_cloze(text, n, reveal):
    """Cache (ou révèle) le trou n° `n`. Les trous peuvent être imbriqués, ou porter plusieurs
    numéros ({{c1,2::…}})."""
    def out(nodes, active):
        return "".join(node if isinstance(node, str) else one(node, active) for node in nodes)

    def one(node, active):
        if n not in node["nums"] or active:
            return out(node["nodes"], active)
        if reveal:
            return f"<cl>{out(node['nodes'], True)}</cl>"
        return f"<cl>[{node['hint'] or '...'}]</cl>"

    return out(_parse_cloze(text), False)


def plain(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s))


def render(tmpl, fields, front_side="", cloze_n=None, reveal=False):
    def cond(m):
        neg, name, inner = m.group(1) == "^", m.group(2).strip(), m.group(3)
        has = bool(plain(fields.get(name, "")).strip())
        return inner if has != neg else ""

    prev = None
    while prev != tmpl:
        prev = tmpl
        tmpl = re.sub(r"\{\{([#^])([^}]+)\}\}(.*?)\{\{/\2\}\}", cond, tmpl, flags=re.S)

    def sub(m):
        name = m.group(1).strip()
        if name == "FrontSide":
            return front_side
        parts = name.split(":")
        field, filters = parts[-1], parts[:-1]
        if "type" in filters or "hint" in filters:
            return ""
        value = fields.get(field, "")
        if "cloze" in filters:
            return apply_cloze(value, cloze_n or 1, reveal)
        if "text" in filters:
            return plain(value)
        return value

    return re.sub(r"\{\{([^}]+)\}\}", sub, tmpl)


def build_card_sides(model, flds, ord_, extra=None):
    names = [f["name"] for f in sorted(model["flds"], key=lambda f: f["ord"])]
    fields = {n: (flds[i] if i < len(flds) else "") for i, n in enumerate(names)}
    for key, value in (extra or {}).items():  # Tags, Deck… (champs spéciaux d'Anki)
        fields.setdefault(key, value)
    is_cloze = model.get("type") == 1
    tmpls = model["tmpls"]
    t = tmpls[0] if is_cloze else (tmpls[ord_] if ord_ < len(tmpls) else None)
    if t is None:
        return None
    n = ord_ + 1 if is_cloze else None
    front = render(t["qfmt"], fields, cloze_n=n, reveal=False)
    back = render(t["afmt"], fields, front_side="@@FS@@", cloze_n=n, reveal=True)
    m = HR_RE.search(back)
    back = back[m.end():] if m else back.replace("@@FS@@", "")
    return front, back


# --------------------------------------------------------------------------
# HTML Anki -> blocs (paragraphes ReportLab / images)
# --------------------------------------------------------------------------
TAGMAP = {
    "b": ["b"], "strong": ["b"], "i": ["i"], "em": ["i"], "u": ["u"],
    "sup": ["super"], "sub": ["sub"],
    "cl": ["b", 'font color="ACCENT"'],
}
BLOCK = {"div", "p", "li", "tr", "ul", "ol", "table",
         "h1", "h2", "h3", "h4", "h5", "h6"}


class _Conv(HTMLParser):
    def __init__(self, accent="#1a5fb4"):
        super().__init__(convert_charrefs=True)
        self.accent = accent
        self.items, self.buf = [], []
        self.stack, self.stack_start = [], []
        self.skip = 0

    def flush(self):
        body = "".join(self.buf)
        body = re.sub(r"^(\s|<br/>)+|(\s|<br/>)+$", "", body)
        if re.sub(r"<[^>]+>", "", body).strip():
            pre = "".join(f"<{t}>" for t in self.stack_start)
            post = "".join(f"</{t.split()[0]}>" for t in reversed(self.stack))
            self.items.append(("p", pre + body + post))
        self.buf = []
        self.stack_start = list(self.stack)

    def _opens(self, tag):
        return [t.replace("ACCENT", self.accent) for t in TAGMAP[tag]]

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.skip += 1
        elif tag == "br":
            self.buf.append("<br/>")
        elif tag == "img":
            src = dict(attrs).get("src")
            if src:
                self.flush()
                self.items.append(("img", unquote(src)))
        elif tag in TAGMAP:
            for t in self._opens(tag):
                self.buf.append(f"<{t}>")
                self.stack.append(t)
        elif tag in BLOCK:
            self.flush()
            if tag == "li":
                self.buf.append("• ")

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.skip = max(0, self.skip - 1)
        elif tag in TAGMAP:
            for t in reversed(self._opens(tag)):
                if self.stack and self.stack[-1] == t:
                    self.stack.pop()
                    self.buf.append(f"</{t.split()[0]}>")
        elif tag in BLOCK:
            self.flush()

    def handle_data(self, data):
        if not self.skip:
            self.buf.append(html.escape(data.replace("\n", " "), quote=False))


def to_items(raw, accent="#1a5fb4"):
    raw = re.sub(r"\[sound:[^\]]*\]", "", raw)
    c = _Conv(accent)
    c.feed(raw)
    c.flush()
    return c.items


# --------------------------------------------------------------------------
# Dessin
# --------------------------------------------------------------------------
def _make_flowables(items, size, aw, ah, font, media, scale):
    style = ParagraphStyle("c", fontName=font, fontSize=size, leading=size * 1.25,
                           alignment=TA_CENTER, textColor=TEXT_COLOR)
    flows = []
    for kind, val in items:
        if kind == "p":
            try:
                flows.append(Paragraph(fonts.markup(val, font), style))
            except Exception:
                flows.append(Paragraph(fonts.markup(html.escape(plain(val)), font), style))
        else:
            path = media.get(os.path.basename(val))
            try:
                iw, ih = ImageReader(path).getSize()
                r = min(aw / iw, ah * 0.7 * scale / ih, 1.5)
                flows.append(Image(path, iw * r, ih * r))
            except Exception:
                flows.append(Paragraph("[image]", style))
    return flows


def _draw_content(c, items, x, y, w, h, font, media, base_size):
    """Dessine le contenu centré ; renvoie True si ça déborde même réduit."""
    pad = 4 * mm
    aw, ah = w - 2 * pad, h - 2 * pad
    gap = 3
    scale = 1.0
    while True:
        size = max(5, base_size * scale)
        flows = _make_flowables(items, size, aw, ah, font, media, scale)
        heights = [f.wrapOn(c, aw, 10 ** 6)[1] for f in flows]
        total = sum(heights) + gap * max(0, len(flows) - 1)
        if total <= ah or scale <= 0.3:
            break
        scale -= 0.05
    cur = y + pad + ah - max(0, (ah - total) / 2)
    for f, hgt in zip(flows, heights):
        cur -= hgt
        if isinstance(f, Image):
            f.drawOn(c, x + pad + (aw - f.drawWidth) / 2, cur)
        else:
            f.drawOn(c, x + pad, cur)
        cur -= gap
    return total > ah


def _draw_card(c, x, y, w, h, items, side, deck, font, media, base_size, theme, labels):
    """Carte arrondie avec bandeau coloré (QUESTION / RÉPONSE + nom du paquet)."""
    r, band, main = 3.5 * mm, 8 * mm, theme["main"]
    bold = "Helvetica-Bold" if font == "Helvetica" else font + "-B"

    # fond (blanc au recto, teinté au verso) + bandeau, découpés aux coins arrondis
    c.saveState()
    path = c.beginPath()
    path.roundRect(x, y, w, h, r)
    c.clipPath(path, stroke=0, fill=0)
    c.setFillColor(colors.white if side == 0 else theme["tint"])
    c.rect(x, y, w, h, stroke=0, fill=1)
    c.setFillColor(main)
    c.rect(x, y + h - band, w, band, stroke=0, fill=1)
    c.restoreState()

    # contour : sert aussi de guide de découpe
    c.saveState()
    c.setStrokeColor(main)
    c.setLineWidth(1.2)
    c.roundRect(x, y, w, h, r, stroke=1, fill=0)
    c.restoreState()

    # libellés du bandeau
    label = labels[side]
    ty = y + h - band / 2 - 2.7
    c.setFillColor(theme["on"])
    c.setFont(bold, 7.5)
    c.drawString(x + 4 * mm, ty, label)
    maxw = w - 12 * mm - c.stringWidth(label, bold, 7.5)
    name = deck
    if fonts.text_width(c, name, font, 7) > maxw:
        while name and fonts.text_width(c, name + "…", font, 7) > maxw:
            name = name[:-1]
        name = name + "…" if name else ""
    fonts.draw_text(c, x + w - 4 * mm - fonts.text_width(c, name, font, 7), ty, name, font, 7)

    if hasattr(items, "draw"):  # côté décrit par un format (richcard.RichSide)
        return items.draw(c, x, y, w, h - band, font, media, base_size)
    return _draw_content(c, items, x, y, w, h - band, font, media, base_size)


GAP = 1.5 * mm  # espace entre cartes : la découpe n'a pas à être parfaite


def _geometry(cols, rows, margin, landscape):
    if cols < 1 or rows < 1:
        raise ApkgError("err.grid_min")
    page = A4[::-1] if landscape else A4
    W, H = page
    m = margin * mm
    cw, ch = (W - 2 * m) / cols, (H - 2 * m) / rows
    if cw < 25 * mm or ch < 20 * mm:
        raise ApkgError("err.too_small")
    return page, m, cw, ch


def _mirror_cols(landscape, flip):
    """Au verso, on miroite l'axe autour duquel la feuille est retournée."""
    long_edge_is_vertical = not landscape
    return (flip == "long") == long_edge_is_vertical


def _draw_sheet(c, chunk, side, page, m, cw, ch, cols, rows, mirror_cols, font, media,
                base_size, theme, labels):
    """Dessine une page de cartes (side 0 = recto, 1 = verso en miroir). Renvoie le nombre
    de faces dont le texte a dû être très réduit."""
    H = page[1]
    overflow = 0
    for i, card in enumerate(chunk):
        col_i, row_i = i % cols, i // cols
        if side == 1:
            if mirror_cols:
                col_i = cols - 1 - col_i
            else:
                row_i = rows - 1 - row_i
        x = m + col_i * cw + GAP
        y = H - m - (row_i + 1) * ch + GAP
        if _draw_card(c, x, y, cw - 2 * GAP, ch - 2 * GAP, card[side], side,
                      card[2], font, media, base_size, theme, labels):
            overflow += 1
    return overflow


MATH_RE = re.compile(r"\\\(|\\\[|\[latex\]|\[\${1,2}\]", re.I)


def inspect_cards(cards, media, font):
    """Ce qui ne pourra pas être imprimé correctement, pour en avertir l'utilisateur :
    images absentes du paquet ou illisibles, caractères sans police, formules, écritures non
    gérées. Les trois premiers sont des listes triées, les autres un nombre de cartes."""
    absent, unreadable, chars, readable = set(), set(), set(), set()
    math = shaping = 0
    for front, back, deck in cards:
        texts = [deck]
        for side in (front, back):
            texts += side.texts() if hasattr(side, "texts") else [
                plain(v) for k, v in side if k == "p"]
            for src in (side.images() if hasattr(side, "images") else
                        [v for k, v in side if k == "img"]):
                name = os.path.basename(src)
                if name in absent or name in unreadable or name in readable:
                    continue
                path = media.get(name)
                if not path:
                    absent.add(name)
                    continue
                try:
                    ImageReader(path).getSize()
                    readable.add(name)
                except Exception:
                    unreadable.add(name)
        text = "\n".join(texts)
        chars |= fonts.missing_chars(text, font)
        math += bool(MATH_RE.search(text))
        shaping += fonts.needs_shaping(text)
    return {"missing_images": sorted(absent), "unreadable_images": sorted(unreadable),
            "missing_chars": sorted(chars), "math_cards": math, "shaping_cards": shaping}


def _some(values, sep=", ", limit=5):
    return sep.join(values[:limit]) + ("…" if len(values) > limit else "")


def warning_lines(result):
    """Avertissements d'une conversion (résultat de convert()), traduits, un par ligne."""
    out = []
    if result.get("overflow"):
        out.append(t("warn.overflow", n=result["overflow"]))
    for key in ("missing_images", "unreadable_images"):
        if result.get(key):
            out.append(t("warn." + key, n=len(result[key]), names=_some(result[key])))
    if result.get("missing_chars"):
        out.append(t("warn.missing_chars", n=len(result["missing_chars"]),
                     chars=_some(result["missing_chars"], " ", 12)))
    for key in ("math_cards", "shaping_cards"):
        if result.get(key):
            out.append(t("warn." + key, n=result[key]))
    return out


def _check_writable(path):
    """Échoue tout de suite si le PDF existant est verrouillé (ouvert dans un lecteur)."""
    if os.path.exists(path):
        try:
            with open(path, "r+b"):
                pass
        except OSError as e:
            raise ApkgError("err.write", path=path, detail=e.strerror or str(e))


def convert(apkg, output=None, cols=2, rows=4, margin=8.0, font_size=16.0,
            landscape=False, flip="long", deck=None, include_reversed=False,
            color=DEFAULT_COLOR, lang=None, formats=None, on_progress=None):
    """Convertit `apkg` en PDF. `lang` : langue des libellés des cartes (défaut : langue courante).
    `formats` : FormatBook (formats de notes) ; par défaut, seul le QCM est reconnu automatiquement.
    Renvoie un dict : output, cards, pages, overflow, et les problèmes relevés par
    inspect_cards() (voir aussi warning_lines()).

    Une carte physique a deux faces : par défaut, on ne garde qu'une carte par note
    (hors cloze), ce qui évite les doublons des types « Basique (et carte inversée) ».
    Mets `include_reversed=True` pour imprimer aussi les cartes inversées.
    """
    theme = make_theme(color)
    labels = card_labels(lang)
    page, m, cw, ch = _geometry(cols, rows, margin, landscape)
    out = output or os.path.splitext(apkg)[0] + "_cartes.pdf"
    _check_writable(out)

    with Collection(apkg) as col:
        cards = col.cards(deck, include_reversed, theme["accent"], formats_book=formats,
                          theme=theme, lang=lang)
        if not cards:
            raise ApkgError("err.no_cards")

        font = setup_font()
        problems = inspect_cards(cards, col.media, font)
        c = canvas.Canvas(out, pagesize=page)
        c.setTitle("Flashcards")

        mirror = _mirror_cols(landscape, flip)
        per = cols * rows
        overflow = 0
        for start in range(0, len(cards), per):
            chunk = cards[start:start + per]
            for side in (0, 1):
                overflow += _draw_sheet(c, chunk, side, page, m, cw, ch, cols, rows, mirror,
                                        font, col.media, font_size, theme, labels)
                c.showPage()
            if on_progress:
                on_progress(min(start + per, len(cards)), len(cards))
        try:
            c.save()
        except OSError as e:
            raise ApkgError("err.write", path=out, detail=e.strerror or str(e))

    return {"output": out, "cards": len(cards),
            "pages": -(-len(cards) // per) * 2, "overflow": overflow, **problems}


# --------------------------------------------------------------------------
# Aperçu d'une carte (PDF de 2 pages : recto, verso) pour l'interface
# --------------------------------------------------------------------------
def card_labels(lang=None):
    """Libellés imprimés sur le bandeau : (recto, verso)."""
    lang = lang or get_language()
    return t_in(lang, "card.front"), t_in(lang, "card.back")


def render_page_preview(col=None, deck=None, include_reversed=False, color=DEFAULT_COLOR,
                        cols=2, rows=4, margin=8.0, font_size=16.0, landscape=False,
                        flip="long", lang=None, formats=None, model_name=None):
    """Dessine la première page telle qu'elle sera imprimée : recto puis verso en miroir.

    Utilise les premières cartes de `col` si fourni (sinon une carte d'exemple répétée).
    Même code de mise en page que convert() : ce que tu vois est ce que tu imprimes.
    Renvoie {"pdf", "size_pt", "card_mm", "sample", "landscape", "per_page", "shown"}.
    """
    theme = make_theme(color)
    lang = lang or get_language()
    labels = card_labels(lang)
    page, m, cw, ch = _geometry(cols, rows, margin, landscape)
    per = cols * rows

    cards, media = [], {}
    if col is not None:
        cards = col.cards(deck, include_reversed, theme["accent"], limit=per,
                          formats_book=formats, theme=theme, lang=lang, model_name=model_name)
        media = col.media
    sample = not cards
    if sample:
        one = (to_items(t_in(lang, "sample.front"), theme["accent"]),
               to_items(t_in(lang, "sample.back"), theme["accent"]),
               t_in(lang, "sample.deck"))
        cards, media = [one] * per, {}

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=page)
    font = setup_font()
    mirror = _mirror_cols(landscape, flip)
    for side in (0, 1):
        c.setFillColor(colors.white)  # la feuille de papier
        c.rect(0, 0, page[0], page[1], stroke=0, fill=1)
        _draw_sheet(c, cards, side, page, m, cw, ch, cols, rows, mirror, font, media,
                    font_size, theme, labels)
        c.showPage()
    c.save()
    return {"pdf": buf.getvalue(), "size_pt": page,
            "card_mm": ((cw - 2 * GAP) / mm, (ch - 2 * GAP) / mm), "sample": sample,
            "landscape": landscape, "per_page": per, "shown": len(cards)}


def render_preview(col=None, deck=None, include_reversed=False, color=DEFAULT_COLOR,
                   cols=2, rows=4, margin=8.0, font_size=16.0, landscape=False,
                   background="#ffffff", lang=None, formats=None, model_name=None, index=0):
    """Dessine une seule carte (recto + verso) à la taille réelle de la grille choisie.

    Utilise la carte n° `index` (0 = première) de `col` si fourni, sinon une carte d'exemple.
    Renvoie {"pdf": bytes, "size_pt": (w, h), "card_mm": (w, h), "sample": bool}.
    """
    theme = make_theme(color)
    lang = lang or get_language()
    labels = card_labels(lang)
    _, _, cw, ch = _geometry(cols, rows, margin, landscape)
    w, h = cw - 2 * GAP, ch - 2 * GAP

    card, media = None, {}
    if col is not None:
        found = col.cards(deck, include_reversed, theme["accent"], limit=index + 1,
                          formats_book=formats, theme=theme, lang=lang, model_name=model_name)
        if found:
            card, media = found[-1], col.media  # la n-ième carte, ou la dernière s'il y en a moins
    sample = card is None
    if sample:
        card = (to_items(t_in(lang, "sample.front"), theme["accent"]),
                to_items(t_in(lang, "sample.back"), theme["accent"]),
                t_in(lang, "sample.deck"))

    pad = 4 * mm
    pw, ph = w + 2 * pad, h + 2 * pad
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(pw, ph))
    font = setup_font()
    bg = parse_color(background)
    for side in (0, 1):
        c.setFillColor(bg)
        c.rect(0, 0, pw, ph, stroke=0, fill=1)
        _draw_card(c, pad, pad, w, h, card[side], side, card[2], font, media, font_size,
                   theme, labels)
        c.showPage()
    c.save()
    return {"pdf": buf.getvalue(), "size_pt": (pw, ph),
            "card_mm": (w / mm, h / mm), "sample": sample}
