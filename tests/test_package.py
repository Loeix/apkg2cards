"""Format récent (.anki21b). tests/data contient le même paquet exporté par Anki 25.09 dans les
deux formats : le récent et l'ancien doivent donner exactement les mêmes cartes."""
import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PIL import Image  # noqa: E402

from apkg2cards import ApkgError, convert, list_decks, package  # noqa: E402
from apkg2cards.core import Collection  # noqa: E402

DATA = os.path.join(os.path.dirname(__file__), "data")
NEW = os.path.join(DATA, "anki_25_09.apkg")
OLD = os.path.join(DATA, "anki_25_09_legacy.apkg")


def content(side):
    return side.elements if hasattr(side, "elements") else side


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def altered(self, **files):
        """Copie du paquet récent dont certains fichiers internes sont remplacés."""
        path = os.path.join(self.tmp.name, "x.apkg")
        with zipfile.ZipFile(NEW) as src, zipfile.ZipFile(path, "w") as out:
            for name in src.namelist():
                data = files.get(name.replace(".", "_").replace("0", "zero"), src.read(name))
                out.writestr(name, data)
        return path

    def test_same_decks_types_and_cards_as_legacy_export(self):
        self.assertEqual(list_decks(NEW), list_decks(OLD))
        self.assertIn("Droit::Civil", list_decks(NEW))
        with Collection(NEW) as new, Collection(OLD) as old:
            self.assertEqual(new.tags, old.tags)
            self.assertEqual([(t["name"], t["fields"], t["type"], t["notes"], t["model"]["css"])
                              for t in new.note_types()],
                             [(t["name"], t["fields"], t["type"], t["notes"], t["model"]["css"])
                              for t in old.note_types()])
            for reversed_ in (False, True):
                a, b = (sorted(([content(f), content(v), d] for f, v, d in
                                c.cards(include_reversed=reversed_)), key=repr)
                        for c in (new, old))
                self.assertEqual(len(a), 6 if reversed_ else 5)
                self.assertEqual(a, b)

    def test_compressed_media(self):
        with Collection(NEW) as col:
            with Image.open(col.media.get("été.png")) as img:
                self.assertEqual(img.size, (16, 12))
            self.assertEqual(col.media.get("été.png"), col.media.get("été.png"))
            self.assertIsNone(col.media.get("absent.png"))

    def test_convert(self):
        out = os.path.join(self.tmp.name, "o.pdf")
        r = convert(NEW, out)
        self.assertEqual((r["cards"], r["missing_images"], r["unreadable_images"]), (5, [], []))
        with open(out, "rb") as f:
            self.assertIn(b"/Subtype /Image", f.read())

    def test_future_version_is_refused(self):
        with self.assertRaises(ApkgError) as ctx:
            Collection(self.altered(meta=b"\x08\x04"))
        self.assertEqual(ctx.exception.key, "err.new_format")

    def test_damaged_files(self):
        with self.assertRaises(ApkgError) as ctx:
            Collection(self.altered(collection_anki21b=b"zzz"))
        self.assertEqual(ctx.exception.key, "err.collection")
        out = os.path.join(self.tmp.name, "o.pdf")
        for files in ({"zero": b"zzz"}, {"media": b"zzz"}):  # image abîmée, liste abîmée
            self.assertEqual(convert(self.altered(**files), out)["missing_images"], ["été.png"])

    def test_protobuf_reader(self):
        data = b"\x08\x96\x01" + b"\x12\x03abc" + b"\x12\x01d" + b"\x1d\x00\x00\x00\x00"
        self.assertEqual(package.read_message(data),
                         {1: [150], 2: [b"abc", b"d"], 3: [b"\0\0\0\0"]})
        for bad in (b"\x08", b"\x12\x05ab", b"\x0b", b"\xff" * 12):
            with self.assertRaises(ValueError):
                package.read_message(bad)


if __name__ == "__main__":
    unittest.main()
