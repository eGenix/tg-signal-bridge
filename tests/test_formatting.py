"""Tests for the formatting helpers (UTF-16 offsets, prefix, style adaption)."""

import pytest

from tg_signal_bridge.formatting import (
    adapt_styles,
    append_text,
    normalize_mentions,
    normalize_styles,
    plain_text_preview,
    prefix_message,
    sanitize_name,
    splice_text,
    strip_sender_prefix,
    utf16_len,
    utf16_slice,
)
from tg_signal_bridge.model import Mention, Platform, Sender, StyleKind, TextStyle

B = StyleKind.BOLD
I = StyleKind.ITALIC

ALICE = Sender(platform=Platform.TELEGRAM, user_id="1", display_name="Alice")


def styled(text: str, styles: list[TextStyle], kind: StyleKind) -> list[str]:
    """Return the text fragments covered by styles of the given kind."""
    return [
        utf16_slice(text, s.start, s.start + s.length) for s in styles if s.kind == kind
    ]


### UTF-16 helpers


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("abc", 3),
        ("äöü", 3),
        ("👍", 2),
        ("👍🏽", 4),  # emoji + skin tone modifier, both astral
        ("𝄞", 2),
        ("é", 2),  # e + combining acute accent
        ("a👍b", 4),
    ],
)
def test_utf16_len(text: str, expected: int) -> None:
    assert utf16_len(text) == expected


def test_utf16_slice() -> None:
    text = "a👍🏽b𝄞c"
    assert utf16_slice(text, 0, 1) == "a"
    assert utf16_slice(text, 1, 5) == "👍🏽"
    assert utf16_slice(text, 5, 6) == "b"
    assert utf16_slice(text, 6, 8) == "𝄞"
    assert utf16_slice(text, 8, 9) == "c"
    assert utf16_slice(text, 0, 100) == text
    assert utf16_slice(text, 3, 3) == ""


def test_utf16_slice_combining() -> None:
    text = "Café!"
    assert utf16_slice(text, 3, 5) == "é"
    assert utf16_slice(text, 5, 6) == "!"


def test_utf16_slice_invalid_range() -> None:
    with pytest.raises(ValueError):
        utf16_slice("abc", -1, 2)
    with pytest.raises(ValueError):
        utf16_slice("abc", 2, 1)


### prefix_message


def test_prefix_message_plain() -> None:
    text, styles, mentions = prefix_message("Alice", "hello", [], [])
    assert text == "Alice: hello"
    assert styles == [TextStyle(0, 5, B)]
    assert mentions == []


def test_prefix_message_shifts_styles_and_mentions_utf16() -> None:
    # Name with astral chars: "👍🏽Bob" has 7 UTF-16 code units
    body = "hi 𝄞 @Alice"
    body_styles = [TextStyle(3, 2, I)]
    body_mentions = [Mention(6, 6, ALICE)]
    text, styles, mentions = prefix_message("👍🏽Bob", body, body_styles, body_mentions)
    assert text == "👍🏽Bob: hi 𝄞 @Alice"
    assert styles[0] == TextStyle(0, 7, B)
    assert styled(text, styles, I) == ["𝄞"]
    assert len(mentions) == 1
    m = mentions[0]
    assert utf16_slice(text, m.start, m.start + m.length) == "@Alice"
    assert m.user == ALICE
    # Input lists are not modified
    assert body_styles == [TextStyle(3, 2, I)]
    assert body_mentions == [Mention(6, 6, ALICE)]


def test_prefix_message_empty_text() -> None:
    text, styles, _ = prefix_message("Alice", "", [], [])
    assert text == "Alice:"
    assert styles == [TextStyle(0, 5, B)]


def test_prefix_message_custom_separator() -> None:
    text, styles, _ = prefix_message("Alice", "x", [TextStyle(0, 1, I)], [], ":\n")
    assert text == "Alice:\nx"
    assert styled(text, styles, I) == ["x"]


### splice_text


def test_splice_text_partial_overlaps() -> None:
    # Replace "cd" (2..4) in "abcdef" with "👍"
    styles = [TextStyle(1, 2, B), TextStyle(3, 2, I), TextStyle(0, 6, B)]
    mentions = [Mention(4, 2, ALICE)]
    text, new_styles, new_mentions = splice_text("abcdef", styles, mentions, 2, 4, "👍")
    assert text == "ab👍ef"
    assert new_styles == [TextStyle(1, 3, B), TextStyle(2, 3, I), TextStyle(0, 6, B)]
    assert new_mentions == [Mention(4, 2, ALICE)]


def test_splice_text_insertion() -> None:
    styles = [TextStyle(0, 2, B), TextStyle(2, 1, I)]
    text, new_styles, _ = splice_text("abc", styles, [], 2, 2, "XY")
    assert text == "abXYc"
    assert new_styles == [TextStyle(0, 2, B), TextStyle(4, 1, I)]


### append_text


def test_append_text() -> None:
    text, styles = append_text(
        "a👍", [TextStyle(0, 1, B)], [], "\nnew", [TextStyle(1, 3, I)]
    )
    assert text == "a👍\nnew"
    assert styles == [TextStyle(0, 1, B), TextStyle(4, 3, I)]


