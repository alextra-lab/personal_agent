"""Small word tools for the rules of the living outline (FRE-2004). No database, no model, no log.

Three jobs, all on plain text:

* find the words of an entry that carry its meaning (:func:`content_words`);
* say what a rewrite took away and what it added (:func:`dropped_words`, :func:`delta`);
* find out whether a quote of the person is a correction (:func:`is_correction`,
  :func:`quote_in_message`).

The word lists are short on purpose. They cover English, French and German function words, the months, and
the words of kinship. A list can only make a rule less sharp, never unsafe: every rule that uses it
refuses or flags, and a person or the model can still go on.
"""

from __future__ import annotations

import difflib
import re
from typing import Final

_LETTERS = re.compile(r"[^\W\d_]{2,}")
_ANY_WORD = re.compile(r"\w+")

_ENGLISH: Final = (
    "about after again also and are around because been before being both but came come could did "
    "does each ever from gave get got had has have her here him his how into its just like made make "
    "many may more most much must not now off once only other our out over said same she should "
    "since some such than that the their them then there these they this those through too under "
    "until upon very was were what when where which while who whom why will with would you your "
    "yours mine myself"
).split()
_FRENCH: Final = (
    "avec dans pour mais donc elle elles nous vous leur leurs cette ces cet une des les aux sur "
    "sous chez entre vers depuis pendant etait avait fait sont tout tous toute toutes"
).split()
_GERMAN: Final = (
    "aber auch dann dass dein deine denn dies diese dieser dieses durch eine einem einen einer "
    "eines euch haben hatte hatten ihre ihrem ihren ihrer jedoch kann mein meine noch oder sein "
    "seine sich sind über und uns unter war waren wenn werden wird wir wurde wurden zwischen"
).split()
_MONTHS: Final = (
    "january february march april may june july august september october november december "
    "janvier fevrier février mars avril mai juin juillet aout août septembre octobre novembre "
    "decembre décembre januar februar märz marz juni juli oktober dezember"
).split()
_KINSHIP: Final = (
    "mother father parent parents sister brother sibling daughter son child children wife "
    "husband partner grandmother grandfather grandparent grandson granddaughter aunt uncle "
    "cousin friend family mère mere père pere soeur sœur frère frere fille fils enfant "
    "mutter vater eltern schwester bruder tochter sohn kind frau mann freund familie"
).split()

#: Words that never carry the meaning of an entry.
FUNCTION_WORDS: Final = frozenset(_ENGLISH + _FRENCH + _GERMAN + _MONTHS)
#: Words of kinship: they say who, not what. They never make two entries near.
KINSHIP_WORDS: Final = frozenset(_KINSHIP)

#: A sign that the person takes something back. English, French and German. Whole words only.
_SIGNS: Final = (
    r"no|not|never|sorry|wrong|mixed(?: it)? up|mix(?:ed)?[- ]up|correction|correct|corrected|"
    r"i meant|i mean|actually|in fact|instead|rather|mistake|mistaken|misspoke|my bad|"
    r"should be|should have said|\w+n['’]t|"
    r"non|pas|désolé|désolée|desole|desolee|pardon|erreur|faux|fausse|trompé|trompée|trompe|"
    r"en fait|plutôt|plutot|je voulais dire|en réalité|en realite|"
    r"nein|nicht|kein|keine|keinen|entschuldigung|verzeihung|tut mir leid|falsch|irrtum|fehler|"
    r"korrektur|ich meinte|ich meine|eigentlich|in wirklichkeit|vielmehr|verwechselt"
)
_SIGN = re.compile(rf"(?<!\w)(?:{_SIGNS})(?!\w)", re.IGNORECASE)


def content_words(*texts: str, minimum: int = 4) -> set[str]:
    """Return the words that carry the meaning of some text.

    A word is a run of letters of at least ``minimum`` characters. Numbers, function words and months
    are left out.

    Args:
        *texts: The texts to read.
        minimum: The shortest word to keep.

    Returns:
        The words, in lower case.
    """
    words: set[str] = set()
    for text in texts:
        for match in _LETTERS.finditer(text.casefold()):
            word = match.group(0)
            if len(word) >= minimum and word not in FUNCTION_WORDS:
                words.add(word)
    return words


