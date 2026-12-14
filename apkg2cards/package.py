"""Format récent des paquets Anki (`collection.anki21b`, export par défaut depuis Anki 2.1.50).

Différences avec l'ancien format :
- la base SQLite, la liste des médias et chaque média sont compressés avec zstd ;
- la liste des médias est un message protobuf au lieu d'un JSON ;
- types de notes et paquets ont leurs propres tables, avec des réglages en protobuf.

On ne lit que quelques champs protobuf, d'où le petit lecteur ci-dessous plutôt qu'une
dépendance. Les numéros de champs viennent des fichiers .proto d'Anki (notetypes.proto,
import_export.proto) ; protobuf garantit qu'ils ne changent pas de sens.
"""
import io
import shutil

import zstandard

# PackageMetadata.version : 1 et 2 = anciens formats, 3 = zstd + protobuf
LATEST_VERSION = 3


# --------------------------------------------------------------------------
# Protobuf (lecture seule)
# --------------------------------------------------------------------------
def _varint(data, pos):
    value = shift = 0
    while True:
        if pos >= len(data) or shift > 63:
            raise ValueError("message protobuf tronqué")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, pos
        shift += 7


def read_message(data):
    """Message protobuf -> {n° de champ: [valeurs]} (entiers ou octets). Lève ValueError."""
    out, pos = {}, 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        wire = key & 7
        if wire == 0:
            value, pos = _varint(data, pos)
        else:
            if wire == 2:
                size, pos = _varint(data, pos)
            elif wire in (1, 5):
                size = 8 if wire == 1 else 4
            else:
                raise ValueError("message protobuf invalide")
            if pos + size > len(data):
                raise ValueError("message protobuf tronqué")
            value = bytes(data[pos:pos + size])
            pos += size
        out.setdefault(key >> 3, []).append(value)
    return out


def _last(message, field, default):
    return message[field][-1] if field in message else default


def _text(message, field):
    return _last(message, field, b"").decode("utf-8", "replace")


# --------------------------------------------------------------------------
# Contenu du zip
# --------------------------------------------------------------------------
def package_version(meta):
    """Version du format d'après le fichier `meta` du paquet (0 si inconnue)."""
    try:
        return int(_last(read_message(meta), 1, 0))
    except (ValueError, TypeError):
        return 0


def decompress_to(src, path):
    """Décompresse le flux zstd `src` dans le fichier `path`."""
    with zstandard.ZstdDecompressor().stream_reader(src, read_across_frames=True) as reader, \
            open(path, "wb") as out:
        shutil.copyfileobj(reader, out, 1024 * 1024)


def read_media_map(data):
    """Liste des médias (compressée) -> {nom dans le zip: nom du fichier}, comme l'ancien JSON."""
    with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data),
                                                    read_across_frames=True) as reader:
        entries = read_message(reader.read()).get(1, [])
    out = {}
    for i, raw in enumerate(entries):
        entry = read_message(raw)
        out[str(_last(entry, 255, i))] = _text(entry, 1)
    return out


# --------------------------------------------------------------------------
# Base de données
# --------------------------------------------------------------------------
def has_new_schema(con):
    return con.execute(
        "select 1 from sqlite_master where type='table' and name='notetypes'").fetchone() is not None


def read_models_and_decks(con):
    """(types de notes, paquets) sous la même forme que le JSON de l'ancien format."""
    # Anki déclare ses noms avec une collation à lui : SQLite la réclame pour lire ces tables
    con.create_collation("unicase", lambda a, b: (a.casefold() > b.casefold())
                         - (a.casefold() < b.casefold()))
    models = {}
    for mid, name, config in con.execute("select id, name, config from notetypes"):
        cfg = read_message(config)
        models[str(mid)] = {"id": mid, "name": name, "type": int(_last(cfg, 1, 0)),
                            "css": _text(cfg, 3), "flds": [], "tmpls": []}
    for mid, ord_, name in con.execute("select ntid, ord, name from fields order by ntid, ord"):
        if str(mid) in models:
            models[str(mid)]["flds"].append({"name": name, "ord": ord_})
    for mid, ord_, name, config in con.execute(
            "select ntid, ord, name, config from templates order by ntid, ord"):
        if str(mid) in models:
            cfg = read_message(config)
            models[str(mid)]["tmpls"].append(
                {"name": name, "ord": ord_, "qfmt": _text(cfg, 1), "afmt": _text(cfg, 2)})
    decks = {str(did): {"id": did, "name": name.replace("\x1f", "::")}
             for did, name in con.execute("select id, name from decks")}
    return models, decks
