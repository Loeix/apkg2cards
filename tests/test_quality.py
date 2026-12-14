"""Contenu qui se perdait sans prévenir : images des QCM, trous imbriqués, caractères sans
police, PDF verrouillé… et les avertissements correspondants."""
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PIL import Image  # noqa: E402

from apkg2cards import ApkgError, cli, convert, fonts, i18n  # noqa: E402
from apkg2cards.core import apply_cloze, warning_lines  # noqa: E402

BASIC = {"name": "Basique", "type": 0, "css": "",
         "flds": [{"name": "Front", "ord": 0}, {"name": "Back", "ord": 1}],
         "tmpls": [{"qfmt": "{{Front}}", "afmt": "{{FrontSide}}<hr id=answer>{{Back}}"}]}
QCM = {"name": "QCM", "type": 0, "css": "",
       "flds": [{"name": n, "ord": i} for i, n in enumerate(
           ["Question", "A", "B", "C", "Reponse", "Explication"])],
       "tmpls": [{"qfmt": "{{Question}}", "afmt": "{{Reponse}}"}]}


def picture(fmt="PNG", color="red"):
    buf = io.BytesIO()
    Image.new("RGB", (80, 60), color).save(buf, fmt)
    return buf.getvalue()


def make_deck(folder, model, notes, media=None, deck="Paquet"):
    """Petit .apkg : une carte par note. `media` : nom de fichier -> contenu."""
    db = os.path.join(folder, "collection.anki21")
    if os.path.exists(db):
        os.remove(db)
    con = sqlite3.connect(db)
    con.execute("create table col(models text, decks text)")
    con.execute("create table notes(id int, mid int, flds text, tags text)")
    con.execute("create table cards(id int, nid int, did int, odid int, ord int)")
    con.execute("insert into col values(?,?)",
                (json.dumps({"1": model}), json.dumps({"1": {"name": deck}})))
    for i, fields in enumerate(notes, 1):
        con.execute("insert into notes values(?,1,?,'')", (i, "\x1f".join(fields)))
        con.execute("insert into cards values(?,?,1,0,0)", (i, i))
    con.commit()
    con.close()
    path = os.path.join(folder, "deck.apkg")
    media = media or {}
    with zipfile.ZipFile(path, "w") as z:
        z.write(db, "collection.anki21")
        z.writestr("media", json.dumps({str(i): name for i, name in enumerate(media)}))
        for i, data in enumerate(media.values()):
            z.writestr(str(i), data)
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.out = os.path.join(self.dir, "o.pdf")
        i18n.set_language("en")

    def tearDown(self):
        self.tmp.cleanup()

    def run_deck(self, model, notes, media=None, **kw):
        result = convert(make_deck(self.dir, model, notes, media, kw.pop("deck", "Paquet")),
                         self.out, **kw)
        with open(self.out, "rb") as f:
            self.pdf = f.read()
        return result


class ImageTests(Base):
    def test_quiz_images_are_drawn(self):
        media = {"a.png": picture(), "b.png": picture(color="blue")}
        r = self.run_deck(QCM, [["Q ?", '<img src="a.png">', "b", "c", "A",
                                 'Voir <img src="b.png">']], media)
        self.assertEqual(self.pdf.count(b"/Subtype /Image"), 2)
        self.assertEqual(r["missing_images"], [])
        self.assertEqual(warning_lines(r), [])

    def test_big_option_images_fit_on_the_card(self):
        buf = io.BytesIO()
        Image.new("RGB", (400, 3000), "red").save(buf, "PNG")
        img = '<img src="a.png">'
        r = self.run_deck(QCM, [["Q ?", img, img, img, "A", "ok"]], {"a.png": buf.getvalue()})
        self.assertEqual(r["overflow"], 0)

    def test_webp(self):
        r = self.run_deck(BASIC, [["q", '<img src="a.webp">']], {"a.webp": picture("WEBP")})
        self.assertEqual(self.pdf.count(b"/Subtype /Image"), 1)
        self.assertEqual(r["unreadable_images"], [])

    def test_missing_and_unreadable_images_are_reported(self):
        for model, note in ((BASIC, ["q", '<img src="no.png"><img src="x.svg">']),
                            (QCM, ["q", '<img src="no.png">', "b", "c", "A",
                                   '<img src="x.svg">'])):
            r = self.run_deck(model, [note], {"x.svg": b"<svg/>"})
            self.assertEqual(r["missing_images"], ["no.png"])
            self.assertEqual(r["unreadable_images"], ["x.svg"])
            self.assertEqual(len(warning_lines(r)), 2)

    def test_images_of_hidden_options_are_not_reported(self):
        media = {"a.png": picture()}
        note = ["q", '<img src="a.png">', "b", "c", "A", "ok"]
        self.assertEqual(self.run_deck(QCM, [note], media)["missing_images"], [])


