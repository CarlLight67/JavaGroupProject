#!/usr/bin/env python3
"""
ctf_magic.py - a mini "CyberChef Magic" + "cryptii pipes" for CTF encoding / classical-crypto challenges.

  AUTO   tries every decoder / cipher it knows, chains them (beam search), ranks the outputs
         by how readable / flag-like they look, and shows the most likely answers first.
  MENU   pick tools yourself (Caesar, Vigenere, Base64, Rail fence, ...), set parameters and
         chain them like cryptii pipes. Auto can be run at any point on the current output.

Pure standard library, no pip install needed.

    python ctf_magic.py                         # open the menu, paste your text, press Enter = Auto
    python ctf_magic.py -t "SGVsbG8gV29ybGQh"   # auto-check pasted text
    python ctf_magic.py -f challenge.txt --flag picoCTF
    python ctf_magic.py -t "..." --pipe "base64 | caesar shift=3 mode=decrypt"
    echo "..." | python ctf_magic.py --depth 8 --beam 100
    python ctf_magic.py --list
"""
from __future__ import annotations

import argparse
import base64
import binascii
import bz2
import functools
import gzip
import html
import itertools
import lzma
import math
import operator
import os
import re
import shlex
import sys
import time
import urllib.parse
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

Op = Callable[[bytes], Iterable[tuple[str, bytes]]]
OPS: dict[str, Op] = {}

MAX_BRUTE = 4096       # skip brute-force ops on inputs bigger than this (keeps it fast)
MAX_OUT = 20_000_000   # decompression-bomb guard
DEFAULT_KEYS = ["key", "flag", "ctf", "secret", "password", "crypto", "cipher",
                "admin", "lemon", "vigenere", "hacker", "root", "test", "pass"]


def op(name: str):
    """Register a decoder. A decoder takes bytes and yields (label, new_bytes)."""
    def register(fn: Op) -> Op:
        OPS[name] = fn
        return fn
    return register


# --------------------------------------------------------------------------- #
#  Scoring: how "interesting" is a piece of data?
# --------------------------------------------------------------------------- #
_EN = {" ": 9.0, "e": 12.7, "t": 9.1, "a": 8.2, "o": 7.5, "i": 7.0, "n": 6.7,
       "s": 6.3, "h": 6.1, "r": 6.0, "d": 4.3, "l": 4.0, "c": 2.8, "u": 2.8,
       "m": 2.4, "w": 2.4, "f": 2.2, "g": 2.0, "y": 2.0, "p": 1.9, "b": 1.5,
       "v": 1.0, "k": 0.8, "j": 0.15, "x": 0.15, "q": 0.10, "z": 0.07}
_EN_FREQ = [8.2, 1.5, 2.8, 4.3, 12.7, 2.2, 2.0, 6.1, 7.0, 0.15, 0.8, 4.0, 2.4,
            6.7, 7.5, 1.9, 0.1, 6.0, 6.3, 9.1, 2.8, 1.0, 2.4, 0.15, 2.0, 0.07]

TABLE = [-5.0] * 256                      # non-printable bytes are heavily penalised
for _b in range(32, 127):
    TABLE[_b] = 0.5
for _b in (9, 10, 13):
    TABLE[_b] = 1.0
for _c, _w in _EN.items():
    TABLE[ord(_c)] = _w
    TABLE[ord(_c.upper())] = _w

_PRINT = bytes(range(32, 127)) + b"\t\n\r"
_LOW, _UP = bytes(range(97, 123)), bytes(range(65, 91))
_LET = _LOW + _UP

WORDS = re.compile(rb"\b(the|and|flag|ctf|that|with|this|have|from|you|are|for|not|key|"
                   rb"password|secret|hello|world|is|of|to)\b", re.I)
GENERIC_FLAG = re.compile(rb"\b[A-Za-z0-9_]{2,15}\{[\w\-!@.,:;=+ ]{3,80}\}")
KNOWN_FLAG = (rb"(?:flag|ctf|picoctf|htb|thm|hitcon|csaw|uiuctf|dctf|rctf|actf|lactf|bctf)"
              rb"\{[ -~]+?\}")

MAGIC = {b"\x89PNG\r\n\x1a\n": "PNG image", b"\xff\xd8\xff": "JPEG image", b"GIF8": "GIF image",
         b"PK\x03\x04": "ZIP archive", b"%PDF": "PDF", b"\x7fELF": "ELF binary",
         b"\x1f\x8b": "gzip", b"BZh": "bzip2", b"\xfd7zXZ": "xz", b"Rar!": "RAR archive",
         b"7z\xbc\xaf": "7-Zip archive", b"SQLite format 3": "SQLite DB"}


def printable_ratio(data: bytes) -> float:
    s = data[:2048]
    return 1 - len(s.translate(None, _PRINT)) / len(s) if s else 0.0


def fitness(data: bytes, n: int = 2048) -> float:
    """Average per-byte English-ness. English text ~7, random letters ~4, binary < 0."""
    if not data:
        return -99.0
    s = data[:n]
    return sum(map(TABLE.__getitem__, s)) / len(s)


def _ngram_re(words: bytes) -> re.Pattern:      # zero-width lookahead => counts overlapping hits
    return re.compile(b"(?=(?:" + b"|".join(words.split()) + b"))")


_BI = _ngram_re(b"th he in er an re on at en nd ti es or te of ed is it al ar st to nt ng se ha as "
                b"ou io le ve co me de hi ri ro ic ne ea ra ce")
_TRI = _ngram_re(b"the and ing ion tio ent ati for her ter hat tha ere ate his con res ver all ons")


def quality(data: bytes) -> float:
    """Like fitness() but also order-sensitive (bigrams/trigrams), so it can judge transpositions."""
    t = data[:600].lower()
    if len(t) < 3:
        return fitness(data)
    hits = len(_BI.findall(t)) + 2 * len(_TRI.findall(t))
    return fitness(data) + 40 * hits / len(t)


def entropy(data: bytes) -> float:
    s = data[:512]
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values()) if n else 0.0


def _is_zlib(d: bytes) -> bool:
    """Header check + a real trial inflate (a 2-byte header alone matches random text)."""
    if not (len(d) > 2 and d[0] & 0x0F == 8 and ((d[0] << 8) | d[1]) % 31 == 0):
        return False
    try:
        return bool(zlib.decompressobj().decompress(d[:256], 1024))
    except zlib.error:
        return False


def magic_name(data: bytes) -> str | None:
    for sig, name in MAGIC.items():
        if data.startswith(sig):
            if sig == b"\x1f\x8b":                      # verify gzip too
                try:
                    zlib.decompressobj(31).decompress(data[:256], 1024)
                except zlib.error:
                    continue
            return name
    return "zlib stream" if _is_zlib(data) else None


def _shape_penalty(data: bytes, sample: bytes) -> float:
    """Penalise junk that scores well on letter frequency alone."""
    pen = 0.0
    spaces = sample.count(b" ") / len(sample) if sample else 0
    if spaces > 0.25:                      # real text is ~18% spaces; "     " is junk
        pen += 40 * (spaces - 0.25)
    if len(data) < 3:
        pen += 10
    elif len(data) >= 16 and (ent := entropy(data)) < 2.5:   # "EEDDEDDE" is not English
        pen += (2.5 - ent) * 8
    return pen


def score(data: bytes, flag_re: "FlagFinder") -> float:
    """Search score (used to prune the beam)."""
    sample = data[:4096]
    s = fitness(data) - _shape_penalty(data, sample)
    s += 2 * min(len(WORDS.findall(sample)), 5)
    if GENERIC_FLAG.search(sample):
        s += 8
    if magic_name(data):
        s += 30            # keeps compressed/binary files alive in the beam
    if flag_re.search(data):
        s += 1000
    return s


_WORDS_B64 = (
    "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"
    "52vZR4vwuE/85yeRBgmUZsXqJfRj7Qp1nyYujQqpv2GelYTbdaj5IldG21Se23qHfpz0kV5Jj6uS49o90iUq59dIzjKl4pwu"
    "wtgKU2CudHZcyTyY5likigR5Q+p4JltbOYy+WTykzMhtQxPXwjtiFRWqa9GooRUhbfxXhDKG6xBNCUQ4DesogUnE1Ei4qlFw"
    "dZvgqtGo6zifiN84V03cu84czXTAXONtv9JEuqpldGWgBkFA83gJwQPO8sU3EfI64hKRiBfsQfRoPLqaZDM+lOvaRbUIuSsZ"
    "NJMBuVmWPKo/mixCYljLIQpQVESUvjlLElu6yqGci9RdckLifSBcfQ6oxZLA4stH6BlDx4dx3TvFpHysXiaSLAu5WXIwuLsM"
    "I+WoSqtMqal0KKZYXeOlvu7R2L3RMbmG6n80LIx4/2hiD6PBIR5LZH/xHtxIIsRoWy/qTXM/bpqpmKr0adidwNZews15LHVU"
    "3TRef+vwF98pI7g3fowbLzFzihT+qxuGH02uRXB9KD8ZluQYyWWlqQM232h5X3Wtykv0hpTgdUThVbn5jQIvxDgjF4kil4Xp"
    "VWiHMi7ceCL+ipLuytSV+FJuQ8/reeN3uEWwEvhCxS+Gjm8QxTd7o6S8aarSbXjwXwuprzQfcKw0J8+H0Y1pci3Bxc9/m+Nn"
    "jGM+D0R5SCmyM8V3yIJQXpharuP7xdcTFu6PIrHoOTQEeZuZL32bFdKCK33gt7l6Jkcz8MizhSDBZtdybzNOWxkt8RQ5P0Km"
    "AgqZ0da0CZQv3TVT6RZfRvzrR4xyUW/QTux2sqGQMw5MEu6brhibPHq6/22vmjxEj9sQrfmfePpo68cP1EmMkvVHSwo+Y9/t"
    "MEJO851G1COp2ly5kik3c/xOg/qsJTl40PzcyseK9B08HjrQuFB+dFh5w3bIHR+qbFvpy26mHJmk23TfjBZms2sekAYDxSSC"
    "2DHsGG9n6r4Z7Uz6520YGJakK60Z/WHVZtl7X3Tu092L/WvpM1F6SE6pfKjpK83oD6vKinYcLdePKefI86sD8zzV8TB92a75"
    "HMN0GXe1kIbJ1Ril8ZRVmTAYB2OckCJZ/eoKCa222zD92xXOND/bxTZ1ctl5xkqzatDoJWrJzhZWIZB/pu6+HXXz7GMccjAT"
    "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"
)


