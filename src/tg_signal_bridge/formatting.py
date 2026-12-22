"""Text formatting helpers working on UTF-16 offsets.

Telegram entities and Signal text styles both count offsets and lengths in
UTF-16 code units, while Python strings index code points. The helpers in
this module hide that difference and take care of keeping style and mention
ranges in sync whenever text gets inserted or replaced.

All functions are pure: they never modify their arguments and return new
lists instead.
"""

import dataclasses
import re
import unicodedata
from collections.abc import Iterable, Sequence

from .model import Mention, Platform, StyleKind, TextStyle

### Types

type Styles = list[TextStyle]
type Mentions = list[Mention]
type StyledText = tuple[str, Styles, Mentions]
type Range = TextStyle | Mention

### Constants

# Styles which Signal can render natively
SIGNAL_STYLES: frozenset[StyleKind] = frozenset(
    {
        StyleKind.BOLD,
        StyleKind.ITALIC,
        StyleKind.STRIKETHROUGH,
        StyleKind.MONOSPACE,
        StyleKind.SPOILER,
    }
)

# Simple 1:1 downgrades for Signal; LINK and QUOTE change the text instead
SIGNAL_DOWNGRADES: dict[StyleKind, StyleKind] = {
    StyleKind.UNDERLINE: StyleKind.ITALIC,
    StyleKind.CODE_BLOCK: StyleKind.MONOSPACE,
}

# Line prefix used to emulate block quotes
QUOTE_PREFIX = "> "

# Ellipsis used by plain_text_preview()
ELLIPSIS = "…"

# Characters which belong to the preceding character and must not be
# separated from it: zero width joiner, variation selectors, emoji skin
# tone modifiers
_ATTACHED_CHARS = re.compile("[‍︎️\U0001f3fb-\U0001f3ff]")

_ZWJ = "\u200d"

# Regional indicator symbols; two of them form a flag
_REGIONAL_INDICATORS = re.compile("[\U0001f1e6-\U0001f1ff]")

# Format characters (category Cf) which are allowed in names, since emoji
# sequences need them: zero width joiner and the emoji tag characters
_ALLOWED_FORMAT_CHARS = re.compile("[\u200d\U000e0020-\U000e007f]")

# Maximum length of a sanitized name in characters (code points)
MAX_NAME_LENGTH = 64

# Name used when neither the name nor the fallback has usable characters
UNKNOWN_NAME = "?"

### UTF-16 helpers


def utf16_len(s: str) -> int:
    """Return the length of `s` in UTF-16 code units."""
    return len(s.encode("utf-16-le")) // 2


def utf16_slice(s: str, start: int, end: int) -> str:
    """Return the part of `s` between the UTF-16 offsets `start` and `end`.

    Offsets beyond the end of the text are clipped. Raises `ValueError` for
    negative offsets, `end < start` or offsets inside a surrogate pair.
    """
    if start < 0 or end < start:
        raise ValueError(f"invalid UTF-16 range {start}..{end}")
    data = s.encode("utf-16-le")
    size = len(data) // 2
    start, end = min(start, size), min(end, size)
    if not (_is_boundary(data, start) and _is_boundary(data, end)):
        raise ValueError(f"UTF-16 range {start}..{end} splits a surrogate pair")
    return data[start * 2 : end * 2].decode("utf-16-le", errors="strict")


def _is_boundary(data: bytes, pos: int) -> bool:
    """Return True if UTF-16-LE offset `pos` is on a code point boundary.

    `pos` must be within `0..len(data) // 2`.
    """
    if pos * 2 >= len(data):
        return True
    unit = int.from_bytes(data[pos * 2 : pos * 2 + 2], "little")
    return not 0xDC00 <= unit <= 0xDFFF


### Range manipulation


def _shift(ranges: Iterable[Range], delta: int) -> list:
    """Return copies of `ranges` moved by `delta` code units."""
    return [dataclasses.replace(r, start=r.start + delta) for r in ranges]


