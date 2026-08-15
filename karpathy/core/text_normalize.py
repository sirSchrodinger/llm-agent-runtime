"""Turkish-aware text normalization + fuzzy match.

Adapted from Alp Ünlü's JARVIS memory_manager (alpunlu12-commits/jarvis).
"""

from __future__ import annotations

import re
import unicodedata


def normalize_text(text: str) -> str:
    text = (text or "").strip().casefold()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("ı", "i")
    return " ".join(text.split())


def tokenize(text: str) -> list[str]:
    normalized = normalize_text(text)
    return [t for t in re.split(r"[^a-z0-9]+", normalized) if t]


def fuzzy_match(needle: str, haystacks: str | list[str], min_token_len: int = 3) -> bool:
    """True if `needle` matches `haystacks` after normalization.

    Single-token needle: must appear (substring or token-substring) once.
    Multi-token needle: at least 2 tokens (or all, if <2) must hit.
    """
    if isinstance(haystacks, str):
        haystack_list = [haystacks]
    else:
        haystack_list = list(haystacks)

    needle_norm = normalize_text(needle)
    if not needle_norm:
        return False

    if any(needle_norm in normalize_text(h) for h in haystack_list):
        return True

    tokens = [t for t in tokenize(needle) if len(t) >= min_token_len]
    if not tokens:
        return False

    entry_tokens: list[str] = []
    for h in haystack_list:
        entry_tokens.extend(tokenize(h))

    matched = sum(
        1 for t in tokens
        if any(t in et or et in t for et in entry_tokens)
    )

    if len(tokens) == 1:
        return matched == 1
    return matched >= min(2, len(tokens))


if __name__ == "__main__":
    cases = [
        (normalize_text("İstanbul"), "istanbul"),
        (normalize_text("Şçığüö"), "scigu o".replace(" ", "")),
        (normalize_text("  Merhaba    Dünya  "), "merhaba dunya"),
        (tokenize("Anneme WhatsApp mesajı gönder"), ["anneme", "whatsapp", "mesaji", "gonder"]),
        (fuzzy_match("anne", "annem"), True),
        (fuzzy_match("anne whatsapp", ["annem cep", "whatsapp web"]), True),
        (fuzzy_match("xyz", ["annem", "whatsapp"]), False),
        (fuzzy_match("İSTANBUL", ["istanbul, türkiye"]), True),
        (fuzzy_match("claude limit", ["claude ai limit yenilenmesi 5h"]), True),
    ]
    for got, expected in cases:
        ok = got == expected
        print(("OK  " if ok else "FAIL"), repr(got), "==" if ok else "!=", repr(expected))