def test_append_text_without_styles() -> None:
    styles_in = [TextStyle(0, 1, B)]
    text, styles = append_text("a", styles_in, [], "b")
    assert text == "ab"
    assert styles == styles_in
    assert styles is not styles_in


### adapt_styles


def test_adapt_styles_telegram_keeps_all() -> None:
    text = "underline code"
    styles = [
        TextStyle(10, 4, StyleKind.CODE_BLOCK, "python"),
        TextStyle(0, 9, StyleKind.UNDERLINE),
    ]
    new_text, new_styles = adapt_styles(Platform.TELEGRAM, text, styles)
    assert new_text == text
    assert new_styles == sorted(styles, key=lambda s: s.start)


def test_adapt_styles_clips_and_drops() -> None:
    text = "abc"
    styles = [
        TextStyle(1, 10, B),
        TextStyle(5, 2, I),
        TextStyle(0, 0, I),
        TextStyle(-2, 3, StyleKind.STRIKETHROUGH),
    ]
    new_text, new_styles = adapt_styles(Platform.SIGNAL, text, styles)
    assert new_text == "abc"
    assert new_styles == [
        TextStyle(0, 1, StyleKind.STRIKETHROUGH),
        TextStyle(1, 2, B),
    ]


def test_adapt_styles_signal_simple_downgrades() -> None:
    text = "under code mono"
    styles = [
        TextStyle(0, 5, StyleKind.UNDERLINE),
        TextStyle(6, 4, StyleKind.CODE_BLOCK, "py"),
        TextStyle(11, 4, StyleKind.MONOSPACE),
        TextStyle(0, 15, StyleKind.SPOILER),
    ]
    new_text, new_styles = adapt_styles(Platform.SIGNAL, text, styles)
    assert new_text == text
    assert TextStyle(0, 5, I) in new_styles
    assert TextStyle(6, 4, StyleKind.MONOSPACE) in new_styles
    assert TextStyle(11, 4, StyleKind.MONOSPACE) in new_styles
    assert TextStyle(0, 15, StyleKind.SPOILER) in new_styles
    assert len(new_styles) == 4


def test_adapt_styles_signal_link() -> None:
    text = "see 👍 docs now"
    styles = [
        TextStyle(7, 4, StyleKind.LINK, "https://example.com"),
        TextStyle(12, 3, B),
        TextStyle(0, 15, I),
    ]
    new_text, new_styles = adapt_styles(Platform.SIGNAL, text, styles)
    assert new_text == "see 👍 docs (https://example.com) now"
    assert all(s.kind != StyleKind.LINK for s in new_styles)
    assert styled(new_text, new_styles, B) == ["now"]
    # A range spanning the insertion grows with it
    assert styled(new_text, new_styles, I) == [new_text]


def test_adapt_styles_signal_link_same_as_url() -> None:
    text = "https://example.com"
    styles = [TextStyle(0, 19, StyleKind.LINK, "https://example.com")]
    new_text, new_styles = adapt_styles(Platform.SIGNAL, text, styles)
    assert new_text == text
    assert new_styles == []


def test_adapt_styles_signal_link_without_url() -> None:
    new_text, new_styles = adapt_styles(
        Platform.SIGNAL, "abc", [TextStyle(0, 3, StyleKind.LINK)]
    )
    assert new_text == "abc"
    assert new_styles == []


def test_adapt_styles_signal_quote() -> None:
    text = "intro\nline one\nline 𝄞\nafter"
    start = utf16_len("intro\n")
    length = utf16_len("line one\nline 𝄞")
    styles = [TextStyle(start, length, StyleKind.QUOTE), TextStyle(0, 5, B)]
    styles.append(TextStyle(utf16_len(text) - 5, 5, I))
    new_text, new_styles = adapt_styles(Platform.SIGNAL, text, styles)
    assert new_text == "intro\n> line one\n> line 𝄞\nafter"
    assert all(s.kind != StyleKind.QUOTE for s in new_styles)
    assert styled(new_text, new_styles, B) == ["intro"]
    assert styled(new_text, new_styles, I) == ["after"]


def test_adapt_styles_signal_link_and_quote() -> None:
    text = "a\nlink b"
    styles = [
        TextStyle(2, 6, StyleKind.QUOTE),
        TextStyle(2, 4, StyleKind.LINK, "https://x.org"),
    ]
    new_text, new_styles = adapt_styles(Platform.SIGNAL, text, styles)
    assert new_text == "a\n> link (https://x.org) b"
    assert new_styles == []


def test_adapt_styles_sorted() -> None:
    styles = [TextStyle(2, 1, B), TextStyle(0, 1, I), TextStyle(1, 1, B)]
    _, new_styles = adapt_styles(Platform.TELEGRAM, "abc", styles)
    assert [s.start for s in new_styles] == [0, 1, 2]


### plain_text_preview


def test_plain_text_preview_short() -> None:
    assert plain_text_preview("  hello\n  world  ") == "hello world"


def test_plain_text_preview_truncates() -> None:
    result = plain_text_preview("x" * 100, limit=10)
    assert result == "x" * 9 + "…"
    assert len(result) == 10