def _compare_words(text: str) -> list[str]:
    """Words for a comparison of two texts: letters and numbers, without function words."""
    return [
        w
        for w in _ANY_WORD.findall(text.casefold())
        if w not in FUNCTION_WORDS and (len(w) >= 3 or w.isdigit())
    ]


_NOTE = re.compile(r"\((?![^)]*\d)[^)]*\)")


def dropped_words(old: str, new: str) -> list[str]:
    """Return the words of the old text that the new text does not hold.

    A new text that only adds words drops none. A new text that replaces a number, a place or a
    statement drops the words of what it replaced. A remark in brackets with no number in it, such as
    "(no date yet)", is not a statement and does not count.

    Args:
        old: The text before.
        new: The text after.

    Returns:
        The missing words, in the order of the old text, without repeats.
    """
    kept = set(_compare_words(new))
    gone: dict[str, None] = {}
    for word in _compare_words(_NOTE.sub(" ", old)):
        if word not in kept:
            gone.setdefault(word, None)
    return list(gone)


_TOKENS = re.compile(r"[\w'’-]+")


def delta(old: str, new: str, limit: int = 48) -> str:
    """Say in one short line what a rewrite took away and what it put in.

    Args:
        old: The text before.
        new: The text after.
        limit: The longest quoted piece in characters.

    Returns:
        For example ``took out "a hospital in Brookfield", put in "home on Wick Street"``.
    """
    before, after = _TOKENS.findall(old), _TOKENS.findall(new)
    removed: list[str] = []
    added: list[str] = []
    matcher = difflib.SequenceMatcher(a=before, b=after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed.append(" ".join(before[i1:i2]))
        if tag in ("replace", "insert"):
            added.append(" ".join(after[j1:j2]))

    def clip(parts: list[str]) -> str:
        joined = " … ".join(parts).strip(" ,.;")
        return joined if len(joined) <= limit else joined[: limit - 1] + "…"

    bits: list[str] = []
    if removed:
        bits.append(f'took out "{clip(removed)}"')
    if added:
        bits.append(f'put in "{clip(added)}"')
    return ", ".join(bits) or "no word changed"


def shares_subject(quote: str, *texts: str) -> bool:
    """Return whether a quote names something that the texts name: a content word or a number.

    Args:
        quote: The words of the person.
        *texts: The title and the text of the entry, and the new values.

    Returns:
        ``True`` when the quote and the texts share a content word or a number of two digits or more.
    """
    if content_words(quote) & content_words(*texts):
        return True
    numbers = {w for w in _ANY_WORD.findall(quote) if w.isdigit() and len(w) >= 2}
    return bool(numbers & {w for t in texts for w in _ANY_WORD.findall(t) if w.isdigit()})


def _loose(text: str) -> str:
    """Casefold, straighten the apostrophes and quotes, and collapse the spaces."""
    straight = (
        text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').casefold()
    )
    return " ".join(straight.split())


def quote_in_message(quote: str, message: str) -> bool:
    """Return whether a quote is a piece of the message, in the same words.

    Case, the spaces and the form of the quotes do not count. A quote of less than two words does not count.

    Args:
        quote: The words that the assistant claims the person said.
        message: The message of the person in this turn.

    Returns:
        ``True`` when the quote is in the message.
    """
    wanted = _loose(quote).strip(" .,;:!?\"'")
    return len(wanted.split()) >= 2 and wanted in _loose(message)


def is_correction(quote: str) -> bool:
    """Return whether a quote holds a sign that the person takes something back.

    Args:
        quote: The words of the person.

    Returns:
        ``True`` for a sign such as "no", "not", "sorry", "wrong", "mixed up", "I meant", "actually",
        or the same in French or German.
    """
    return _SIGN.search(quote) is not None