def splice_text(
    text: str,
    styles: Sequence[TextStyle],
    mentions: Sequence[Mention],
    start: int,
    end: int,
    new: str,
) -> StyledText:
    """Replace the UTF-16 range `start..end` of `text` with `new`.

    Ranges after the replaced part are moved, ranges enclosing it grow or
    shrink accordingly. With `start == end`, this is an insertion; ranges
    starting at the insertion point are moved behind the inserted text,
    ranges ending there are left alone.

    Raises `ValueError` if the range is outside of the text, reversed or
    splits a surrogate pair.
    """
    data = text.encode("utf-16-le")
    size = len(data) // 2
    if not 0 <= start <= end <= size:
        raise ValueError(f"invalid UTF-16 range {start}..{end} (size {size})")
    if not (_is_boundary(data, start) and _is_boundary(data, end)):
        raise ValueError(f"UTF-16 range {start}..{end} splits a surrogate pair")
    new_text = (data[: start * 2] + new.encode("utf-16-le") + data[end * 2 :]).decode(
        "utf-16-le", errors="strict"
    )
    new_len = utf16_len(new)
    delta = new_len - (end - start)

    def map_start(pos: int) -> int:
        """Map a range start position."""
        if pos < start:
            return pos
        if pos >= end:
            return pos + delta
        return start

    def map_end(pos: int) -> int:
        """Map a range end position."""
        if pos <= start:
            return pos
        if pos >= end:
            return pos + delta
        return start + new_len

    def remap(ranges: Sequence[Range]) -> list:
        """Apply the position mapping to all ranges."""
        result = []
        for r in ranges:
            new_start = map_start(r.start)
            new_end = map_end(r.start + r.length)
            result.append(
                dataclasses.replace(r, start=new_start, length=new_end - new_start)
            )
        return result

    return new_text, remap(styles), remap(mentions)


def normalize_styles(text: str, styles: Iterable[TextStyle]) -> Styles:
    """Return valid copies of `styles`, sorted by position.

    Ranges are clipped to the text bounds and widened to code point
    boundaries where they start or end inside a surrogate pair; empty
    ranges are dropped.
    """
    data = text.encode("utf-16-le")
    size = len(data) // 2
    result = []
    for style in styles:
        start = min(max(style.start, 0), size)
        end = min(style.start + style.length, size)
        if end <= start:
            continue
        if not _is_boundary(data, start):
            start -= 1
        if not _is_boundary(data, end):
            end += 1
        result.append(dataclasses.replace(style, start=start, length=end - start))
    result.sort(key=lambda s: (s.start, s.length, s.kind))
    return result


def normalize_mentions(text: str, mentions: Iterable[Mention]) -> Mentions:
    """Return the valid `mentions`, sorted by position.

    Mentions are dropped if they are empty, reach outside of the text,
    split a surrogate pair or overlap an earlier mention (the one starting
    first wins).
    """
    data = text.encode("utf-16-le")
    size = len(data) // 2
    result: Mentions = []
    last_end = 0
    for mention in sorted(mentions, key=lambda m: m.start):
        start, end = mention.start, mention.start + mention.length
        if not 0 <= start < end <= size or start < last_end:
            continue
        if not (_is_boundary(data, start) and _is_boundary(data, end)):
            continue
        result.append(mention)
        last_end = end
    return result


def sanitize_name(name: str, fallback: str) -> str:
    """Return a display name which is safe to show in a message.

    Control characters and line or paragraph separators become spaces,
    bidi controls and other invisible format characters are removed,
    whitespace runs collapse to single spaces and the result is cut to
    `MAX_NAME_LENGTH` characters (ending with an ellipsis). If nothing is
    left, the sanitized `fallback` (e.g. username or user ID) is used, and
    "?" if that is empty as well.
    """
    for candidate in (name, fallback):
        chars = []
        for char in candidate:
            category = unicodedata.category(char)
            if category in ("Cc", "Zl", "Zp"):
                chars.append(" ")
            elif category == "Cf" and not _ALLOWED_FORMAT_CHARS.match(char):
                continue
            else:
                chars.append(char)
        result = plain_text_preview("".join(chars), MAX_NAME_LENGTH)
        if result:
            return result
    return UNKNOWN_NAME


### Public API


def prefix_message(
    name: str,
    text: str,
    styles: Sequence[TextStyle],
    mentions: Sequence[Mention],
    separator: str = ": ",
    *,
    fallback: str = UNKNOWN_NAME,
) -> StyledText:
    """Prepend the sender `name` to `text` and shift all ranges.

    The name is cleaned with `sanitize_name()` (using `fallback` for empty
    names). The bold range covers only the name, not the separator. If
    `text` is empty, trailing whitespace of the separator is dropped, so
    that a media-only message gets the caption "Name:".
    """
    name = sanitize_name(name, fallback)
    if not text:
        separator = separator.rstrip()
    prefix = name + separator
    delta = utf16_len(prefix)
    new_styles = [TextStyle(0, utf16_len(name), StyleKind.BOLD)]
    new_styles.extend(_shift(styles, delta))
    return prefix + text, new_styles, _shift(mentions, delta)


def append_text(
    text: str,
    styles: Sequence[TextStyle],
    mentions: Sequence[Mention],
    extra: str,
    styles_for_extra: Sequence[TextStyle] = (),
) -> tuple[str, Styles]:
    """Append `extra` to `text` and return the new text and styles.

    `styles_for_extra` use offsets relative to `extra` and are moved to
    their place in the combined text. Appending never moves existing
    ranges, so `mentions` stay valid as they are; the argument only exists
    for symmetry with the other helpers.
    """
    new_styles = list(styles)
    new_styles.extend(_shift(styles_for_extra, utf16_len(text)))
    return text + extra, new_styles


