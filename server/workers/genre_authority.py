"""Pure authority rule for the canonical track genre (C16, no I/O, no session).

WHY — C16 gives each catalog row ONE canonical genre (``genre_id`` /
``sub_genre_id`` / ``genre_family`` / ``genre_detail``) that several writers may
want to set. This module is the SINGLE place that decides who may overwrite
whom (decisions C16 D3):

Authority order (highest first): ``beatport`` > ``admin`` > ``model``.

- No current genre (``current_source`` is None) → anyone may write.
- A source may always refresh its own value (model rewrites model, beatport
  rewrites beatport), and a higher source overwrites a lower one; a lower source
  never overwrites a higher one.
- "Force": an admin may pass ``force=True`` to write ABOVE Beatport. The genre
  is then stored with ``genre_forced=True``, and while it is forced only an
  admin may write it again — Beatport and the model are both refused, so a
  later enrichment never silently undoes a human correction.

``genre_confidence`` only means something for the model: it is reset to None
when Beatport or an admin writes.

Importable from the worker, the API and the ops scripts alike (stdlib only).
"""

SOURCE_RANK = {"model": 1, "admin": 2, "beatport": 3}

# Canonical genre fields written as one block (also used by the catalog merge).
GENRE_FIELDS = (
    "genre_id",
    "sub_genre_id",
    "genre_family",
    "genre_detail",
    "genre_source",
    "genre_confidence",
    "genre_forced",
    "genre_set_at",
)


def _rank(source):
    try:
        return SOURCE_RANK[source]
    except KeyError:
        raise ValueError(f"unknown genre source: {source!r}") from None


def can_write(current_source, current_forced, new_source, force=False) -> bool:
    """True when ``new_source`` may overwrite the current canonical genre.

    Raises ``ValueError`` on an unknown ``new_source`` (or unknown non-None
    ``current_source``).
    """
    new_rank = _rank(new_source)
    if current_source is None:
        return True
    current_rank = _rank(current_source)
    if new_source == "admin" and force:
        return True
    if current_forced:
        return new_source == "admin"
    return new_rank >= current_rank


def apply_genre(
    entry,
    *,
    source,
    genre_id,
    sub_genre_id,
    family,
    detail,
    confidence,
    forced=False,
    now,
) -> bool:
    """Write the canonical genre block on ``entry`` if the authority rule allows.

    ``entry`` is any object carrying the genre attributes (a ``CatalogEntry`` or
    a test stand-in). Returns True when something changed, False on a refusal or
    when the values are already identical. Never commits nor flushes.
    """
    if not can_write(
        getattr(entry, "genre_source", None),
        bool(getattr(entry, "genre_forced", False)),
        source,
        force=forced,
    ):
        return False

    values = {
        "genre_id": genre_id,
        "sub_genre_id": sub_genre_id,
        "genre_family": family,
        "genre_detail": detail,
        "genre_source": source,
        "genre_confidence": None if source in ("beatport", "admin") else confidence,
        "genre_forced": bool(source == "admin" and forced),
    }
    if all(getattr(entry, k, None) == v for k, v in values.items()):
        return False

    for key, value in values.items():
        setattr(entry, key, value)
    entry.genre_set_at = now
    return True


def clear_genre(entry, *, source, now=None) -> bool:
    """Erase the canonical genre block of ``entry`` when it comes from ``source``.

    The only "erase" write of the block (``apply_genre`` has no such mode): it
    clears nothing when the block belongs to another source, when there is no
    genre at all, or when the genre is forced (a human correction is never
    erased by a writer). Every field of :data:`GENRE_FIELDS` is reset to its
    empty value (``genre_forced`` → False, the rest → None — ``genre_set_at``
    included: "no genre" carries no date). ``now`` is accepted for symmetry with
    :func:`apply_genre` and unused. Returns True when something changed. Never
    commits nor flushes.
    """
    _rank(source)
    if getattr(entry, "genre_source", None) != source:
        return False
    if getattr(entry, "genre_forced", False):
        return False
    for key in GENRE_FIELDS:
        setattr(entry, key, False if key == "genre_forced" else None)
    return True


def genre_precedence(source, forced):
    """Sort key of a stored genre block: larger = more authoritative.

    A forced (admin) genre beats everything, then the source rank; no genre at
    all ranks lowest. Used by the catalog merge to keep the block of the most
    authoritative row.
    """
    if source is None:
        return (0, 0)
    return (1 if forced else 0, _rank(source))