@functools.lru_cache(maxsize=1)
def _wordset() -> dict:
    """word -> weight. ~4,000 common English words (+ CTF vocabulary) weigh 1.0, ~4,000 rarer
    ones weigh 0.5 so lucky hits on obscure words cannot make junk look like text."""
    common, rare = zlib.decompress(base64.b64decode("".join(_WORDS_B64))).decode().split("\n")
    d = dict.fromkeys(rare.split(), 0.5)
    d.update(dict.fromkeys(common.split(), 1.0))
    return d


_LEET = str.maketrans({"0": "o", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b", "9": "g", "@": "a", "$": "s"})


def _cover_run(run: str, words: dict) -> tuple[float, float]:
    """(weighted letters of `run` explained by non-overlapping dictionary words of len >= 3,
        weighted count of the 4+ letter words used) for the best such cover."""
    best = [(0.0, 0.0)] * (len(run) + 1)
    for i in range(1, len(run) + 1):
        best[i] = best[i - 1]
        for j in range(max(0, i - 15), i - 2):
            w = words.get(run[j:i])
            if w:
                cand = (best[j][0] + w * (i - j), best[j][1] + (w if i - j >= 4 else 0.0))
                if cand > best[i]:
                    best[i] = cand
    return best[-1]


def word_coverage(data: bytes) -> tuple[float, int, float]:
    """(share of letters/digits inside real words, number of such characters, weighted number of
    4+ letter words found). Leetspeak aware (n1ce -> nice). Random letters ~0.1, English ~0.85+."""
    text = data[:400].decode("latin-1").lower()
    runs = re.findall(r"[a-z0-9@$]+", text)
    total = sum(map(len, runs))
    if not total:
        return 0.0, 0, 0.0
    words = _wordset()
    covered = long = 0.0
    for run in runs:
        leet = run.translate(_LEET)
        c, n4 = max(_cover_run(leet.replace("1", "i"), words), _cover_run(leet.replace("1", "l"), words))
        covered, long = covered + c, long + n4
    return covered / total, total, long


def confidence(data: bytes, flag_re: "FlagFinder") -> int:
    """0-100 display value: how likely this output is the readable answer.
    Based on how much of it is real words (hard to fool) - a heuristic, not a proof."""
    if flag_re.search(data):
        return 99
    if magic_name(data):
        return 85
    if printable_ratio(data) < 0.9:
        return 2
    cov, total, long = word_coverage(data)
    conf = 100 / (1 + math.exp(-(cov - 0.55) * 10))
    if total < 6:                                  # too short to judge
        conf = min(conf, 40)
    if long < 1:                                   # chance hits are mostly 3-letter / rare "words"
        conf = min(conf, 35)
    elif long < 1.5 and total < 15:                # one short word is weak evidence
        conf = min(conf, 40)
    if len(data) >= 24:                            # "ENTENENSENTEN" re-uses the same few words
        conf *= min(1.0, max(0.0, (entropy(data) - 2.4) / 1.2))
    return min(95, round(conf))


# --------------------------------------------------------------------------- #
#  Decoders - encodings
# --------------------------------------------------------------------------- #
def _squash(data: bytes) -> bytes:
    return b"".join(data.split())


@op("base64")
def from_base64(data):
    s = _squash(data)
    if len(s) < 4 or not re.fullmatch(rb"[A-Za-z0-9+/]+={0,2}", s):
        return
    try:
        yield "From Base64", base64.b64decode(s + b"=" * (-len(s) % 4))
    except (binascii.Error, ValueError):
        pass


@op("base64url")
def from_base64url(data):
    s = _squash(data)
    if len(s) < 4 or not re.fullmatch(rb"[A-Za-z0-9_\-]+={0,2}", s) or not (b"-" in s or b"_" in s):
        return
    try:
        yield "From Base64 (URL-safe)", base64.urlsafe_b64decode(s + b"=" * (-len(s) % 4))
    except (binascii.Error, ValueError):
        pass


@op("base32")
def from_base32(data):
    s = _squash(data).upper().rstrip(b"=")
    if len(s) < 8 or not re.fullmatch(rb"[A-Z2-7]+", s):
        return
    try:
        yield "From Base32", base64.b32decode(s + b"=" * (-len(s) % 8))
    except (binascii.Error, ValueError):
        pass


B58 = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58decode(s: bytes) -> bytes:
    n = 0
    for c in s:
        if c not in B58:
            raise ValueError("not valid Base58 (bad character)")
        n = n * 58 + B58.index(c)
    pad = len(s) - len(s.lstrip(b"1"))
    return b"\0" * pad + n.to_bytes((n.bit_length() + 7) // 8, "big")


def _b58encode(data: bytes) -> bytes:
    n, out = int.from_bytes(data, "big"), bytearray()
    while n:
        n, r = divmod(n, 58)
        out.append(B58[r])
    return B58[:1] * (len(data) - len(data.lstrip(b"\0"))) + bytes(reversed(out))


@op("base58")
def from_base58(data):
    s = _squash(data)
    if not 4 <= len(s) <= 20_000 or not re.fullmatch(rb"[1-9A-HJ-NP-Za-km-z]+", s):
        return                                   # bignum decode is O(n^2): cap the size
    yield "From Base58", _b58decode(s)


@op("base85")
def from_base85(data):
    s = data.strip()
    if len(s) < 5 or printable_ratio(s) < 1:
        return
    try:
        yield "From Base85", base64.b85decode(s)
    except (ValueError, binascii.Error):
        pass
    try:
        yield "From Ascii85", base64.a85decode(s, adobe=s.startswith(b"<~"))
    except (ValueError, binascii.Error):
        pass


@op("hex")
def from_hex(data):
    s = re.sub(rb"0x|\\x|[\s,:;|-]", b"", data)
    if len(s) < 2 or len(s) % 2 or not re.fullmatch(rb"[0-9a-fA-F]+", s):
        return
    yield "From Hex", binascii.unhexlify(s)


def _bits(s: bytes, width: int) -> bytes:
    return bytes(int(s[i:i + width], 2) for i in range(0, len(s), width))


@op("binary")
def from_binary(data):
    s = re.sub(rb"[\s,_]", b"", data)
    if len(s) < 7 or not re.fullmatch(rb"[01]+", s):
        return
    if len(s) % 8 == 0:
        yield "From Binary", _bits(s, 8)
        yield "From Binary (inverted)", _bits(s.translate(bytes.maketrans(b"01", b"10")), 8)
    if len(s) % 7 == 0:
        yield "From Binary (7-bit)", _bits(s, 7)


@op("octal")
def from_octal(data):
    toks = re.split(rb"[\s,]+", data.strip())
    if len(toks) == 1 and len(toks[0]) >= 6 and len(toks[0]) % 3 == 0:
        toks = [toks[0][i:i + 3] for i in range(0, len(toks[0]), 3)]
    if len(toks) < 2 or not all(re.fullmatch(rb"[0-7]{1,3}", t) for t in toks):
        return
    vals = [int(t, 8) for t in toks]
    if max(vals) <= 255:
        yield "From Octal", bytes(vals)


@op("decimal")
def from_decimal(data):
    toks = re.split(rb"[\s,;]+", data.strip())
    if len(toks) < 2 or not all(re.fullmatch(rb"\d{1,3}", t) for t in toks):
        return
    vals = [int(t) for t in toks]
    if max(vals) <= 255:
        yield "From Decimal", bytes(vals)


@op("a1z26")
def from_a1z26(data):
    toks = [t for t in re.split(rb"[^0-9]+", data.strip()) if t]
    if len(toks) < 3 or not all(len(t) <= 2 and 1 <= int(t) <= 26 for t in toks):
        return
    if re.search(rb"[-,]", data) and len(data.split()) > 1:
        words = [bytes(64 + int(t) for t in re.split(rb"[^0-9]+", w) if t) for w in data.split()]
        yield "From A1Z26", b" ".join(words)
    else:
        yield "From A1Z26", bytes(64 + int(t) for t in toks)


@op("url")
def url_decode(data):
    if b"%" in data:
        out = urllib.parse.unquote_to_bytes(data)
        if out != data:
            yield "URL Decode", out


@op("html")
def html_decode(data):
    if b"&" in data and re.search(rb"&(#\d+|#x[0-9a-fA-F]+|\w+);", data):
        yield "From HTML Entity", html.unescape(data.decode("utf-8", "replace")).encode()


_MORSE_SRC = ("A .- B -... C -.-. D -.. E . F ..-. G --. H .... I .. J .--- K -.- L .-.. M -- "
              "N -. O --- P .--. Q --.- R .-. S ... T - U ..- V ...- W .-- X -..- Y -.-- Z --.. "
              "0 ----- 1 .---- 2 ..--- 3 ...-- 4 ....- 5 ..... 6 -.... 7 --... 8 ---.. 9 ----.")
MORSE = {code: ch for ch, code in zip(*[iter(_MORSE_SRC.split())] * 2)}


@op("morse")
def from_morse(data):
    s = data.decode("ascii", "ignore").strip().replace("_", "-")
    if not s or not re.fullmatch(r"[.\-/| \n]+", s) or not re.search(r"[.\-]", s):
        return
    words, unknown, total = [], 0, 0
    for w in re.split(r"\s*[/|]\s*|\s{3,}|\n+", s):
        chars = []
        for code in w.split():
            total += 1
            ch = MORSE.get(code)
            if ch is None:
                unknown, ch = unknown + 1, "?"
            chars.append(ch)
        words.append("".join(chars))
    if total and unknown * 3 <= total:
        yield "From Morse", " ".join(words).encode()


@op("bacon")
def from_bacon(data):
    s = re.sub(rb"\s", b"", data).lower()
    if len(s) < 10 or not re.fullmatch(rb"[ab]+", s):
        return
    for label, table in (("", b"01"), (" (inverted)", b"10")):
        bits = s.translate(bytes.maketrans(b"ab", table))
        out = bytes(65 + v if (v := int(bits[i:i + 5], 2)) < 26 else 63
                    for i in range(0, len(bits) - 4, 5))
        yield f"From Bacon{label}", out


# --------------------------------------------------------------------------- #
#  Decoders - compression
# --------------------------------------------------------------------------- #
@op("zlib")
def zlib_inflate(data):
    try:
        if _is_zlib(data):
            yield "Zlib Inflate", zlib.decompressobj().decompress(data, MAX_OUT)
        elif data[:2] == b"\x1f\x8b":
            yield "Gunzip", zlib.decompressobj(31).decompress(data, MAX_OUT)
    except zlib.error:
        pass


@op("bzip2")
def bzip2_decompress(data):
    if data.startswith(b"BZh"):
        try:
            yield "Bzip2 Decompress", bz2.BZ2Decompressor().decompress(data, MAX_OUT)
        except (OSError, ValueError):
            pass


@op("lzma")
def lzma_decompress(data):
    if data.startswith(b"\xfd7zXZ"):
        try:
            yield "LZMA/XZ Decompress", lzma.LZMADecompressor().decompress(data, max_length=MAX_OUT)
        except lzma.LZMAError:
            pass


# --------------------------------------------------------------------------- #
#  Decoders - classical ciphers (brute force, but only keep the *improvements*)
# --------------------------------------------------------------------------- #
def _caesar(data: bytes, n: int) -> bytes:
    return data.translate(bytes.maketrans(_LET, _LOW[n:] + _LOW[:n] + _UP[n:] + _UP[:n]))


SAMPLE = 400   # brute-force ops score only this many bytes, then build the full output for winners


@op("caesar")
def caesar_brute(data):
    if len(data) > MAX_BRUTE or not re.search(rb"[A-Za-z]{3}", data):
        return
    head = data[:SAMPLE]
    base, cands = fitness(head), []
    for n in range(1, 26):
        f = fitness(_caesar(head, n))
        if n == 13 or f > base:
            cands.append((f, n))
    top = sorted(cands, reverse=True)[:3]
    rot13 = next(c for c in cands if c[1] == 13)       # the classic: ALWAYS try it, even mid-chain
    if rot13 not in top:                               # (ROT13 of a Base64 string does not "look better")
        top.append(rot13)
    for f, n in top:
        label = "ROT13" if n == 13 else f"ROT{n} (= Caesar decrypt, shift {26 - n})"
        yield label, _caesar(data, n)


_ROT47 = bytes.maketrans(bytes(range(33, 127)), bytes(33 + (i - 33 + 47) % 94 for i in range(33, 127)))
_ATBASH = bytes.maketrans(_LET, _LOW[::-1] + _UP[::-1])


@op("rot47")
def rot47(data):
    yield "ROT47", data.translate(_ROT47)


@op("atbash")
def atbash(data):
    if re.search(rb"[A-Za-z]{3}", data):
        yield "Atbash", data.translate(_ATBASH)


@op("reverse")
def reverse(data):
    if len(data) > 1:
        yield "Reverse", data[::-1]


def _affine_tables():
    for a in (3, 5, 7, 9, 11, 15, 17, 19, 21, 23, 25):
        inv = pow(a, -1, 26)
        for b in range(26):
            low = bytes(97 + inv * (i - b) % 26 for i in range(26))
            yield a, b, bytes.maketrans(_LET, low + low.upper())


_AFFINE = list(_affine_tables())          # built once (286 tables)


@op("affine")
def affine(data):
    if len(data) > MAX_BRUTE or sum(b in _LET for b in data) < 8:
        return
    head = data[:SAMPLE]
    base = fitness(head)
    cands = [(f, a, b, t) for a, b, t in _AFFINE if (f := fitness(head.translate(t))) > base]
    for f, a, b, t in sorted(cands, key=lambda c: c[0], reverse=True)[:2]:
        yield f"Affine (a={a}, b={b})", data.translate(t)


@functools.lru_cache(maxsize=512)
def _rail_inverse(n: int, rails: int, offset: int = 0) -> list[int]:
    """plain[i] = cipher[inv[i]] for a rail-fence of `rails` rails and length n."""
    cycle = list(range(rails)) + list(range(rails - 2, 0, -1))
    rail_of = [cycle[(i + offset) % len(cycle)] for i in range(n)]
    order = sorted(range(n), key=rail_of.__getitem__)      # order[cipher_pos] = plain_pos
    inv = [0] * n
    for ct_pos, pt_pos in enumerate(order):
        inv[pt_pos] = ct_pos
    return inv


@op("railfence")
def rail_fence(data):
    n = len(data)
    if n < 6 or n > 2000:
        return
    base, cands = quality(data) + 1.0, []
    for rails in range(2, min(11, n)):
        inv = _rail_inverse(n, rails)
        f = quality(bytes(map(data.__getitem__, inv[:600])))
        if f > base:
            cands.append((f, rails))
    for f, rails in sorted(cands, reverse=True)[:2]:
        yield f"Rail Fence ({rails} rails)", bytes(map(data.__getitem__, _rail_inverse(n, rails)))


_XOR = [bytes(i ^ k for i in range(256)) for k in range(256)]


@op("xor")
def xor_brute(data):
    if not data or len(data) > MAX_BRUTE:
        return
    head = data[:SAMPLE]
    base, cands = fitness(head), []
    for k in range(1, 256):
        out = head.translate(_XOR[k])
        if printable_ratio(out) >= 0.95 and (f := fitness(out)) > base:
            cands.append((f, k))
    for f, k in sorted(cands, reverse=True)[:3]:
        out = data.translate(_XOR[k])
        if printable_ratio(out) >= 0.95:
            yield f"XOR (key=0x{k:02x})", out


def _vigenere(data: bytes, key: bytes) -> bytes:
    shifts, out, j = [k - 97 for k in key], bytearray(data), 0
    for i, b in enumerate(data):
        if 65 <= b <= 90:
            out[i] = (b - 65 - shifts[j % len(shifts)]) % 26 + 65
            j += 1
        elif 97 <= b <= 122:
            out[i] = (b - 97 - shifts[j % len(shifts)]) % 26 + 97
            j += 1
    return bytes(out)


def _ioc(seq: bytes) -> float:
    n = len(seq)
    return sum(c * (c - 1) for c in Counter(seq).values()) / (n * (n - 1)) if n > 1 else 0.0


@op("vigenere-auto")
def vigenere_auto(data):
    """Break Vigenere with NO key: index-of-coincidence for the length, chi-squared per column."""
    if len(data) > MAX_BRUTE:
        return
    text = bytes(b for b in data.lower() if 97 <= b <= 122)
    if len(text) < 40 or _ioc(text) > 0.06:      # too short, or already monoalphabetic
        return
    scores = {L: sum(_ioc(text[i::L]) for i in range(L)) / L
              for L in range(2, min(17, len(text) // 8))}
    if not scores or max(scores.values()) < 0.055:
        return
    best = max(scores.values())
    L = min(l for l, v in scores.items() if v >= best * 0.92)
    key = bytearray()
    for i in range(L):
        col = text[i::L]
        counts, n = Counter(col), len(col)

        def chi(s: int) -> float:
            return sum((counts.get(97 + (j + s) % 26, 0) - n * _EN_FREQ[j] / 100) ** 2
                       / (n * _EN_FREQ[j] / 100) for j in range(26))
        key.append(97 + min(range(26), key=chi))
    if quality(_vigenere(data[:400], bytes(key))) < quality(data[:400]) + 3:
        return                                   # first guess is not even close: not Vigenere
    sample = data[:400]                          # chi-squared is noisy on short columns:
    for _ in range(2):                           # polish each key letter with bigram/trigram score
        changed = False
        for i in range(L):
            def trial(s: int) -> float:
                k = bytes(key[:i]) + bytes([97 + s]) + bytes(key[i + 1:])
                return quality(_vigenere(sample, k))
            best = 97 + max(range(26), key=trial)
            if best != key[i]:
                key[i], changed = best, True
        if not changed:
            break
    out = _vigenere(data, bytes(key))
    if fitness(out) > fitness(data):
        yield f"Vigenere (auto, key={key.decode()})", out


def make_key_ops(keys: list[str]) -> dict[str, Op]:
    """Ops that need a wordlist of candidate keys (built-ins + your --keys)."""
    alpha = [k.lower().encode() for k in keys if re.fullmatch(r"[A-Za-z]+", k)]
    raw = [k.encode() for k in keys if k]

    def vig_keys(data):
        if not 6 <= len(data) <= MAX_BRUTE:
            return
        head = data[:150]
        base = fitness(head)
        scored = [(f, k) for k in alpha if (f := fitness(_vigenere(head, k))) > base + 1.0]
        for f, k in sorted(scored, reverse=True)[:3]:
            yield f"Vigenere (key={k.decode()})", _vigenere(data, k)

    def xor_keys(data):
        if not 4 <= len(data) <= MAX_BRUTE:
            return
        head, scored = data[:64], []
        for k in raw:
            out = bytes(map(operator.xor, head, itertools.cycle(k)))
            if printable_ratio(out) >= 0.9:
                scored.append((fitness(out), k))
        for f, k in sorted(scored, reverse=True)[:3]:
            yield f"XOR (key={k.decode(errors='replace')})", bytes(map(operator.xor, data, itertools.cycle(k)))

    return {"vigenere-keys": vig_keys, "xor-keys": xor_keys}


# --------------------------------------------------------------------------- #
#  The search
# --------------------------------------------------------------------------- #
_LOOKAHEAD = (from_base64, from_base32, from_hex, from_binary, from_decimal, from_octal)


def lookahead(data: bytes, flag_re: "FlagFinder") -> float:
    """Best score reachable with ONE more cheap decode. An encoded intermediate (e.g. ROT13 of a
    Base64 string) looks like random letters, but if it decodes to something good it must survive
    the beam - so it is ranked by what it decodes to."""
    if len(data) > 4096:
        return -99.0
    best = -99.0
    try:
        for fn in _LOOKAHEAD:
            for _, dec in fn(data):
                if dec:
                    best = max(best, score(dec, flag_re) - 2)
    except Exception:
        pass
    return best


def _family(label: str) -> str:
    """'XOR (key=0x5a)' -> 'XOR', 'ROT23 (...)' -> 'ROT', 'From Base64' -> 'From Base64'."""
    fam = re.sub(r"\s*\(.*", "", label)
    return fam if fam == "ROT13" else ("ROT" if fam.startswith("ROT") else fam)


def pick_frontier(found: list["Node"], beam: int) -> list["Node"]:
    """Best `beam` nodes, but no single operation family (XOR, Affine, ...) may hog the beam."""
    cap, per, chosen = max(4, beam // 4), Counter(), []
    for n in found:
        fam = _family(n.path[-1])
        if per[fam] < cap:
            per[fam] += 1
            chosen.append(n)
            if len(chosen) >= beam:
                break
    return chosen


@dataclass(frozen=True)
class Node:
    data: bytes
    path: tuple[str, ...]
    score: float
    flag: bool


def run(data: bytes, ops: dict[str, Op], flag_re: "FlagFinder", depth: int, beam: int,
        time_limit: float, stop_on_flag: bool, verbose: bool) -> list[Node]:
    deadline = time.monotonic() + time_limit
    root = Node(data, (), score(data, flag_re), bool(flag_re.search(data)))
    results, frontier, seen = [root], [root], {data}
    if root.flag and stop_on_flag:
        return results

    for level in range(1, depth + 1):
        if time.monotonic() > deadline:
            print("[!] time limit reached", file=sys.stderr)
            break
        found: list[Node] = []
        for node in frontier:
            if time.monotonic() > deadline:
                break
            for fn in ops.values():
                try:
                    outs = list(fn(node.data))
                except Exception:           # a buggy/odd input must never kill the search
                    continue
                for label, out in outs:
                    if not out or out in seen:
                        continue
                    seen.add(out)
                    found.append(Node(out, node.path + (label,),
                                      max(score(out, flag_re), lookahead(out, flag_re)),
                                      bool(flag_re.search(out))))
        found.sort(key=lambda n: n.score, reverse=True)
        results.extend(found)
        if verbose:
            print(f"[level {level}] {len(found)} new outputs, keeping {min(beam, len(found))}",
                  file=sys.stderr)
        if stop_on_flag and any(n.flag for n in found):
            break
        frontier = pick_frontier(found, beam)
        if not frontier:
            break
    return results


# --------------------------------------------------------------------------- #
#  Manual tools ("pipes"): pick a tool, give it parameters, chain them.
#  Used by the menu, and from the shell:  --pipe "base64 | caesar shift=3"
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Param:
    name: str
    kind: str                       # "int" | "str" | "choice"
    default: object
    choices: tuple = ()


@dataclass(frozen=True)
class PipeOp:
    key: str
    title: str
    category: str
    params: tuple
    fn: Callable


PIPE: dict[str, PipeOp] = {}


def pipe_op(key: str, title: str, category: str, *params: Param):
    def register(fn):
        PIPE[key] = PipeOp(key, title, category, params, fn)
        return fn
    return register


def _mode(a: str, b: str) -> Param:
    return Param("mode", "choice", a, (a, b))


def _need(cond, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


# ---- encodings ------------------------------------------------------------ #
@pipe_op("base64", "Base64", "Encodings", _mode("decode", "encode"),
         Param("variant", "choice", "standard", ("standard", "url")))
def p_base64(data, p):
    url = p["variant"] == "url"
    if p["mode"] == "encode":
        return (base64.urlsafe_b64encode if url else base64.b64encode)(data)
    s = b"".join(data.split())
    s += b"=" * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s) if url else base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"not valid Base64 ({e})")


@pipe_op("base32", "Base32", "Encodings", _mode("decode", "encode"))
def p_base32(data, p):
    if p["mode"] == "encode":
        return base64.b32encode(data)
    s = b"".join(data.split()).upper().rstrip(b"=")
    try:
        return base64.b32decode(s + b"=" * (-len(s) % 8))
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"not valid Base32 ({e})")


@pipe_op("base58", "Base58", "Encodings", _mode("decode", "encode"))
def p_base58(data, p):
    return _b58encode(data) if p["mode"] == "encode" else _b58decode(b"".join(data.split()))


@pipe_op("base85", "Base85", "Encodings", _mode("decode", "encode"),
         Param("variant", "choice", "b85", ("b85", "ascii85")))
def p_base85(data, p):
    b85 = p["variant"] == "b85"
    if p["mode"] == "encode":
        return base64.b85encode(data) if b85 else base64.a85encode(data)
    s = data.strip()
    try:
        return base64.b85decode(s) if b85 else base64.a85decode(s, adobe=s.startswith(b"<~"))
    except (ValueError, binascii.Error) as e:
        raise ValueError(f"not valid Base85 ({e})")


@pipe_op("hex", "Hex", "Encodings", _mode("decode", "encode"))
def p_hex(data, p):
    if p["mode"] == "encode":
        return binascii.hexlify(data)
    s = re.sub(rb"0x|\\x|[\s,:;|-]", b"", data)
    _need(len(s) % 2 == 0 and re.fullmatch(rb"[0-9a-fA-F]*", s), "not valid hex (odd length or non-hex characters)")
    return binascii.unhexlify(s)


@pipe_op("binary", "Binary", "Encodings", _mode("decode", "encode"),
         Param("bits", "choice", "8", ("8", "7")))
def p_binary(data, p):
    w = int(p["bits"])
    if p["mode"] == "encode":
        _need(w == 8 or all(b < 128 for b in data), "7-bit needs ASCII-only input")
        return " ".join(format(b, f"0{w}b") for b in data).encode()
    s = re.sub(rb"[\s,_]", b"", data)
    _need(s and re.fullmatch(rb"[01]+", s) and len(s) % w == 0,
          f"need only 0/1 digits, total length a multiple of {w}")
    return _bits(s, w)


def _numbers(data: bytes, pattern: bytes, base: int, name: str) -> bytes:
    toks = [t for t in re.split(rb"[\s,;]+", data.strip()) if t]
    _need(toks and all(re.fullmatch(pattern, t) for t in toks), f"expected {name} numbers separated by spaces")
    vals = [int(t, base) for t in toks]
    _need(max(vals) <= 255, f"each {name} number must be 0-255")
    return bytes(vals)


@pipe_op("octal", "Octal", "Encodings", _mode("decode", "encode"))
def p_octal(data, p):
    if p["mode"] == "encode":
        return " ".join(format(b, "o") for b in data).encode()
    return _numbers(data, rb"[0-7]{1,3}", 8, "octal")


@pipe_op("decimal", "Decimal (ASCII codes)", "Encodings", _mode("decode", "encode"))
def p_decimal(data, p):
    if p["mode"] == "encode":
        return " ".join(str(b) for b in data).encode()
    return _numbers(data, rb"\d{1,3}", 10, "decimal")


@pipe_op("a1z26", "A1Z26 (A=1 ... Z=26)", "Encodings", _mode("decode", "encode"))
def p_a1z26(data, p):
    if p["mode"] == "encode":
        words = [b"-".join(str(c - 64).encode() for c in w if 65 <= c <= 90) for w in data.upper().split()]
        return b" ".join(w for w in words if w)
    _need(re.fullmatch(rb"[\d\s,.\-]+", data.strip() or b"x"), "expected numbers 1-26 separated by - , or spaces")
    nums = lambda chunk: [int(t) for t in re.split(rb"[^0-9]+", chunk) if t]   # noqa: E731
    groups = data.split() if re.search(rb"[-,]", data) else [data]
    words = []
    for g in groups:
        ns = nums(g)
        _need(ns and all(1 <= n <= 26 for n in ns), "every number must be between 1 and 26")
        words.append(bytes(64 + n for n in ns))
    return b" ".join(words)


@pipe_op("url", "URL (percent) encoding", "Encodings", _mode("decode", "encode"))
def p_url(data, p):
    if p["mode"] == "encode":
        return urllib.parse.quote_from_bytes(data).encode()
    return urllib.parse.unquote_to_bytes(data)


_MORSE_ENC = {v: k for k, v in MORSE.items()}


@pipe_op("morse", "Morse code", "Encodings", _mode("decode", "encode"))
def p_morse(data, p):
    if p["mode"] == "encode":
        words = [" ".join(_MORSE_ENC[c] for c in w if c in _MORSE_ENC) for w in data.decode("utf-8", "replace").upper().split()]
        return " / ".join(w for w in words if w).encode()
    s = data.decode("ascii", "ignore").strip().replace("_", "-")
    _need(s and re.fullmatch(r"[.\-/| \n]+", s), "Morse input may only contain . - / | and spaces")
    words = re.split(r"\s*[/|]\s*|\s{3,}|\n+", s)
    return " ".join("".join(MORSE.get(c, "?") for c in w.split()) for w in words).encode()


@pipe_op("compression", "Compression", "Encodings", _mode("decompress", "compress"),
         Param("algo", "choice", "zlib", ("zlib", "gzip", "bzip2", "lzma")))
def p_compression(data, p):
    algo = p["algo"]
    try:
        if p["mode"] == "compress":
            return {"zlib": zlib.compress, "gzip": gzip.compress, "bzip2": bz2.compress, "lzma": lzma.compress}[algo](data)
        if algo in ("zlib", "gzip"):
            return zlib.decompressobj(15 if algo == "zlib" else 31).decompress(data, MAX_OUT)
        if algo == "bzip2":
            return bz2.BZ2Decompressor().decompress(data, MAX_OUT)
        return lzma.LZMADecompressor().decompress(data, max_length=MAX_OUT)
    except Exception:
        raise ValueError(f"not valid {algo} data")


# ---- classical ciphers ----------------------------------------------------- #
@pipe_op("caesar", "Caesar cipher", "Ciphers", Param("shift", "int", 3), _mode("decrypt", "encrypt"))
def p_caesar(data, p):
    n = p["shift"] % 26
    return _caesar(data, n if p["mode"] == "encrypt" else (-n) % 26)


@pipe_op("rot13", "ROT13", "Ciphers")
def p_rot13(data, p):
    return _caesar(data, 13)


_ROT18 = bytes.maketrans(_LET + b"0123456789",
                         _LOW[13:] + _LOW[:13] + _UP[13:] + _UP[:13] + b"5678901234")


@pipe_op("rot18", "ROT18 (letters + digits)", "Ciphers")
def p_rot18(data, p):
    return data.translate(_ROT18)


@pipe_op("rot47", "ROT47", "Ciphers")
def p_rot47(data, p):
    return data.translate(_ROT47)


@pipe_op("atbash", "Atbash", "Ciphers")
def p_atbash(data, p):
    return data.translate(_ATBASH)


@pipe_op("affine", "Affine cipher", "Ciphers", Param("a", "int", 5), Param("b", "int", 8),
         _mode("decrypt", "encrypt"))
def p_affine(data, p):
    a, b = p["a"], p["b"]
    _need(math.gcd(a, 26) == 1, "a must be coprime with 26 (1,3,5,7,9,11,15,17,19,21,23,25)")
    if p["mode"] == "encrypt":
        low = bytes(97 + (a * i + b) % 26 for i in range(26))
    else:
        inv = pow(a, -1, 26)
        low = bytes(97 + inv * (i - b) % 26 for i in range(26))
    return data.translate(bytes.maketrans(_LET, low + low.upper()))


def _vigenere_ex(data: bytes, key: str, sign: int, every: bool, beaufort: bool = False) -> bytes:
    """Vigenere/Beaufort. every=True: the key index advances on EVERY character (many CTF
    scripts do this); every=False: only letters use up key letters (the textbook way)."""
    shifts = [k - 97 for k in key.lower().encode() if 97 <= k <= 122]
    _need(shifts, "the key must contain letters")
    out, j = bytearray(data), 0
    for i, b in enumerate(data):
        if 65 <= b <= 90:
            base = 65
        elif 97 <= b <= 122:
            base = 97
        else:
            continue
        k = shifts[(i if every else j) % len(shifts)]
        out[i] = ((k - (b - base)) if beaufort else (b - base + sign * k)) % 26 + base
        j += 1
    return bytes(out)


@pipe_op("vigenere", "Vigenere cipher", "Ciphers", Param("key", "str", "key"), _mode("decrypt", "encrypt"),
         Param("key_advances_on", "choice", "letters", ("letters", "every char")))
def p_vigenere(data, p):
    return _vigenere_ex(data, p["key"], -1 if p["mode"] == "decrypt" else 1, p["key_advances_on"] == "every char")


@pipe_op("beaufort", "Beaufort cipher", "Ciphers", Param("key", "str", "key"),
         Param("key_advances_on", "choice", "letters", ("letters", "every char")))
def p_beaufort(data, p):
    return _vigenere_ex(data, p["key"], 0, p["key_advances_on"] == "every char", beaufort=True)


@pipe_op("substitution", "Substitution (keyed alphabet)", "Ciphers",
         Param("alphabet", "str", "qwertyuiopasdfghjklzxcvbnm"), _mode("decrypt", "encrypt"))
def p_substitution(data, p):
    a = p["alphabet"].lower().encode()
    _need(len(a) == 26 and len(set(a)) == 26 and all(97 <= c <= 122 for c in a),
          "alphabet must be 26 different letters = the cipher letters for a..z")
    plain, cipher = (_LOW, a) if p["mode"] == "encrypt" else (a, _LOW)
    return data.translate(bytes.maketrans(plain + plain.upper(), cipher + cipher.upper()))


@pipe_op("railfence", "Rail fence", "Ciphers", Param("rails", "int", 3), Param("offset", "int", 0),
         _mode("decrypt", "encrypt"))
def p_railfence(data, p):
    n, rails = len(data), p["rails"]
    _need(n >= 2 and 2 <= rails <= n, "rails must be between 2 and the text length")
    inv = _rail_inverse(n, rails, p["offset"] % (2 * rails - 2))
    if p["mode"] == "decrypt":
        return bytes(map(data.__getitem__, inv))
    out = bytearray(n)
    for i, c in enumerate(inv):
        out[c] = data[i]
    return bytes(out)


@pipe_op("columnar", "Columnar transposition", "Ciphers", Param("key", "str", "zebras"),
         _mode("decrypt", "encrypt"))
def p_columnar(data, p):
    _need(p["key"], "enter a key (a word or digits such as 3142)")
    perm = sorted(range(len(p["key"])), key=lambda i: (p["key"][i].lower(), i))   # perm[j] = j-th column read
    w, n = len(perm), len(data)
    if p["mode"] == "encrypt":
        return b"".join(data[c::w] for c in perm)
    rows, full = -(-n // w), n % w or w
    lens = [rows if c < full else rows - 1 for c in range(w)]
    cols, pos = {}, 0
    for c in perm:
        cols[c] = data[pos:pos + lens[c]]
        pos += lens[c]
    return bytes(cols[c][r] for r in range(rows) for c in range(w) if r < len(cols[c]))


@pipe_op("xor", "XOR with key", "Ciphers", Param("key", "str", "key"),
         Param("key_format", "choice", "text", ("text", "hex")))
def p_xor(data, p):
    try:
        k = bytes.fromhex(p["key"]) if p["key_format"] == "hex" else p["key"].encode()
    except ValueError:
        raise ValueError("key is not valid hex")
    _need(k, "the key is empty")
    return bytes(map(operator.xor, data, itertools.cycle(k)))


# ---- text helpers ---------------------------------------------------------- #
@pipe_op("reverse", "Reverse", "Text", Param("unit", "choice", "text", ("text", "each word", "word order")))
def p_reverse(data, p):
    if p["unit"] == "text":
        return data[::-1]
    if p["unit"] == "each word":
        return b"".join(w[::-1] for w in re.split(rb"(\s+)", data))
    return b" ".join(data.split()[::-1])


@pipe_op("case", "Change case", "Text", Param("to", "choice", "lower", ("lower", "upper", "swap")))
def p_case(data, p):
    return {"lower": data.lower, "upper": data.upper, "swap": data.swapcase}[p["to"]]()


@pipe_op("filter", "Keep only...", "Text", Param("keep", "choice", "letters", ("letters", "letters+digits", "no spaces")))
def p_filter(data, p):
    pat = {"letters": rb"[^A-Za-z]", "letters+digits": rb"[^A-Za-z0-9]", "no spaces": rb"\s"}[p["keep"]]
    return re.sub(pat, b"", data)


# ---- running pipelines ----------------------------------------------------- #
def coerce(param: Param, text: str):
    if param.kind == "str":
        return text
    text = text.strip()
    if param.kind == "int":
        try:
            return int(text)
        except ValueError:
            raise ValueError(f"{param.name} must be a whole number")
    for c in param.choices:
        if c.lower() == text.lower():
            return c
    raise ValueError(f"{param.name} must be one of: {', '.join(param.choices)}")


def step_label(op: PipeOp, params: dict) -> str:
    inner = ", ".join(f"{k}={v}" for k, v in params.items())
    return f"{op.title}({inner})" if inner else op.title


def apply_step(data: bytes, key: str, params: dict) -> bytes:
    try:
        return PIPE[key].fn(data, params)
    except ValueError:
        raise
    except Exception as e:                           # never crash the menu on odd input
        raise ValueError(f"{type(e).__name__}: {e}")


def apply_steps(data: bytes, steps: list) -> list[tuple[str, bytes]]:
    out = []
    for key, params in steps:
        data = apply_step(data, key, params)
        out.append((step_label(PIPE[key], params), data))
    return out


def parse_pipe(spec: str) -> list:
    """'base64 | caesar shift=3 mode=decrypt'  ->  [('base64', {...}), ('caesar', {...})]"""
    steps = []
    for segment in spec.split("|"):
        toks = shlex.split(segment)
        if not toks:
            continue
        key = toks[0].lower()
        if key not in PIPE:
            raise ValueError(f"unknown tool '{toks[0]}' (see --list)")
        op = PIPE[key]
        params = {p.name: p.default for p in op.params}
        by_name = {p.name: p for p in op.params}
        for t in toks[1:]:
            name, eq, val = t.partition("=")
            if not eq or name not in by_name:
                raise ValueError(f"{key}: expected name=value with name in {list(by_name) or 'none (no parameters)'}")
            params[name] = coerce(by_name[name], val)
        steps.append((key, params))
    return steps


# --------------------------------------------------------------------------- #
#  Auto mode helpers + output
# --------------------------------------------------------------------------- #
class FlagFinder:
    """Regex wrapper: flags contain '{', so a C-speed substring test skips the regex on most data."""

    def __init__(self, pattern: bytes, needs_brace: bool, flags: int = 0):
        self.rx, self.needs_brace = re.compile(pattern, flags), needs_brace

    def search(self, data: bytes):
        if self.needs_brace and b"{" not in data:
            return None
        return self.rx.search(data)


def build_flag_re(arg: str | None) -> FlagFinder:
    if not arg:
        return FlagFinder(KNOWN_FLAG, True, re.I)
    if re.fullmatch(r"\w+\{?", arg):                       # "--flag HTB" -> HTB{...}
        return FlagFinder(re.escape(arg.rstrip("{")).encode() + rb"\{[ -~]+?\}", True, re.I)
    return FlagFinder(arg.encode(), False)                 # your own regex: always searched


def build_ops(keys_arg: str | None, only: str | None = None, exclude: str | None = None) -> dict:
    keys = list(DEFAULT_KEYS)
    if keys_arg:
        p = Path(keys_arg)
        extra = p.read_text(errors="ignore").split() if p.is_file() else keys_arg.split(",")
        keys += [k.strip() for k in extra if k.strip()]
    ops = {**OPS, **make_key_ops(keys)}
    for names, keep in ((only, True), (exclude, False)):
        if names:
            wanted = {n.strip() for n in names.split(",")}
            if bad := wanted - ops.keys():
                raise ValueError(f"unknown op(s): {', '.join(sorted(bad))}  (try --list)")
            ops = {k: v for k, v in ops.items() if (k in wanted) == keep}
    return ops


def preview(data: bytes, limit: int = 200) -> str:
    if printable_ratio(data) >= 0.85:
        txt = data[:limit].decode("utf-8", "replace").replace("\n", "\\n")
    else:
        txt = f"<{len(data)} bytes binary> {data[:24].hex(' ')}"
    return txt + ("..." if len(data) > limit else "")


def bar(pct: int, width: int = 10) -> str:
    n = round(pct / 100 * width)
    return "█" * n + "░" * (width - n)


def rank_results(results: list, flag_re: FlagFinder, top: int) -> list[tuple[int, Node]]:
    """Most likely answers first: flags (99%), then by confidence; shorter chains win ties."""
    flags = [r for r in results if r.flag]
    rest = sorted((r for r in results if not r.flag and r.path),
                  key=lambda r: r.score - 3 * len(r.path), reverse=True)[:400]
    scored = [(confidence(r.data, flag_re), r) for r in flags + rest]
    scored.sort(key=lambda t: (-t[0], len(t[1].path), -t[1].score))
    return scored[:top]


def print_ranked(ranked: list, flag_re: FlagFinder, numbered: bool = True) -> None:
    for i, (conf, r) in enumerate(ranked, 1):
        kind = magic_name(r.data)
        tag = "  <- FLAG" if r.flag else (f"  [{kind}]" if kind else "")
        print(f"\n#{i}  {bar(conf)} {conf:3d}%{tag}")
        print(f"     steps : {' -> '.join(r.path) or '(input as-is)'}")
        print(f"     output: {preview(r.data)}")


def run_auto(data: bytes, ops: dict, flag_re: FlagFinder, depth: int, beam: int, time_limit: float,
             find_all: bool, top: int, verbose: bool = False):
    t0 = time.monotonic()
    results = run(data, ops, flag_re, depth, beam, time_limit, not find_all, verbose)
    elapsed = time.monotonic() - t0
    for r in (r for r in results if r.flag):
        m = flag_re.search(r.data)
        print(f"\n[FLAG FOUND]  {m.group().decode('utf-8', 'replace')}")
        print(f"  steps : {' -> '.join(r.path) or '(input as-is)'}")
    ranked = rank_results(results, flag_re, top)
    print(f"\n--- most likely answers, best first ({len(results) - 1} outputs tried, {elapsed:.2f}s) ---")
    print("    confidence = how readable / flag-like the output looks (a guess, not a proof)")
    print_ranked(ranked, flag_re)
    if not ranked:
        print("nothing decoded - try a different --flag, more --depth, or a --keys wordlist")
    return ranked


# --------------------------------------------------------------------------- #
#  Interactive menu
# --------------------------------------------------------------------------- #
def ask(prompt: str) -> str | None:
    try:
        return input(prompt)
    except EOFError:
        return None


def paste_text() -> bytes | None:
    print("\nPaste your text now. When finished press Enter on an empty line.")
    print("(one-line paste: just press Enter once more)")
    lines: list[str] = []
    while True:
        line = ask("> " if not lines else "")
        if line is None:
            break
        if line == "":
            if lines:
                break
            continue
        lines.append(line)
    if not lines:
        return None
    data = "\n".join(lines).encode("utf-8", "surrogateescape")
    return data.strip() if printable_ratio(data) == 1.0 else data


class Session:
    def __init__(self, data: bytes | None, args):
        self.original = data or b""
        self.steps: list = []
        self.args = args
        self.depth, self.beam, self.time_limit = args.depth, args.beam, args.time
        self.keys_arg, self.flag_arg = args.keys, args.flag
        self.ops = build_ops(args.keys, args.only, args.exclude)
        self.flag_re = build_flag_re(args.flag)

    def outputs(self) -> list[tuple[str, bytes]]:
        return apply_steps(self.original, self.steps)

    @property
    def current(self) -> bytes:
        outs = self.outputs()
        return outs[-1][1] if outs else self.original


def show_status(sess: Session) -> None:
    print("\n" + "=" * 66)
    print(f" Input   : {preview(sess.original, 60)}   ({len(sess.original)} bytes)")
    outs = sess.outputs()
    if outs:
        print(" Pipeline:")
        for i, (label, out) in enumerate(outs, 1):
            print(f"   {i}. {label}\n        -> {preview(out, 62)}")
    else:
        print(" Pipeline: (empty - add steps with P, or just press Enter for Auto)")
    print("=" * 66)
    print("  [Enter] AUTO-CHECK: try everything, show the most likely answers")
    print("  [P] add a tool    [U] undo last    [X] clear tools    [R] show full output")
    print("  [I] new input     [S] settings     [H] help           [Q] quit")


def choose_op() -> PipeOp | None:
    items = list(PIPE.values())
    print()
    n = 0
    for cat in dict.fromkeys(o.category for o in items):
        print(f" {cat}:")
        row = ""
        for o in (o for o in items if o.category == cat):
            n += 1
            cell = f"{n:>3}. {o.title}"[:35]
            row += cell.ljust(37)
            if len(row) > 70:
                print("  " + row.rstrip()); row = ""
        if row:
            print("  " + row.rstrip())
    raw = ask("\nPick a number or a name (Enter = cancel): ")
    if not raw or not raw.strip():
        return None
    raw = raw.strip().lower()
    if raw.isdigit() and 1 <= int(raw) <= len(items):
        return items[int(raw) - 1]
    for o in items:
        if raw == o.key or o.title.lower().startswith(raw):
            return o
    print("  ! no such tool")
    return None


def ask_params(op: PipeOp) -> dict | None:
    params = {}
    if op.params:
        print(f"\n {op.title}: press Enter to accept the [default]")
    for p in op.params:
        hint = "/".join(p.choices) if p.choices else p.kind
        while True:
            raw = ask(f"   {p.name} ({hint}) [{p.default}]: ")
            if raw is None:
                return None
            if raw.strip() == "" and p.kind != "str" or raw == "":
                params[p.name] = p.default
                break
            try:
                params[p.name] = coerce(p, raw)
                break
            except ValueError as e:
                print("   !", e)
    return params


def add_step(sess: Session) -> None:
    op = choose_op()
    if not op:
        return
    params = ask_params(op)
    if params is None:
        return
    try:
        apply_step(sess.current, op.key, params)          # dry run: refuse steps that fail
    except ValueError as e:
        print(f"  ! {op.title} cannot be applied here: {e}")
        return
    sess.steps.append((op.key, params))


def do_auto(sess: Session) -> None:
    data = sess.current
    print(f"\nAuto-checking {len(data)} bytes (depth {sess.depth}, beam {sess.beam}) ...")
    ranked = run_auto(data, sess.ops, sess.flag_re, sess.depth, sess.beam, sess.time_limit, False, 8)
    if not ranked:
        return
    pick = ask("\nType a result number to continue from it (Enter = back): ")
    if pick and pick.strip().isdigit() and 1 <= int(pick) <= len(ranked):
        sess.original, sess.steps = ranked[int(pick) - 1][1].data, []
        print("  loaded as the new input, pipeline cleared.")


def do_settings(sess: Session) -> None:
    while True:
        print(f"\n Settings: [1] depth={sess.depth}  [2] beam={sess.beam}  [3] time limit={sess.time_limit}s"
              f"\n           [4] flag format={sess.flag_arg or 'auto (flag/ctf/picoctf/htb/...)'}"
              f"\n           [5] extra keys={sess.keys_arg or 'none'}   [Enter] back")
        c = ask("Change which? ")
        if not c or not c.strip():
            return
        c = c.strip()
        try:
            if c == "1":
                sess.depth = int(ask("depth (1-10): "))
            elif c == "2":
                sess.beam = int(ask("beam (10-500): "))
            elif c == "3":
                sess.time_limit = float(ask("seconds: "))
            elif c == "4":
                sess.flag_arg = (ask("prefix like HTB, or a regex (empty = auto): ") or "").strip() or None
                sess.flag_re = build_flag_re(sess.flag_arg)
            elif c == "5":
                sess.keys_arg = (ask("comma list or wordlist file path: ") or "").strip() or None
                sess.ops = build_ops(sess.keys_arg, sess.args.only, sess.args.exclude)
        except (ValueError, TypeError) as e:
            print("  ! invalid value", e if str(e) else "")


MENU_HELP = """
 AUTO (Enter)  Tries every decoder / cipher it knows, chains them, and shows the most
               likely answers first with a confidence bar. Type a number afterwards to
               continue manually from that result.
 P  add tool   Like cryptii: pick a tool (Caesar, Vigenere, Base64, Rail fence, ...), set
               its parameters, and it is appended to the pipeline. Each step shows its output.
               Auto always works on the CURRENT output, so you can mix manual + automatic.
 Tips          * Vigenere/Beaufort have 'key_advances_on': try 'every char' if letters-only fails.
               * Decode/encode is the 'mode' parameter of each tool.
               * Pasting avoids shell-quoting problems with ' " { } characters.
"""


def interactive(data: bytes | None, args) -> None:
    print("\n  CTF MAGIC - menu")
    if data is None:
        data = paste_text()
        if data is None:
            print("no input, bye")
            return
    sess = Session(data, args)
    while True:
        show_status(sess)
        choice = ask("\nChoose (Enter = Auto): ")
        if choice is None:
            print()
            return
        c = choice.strip().lower()
        if c in ("", "a"):
            do_auto(sess)
        elif c == "p":
            add_step(sess)
        elif c == "u":
            if sess.steps:
                print(f"  removed: {step_label(PIPE[sess.steps[-1][0]], sess.steps[-1][1])}")
                sess.steps.pop()
        elif c == "x":
            sess.steps.clear()
        elif c == "r":
            out = sess.current
            print(f"\n--- full output ({len(out)} bytes) ---\n{preview(out, 5000)}")
            print(f"confidence: {confidence(out, sess.flag_re)}%")
        elif c == "i":
            new = paste_text()
            if new is not None:
                sess.original, sess.steps = new, []
        elif c == "s":
            do_settings(sess)
        elif c in ("h", "?"):
            print(MENU_HELP)
        elif c in ("q", "quit", "exit"):
            return
        else:
            print("  ? unknown choice, press H for help")


# --------------------------------------------------------------------------- #
#  Built-in practice puzzles:  --samples  (print them)   --selftest  (solve them all)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Sample:
    title: str            # what it is (shown only with --answers)
    level: str            # easy | medium | hard | key (needs a key: use the menu) | control
    cipher: str           # the text to paste
    answer: str           # text that must appear in the solution ("" for the control)
    how: str = ""         # --pipe chain for the 'key' puzzles
    hint: str = ""
    extra: str = ""       # extra --keys for the wordlist puzzle


SAMPLES = (
    Sample(title='Base64', level='easy', cipher='ZmxhZ3toZWxsb19jdGZfcGxheWVyfQ==', answer='flag{hello_ctf_player}'),
    Sample(title='Hex', level='easy', cipher='666c61677b6865785f69735f656173795f70656173797d', answer='flag{hex_is_easy_peasy}'),
    Sample(title='Binary', level='easy', cipher='01100110 01101100 01100001 01100111 01111011 01100010 00110001 01101110 01100001 01110010 01111001 01011111 00110000 01101110 00110011 01110011 01011111 01100001 01101110 01100100 01011111 01111010 00110011 01110010 00110000 01110011 01111101', answer='flag{b1nary_0n3s_and_z3r0s}'),
    Sample(title='ROT13', level='easy', cipher='synt{ebg13_vf_vgf_bja_vairefr}', answer='flag{rot13_is_its_own_inverse}'),
    Sample(title='Caesar (shift 7)', level='easy', cipher='mshn{jhlzhy_dvbsk_il_wyvbk}', answer='flag{caesar_would_be_proud}'),
    Sample(title='Atbash', level='easy', cipher='uozt{nriili_nriili_lm_gsv_dzoo}', answer='flag{mirror_mirror_on_the_wall}'),
    Sample(title='Morse code', level='easy', cipher='- .... . / - .-. . .- ... ..- .-. . / .. ... / -... ..- .-. .. . -.. / ..- -. -.. . .-. / - .... . / --- .-.. -.. / --- .- -.- / - .-. . .', answer='the treasure is buried under the old oak tree'),
    Sample(title='Decimal ASCII codes', level='easy', cipher='102 108 97 103 123 110 117 109 98 101 114 115 95 97 114 101 95 108 101 116 116 101 114 115 125', answer='flag{numbers_are_letters}'),
    Sample(title='A1Z26', level='easy', cipher='13-5-5-20-13-5-1-20-20-8-5-2-18-9-4-7-5', answer='meetmeatthebridge'),
    Sample(title='URL-encoded + Base64', level='easy', cipher='ZmxhZ3twZXJjZW50X3RoZW5fYjY0IX0%2F', answer='flag{percent_then_b64!}'),
    Sample(title='Base32', level='easy', cipher='MZWGCZ33ORUGS4TUPFPXI53PL5ZXS3LCN5WHG7I=', answer='flag{thirty_two_symbols}'),
    Sample(title='Base85', level='easy', cipher='W^7?+du3^7XmojBW@&b1Ut?%ta&vt', answer='flag{eighty_five_chars}'),
    Sample(title='Octal', level='easy', cipher='146 154 141 147 173 157 143 164 141 154 137 144 151 147 151 164 163 137 157 156 154 171 175', answer='flag{octal_digits_only}'),
    Sample(title='Reversed text + Base64', level='medium', cipher='fWRlZG9jbmVfZG5hX3NkcmF3a2NhYntnYWxm', answer='flag{backwards_and_encoded}'),
    Sample(title='Binary -> Base64', level='medium', cipher='01011010 01101101 01111000 01101000 01011010 00110011 01110100 00110000 01100100 00110010 00111001 01100110 01100010 01000111 01000110 00110101 01011010 01011000 01001010 01111010 01011000 00110010 01010010 01101100 01011010 01011000 01000010 00111001', answer='flag{two_layers_deep}'),
    Sample(title='Base64 -> ROT13 -> Hex', level='medium', cipher='4d7a6b754d3367306e5557794d4939664c4b7979706141734c3253654d4b303d', answer='flag{three_layers_cake}'),
    Sample(title='Single-byte XOR (0x2a) -> Base64', level='medium', cipher='TEZLTVFSRVh1XUNeQnVLdVlDRE1GT3VIU15PVw==', answer='flag{xor_with_a_single_byte}'),
    Sample(title='zlib -> Base64', level='medium', cipher='eJxLy0lMr07Ozy0oSi0uTk2JL8lIzYtPzUvOT0lNqQUAtOUMBw==', answer='flag{compressed_then_encoded}'),
    Sample(title='Affine (a=5, b=8)', level='medium', cipher='zrwu vazc wu fpazcszcx ny iv ihhwvc swfrcp ivx zrc hlim wu hlim{ihhwvc_swfrcp_spisgcx}', answer='flag{affine_cipher_cracked}'),
    Sample(title='Rail fence (4 rails)', level='medium', cipher='fi__}fihlzggfers  e sga{_aecaltene igznihch', answer='flag{zig_zag_fence_rails}'),
    Sample(title='Vigenere, key unknown (auto breaks it)', level='hard', cipher='fhv tpgdek npifieh hmxl kbvi blrdp ef mzeymshk oped tyf zpp bijokq sf ccmzg kip haclnprfs roo xte bfj jxax{wtkqnvsp_me_biflombcf} os zok uppx aezzrq aspfx fhzt apmn', answer='flag{vigenere_is_breakable}'),
    Sample(title='gzip -> Base64 -> Hex', level='hard', cipher='48347349414742732b576f432f30764c5355797654712f4b4c496a507a43764f54456d4e54306f73546a557a6766457955697471416663584c494d6a41414141', answer='flag{gzip_inside_base64_inside_hex}'),
    Sample(title='5 layers: ROT13 -> Base64 -> Hex -> Base32 -> Base64', level='hard', cipher='R1laVEdNWldNTTNUS05SVUdRNERPTkJYTUUzRElOVEVHWlJUT09KVkhBWlRHTlRERzQyVE1NUlVIQTJHQ05UREdWUVRNWVpUSEUzRFNOUlRHTVlUR09KV0hFMlRTTkpZR1ZRVE1PSlZIRTJUUU1aUUdOU0E9PT09', answer='flag{five_layers_of_onion}'),
    Sample(title='Short Vigenere, key from your wordlist (--keys puzzle)', level='hard', cipher='byds xi pn mnzr ufzf{dldls_jpc_iyws}', answer='flag{short_key_text}', hint='run with:  --keys puzzle,riddle,enigma', extra='puzzle,riddle,enigma'),
    Sample(title='Vigenere, key advances on EVERY character', level='key', cipher='tcat{qseu_vmdvlvti_noeqw}', answer='flag{menu_pipeline_works}', how='vigenere key=orange mode=decrypt key_advances_on="every char"', hint='Vigenere, key = orange, key_advances_on = every char'),
    Sample(title='Beaufort', level='key', cipher='lltolb et lnpr, hdnf{diotgqvv_ft_nimfwnymna}', answer='flag{beaufort_is_reciprocal}', how='beaufort key=lemon', hint='Beaufort, key = lemon'),
    Sample(title='Columnar transposition', level='key', cipher='{n_loauefa}llgu_dgmtfrcsseufo_hdn', answer='flag{columns_get_shuffled_around}', how='columnar key=zebras mode=decrypt', hint='Columnar transposition, key = zebras'),
    Sample(title='Keyed substitution alphabet', level='key', cipher='ysqu{atnwgqkr_sqngxz_eohitk}', answer='flag{keyboard_layout_cipher}', how='substitution alphabet=qwertyuiopasdfghjklzxcvbnm mode=decrypt', hint='Substitution, alphabet = qwertyuiopasdfghjklzxcvbnm'),
    Sample(title='Rail fence with an offset', level='key', cipher='{eao_ogtfnhs_ftow}fah_c__nfeftleeas_', answer='flag{the_fence_has_an_offset_of_two}', how='railfence rails=4 offset=2 mode=decrypt', hint='Rail fence, rails = 4, offset = 2 (auto only tries offset 0)'),
    Sample(title='Base64 -> Vigenere (every char) -> reverse words', level='key', cipher='yrnuzkcib bonho mtnm ezubt fkutquug', answer='pipelines chain many tools together', how='reverse unit="each word" | vigenere key=mango key_advances_on="every char"', hint='reverse each word, then Vigenere key = mango (every char)'),
    Sample(title='Your mystery string (no key known)', level='control', cipher="fneV_p1u3_2'_djbeo_h_35caov{fsd_h_j65atennym_ashc}5eyb", answer='', hint='unsolved - the meter should stay LOW instead of claiming a false answer'),
)


def print_samples(show_answers: bool) -> None:
    print("Practice puzzles. Paste one into the menu (python ctf_magic.py) and press Enter for Auto.")
    print("'key' puzzles need the menu's P (add tool) because a key is required - the key is given.\n")
    for i, s in enumerate(SAMPLES, 1):
        print(f"{i:>2}) [{s.level}]  {s.cipher}")
        if s.level == "key" and not show_answers:
            print(f"      needs a key: {s.hint}")
        if s.hint and s.level != "key" and not show_answers:
            print(f"      hint: {s.hint}")
        if show_answers:
            print(f"      = {s.title}" + (f"   |   {s.hint}" if s.hint else ""))
            print(f"      answer: {s.answer or '(unsolved on purpose - confidence should stay low)'}")
            if s.how:
                print(f"      pipe  : {s.how}")
        print()


def run_selftest(args) -> int:
    flag_re = build_flag_re(None)
    print(f"{'#':>2}  {'result':<6} {'level':<8} {'time':>6}  puzzle")
    passed = 0
    for i, s in enumerate(SAMPLES, 1):
        t0 = time.monotonic()
        note = ""
        try:
            if s.how:                                         # key given -> manual pipeline
                out = apply_steps(s.cipher.encode(), parse_pipe(s.how))[-1][1]
                ok = s.answer.lower() in out.decode("utf-8", "replace").lower()
                note = "pipe: " + s.how.split()[0]
            else:
                ops = build_ops(s.extra or None)
                results = run(s.cipher.encode(), ops, flag_re, args.depth, args.beam, min(args.time, 30), True, False)
                ranked = rank_results(results, flag_re, 5)
                if s.level == "control":                      # must NOT claim a confident answer
                    best = ranked[0][0] if ranked else 0
                    ok, note = best < 50, f"best confidence {best}%"
                else:
                    hit = next(((c, r) for c, r in ranked if s.answer.lower() in r.data.decode("utf-8", "replace").lower()), None)
                    ok = hit is not None
                    note = " -> ".join(hit[1].path) if hit else "NOT FOUND"
        except Exception as e:                                # a puzzle must never crash the runner
            ok, note = False, f"{type(e).__name__}: {e}"
        passed += ok
        print(f"{i:>2}  {'PASS' if ok else 'FAIL':<6} {s.level:<8} {time.monotonic() - t0:5.2f}s  {s.title}\n{'':>29}{note[:90]}")
    print(f"\n{passed}/{len(SAMPLES)} passed")
    return 0 if passed == len(SAMPLES) else 1


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #
def read_input(args) -> bytes | None:
    text = args.text if args.text is not None else args.input
    if args.file:
        data = Path(args.file).read_bytes()
    elif text is not None:
        data = text.encode("utf-8", "surrogateescape")
    elif not sys.stdin.isatty() and not args.interactive:
        data = sys.stdin.buffer.read()
    else:
        return None
    return data.strip() if printable_ratio(data) == 1.0 else data


def print_tool_lists() -> None:
    print("AUTO-CHECK tools (tried automatically):")
    print("  " + ", ".join([*OPS, "vigenere-keys", "xor-keys"]))
    print("\nMANUAL tools (menu / --pipe):  name  parameter=default ...")
    for o in PIPE.values():
        ps = "  ".join(f"{p.name}={p.default}" + (f" ({'|'.join(p.choices)})" if p.choices else "") for p in o.params)
        print(f"  {o.key:<13} {o.title}" + (f"\n{'':16}{ps}" if ps else ""))


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(
        description="Mini CyberChef-Magic for CTFs. No arguments = interactive menu.",
        epilog="examples:\n  python ctf_magic.py                      open the menu and paste your text\n"
               "  python ctf_magic.py -t \"SGVsbG8h\"        auto-check this text\n"
               "  python ctf_magic.py -t \"...\" --pipe \"base64 | caesar shift=3\"   run your own chain",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="?", help="text to analyse (same as -t)")
    ap.add_argument("-t", "--text", help="the text to crack (paste it here; use --text=-abc if it starts with '-')")
    ap.add_argument("-f", "--file", help="read input from a file")
    ap.add_argument("-i", "--interactive", action="store_true", help="open the menu (also the default with no input)")
    ap.add_argument("--pipe", metavar="CHAIN", help="run your own chain, e.g. \"base64 | caesar shift=3 mode=decrypt\"")
    ap.add_argument("-d", "--depth", type=int, default=6, help="max chained operations in auto mode (default 6)")
    ap.add_argument("-b", "--beam", type=int, default=60, help="branches kept per level (default 60)")
    ap.add_argument("--time", type=float, default=60, help="auto-mode time limit in seconds (default 60)")
    ap.add_argument("--flag", help="flag prefix (e.g. picoCTF) or full regex (e.g. 'HTB\\{.*?\\}')")
    ap.add_argument("--keys", help="extra keys for Vigenere/XOR: comma list or a wordlist file")
    ap.add_argument("--only", help="comma list of auto tools to use (see --list)")
    ap.add_argument("--exclude", help="comma list of auto tools to skip")
    ap.add_argument("--all", action="store_true", help="don't stop at the first flag")
    ap.add_argument("-n", "--top", type=int, default=8, help="how many results to show (default 8)")
    ap.add_argument("--save", metavar="DIR", help="write the shown results to DIR as files")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--list", action="store_true", help="list all tools and exit")
    ap.add_argument("--samples", action="store_true", help="print built-in practice puzzles to paste and solve")
    ap.add_argument("--answers", action="store_true", help="with --samples: also show what each puzzle is")
    ap.add_argument("--selftest", action="store_true", help="solve every built-in puzzle and report PASS/FAIL")
    args = ap.parse_args()
    if args.samples:
        print_samples(args.answers)
        return
    if args.selftest:
        sys.exit(run_selftest(args))

    if args.list:
        print_tool_lists()
        return
    try:
        data = read_input(args)
        if args.interactive or data is None:
            interactive(data, args)
            return
        if args.pipe:
            steps = parse_pipe(args.pipe)
            print(f"input : {preview(data)}")
            for label, out in apply_steps(data, steps):
                print(f"{label}\n  -> {preview(out)}")
            return
        ops = build_ops(args.keys, args.only, args.exclude)
    except (ValueError, OSError) as e:
        sys.exit(f"error: {e}")

    ranked = run_auto(data, ops, build_flag_re(args.flag), args.depth, args.beam, args.time,
                      args.all, args.top, args.verbose)
    if args.save and ranked:
        out_dir = Path(args.save)
        out_dir.mkdir(parents=True, exist_ok=True)
        for i, (_, r) in enumerate(ranked, 1):
            (out_dir / f"result_{i:02d}.bin").write_bytes(r.data)
        print(f"\nsaved {len(ranked)} file(s) to {out_dir}/")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\ninterrupted")
        sys.exit(130)
    except BrokenPipeError:                      # e.g. `python ctf_magic.py ... | head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)