class ClozeTests(unittest.TestCase):
    def test_simple(self):
        text = "{{c1::Alpha}} et {{c2::bêta::indice}}"
        self.assertEqual(apply_cloze(text, 1, False), "<cl>[...]</cl> et bêta")
        self.assertEqual(apply_cloze(text, 2, False), "Alpha et <cl>[indice]</cl>")
        self.assertEqual(apply_cloze(text, 2, True), "Alpha et <cl>bêta</cl>")

    def test_nested(self):
        text = "{{c1::a {{c2::b}} c}} d"
        self.assertEqual(apply_cloze(text, 1, False), "<cl>[...]</cl> d")
        self.assertEqual(apply_cloze(text, 1, True), "<cl>a b c</cl> d")
        self.assertEqual(apply_cloze(text, 2, False), "a <cl>[...]</cl> c d")
        self.assertEqual(apply_cloze(text, 2, True), "a <cl>b</cl> c d")

    def test_nested_with_hint(self):
        text = "{{c1::a {{c2::b::h2}} c::h1}}"
        self.assertEqual(apply_cloze(text, 1, False), "<cl>[h1]</cl>")
        self.assertEqual(apply_cloze(text, 2, False), "a <cl>[h2]</cl> c")

    def test_several_numbers(self):
        text = "{{c1,3::a}} {{c2::b}}"
        self.assertEqual(apply_cloze(text, 3, False), "<cl>[...]</cl> b")
        self.assertEqual(apply_cloze(text, 2, False), "a <cl>[...]</cl>")

    def test_malformed_text_is_kept(self):
        for text in ("{{c1::jamais fermé", "a }} b", "x::y", "{{c1::a::b {{c2::c"):
            self.assertEqual(apply_cloze(text, 5, False), text)


class FontTests(Base):
    def tearDown(self):
        super().tearDown()
        fonts._loaded.clear()

    def test_no_fallback_font_is_reported(self):
        fonts._loaded.clear()
        with mock.patch.object(fonts, "FALLBACKS", []):
            r = self.run_deck(BASIC, [["日本", "été"]])
        self.assertEqual(r["missing_chars"], ["日", "本"])
        self.assertIn("日 本", warning_lines(r)[0])

    def test_choice_of_the_font(self):
        # 🦄 et non 😀 : DejaVu (Linux) contient déjà les emojis les plus anciens
        chars = {"Jp": {ord("日")}, "Zh": {ord("日"), ord("汉")}, "Emo": {ord("🦄")}}
        with mock.patch.object(fonts, "FALLBACKS", [("Jp", "", 0), ("Zh", "", 0), ("Emo", "", 0)]), \
                mock.patch.object(fonts, "_fallback_chars", lambda n, p, i: chars[n]):
            main = fonts.setup_font()
            self.assertEqual(fonts.runs("a日b", main), [(main, "a"), ("Jp", "日"), (main, "b")])
            # une seule police pour tout le mot, même si la première a une partie des signes
            self.assertEqual(fonts.runs("日汉🦄", main), [("Zh", "日汉"), ("Emo", "🦄")])
            self.assertEqual(fonts.markup("<b>é &lt; 日</b>", main),
                             '<b>é &lt; <font name="Jp">日</font></b>')
            self.assertEqual(fonts.missing_chars("日汉한", main), {"한"})

    def test_variation_selectors_are_not_missing(self):
        self.assertEqual(fonts.missing_chars("é️‍", fonts.setup_font()), set())

    @unittest.skipUnless(all(os.path.exists(rf"C:\Windows\Fonts\{f}") for f in (
        "seguisym.ttf", "msgothic.ttc", "msyh.ttc", "malgun.ttf", "seguiemj.ttf",
        "LeelawUI.ttf")), "polices de Windows absentes")
    def test_windows_fonts_cover_usual_scripts(self):
        text = "日本語 かな 汉字 한국어 ∀∈√ ✅😀 ไทย"
        r = self.run_deck(BASIC, [[text, f"<b>{text}</b>"]], deck="日本語 N5")
        self.assertEqual(r["missing_chars"], [])
        self.assertEqual(r["overflow"], 0)
        r = self.run_deck(QCM, [[text, text, "b", "c", "A", text]], deck="日本語 N5")
        self.assertEqual(r["missing_chars"], [])


class WarningTests(Base):
    def test_formulas_and_scripts(self):
        r = self.run_deck(BASIC, [[r"\(x^2\)", "a"], ["[latex]x[/latex]", "b"],
                                  ["f(x) [a]", "c"], ["سلام", "d"]])
        self.assertEqual((r["math_cards"], r["shaping_cards"]), (2, 1))

    def test_cli_prints_warnings(self):
        deck = make_deck(self.dir, BASIC, [[r"\(x\)", "a"]])
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.main([deck, "-o", self.out, "--lang", "en"]), 0)
        self.assertIn("Warning: 1 card(s) with LaTeX", buf.getvalue())


class LockedPdfTests(Base):
    def test_unwritable_output_is_a_readable_error(self):
        deck = make_deck(self.dir, BASIC, [["a", "b"]])
        for out in (self.dir, os.path.join(self.dir, "absent", "o.pdf")):
            with self.assertRaises(ApkgError) as ctx:
                convert(deck, out)
            self.assertEqual(ctx.exception.key, "err.write")
            buf = io.StringIO()
            with redirect_stderr(buf):
                self.assertEqual(cli.main([deck, "-o", out]), 1)
            self.assertNotIn("Traceback", buf.getvalue())

    def test_locked_pdf_fails_before_the_conversion(self):
        deck = make_deck(self.dir, BASIC, [["a", "b"]])
        open(self.out, "wb").close()
        with mock.patch("builtins.open", side_effect=PermissionError(13, "Permission denied")), \
                mock.patch("apkg2cards.core.Collection") as col:
            with self.assertRaises(ApkgError):
                convert(deck, self.out)
        col.assert_not_called()


if __name__ == "__main__":
    unittest.main()