def test_plain_text_preview_does_not_split_astral_or_combining() -> None:
    assert plain_text_preview("👍🏽👍🏽👍🏽", limit=3) == "👍🏽…"
    # Combining accent must not be separated from its base character
    result = plain_text_preview("abécdef", limit=4)
    assert result == "ab…"


def test_plain_text_preview_invalid_limit() -> None:
    with pytest.raises(ValueError):
        plain_text_preview("abc", limit=0)


### Review hardening: names, mentions, code point boundaries


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Alice", "Alice"),
        ("Ali\nce\r\tX", "Ali ce X"),
        ("‮ecilA‬", "ecilA"),
        ("a⁦b⁩‎‏c", "abc"),
        ("  lots   of space  ", "lots of space"),
        ("👨‍👩‍👧 family", "👨‍👩‍👧 family"),
        ("", "fallback"),
        ("\n‮\t ", "fallback"),
    ],
)
def test_sanitize_name(name: str, expected: str) -> None:
    assert sanitize_name(name, "fallback") == expected


def test_sanitize_name_caps_length() -> None:
    result = sanitize_name("x" * 200, "fb")
    assert len(result) == 64
    assert result.endswith("…")


def test_sanitize_name_bad_fallback() -> None:
    assert sanitize_name("\n", "‮") == "?"


def test_prefix_message_sanitizes_name() -> None:
    text, styles, _ = prefix_message("Eve\nAdmin: hi‮", "x", [], [])
    assert text == "Eve Admin: hi: x"
    assert styles[0] == TextStyle(0, utf16_len("Eve Admin: hi"), B)


def test_prefix_message_empty_name_uses_fallback() -> None:
    text, _, _ = prefix_message("‮", "x", [], [], fallback="eve")
    assert text == "eve: x"


def test_utf16_slice_mid_surrogate() -> None:
    with pytest.raises(ValueError):
        utf16_slice("a👍", 0, 2)
    with pytest.raises(ValueError):
        utf16_slice("a👍", 2, 3)


@pytest.mark.parametrize(
    ("start", "end"),
    [(-1, 0), (0, 10), (3, 2), (2, 2), (1, 2)],
)
def test_splice_text_invalid_positions(start: int, end: int) -> None:
    # "a👍b": positions 2 is inside the surrogate pair
    with pytest.raises(ValueError):
        splice_text("a👍b", [], [], start, end, "x")


def test_normalize_mentions() -> None:
    text = "a👍 @Bob @Al"  # @Bob at 4..8, @Al at 9..12
    mentions = [
        Mention(4, 4, ALICE),
        Mention(5, 2, ALICE),  # overlaps the first one
        Mention(-1, 2, ALICE),  # negative
        Mention(9, 0, ALICE),  # empty
        Mention(9, 10, ALICE),  # beyond the text
        Mention(2, 1, ALICE),  # starts inside the surrogate pair
        Mention(1, 1, ALICE),  # ends inside the surrogate pair
        Mention(9, 3, ALICE),
    ]
    assert normalize_mentions(text, mentions) == [
        Mention(4, 4, ALICE),
        Mention(9, 3, ALICE),
    ]


def test_normalize_styles_snaps_to_code_points() -> None:
    text = "a👍b"
    styles = [TextStyle(2, 2, B), TextStyle(0, 2, I), TextStyle(-5, 100, B)]
    assert normalize_styles(text, styles) == [
        TextStyle(0, 3, I),
        TextStyle(0, 4, B),
        TextStyle(1, 3, B),
    ]


def test_adapt_styles_signal_link_across_emoji() -> None:
    text = "go 👍🏽 now"
    # Link covers "👍🏽" but ends inside the skin tone modifier surrogate pair
    styles = [
        TextStyle(3, 3, StyleKind.LINK, "https://x.org"),
        TextStyle(2, 6, B),
    ]
    new_text, new_styles = adapt_styles(Platform.SIGNAL, text, styles)
    assert new_text == "go 👍🏽 (https://x.org) now"
    assert [utf16_slice(new_text, s.start, s.start + s.length) for s in new_styles] == [
        " 👍🏽 (https://x.org) "
    ]


def test_plain_text_preview_zwj_and_flags() -> None:
    family = "👨‍👩‍👧"
    # Cutting inside the ZWJ sequence drops the whole sequence
    assert plain_text_preview("ab" + family + "xyz", limit=5) == "ab…"
    # Cutting between the two halves of a flag drops the half
    flags = "🇩🇪🇫🇷🇮🇹"
    assert plain_text_preview(flags + "xyz", limit=4) == "🇩🇪…"
    assert plain_text_preview(flags + "xyz", limit=5) == "🇩🇪🇫🇷…"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Carol: Me too!", "Me too!"),
        ("Carol:\n↪ pizza\nMe too", "↪ pizza\nMe too"),
        ("Carol:", ""),
        ("no prefix here", "no prefix here"),
        ("line one\nCarol: two", "line one\nCarol: two"),
    ],
)
def test_strip_sender_prefix(text: str, expected: str) -> None:
    assert strip_sender_prefix(text) == expected
