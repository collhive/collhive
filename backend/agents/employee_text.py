"""Sanitising employee-written text.

``unfence`` is the ONE form of a personal skill's employee-written text
that any model sees — both framings in ``backend.agents.groups.base``
(``frame_employee_written``, ``_employee_note_block``) render it — and so
also the form the chat policy screens it in when it is saved
(``backend.services.personal_skills._screen_text``): what is screened is
exactly what a model will read. The raw text is what is stored.
"""

from __future__ import annotations

import unicodedata

NOTE_OPEN = "<<<"
NOTE_CLOSE = ">>>"


def unfence(text: str) -> str:
    """*text* with every way to write a delimiter removed, so employee text
    cannot close its own ``<<<``/``>>>`` fence: NFKC-normalised (full-width
    and small-form ``＜``/``﹤`` fold to ``<``), every invisible format
    character (Unicode category ``Cf`` — zero-width space/joiners, word
    joiner, BOM, bidi controls) dropped, then ``<<<``/``>>>`` replaced by a
    space."""
    normalised = unicodedata.normalize("NFKC", text)
    visible = "".join(ch for ch in normalised if unicodedata.category(ch) != "Cf")
    return visible.replace(NOTE_OPEN, " ").replace(NOTE_CLOSE, " ")
