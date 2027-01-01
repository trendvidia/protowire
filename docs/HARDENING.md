# Decoder Hardening

This document is the normative specification of how every `protowire-*` port must behave when given **untrusted input**. It complements [`STABILITY.md`](../STABILITY.md): where `STABILITY.md` defines what bytes a conforming decoder must *accept*, this document defines what bytes a conforming decoder must *safely reject*, and how it must reject them.

It is one of the load-bearing documents of the project alongside [`docs/grammar.ebnf`](grammar.ebnf), the canonical `.proto` files under [`proto/`](../proto/), and `STABILITY.md`. Effective at the next minor release, conformance with this document is a release-gating CI requirement (see [§ Conformance corpus](#conformance-corpus)).

## Threat model

A `protowire-*` decoder operates on bytes (PB binary, SBE binary, Envelope binary) or text (PXF) supplied by an **attacker**. The attacker:

- chooses every byte of the input,
- chooses the byte length of the input up to the configured maximum,
- may submit many inputs in series, in parallel, or concurrently from many sources,
- cannot influence the schema (`.proto`, SBE template) supplied by the calling application — schemas are part of the trusted compute base,
- cannot influence configured limits (see below) — those are set by the calling application.

A conforming decoder, given any such input, must terminate in time and memory bounded by **the input length and the configured limits only**. It must not crash, abort, or unwind the host process; it must not allocate beyond the configured memory budget; it must not return malformed `string` fields that violate proto3 invariants.

Schemas (`FileDescriptorSet`, SBE XML) read at runtime are **not** in scope of this document by default. A port that exposes `unmarshal(bytes, descriptor)` against an attacker-controlled descriptor must apply the same protections to the descriptor parser; see [§ Schema input](#schema-input).

## Mandatory limits

Every decoder must enforce the following hard limits. All limits except `MaxVarintBytes` are configurable per call; the values below are the **default** that ports must ship with and are the values used by [§ Conformance corpus](#conformance-corpus).

| Limit | Default | Applies to | Rationale |
|---|---|---|---|
| `MaxNestingDepth` | **100** | PXF `{` / `[` nesting; PB submessage / group / map-entry nesting, a big-number message bound to a native number excepted (§ Recursion); Envelope nested fields | Bounds native call-stack growth. Matches the default in `google.golang.org/protobuf` and `prost`. |
| `MaxMessageSize` | **64 MiB** | Total input length to a single decode call | Bounds peak memory. Matches Google.Protobuf's `CodedInputStream` default. |
| `MaxNumericLiteralDigits` | **4096** | Significant digits of any single PXF integer / decimal / float literal's mantissa (its exponent and precision suffix not counted, #410) before parsing into `BigInt` / `BigFloat` / `Decimal`; magnitude of `pxf.Decimal.scale` on the PB wire; the digit count N = (decimal digits of 2^prec) + 1 that a `pxf.BigFloat` literal's precision suffix `p<prec>` implies, so a suffix above `p13603` at the default (#406); the same N for a `pxf.BigFloat`'s `prec` on the PB wire, where a decoder computes the value (#499) | Bounds quadratic big-number parsers, the `10^scale` a decoder materialises for a Decimal, and the significand a suffix makes a decoder allocate. 4096 decimal digits is ~13.6 Kbits, far above any legitimate use. |
| `MaxBigFloatExponent` | **16384** | Magnitude of a `pxf.BigFloat` value's binary exponent (wire `exponent` + mantissa bit length), from the PB wire or a PXF literal | Rendering a BigFloat in decimal costs time that grows with the square of that exponent (measured, 3.3 ms at −2^14, 200 ms at −2^17, past 10 s at −2^20, in both protowire-go and protowire-rust; #281). 16384 is IEEE 754 binary128's exponent range: literals up to about `1e±4932`. |
| `MaxBytesLiteralLength` | **`MaxMessageSize`** | The decoded byte length of any single PXF `b"…"` or base64 literal | Already bounded by `MaxMessageSize` transitively, but stated explicitly so per-token streaming decoders can short-circuit. |
| `MaxVarintBytes` | **10** | Every varint read | The maximum length of a 64-bit varint. Non-configurable. |
| `MaxRepeatedCount` | **`MaxMessageSize`** | Number of elements in any repeated field, map, SBE group | Bounded transitively because each element costs at least one byte on the wire, but ports must reject *before* allocating writer state for `count` elements (see [§ SBE](#sbe-validation)). |

Limits compose multiplicatively: a decoder may not allocate `MaxMessageSize × MaxNestingDepth × MaxRepeatedCount` worst-case. Each individual limit is a hard cap.

A stream decoder may cap a frame below `MaxMessageSize` — the reference's length-prefixed `pb` and SOFH `sbe` stream decoders default to 16 MiB — and `MaxMessageSize` still applies to a frame's payload when the frame cap is raised. Neither cap substitutes for the other.

A decoder presented with input that requires exceeding any limit **must** return an error before allocating memory proportional to the violating quantity. It must not abort, panic, `fatalError`, `precondition`, throw an uncatchable exception, or unwind into a state from which the caller cannot recover.

**Arbitrary-precision magnitudes.** `pxf.Decimal.scale` is a plain `int32` on the PB wire and *value = unscaled × 10^(−scale)*, so a decoder that materialises the value computes `10^scale` from five attacker-written bytes; the scale is a digit count, and `MaxNumericLiteralDigits` bounds its magnitude. Reject before materialising, on both signs. A `pxf.BigFloat`'s binary exponent (the wire `exponent` plus the mantissa's bit length, not the field alone, which shifts with precision) is bounded by `MaxBigFloatExponent`. Reject past it, on both signs, whether it comes off the PB wire or out of a parsed literal, and before materialising or rendering anything. Its `prec` is bounded the way a precision suffix is: a decoder rejects a `prec` whose N exceeds `MaxNumericLiteralDigits` (above 13603 at the default) before allocating anything for it. A producer writes the mantissa widened to `prec` bits, so without this bound an 11-byte message stating `prec` 2^31−1 re-encodes to 256 MiB, past `MaxMessageSize`. With it, every BigFloat a decoder accepts has a literal (#499), but one: the exponent bound is checked on the mantissa as it arrives, and rounding it to `prec` can carry the value to the next power of two, one past the bound. A decoder still accepts that value, and a producer of PXF text fails on it (protowire-go#261). Both bounds apply where a value is materialised, not where its fields are read: a decoder that stores a `Decimal` or `BigFloat` message's fields without computing the value (PXF's block form `f { mantissa = … exponent = … }`, or protobuf read as plain fields) is not subject to them, and one that computes the value applies the bound first, whatever form the value arrived in. A producer of PXF text still fails on a value past a bound, so it is never written back out as a literal (protowire-go#188). A producer that writes the block form instead computes nothing and has no literal to bound. The corpus tests the two sides separately: `pb` rows test a decoder, which a store-only decoder skips, and `pb-render` rows test a producer (#448). Parsing `1e646456992` is cheap; rendering what it denotes is not. Inside the bound, rendering is the consumer's operation, and where it is a PXF literal (a carrier default, a marshaller) it is bounded by `MaxNumericLiteralDigits` like any other literal. A decimal literal cannot hold a power of two exactly, so the literal of a value at 2^±16384 can lie just past the bound; check the bound on the value after rounding to the read precision, and that literal reads back (#410). A literal or big-number message whose value the port's arbitrary-precision type cannot represent is an error, never an infinity or a truncated value. The same applies to schema input: a `(pxf.default)` carried as a `Decimal` or `BigFloat` is rendered to a literal by the binder and is subject to the same bound.

The two jobs `MaxNumericLiteralDigits` does are independent, and neither implies the other: the scale cap is a *work* bound on the PB decoder, the digit cap a *length* bound on text. A big number can therefore be representable on the wire and have no PXF spelling, and this is not a boundary one-off. `BigInt.abs` and `Decimal.unscaled` are bounded on the wire only by `MaxMessageSize`, so a `BigInt` of 5000 digits, or a `Decimal` with 5000 unscaled digits at scale 0, is accepted over PB and has no literal under the cap; a `Decimal` at scale −4096 is the smallest instance (its unscaled digits followed by 4096 zeros, 4097 or more significant digits). A `Decimal` at scale +4096 does have a literal, `0.000…1`: the digit cap counts significant digits, and leading zeros are not significant (#410, which reversed this part of #310). A marshaller or binder that meets such a value **must** fail with an error naming the digit count, as it already must for a `BigFloat`; it must not truncate, round or switch notation. The `pb/decimal-scale-4096.binpb` corpus row stays `accept` (issue #310, decided as option 1: moving the scale cap by one would make the boundary pair renderable and leave every other wire-only value where it is, for a MUST-level acceptance change in every port; a grammar change for exponent-form Decimal literals would be the same non-result at a higher cost).

## API contract

The following are **non-negotiable** on the decoder hot path:

1. **No process-fatal failures on attacker input.** No `panic` (Rust/Go-of-the-runtime kind), no `fatalError` / `precondition` / `assertionFailure` (Swift), no `unreachable!` (Rust), no `StackOverflowError` propagation (Java), no `RangeError` from V8 stack overflow (TypeScript), no `RecursionError` (Python), no `abort()` / SIGSEGV (C / C++). Every reachable error path returns an error value to the caller.
2. **No force-unwraps on attacker-derived optionals.** Swift `!`, Rust `unwrap()` / `expect()`, C# `!.` against attacker data is a bug.
3. **No trapping integer conversions on attacker-supplied lengths.** Swift `Int(x)`, Rust `as usize`, C `static_cast<int>(x)`, Java implicit `int` narrowing, Go `int(x)` of a `uint64` — when `x` is a wire-supplied length, the conversion must be fallible. Use `checked_add` / `Int(exactly:)` / `Math.toIntExact` / explicit bounds tests.
4. **Length math is checked.** Every `offset + length`, `count × element_size`, `pos + header + count × block_length` is computed in 64-bit unsigned arithmetic and checked against the buffer length **before** narrowing to a native `int` / `usize` and **before** allocating.
5. **Decoder errors do not leak heterogeneous exception types.** A decoder that documents `ValueError` / `Err(DecodeError)` / `IOException` may not let `IndexError` / `panic` / `NullPointerException` escape on a malformed input.

## Recursion

PXF parsers are recursive descent over `{ … }` blocks and `[ … ]` lists. PB decoders recurse on length-delimited submessages, groups, and map entries. Both must:

- track a depth counter, incremented on every recursive descent,
- reject with an error when the counter exceeds `MaxNestingDepth`,
  — the root message is depth 0; every `{` or `[` in PXF, and every submessage, group or map entry in PB, is one descent; a document whose deepest point is exactly `MaxNestingDepth` descents is accepted and one more is rejected, the same for a PXF text parser and a PXF decoder, and the corpus pins both sides (`pxf/deep-nesting-100` / `-101`, `pxf/deep-nesting-lists-100` / `-101`, `pxf/deep-nesting-maps-100` / `-101`, `pxf/deep-nesting-scalar-map-100` / `-101`, `pb/deep-submessage-100` / `-101`, `pb/deep-map-100` / `-101`, `pb/deep-scalar-map-100` / `-101`; issues #301, #449). A map's `{` counts like any other, and a PB map entry is a descent whatever its value's type. A `pxf.BigInt`, `pxf.Decimal` or `pxf.BigFloat` message that a decoder binds to a native arbitrary-precision number is a value, not a descent, as its PXF literal is: such a decoder reads it as one field and recurses into nothing (protowire-cpp#148, as protowire-go's `encoding/pb` counts it). Read as a message of plain fields, as a stock protobuf runtime or the PXF block form `f { mantissa = … }` reads it, it is a submessage like any other,
- thread the counter through inner decoders constructed mid-stream — in particular, when a nested protobuf submessage is decoded by handing its bytes to a fresh `CodedInputStream` / `Reader`, the depth counter must be passed in, not reset to zero.

Iterative skip routines (e.g. `skipBraced` in the C++ and Java fast decoders) already use an explicit counter; the live decode path must use the same model.

**Producers.** A producer of PXF text or of PB **must** fail with an error on a message nested more deeply than `MaxNestingDepth`, counted as a decoder reading its output would count it, rather than write a document a decoder at the same limit refuses (#502). The limit is configurable per call. Such a message comes from outside a conforming decoder at that limit: a language value built in memory, or a protobuf runtime with a higher limit. A producer that follows a reference cycle meets the limit instead of exhausting its stack. The corpus pins the PXF producer with `pb-render` rows (`pb/deep-submessage-100` / `-101`, `pb/deep-map-100` / `-101`). For those rows the harness's stock protobuf reader must allow deeper input than the producer's limit, or it refuses the message before the producer runs, and the reject row passes without testing anything. Most stock runtimes stop at 100 by default.

## UTF-8

A proto3 `string` field is a sequence of valid UTF-8 bytes. A conforming decoder:

- **MUST** validate UTF-8 strictly when populating any `string`-typed field, regardless of the source encoding (PB length-delimited bytes, SBE `char[]` array, SBE varData, PXF `"…"` literal).
- **MUST NOT** use lossy decoders that substitute U+FFFD silently. This rules out `Encoding.UTF8.GetString` (C# default), `TextDecoder("utf-8")` without `{fatal: true}` (TS), `String(decoding: bytes, as: UTF8.self)` (Swift), `String.fromCharCodes(bytes)` (Dart), `new String(bytes, UTF_8)` (Java default), `utf8.decode(bytes, allowMalformed: true)` (Dart), or any equivalent.
- **MUST** reject PXF `\xHH` byte escapes and octal `\NNN` escapes that produce invalid UTF-8 when the surrounding literal is being decoded into a `string` field. Invalid byte sequences inside PXF `b"…"` (`bytes` field) are permitted; invalid byte sequences anywhere else are not. A string literal never binds to a `bytes` field (draft -01 § Bytes Literals, #613), so a port may refuse an escape that produces invalid UTF-8 as soon as it reads the string.
- **MUST** reject `\u` / `\U` / `\xHH` escapes that encode Unicode surrogates (U+D800–U+DFFF) or values above U+10FFFF.

`bytes` fields and SBE non-string varData impose no UTF-8 constraint. An SBE char type whose `characterEncoding` is not US-ASCII or UTF-8 is imported as `bytes` for this reason (draft -01 § Character Encoding, #494).

## SBE validation

The SBE wire format is fixed-layout. Every conforming decoder must, at view construction (or before reading any field):

1. Validate `data.length ≥ HEADER_SIZE + wire_block_length`.
2. Validate `wire_block_length ≥ template_block_length`. A wire block strictly smaller than the schema's block length means at least one field's `offset + size` exceeds the wire block; reject. A wire block larger than the schema's block length is **valid** (forward compatibility — newer schema with extra trailing fields).
3. For each repeating group, validate **before iterating**:
   - `pos + GROUP_HEADER_SIZE ≤ data.length`,
   - `count × wire_block_length` does not overflow 64-bit,
   - `pos + GROUP_HEADER_SIZE + count × wire_block_length ≤ data.length`.
4. Reject `wire_block_length == 0` when `count > 0`. (Otherwise an attacker can ask the decoder to allocate `count` writer entries for arbitrary `count` while consuming zero further bytes.)
5. For composite (sub-block) field reads, validate `composite_offset + composite_size ≤ enclosing_block.length`.
6. Validate that the header's `templateId` and `schemaId` are the target message's `sbe.template_id` and its file's `sbe.schema_id`, or, for a decoder that picks the message from the header, look it up by the two together and reject a pair it does not hold. A template id is unique only within a schema, so a match on `templateId` alone lets one schema's bytes be read as another schema's message (draft -01 § Header and Block Length).

Group walk in `view()` (skipping past unrequested groups) is subject to the same arithmetic — `pos += GROUP_HEADER_SIZE + count × block_length` must be 64-bit-checked against `data.length` before the next iteration.

## Schema input

A port that accepts a `FileDescriptorSet` or SBE XML schema *at runtime* (i.e. not embedded at codegen) and exposes that to attacker bytes must apply the limits above to the schema parser as well. Specifically:

- XML schema parsers **MUST** disable DTDs and external entities. Concretely:
  - Java: `factory.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true)` and disable both `external-general-entities` and `external-parameter-entities`.
  - .NET: `XmlReaderSettings.DtdProcessing = DtdProcessing.Prohibit`.
  - Python: use `defusedxml`.
  - Go: `xml.Decoder` with `Strict = true` and no `Entity` map.
  - C++ / TypeScript: use parsers without entity expansion or apply length caps.
- `FileDescriptorSet` parsers must enforce `MaxMessageSize` and `MaxNestingDepth`.

If a port restricts schema input to *application-trusted* bytes (build-time embedding only), this section is informational; document the restriction prominently.

## Map keys and dynamic property assignment

Languages where dynamic property assignment (`obj[key] = value`) walks a prototype chain (notably JavaScript / TypeScript) **MUST NOT** use plain object literals (`{}`) as the target for attacker-keyed maps. Use `Object.create(null)` or `Map`, or explicitly reject keys equal to `__proto__`, `constructor`, `prototype`. The same applies to any other language with prototype-mutation semantics for reserved string keys.

## Conformance corpus

The repository ships an adversarial test corpus under `testdata/adversarial/`, seeded as part of [ROADMAP M8](../ROADMAP.md#m8--hardening-conformance-corpus-target-0750). Every port's `check-decode` binary must produce the manifest-declared verdict (accept / reject) for each corpus input within the wall-clock budget defined in [`scripts/cross_security_check.sh`](../scripts/cross_security_check.sh). A manifest entry may carry `"limits": {"NAME": VALUE, …}`, lowering one or more of the limits above for that run; the harness passes each as `check-decode --limit NAME=VALUE`, and the binary applies it through the port's per-call configuration (every name in the table but `MaxVarintBytes`). That is how a 64 MiB cap is proved by a 2 KiB fixture rather than a 64 MiB file in git, and how the same fixture is listed twice — rejected under a lowered limit, accepted under one above its size — so an over-eager port fails as well. A port without the flag fails the row and is listed in the entry's `skip` until it has it (issue #299). The corpus covers, at minimum:

| Category | What it tests |
|---|---|
| `pxf/deep-nesting-{N}.pxf` for N ∈ {100, 101, 200, 1000, 100000}, `pxf/deep-nesting-{lists,maps,scalar-map}-{100,101}.pxf` | Nesting depth limit, both sides of the bound, blocks, lists and maps alike |
| `pxf/long-numeric.pxf`, `pxf/long-numeric-4096.pxf` | Numeric literal digit cap — on a `pxf.BigInt` field, so only the cap can reject the long one; the 4096-digit one sits at the cap and is accepted |
| `pb/decimal-{huge-scale,huge-negative-scale,scale-4096}.binpb` | `Decimal.scale` magnitude cap (± `MaxNumericLiteralDigits`), refused before `10^scale` is materialised; 4096 accepted |
| `pb/bigfloat-rounds-past-bound.binpb` | A `BigFloat` at `MaxBigFloatExponent` whose mantissa rounds up to the next power of two at its `prec`: a 54-bit all-ones mantissa at prec 3, binary exponent 16384 as it arrives and 16385 rounded. A `pb` decoder accepts it, and a `pb-render` producer refuses it |
| `pb/bigfloat-{huge-exponent,huge-negative-exponent,exponent-past-bound,exponent-at-bound,negative-exponent-at-bound}.binpb`, `pxf/bigfloat-{huge-exponent,exponent-at-bound}.pxf` | `BigFloat` binary-exponent cap (± `MaxBigFloatExponent`, #281): the int32 extremes, 16385 and `1e646456992` refused; ±16384 and `1e4932` accepted |
| `pb/bigfloat-prec-{huge,past-bound,at-bound}.binpb` | `BigFloat` precision cap (#499): `prec` 2^31−1 and 13604 refused, 13603 accepted, by a decoder that computes the value and by a producer of PXF text |
| `pxf/invalid-utf8-string.pxf` | UTF-8 enforcement on `string` |
| `pb/utf8-{invalid,surrogate,valid}-string.binpb`, `pb/utf8-invalid-bytes.binpb`, `sbe/utf8-{invalid,split-char,valid}-string.sbe`, `sbe/utf8-invalid-bytes.sbe` | UTF-8 enforcement on the binary wires (#496): invalid bytes, a lone surrogate and a character cut in two are refused in a `string`; valid multi-byte text, and the same invalid bytes in a `bytes` field, are accepted |
| `pxf/lone-surrogate.pxf` | Surrogate rejection in `\u` |
| `pxf/bytes-field-{literal,quoted-string,quoted-invalid-utf8,triple-quoted}.pxf` | A `bytes` field takes a bytes literal only (#613): `b"…"` holding bytes that are not UTF-8 is accepted; a quoted, escaped or triple-quoted string is refused |
| `pxf/proto-source-{simple-quoted,triple-quoted}.pxf`, `pxf/proto-descriptor-bytes.pxf` | A `@proto` source body is a triple-quoted string only (#623): `@proto "…"` is refused, because its escapes can put `"""` in a body no formatter can write back; the same body triple-quoted, and the descriptor form `@proto b"…"`, are accepted |
| `pxf/giant-base64.pxf` | Bytes literal length cap (`MaxBytesLiteralLength`, via `limits`) |
| `pxf/oversize-2kib.pxf`, `pb/oversize-2kib.binpb` | Total input size cap (`MaxMessageSize`, via `limits`) |
| `pxf/many-elements-16.pxf`, `pb/many-elements-16.binpb`, `sbe/group-count-16.sbe` | Element count cap (`MaxRepeatedCount`, via `limits`; the SBE one before any entry is allocated) |
| `pb/deep-submessage-{100,101,200}.binpb`, `pb/deep-{map,scalar-map}-{100,101}.binpb` | PB submessage and map-entry depth limit, both sides of the bound |
| `pb/length-prefix-overflow.binpb` | Length-prefix integer overflow |
| `pb/wiretype-{6,7}-{known,unknown}.binpb`, `pb/wiretype-mismatch-*.binpb` | Wire types (draft -01 § PB Binary Encoding, #614): 6 and 7 are refused on any field; a known field sent with another wire type is an unknown field, accepted with the field left as it was, and refused when its bytes are cut short |
| `pb/wiretype-{6,7}-in-map-entry.binpb`, `pb/wiretype-7-in-map-entry-after-key.binpb`, `pb/map-entry-unknown-field.binpb`, `pb/wiretype-mismatch-in-map-entry.binpb` | The same wire-type rule inside a map entry (#625): 6 and 7 are refused there too, before or after a good key, and an entry field that is unknown or sent with another wire type is skipped |
| `pb/recursion-via-fresh-stream.binpb` | Depth counter survives nested-stream construction |
| `sbe/group-count-overflow.sbe` | `count × block_length` overflow |
| `sbe/group-zero-blocklength-nonzero-count.sbe` | Pre-iteration allocation |
| `sbe/short-block-length.sbe` | Wire block length < template |
| `sbe/header-ids-match.sbe`, `sbe/header-{schema,template}-id-mismatch.sbe` | The header names the target message (step 6, #572): one well-formed message whose header names the target's templateId and schemaId is accepted, and the same bytes naming schemaId 9002, or templateId 9002 (another template of the same schema), are refused. The root block is padded to the other template's length, so a decoder that looks the header up instead of comparing it has nothing else to refuse the row on |
| `envelope/skip-unknown-runaway.binpb` | Skip-field length validation |

A second corpus, [`testdata/bind-time/`](../testdata/bind-time/), holds schemas rather than inputs: each row names its own `.proto`, and a port must refuse to bind every schema a bind-time check of the draft refuses, whatever the document, and also when the schema is only imported (#231). Its README lists the classes.

CI (`scripts/cross_security_check.sh`) runs each port's binary against the corpus with a 5-second wall-clock budget; any process that crashes, hangs past the budget, or returns success on a corpus input fails the build. A real RSS cap is left to the host runner — `ulimit -v` is virtual-address-space, not RSS, and trips Go-style runtimes that mmap multi-GiB heap arenas at startup; cgroup-based RSS gating is a planned follow-up. In practice the wall-clock budget catches memory blow-ups: anything that allocates enough to matter on adversarial input also runs long enough to trip `timeout`.

## Reporting a hardening regression

A decoder that crashes, hangs, or produces invalid `string` output on an adversarial input is a **hardening regression** and should be filed as a security issue against [`trendvidia/protowire`](https://github.com/trendvidia/protowire), not against the individual port. Cross-port issues are triaged here. Coordinated disclosure: a 30-day embargo applies to issues that affect more than one port.

## Versioning of this document

`HARDENING.md` is versioned with the project. Edits that *strengthen* requirements (lower a limit, add a mandatory check) are accepted at any minor version, with a one-minor-version notice in `CHANGELOG.md` so port maintainers can adjust. Edits that *weaken* requirements (raise a limit beyond the values above, remove a mandatory check) require a major bump.