def adapt_with_mentions(
    target: Platform,
    text: str,
    styles: Sequence[TextStyle],
    mentions: Sequence[Mention],
) -> StyledText:
    """Adapt styles to `target` and keep mentions in sync.

    Works like `adapt_styles()`, but also moves the `mentions`, since the
    Signal emulations for links and quotes insert text. Invalid mentions
    are dropped, see `normalize_mentions()`.
    """
    norm = normalize_styles(text, styles)
    new_mentions = normalize_mentions(text, mentions)
    if target is Platform.TELEGRAM:
        return text, norm, new_mentions

    # Collect all text insertions in original coordinates; the second
    # element orders insertions at the same position: quote markers are
    # applied first, so that they end up behind a link suffix
    insertions: list[tuple[int, int, str]] = []
    kept: Styles = []
    for style in norm:
        end = style.start + style.length
        if style.kind is StyleKind.LINK:
            covered = utf16_slice(text, style.start, end)
            if style.value and style.value != covered:
                insertions.append((end, 1, f" ({style.value})"))
        elif style.kind is StyleKind.QUOTE:
            insertions.append((style.start, 0, QUOTE_PREFIX))
            covered = utf16_slice(text, style.start, end).rstrip("\n")
            pos = style.start
            for line in covered.split("\n")[:-1]:
                pos += utf16_len(line) + 1
                insertions.append((pos, 0, QUOTE_PREFIX))
        elif style.kind in SIGNAL_DOWNGRADES:
            kept.append(
                TextStyle(style.start, style.length, SIGNAL_DOWNGRADES[style.kind])
            )
        elif style.kind in SIGNAL_STYLES:
            kept.append(style)
        else:
            raise ValueError(f"unhandled style kind {style.kind!r}")

    # Apply insertions from right to left, so that pending positions stay
    # valid
    insertions.sort(key=lambda item: (-item[0], item[1]))
    for pos, _order, insert in insertions:
        text, kept, new_mentions = splice_text(
            text, kept, new_mentions, pos, pos, insert
        )
    return text, normalize_styles(text, kept), new_mentions


def adapt_styles(
    target: Platform, text: str, styles: Sequence[TextStyle]
) -> tuple[str, Styles]:
    """Downgrade styles which `target` cannot render and normalize ranges.

    Telegram supports all style kinds. Signal gets these downgrades:

    - LINK -> " (url)" inserted after the link text (unless the link text
      already is the URL)
    - UNDERLINE -> ITALIC
    - CODE_BLOCK -> MONOSPACE
    - QUOTE -> every covered line prefixed with "> "

    Ranges are clipped to the text and widened to code point boundaries,
    empty ones dropped and the result is sorted by start offset.
    """
    new_text, new_styles, _ = adapt_with_mentions(target, text, styles, ())
    return new_text, new_styles


# Sender prefix of a forwarded message: the name, a colon and a space or a
# line break (or nothing, for media without caption)
_SENDER_PREFIX_RE = re.compile(r"[^\n]*?:(?: |\n|$)")


def strip_sender_prefix(text: str) -> str:
    """Remove the "Name: " prefix the bridge put in front of `text`.

    Used for the text of forwarded messages, to get back the original
    text. A name containing ": " itself is cut at its first ": ".
    """
    match = _SENDER_PREFIX_RE.match(text)
    return text[match.end() :] if match else text


def plain_text_preview(text: str, limit: int = 80) -> str:
    """Return a single line preview of `text` with at most `limit` characters.

    Whitespace runs (including newlines) collapse to single spaces. Longer
    texts are cut and end with an ellipsis; the cut never separates a
    combining mark or emoji modifier from its base character, never ends
    on a zero width joiner and never splits a flag (regional indicator
    pair).
    """
    if limit < 1:
        raise ValueError(f"limit must be positive, got {limit}")
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    cut = limit - 1
    while cut > 0 and (
        unicodedata.combining(flat[cut])
        or _ATTACHED_CHARS.match(flat[cut])
        or flat[cut - 1] == _ZWJ
        or _splits_flag(flat, cut)
    ):
        cut -= 1
    return flat[:cut].rstrip() + ELLIPSIS


def _splits_flag(text: str, pos: int) -> bool:
    """Return True if cutting `text` at `pos` splits a regional indicator pair."""
    if not _REGIONAL_INDICATORS.match(text[pos]):
        return False
    run = 0
    while pos - run - 1 >= 0 and _REGIONAL_INDICATORS.match(text[pos - run - 1]):
        run += 1
    return run % 2 == 1
