#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 TrendVidia, LLC.
"""Regenerate the adversarial corpus fixtures from spec.

Run from any working directory:

    python3 testdata/adversarial/generate.py

Idempotent — produces byte-identical files on every run for the same input
parameters. Edit this script (not the outputs) when adjusting parameters.

Inputs that don't need parameterisation (small, hand-written PXF) are NOT
managed by this script — they live in the corpus directly. See README.md.
"""
import pathlib
import shutil
import struct
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent


def write_text(path: pathlib.Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")
    print(f"  wrote {path.relative_to(HERE)} ({len(data)} chars)")


def write_bytes(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    print(f"  wrote {path.relative_to(HERE)} ({len(data)} bytes)")


def pxf_nested_tree(depth: int) -> str:
    """PXF text: `depth` levels of `child { ... }` against adversarial.v1.Tree.

    Whitespace is intentionally minimised (no indentation) to keep the corpus
    file size linear in `depth`. The decoder must not care.
    """
    return "@type adversarial.v1.Tree\n\n" + "child{" * depth + "}" * depth + "\n"


def pxf_nested_lists(pairs: int, extra_block: int = 0) -> str:
    """PXF text: `pairs` levels of `children = [{ ... }]` — a list and a block per
    pair, so 2*pairs descents of both kinds (HARDENING § Recursion counts
    `{` and `[` alike) — plus `extra_block` levels of `child{` at the deepest
    point to step over the boundary by one.
    """
    inner = "child{" * extra_block + "}" * extra_block
    return (
        "@type adversarial.v1.Tree\n\n"
        + "children = [{" * pairs
        + inner
        + "}]" * pairs
        + "\n"
    )


def pxf_nested_maps(pairs: int, extra_block: int = 0) -> str:
    """PXF text: `pairs` levels of `branches = { k: { ... } }` — the map's own
    `{` and the value's, so 2*pairs descents (issue #449) — plus `extra_block`
    levels of `child{` at the deepest point to step over the boundary by one.
    """
    inner = "child{" * extra_block + "}" * extra_block
    return (
        "@type adversarial.v1.Tree\n\n"
        + "branches = {k: {" * pairs
        + inner
        + "}}" * pairs
        + "\n"
    )

def pxf_scalar_map(blocks: int) -> str:
    """PXF text: `blocks` levels of `child{`, then a scalar-valued map, whose
    `{` is one more descent though no message value sits under it."""
    return (
        "@type adversarial.v1.Tree\n\n"
        + "child{" * blocks
        + 'tags = {k: "v"}'
        + "}" * blocks
        + "\n"
    )

def pb_decimal(scale: int) -> bytes:
    """PB binary: BigNumHolder.decimal (field 2) carrying pxf.Decimal with
    unscaled = 25 and the given scale, a plain int32 varint sign-extended to
    64 bits when negative (bignum.proto declares int32, not sint32)."""
    sub = b"\x0a" + varint(1) + b"\x19"
    sub += b"\x10" + varint(scale & 0xFFFFFFFFFFFFFFFF)
    return b"\x12" + varint(len(sub)) + sub


def pb_bigfloat(mantissa: int, exponent: int, prec: int = 64) -> bytes:
    """PB binary: BigNumHolder.big_float (field 3) carrying pxf.BigFloat
    with the given mantissa, exponent (a plain int32 varint, sign-extended
    to 64 bits when negative) and precision."""
    mant = mantissa.to_bytes((mantissa.bit_length() + 7) // 8, "big")
    sub = b"\x0a" + varint(len(mant)) + mant
    sub += b"\x10" + varint(exponent & 0xFFFFFFFFFFFFFFFF)
    sub += b"\x18" + varint(prec)
    return b"\x1a" + varint(len(sub)) + sub


def pb_nested_tree(depth: int) -> bytes:
    """PB binary: `depth` levels of length-delimited Tree.child=1 (wire-type 2).

    The innermost message is empty (label="" omitted, child absent).
    """
    payload = b""
    for _ in range(depth):
        # Tag for field 1, wire-type 2 (LEN) = (1 << 3) | 2 = 0x0a.
        # Then varint-encoded length, then the inner payload.
        n = len(payload)
        length = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            if n:
                length.append(b | 0x80)
            else:
                length.append(b)
                break
        payload = b"\x0a" + bytes(length) + payload
    return payload


def pb_nested_maps(pairs: int, extra_child: int = 0) -> bytes:
    """PB binary: `pairs` levels of Tree.branches=4, an entry and its message
    value per level, so 2*pairs descents, plus `extra_child` levels of
    Tree.child=1 at the deepest point."""
    inner = pb_nested_tree(extra_child)
    for _ in range(pairs):
        entry = b"\x0a\x01k" + b"\x12" + varint(len(inner)) + inner
        inner = b"\x22" + varint(len(entry)) + entry
    return inner

def pb_scalar_map(children: int) -> bytes:
    """PB binary: `children` levels of Tree.child=1, then one Tree.tags=5
    entry, a descent with a scalar value and so no message under it."""
    entry = b"\x0a\x01k\x12\x01v"
    inner = b"\x2a" + varint(len(entry)) + entry
    for _ in range(children):
        inner = b"\x0a" + varint(len(inner)) + inner
    return inner

def varint(n: int) -> bytes:
    """Standard protobuf varint encoding."""
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


# --- SBE wire-format helpers ---
#
# SBE is little-endian fixed-layout. Every adversarial input below targets a
# specific HARDENING.md § SBE invariant by hand-rolling the wire bytes — no
# encoder library is needed because the whole point is to construct headers
# the encoder would refuse to emit.
#
# Layout for adversarial.v1.SbeWithGroup (template_id=9001, schema_id=9001):
#   header        : block_length(2) | template_id(2) | schema_id(2) | version(2)
#   root_block    : root_value      (uint32 LE — template block_length = 4)
#   group_header  : entry_block(2)  | count(2)
#   entry_block * count
SBE_TEMPLATE_ID = 9001
SBE_SCHEMA_ID = 9001
SBE_VERSION = 0
SBE_TEMPLATE_BLOCK = 4   # one uint32 root_value
SBE_GROUP_BLOCK = 4      # one uint32 entry_value


def sbe_header(
    block_length: int,
    template_id: int = SBE_TEMPLATE_ID,
    schema_id: int = SBE_SCHEMA_ID,
) -> bytes:
    """8-byte SBE message header (little-endian uint16s)."""
    return struct.pack(
        "<HHHH", block_length, template_id, schema_id, SBE_VERSION
    )


def sbe_group_header(block_length: int, count: int) -> bytes:
    """4-byte SBE group header (little-endian uint16s)."""
    return struct.pack("<HH", block_length, count)


# adversarial.v1.SbeText (template_id=9002): two 8-byte fields, `text` a
# string and `raw` bytes, each NUL-padded to its sbe.length.
SBE_TEXT_TEMPLATE_ID = 9002
SBE_TEXT_LENGTH = 8


def sbe_text(text: bytes, raw: bytes = b"") -> bytes:
    """An SbeText message: header, then `text` and `raw` NUL-padded to 8."""
    assert len(text) <= SBE_TEXT_LENGTH and len(raw) <= SBE_TEXT_LENGTH
    return (
        struct.pack(
            "<HHHH", 2 * SBE_TEXT_LENGTH, SBE_TEXT_TEMPLATE_ID, SBE_SCHEMA_ID, SBE_VERSION
        )
        + text.ljust(SBE_TEXT_LENGTH, b"\x00")
        + raw.ljust(SBE_TEXT_LENGTH, b"\x00")
    )


def pb_len_field(payload: bytes) -> bytes:
    """Field 1, wire type LEN: the one field of StringHolder and BytesHolder."""
    return b"\x0a" + varint(len(payload)) + payload


def main() -> None:
    print(f"writing corpus under {HERE}")

    # --- PXF: nesting cases ---
    # 100k levels reliably blows growable native stacks (Rust's 8 MB main, Go's
    # ~1 GB cap, Swift's iOS 512 KB). The 200/1000 entries surface the missing
    # depth check via FAIL_VERDICT; 100k surfaces it via FAIL_CRASH on ports
    # whose stack actually trips before the input runs out.
    write_text(HERE / "pxf" / "nesting-baseline-10.pxf", pxf_nested_tree(10))
    write_text(HERE / "pxf" / "deep-nesting-200.pxf", pxf_nested_tree(200))
    write_text(HERE / "pxf" / "deep-nesting-1000.pxf", pxf_nested_tree(1000))
    write_text(HERE / "pxf" / "deep-nesting-100000.pxf", pxf_nested_tree(100_000))
    # Both sides of the boundary (issue #301): HARDENING § Recursion counts
    # descents from a root at depth 0, so exactly MaxNestingDepth (100) levels
    # are accepted and 101 are not — through blocks alone, and through
    # alternating lists and blocks, which count alike.
    write_text(HERE / "pxf" / "deep-nesting-100.pxf", pxf_nested_tree(100))
    write_text(HERE / "pxf" / "deep-nesting-101.pxf", pxf_nested_tree(101))
    write_text(HERE / "pxf" / "deep-nesting-lists-100.pxf", pxf_nested_lists(50))
    write_text(HERE / "pxf" / "deep-nesting-lists-101.pxf", pxf_nested_lists(50, extra_block=1))
    write_text(HERE / "pxf" / "deep-nesting-maps-100.pxf", pxf_nested_maps(50))
    write_text(HERE / "pxf" / "deep-nesting-maps-101.pxf", pxf_nested_maps(50, extra_block=1))
    write_text(HERE / "pxf" / "deep-nesting-scalar-map-100.pxf", pxf_scalar_map(99))
    write_text(HERE / "pxf" / "deep-nesting-scalar-map-101.pxf", pxf_scalar_map(100))

    # --- PXF: numeric-literal digit cap ---
    # On a pxf.BigInt field, so only MaxNumericLiteralDigits can reject the
    # 5000-digit literal (on the int64 field it used to target, the out-of-
    # range check rejected it for any port, cap or no cap — #279); the
    # 4096-digit sibling sits at the cap and must be accepted.
    write_text(
        HERE / "pxf" / "long-numeric.pxf",
        "@type adversarial.v1.BigNumHolder\n\nbig_int = " + "1" * 5000 + "\n",
    )
    write_text(
        HERE / "pxf" / "long-numeric-4096.pxf",
        "@type adversarial.v1.BigNumHolder\n\nbig_int = " + "1" * 4096 + "\n",
    )

    # --- PB: Decimal.scale magnitude cap ---
    # HARDENING § Mandatory limits bounds |Decimal.scale| by
    # MaxNumericLiteralDigits, because a decoder materialises 10^|scale| from
    # five attacker-written bytes. The scale is a plain int32 varint, sign-
    # extended when negative; 2^31-1 and -2^31 must be refused before any
    # exponentiation, and 4096 sits at the cap and must be accepted.
    write_bytes(HERE / "pb" / "decimal-huge-scale.binpb", pb_decimal(2**31 - 1))
    write_bytes(HERE / "pb" / "decimal-huge-negative-scale.binpb", pb_decimal(-(2**31)))
    write_bytes(HERE / "pb" / "decimal-scale-4096.binpb", pb_decimal(4096))

    # --- BigFloat exponent bound (#281) ---
    # HARDENING § Mandatory limits bounds the binary exponent of a
    # pxf.BigFloat value (wire exponent + mantissa bit length) by
    # MaxBigFloatExponent = 16384: rendering it in decimal costs time that
    # grows with the square of that exponent, and five wire bytes or a
    # thirteen-byte literal set it. Mantissa 1 has one bit, so exponent
    # 16383 is exactly the bound and 16384 is one past it.
    write_bytes(HERE / "pb" / "bigfloat-huge-exponent.binpb", pb_bigfloat(1, 2**31 - 1))
    write_bytes(HERE / "pb" / "bigfloat-huge-negative-exponent.binpb", pb_bigfloat(1, -(2**31)))
    write_bytes(HERE / "pb" / "bigfloat-exponent-past-bound.binpb", pb_bigfloat(1, 16384))
    write_bytes(HERE / "pb" / "bigfloat-exponent-at-bound.binpb", pb_bigfloat(1, 16383))
    write_bytes(HERE / "pb" / "bigfloat-negative-exponent-at-bound.binpb", pb_bigfloat(1, -16385))
    # The precision bound (#499): a mantissa of 0x19 at prec 2^31-1 is 11
    # bytes that a producer widening to prec bits re-encodes to 256 MiB.
    # 13603 is the largest prec whose N (digits of 2^prec, plus one) is
    # within MaxNumericLiteralDigits, the bound a p<prec> suffix has.
    write_bytes(HERE / "pb" / "bigfloat-prec-huge.binpb", pb_bigfloat(0x19, 0, 2**31 - 1))
    write_bytes(HERE / "pb" / "bigfloat-prec-past-bound.binpb", pb_bigfloat(0x19, 0, 13604))
    write_bytes(HERE / "pb" / "bigfloat-prec-at-bound.binpb", pb_bigfloat(0x19, 0, 13603))
    write_text(
        HERE / "pxf" / "bigfloat-huge-exponent.pxf",
        "@type adversarial.v1.BigNumHolder\n\nbig_float = 1e646456992\n",
    )
    write_text(
        HERE / "pxf" / "bigfloat-exponent-at-bound.pxf",
        "@type adversarial.v1.BigNumHolder\n\nbig_float = 1e4932\n",
    )

    # --- PB: deep submessage ---
    write_bytes(HERE / "pb" / "deep-submessage-200.binpb", pb_nested_tree(200))
    write_bytes(HERE / "pb" / "deep-submessage-100.binpb", pb_nested_tree(100))
    write_bytes(HERE / "pb" / "deep-submessage-101.binpb", pb_nested_tree(101))
    write_bytes(HERE / "pb" / "deep-map-100.binpb", pb_nested_maps(50))
    write_bytes(HERE / "pb" / "deep-map-101.binpb", pb_nested_maps(50, extra_child=1))
    write_bytes(HERE / "pb" / "deep-scalar-map-100.binpb", pb_scalar_map(99))
    write_bytes(HERE / "pb" / "deep-scalar-map-101.binpb", pb_scalar_map(100))

    # --- PB: length-prefix truncation ---
    # Tag 0x0a (field 1, wire-type LEN) + varint length 100, then no payload.
    # The decoder must reject because the declared length exceeds the bytes
    # actually available. This is the most basic length-prefix bounds check.
    write_bytes(HERE / "pb" / "length-prefix-truncated.binpb", b"\x0a\x64")

    # --- PB: length-prefix integer overflow ---
    # Tag 0x0a + max-varint length (10-byte 0xFFFFFFFFFFFFFFFF). A decoder
    # that narrows the uint64 length to int32/int64 without a checked cast
    # may compute a negative or wrapped offset, then index out-of-bounds or
    # allocate gigabytes. HARDENING.md § API contract item 3 (no trapping
    # integer conversions) and item 4 (length math is checked) both apply.
    write_bytes(
        HERE / "pb" / "length-prefix-overflow.binpb",
        b"\x0a" + b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\x01",
    )

    # --- SBE: short root block_length ---
    # Wire block_length=2, template requires 4 (one uint32 root_value).
    # Per HARDENING.md § SBE: a wire block strictly smaller than template
    # means at least one field's offset+size exceeds the wire block, so the
    # decoder must reject before reading any field. A naive decoder reads
    # past the block boundary and either returns garbage or segfaults.
    write_bytes(
        HERE / "sbe" / "short-block-length.sbe",
        sbe_header(block_length=2) + b"\x00\x00",  # only 2 bytes of root.
    )

    # --- SBE: group count × block_length overflow ---
    # entry_block_length = 0xFFFF, count = 0xFFFF — product 0xFFFE_0001 (~4
    # GB). With no group body in the input, a decoder that doesn't validate
    # `pos + 4 + count*block_length ≤ data.length` before iterating either
    # OOMs allocating writer state or indexes far past end of buffer.
    write_bytes(
        HERE / "sbe" / "group-count-overflow.sbe",
        sbe_header(SBE_TEMPLATE_BLOCK)
        + b"\x00\x00\x00\x00"  # root_value = 0
        + sbe_group_header(block_length=0xFFFF, count=0xFFFF),
    )

    # --- SBE: zero block_length with non-zero count ---
    # entry_block_length = 0, count = 10000. Product is zero so the bounds
    # math succeeds, but the decoder is still asked to allocate 10000 entry
    # writers from zero further bytes of input — an attacker amplification
    # pattern. HARDENING.md § SBE step 4 requires explicit rejection.
    write_bytes(
        HERE / "sbe" / "group-zero-blocklength-nonzero-count.sbe",
        sbe_header(SBE_TEMPLATE_BLOCK)
        + b"\x00\x00\x00\x00"  # root_value = 0
        + sbe_group_header(block_length=0, count=10000),
    )

    # --- UTF-8 in pb and SBE string fields (HARDENING.md § UTF-8, #496) ---
    # The pxf rows test the text decoder; these test the binary ones, which
    # the corpus did not cover (protowire-go accepted such bytes until
    # protowire-go#227). Each reject has an accept beside it: valid
    # multi-byte text in the same string field, and the same invalid bytes
    # in a bytes field, so a port that over-rejects fails too.
    #   FF FE     bytes that never occur in UTF-8
    #   ED A0 80  U+D800 encoded as if it were a character (a lone surrogate)
    #   café€     valid two- and three-byte characters; 8 bytes, so in SBE it
    #             fills the field with no NUL padding
    #   C3        the lead byte of é with its continuation cut off, which is
    #             what a byte-exact sbe.length cut of "ABCDEFGé" writes (#495)
    write_bytes(HERE / "pb" / "utf8-invalid-string.binpb", pb_len_field(b"AB\xff\xfe"))
    write_bytes(HERE / "pb" / "utf8-surrogate-string.binpb", pb_len_field(b"\xed\xa0\x80"))
    write_bytes(HERE / "pb" / "utf8-valid-string.binpb", pb_len_field("café€".encode()))
    write_bytes(HERE / "pb" / "utf8-invalid-bytes.binpb", pb_len_field(b"AB\xff\xfe"))
    write_bytes(HERE / "sbe" / "utf8-invalid-string.sbe", sbe_text(b"AB\xff\xfe"))
    write_bytes(HERE / "sbe" / "utf8-split-char-string.sbe", sbe_text(b"ABCDEFG\xc3"))
    write_bytes(HERE / "sbe" / "utf8-valid-string.sbe", sbe_text("café€".encode()))
    write_bytes(HERE / "sbe" / "utf8-invalid-bytes.sbe", sbe_text(b"AB", raw=b"AB\xff\xfe"))

    # --- Wire types (draft -01 § PB Binary Encoding, #614) ---
    # A decoder does what protobuf does with a tag's wire type: 6 and 7 are
    # reserved and rejected on any field, and a known field whose wire type is
    # not its type's is an unknown field, skipped by its wire type. Field 1 is
    # an int64 in BigIntHolder and a string in StringHolder.
    #   0e 01        field 1, wire type 6
    #   0f 01 61     field 1, wire type 7
    #   9f 06        field 99 (unknown), wire type 7, nothing after it
    #   9e 06 01     field 99 (unknown), wire type 6
    #   0a 01 01     int64 sent length-delimited: unknown, so accepted
    #   0d 01000000  int64 sent as fixed32: unknown, so accepted
    #   08 01        string sent as a varint: unknown, so accepted
    #   0a 01        length 1 with no byte after it: cut short
    #   0d 01        fixed32 with one byte of four: cut short
    write_bytes(HERE / "pb" / "wiretype-6-known.binpb", b"\x0e\x01")
    write_bytes(HERE / "pb" / "wiretype-7-known.binpb", b"\x0f\x01\x61")
    write_bytes(HERE / "pb" / "wiretype-7-unknown.binpb", b"\x9f\x06")
    write_bytes(HERE / "pb" / "wiretype-6-unknown.binpb", b"\x9e\x06\x01")
    write_bytes(HERE / "pb" / "wiretype-mismatch-len-on-int64.binpb", b"\x0a\x01\x01")
    write_bytes(HERE / "pb" / "wiretype-mismatch-fixed32-on-int64.binpb", b"\x0d\x01\x00\x00\x00")
    write_bytes(HERE / "pb" / "wiretype-mismatch-varint-on-string.binpb", b"\x08\x01")
    write_bytes(HERE / "pb" / "wiretype-mismatch-len-cut-short.binpb", b"\x0a\x01")
    write_bytes(HERE / "pb" / "wiretype-mismatch-fixed32-cut-short.binpb", b"\x0d\x01")
    # The same rule inside a map entry (#625). Field 5 of Tree is a
    # map<string, string>, so 2a <len> frames one entry, whose own fields are
    # 1 (key) and 2 (value).
    #   2a 01 1f        entry field 3, wire type 7
    #   2a 01 1e        entry field 3, wire type 6
    #   2a 03 0a00 1f   an empty key, then field 3 with wire type 7
    #   2a 02 18 00     entry field 3 as a varint: unknown, skipped, accepted
    #   2a 02 08 01     the key sent as a varint: unknown, so accepted with
    #                   an empty key
    write_bytes(HERE / "pb" / "wiretype-7-in-map-entry.binpb", b"\x2a\x01\x1f")
    write_bytes(HERE / "pb" / "wiretype-6-in-map-entry.binpb", b"\x2a\x01\x1e")
    write_bytes(HERE / "pb" / "wiretype-7-in-map-entry-after-key.binpb", b"\x2a\x03\x0a\x00\x1f")
    write_bytes(HERE / "pb" / "map-entry-unknown-field.binpb", b"\x2a\x02\x18\x00")
    write_bytes(HERE / "pb" / "wiretype-mismatch-in-map-entry.binpb", b"\x2a\x02\x08\x01")

    # --- Size limits, proved with small fixtures under per-call overrides ---
    # HARDENING.md § Mandatory limits makes MaxMessageSize (64 MiB),
    # MaxBytesLiteralLength and MaxRepeatedCount mandatory, and configurable
    # per call. A 64 MiB file has no place in git, so each of these is a
    # small input the manifest pairs with a lowered limit ("limits") that
    # check-decode applies via --limit NAME=VALUE (issue #299). The same file
    # appears twice in the manifest: rejected under the lowered limit, and
    # accepted under a limit above its size, so an over-eager port fails too.
    write_text(
        HERE / "pxf" / "oversize-2kib.pxf",
        "@type adversarial.v1.StringHolder\n\nvalue = \"" + "a" * 2048 + "\"\n",
    )
    write_bytes(
        HERE / "pb" / "oversize-2kib.binpb",
        b"\x0a" + varint(2048) + b"a" * 2048,
    )
    # 256 base64 characters decode to 192 bytes.
    write_text(
        HERE / "pxf" / "giant-base64.pxf",
        "@type adversarial.v1.BytesHolder\n\nvalue = b\"" + "QUJD" * 64 + "\"\n",
    )
    write_text(
        HERE / "pxf" / "many-elements-16.pxf",
        "@type adversarial.v1.ListHolder\n\nvalues = ["
        + ", ".join(str(i) for i in range(16))
        + "]\n",
    )
    # Packed repeated int32: tag 0x0a (field 1, LEN), 16 single-byte varints.
    write_bytes(
        HERE / "pb" / "many-elements-16.binpb",
        b"\x0a" + varint(16) + bytes(range(16)),
    )
    # A well-formed group of 16 entries; the manifest bounds it at 8.
    write_bytes(
        HERE / "sbe" / "group-count-16.sbe",
        sbe_header(SBE_TEMPLATE_BLOCK)
        + struct.pack("<I", 7)
        + sbe_group_header(block_length=SBE_GROUP_BLOCK, count=16)
        + b"".join(struct.pack("<I", i) for i in range(16)),
    )

    # --- SBE: a header naming another message (HARDENING.md § SBE step 6) ---
    # sbe.template_id is unique only within a schema, so a decoder given the
    # message to decode checks the header's schemaId as well as its
    # templateId (#571, protowire-go#257). The three files are one
    # well-formed SbeWithGroup message and differ only in the header: the
    # matching one is the accept row, so a port that rejects all three fails.
    # The templateId row names 9002, SbeText, a template this schema does
    # hold, so a decoder that looks the header up instead of comparing it
    # finds a message and still has to refuse it (#572). The root block is
    # padded to SbeText's 16 bytes, a wider block being valid (step 2), so
    # such a decoder finds every field SbeText reads and nothing but the id
    # check can refuse the row: at SbeWithGroup's 4 bytes it was refused as
    # a block shorter than its template, whatever the decoder did with the
    # id.
    wide_block = max(SBE_TEMPLATE_BLOCK, 2 * SBE_TEXT_LENGTH)
    sbe_body = (
        struct.pack("<I", 7).ljust(wide_block, b"\x00")
        + sbe_group_header(block_length=SBE_GROUP_BLOCK, count=2)
        + struct.pack("<II", 1, 2)
    )
    write_bytes(
        HERE / "sbe" / "header-ids-match.sbe",
        sbe_header(wide_block) + sbe_body,
    )
    write_bytes(
        HERE / "sbe" / "header-schema-id-mismatch.sbe",
        sbe_header(wide_block, schema_id=SBE_SCHEMA_ID + 1) + sbe_body,
    )
    write_bytes(
        HERE / "sbe" / "header-template-id-mismatch.sbe",
        sbe_header(wide_block, template_id=SBE_TEXT_TEMPLATE_ID) + sbe_body,
    )

    # --- FileDescriptorSet for ports that can't compile .proto at runtime ---
    # Rust (prost-reflect) and a few others load DescriptorPool from a
    # FileDescriptorSet binary. Generated via `protoc --include_imports
    # --descriptor_set_out=...`; both files must move together when the .proto
    # changes. Skipped silently if protoc isn't on PATH so this script remains
    # runnable without a protobuf toolchain.
    if shutil.which("protoc"):
        # Resolve the repo's `proto/` root so `import "sbe/annotations.proto"`
        # in adversarial.proto can be located. testdata/adversarial → repo
        # root is two levels up; proto/ sits beside testdata/.
        repo_root = HERE.parent.parent
        subprocess.run(
            [
                "protoc",
                f"-I{HERE}",
                f"-I{repo_root / 'proto'}",
                "--include_imports",
                f"--descriptor_set_out={HERE / 'adversarial.binpb'}",
                "adversarial.proto",
            ],
            check=True,
        )
        size = (HERE / "adversarial.binpb").stat().st_size
        print(f"  wrote adversarial.binpb ({size} bytes)")
    else:
        print("  (protoc not on PATH — skipping adversarial.binpb regeneration)",
              file=sys.stderr)


if __name__ == "__main__":
    main()
