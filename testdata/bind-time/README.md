# Bind-time corpus — schemas a PXF tool MUST NOT bind

Every schema under *Rejected* below breaks a rule that draft -01 states
against "a schema bound for PXF use", so a conforming tool refuses to bind
it. It refuses before reading a byte of the document, and it refuses no
matter what the document says (draft -01 § Default Placement: "independently
of what any document contains"). What a port has to show is that its
decoder refuses to bind: `check-decode` exits 1 for each row.

`scripts/cross_security_check.sh` runs this corpus next to
`testdata/adversarial/`, with the same contract (exit 0 accept, 1 reject,
anything else a bug). It takes every row's schema from the row's `proto`
key instead of `adversarial.proto`, because the schema is the thing under
test. A port has no bindings generated in advance for these schemas, so it
binds what it is handed: `--proto`, or the FileDescriptorSet beside it.

## Layout

- `<name>.proto` — a schema, with its `.binpb` beside it. The `.binpb` is a
  FileDescriptorSet built by `protoc --include_imports`, so it holds the
  schema and everything it imports, `pxf/annotations.proto` and
  `google/protobuf/descriptor.proto` included. This is for ports that cannot
  compile `.proto` text at runtime. Regenerate with `python3 generate.py`;
  the test `TestBindTime_DescriptorSetsMatchSources` in `cmd/pxf` fails when
  a `.binpb` is stale.
- `imports-<name>.proto` — the closure variant. It imports `<name>.proto`
  and declares one message that uses nothing from it. Binding that message
  must still fail, because the bind-time checks cover the bound file and
  every file it imports, transitively (draft -01 § Scope of Bind-Time
  Checks). A port that checks only the file it was handed accepts these rows.
- `pxf/` — the documents: `empty.pxf` (no fields), `imports.pxf` (sets only
  the importer's own field), and one document per schema that writes the
  schema's fields.
- `MANIFEST.jsonl` — one row per (document, schema) pair, in the shape
  `testdata/adversarial/MANIFEST.jsonl` uses, plus two keys:
  - `proto`: the schema the row binds, relative to this directory;
  - `class`: the error class in the table below, or `control` for a row
    that must accept.

  A port that fails a row is listed in its `skip`. A port that has a gap to
  close is named by an issue after "skipped until" in the `reason`. A port
  whose design keeps it off the row has a `skip_reason` that starts
  `<port>:` instead. The test `TestBindTime_SkipsSayWhy` in `cmd/pxf` fails
  a skip that has neither.

Each rejected schema has four rows: the empty document and its own document
against `<name>.proto`, then `empty.pxf` and `imports.pxf` against
`imports-<name>.proto`. All four expect `reject`.

## Rejected

| Fixture | Error class | Violated requirement |
|---|---|---|
| `default-on-repeated.proto` | `default-on-repeated` | `pxf.default` MUST NOT be set on a repeated field: one literal cannot denote a list (draft -01 § Default Placement). |
| `default-on-map.proto` | `default-on-map` | `pxf.default` MUST NOT be set on a map field: one literal cannot denote a map (§ Default Placement). |
| `default-on-group.proto` | `default-on-group` | `pxf.default` MUST NOT be set on a group field (§ Default Placement). proto2, since groups exist only there. |
| `default-on-message.proto` | `default-on-message` | `pxf.default` MUST NOT be set on a message-typed field other than Timestamp, Duration, the nine wrappers, `pxf.BigInt`, `pxf.Decimal` and `pxf.BigFloat` (§ Default Placement). |
| `two-defaults-in-oneof.proto` | `two-defaults-in-oneof` | At most one member of a oneof may carry `pxf.default` (§ Oneof Members). |
| `required-on-oneof-member.proto` | `required-on-oneof-member` | `pxf.required` MUST NOT be set on a member of a oneof (§ Oneof Members). |
| `required-and-default.proto` | `required-and-default` | `pxf.required` and `pxf.default` MUST NOT both be set on one field (§ Required and Default). |
| `key-on-singular-message.proto` | `key-not-repeated-message` | `pxf.key` is valid only on a repeated field of message type. This one is on a singular message field (§ Keyed Schema Placement). |
| `key-on-map.proto` | `key-not-repeated-message` | The same rule: map fields "do not accept it", even with message values (§ Keyed Schema Placement). |
| `key-on-repeated-scalar.proto` | `key-not-repeated-message` | The same rule: scalar fields do not accept it either, though this one is repeated (§ Keyed Schema Placement). |
| `key-not-string-field.proto` | `key-not-string-field` | The named key field must be a singular field of type `string`. This one names an `int32` (§ Keyed Schema Placement). |
| `key-unknown-field.proto` | `key-unknown-field` | The annotation value must name a field of the element message (§ Keyed Schema Placement). |
| `reserved-field-name.proto` | `reserved-field-name` | No message field may be named `null`, `true` or `false` (§ Schema Constraints). |
| `reserved-oneof.proto` | `reserved-oneof` | No oneof may be named `null`, `true` or `false` (§ Schema Constraints). |
| `reserved-enum-value.proto` | `reserved-enum-value` | No enum value may be named `null`, `true` or `false` (§ Schema Constraints). |
| `wkt-shape.proto` | `wkt-shape` | A schema that declares `google.protobuf.Duration` itself must declare `int64 seconds` and `int32 nanos`. This one declares `string seconds` (draft -01 § Well-Known Type Shapes). |

Each fixture above also has an `imports-` variant with the same class.

## Accepted (controls)

These rows stop a port from passing the corpus by refusing everything that
carries an annotation.

| Fixture | What it pins |
|---|---|
| `conformant-closure.proto` | A closure three files deep that follows every rule: it imports `pxf/annotations.proto` (and through it `descriptor.proto`), `pxf/bignum.proto`, a Timestamp, and `conformant-dependency.proto`. The dependency has a keyed list, a oneof with one default member, and a message the bound one never references but which is conformant. Checking every file of the closure must find nothing. |
| `default-admitted.proto` | `pxf.default` on every placement § Default Placement admits: all fifteen scalar types, a proto3 `optional`, an enum by value name and by value number, Timestamp, Duration, the nine wrappers, `pxf.BigInt`, `pxf.Decimal`, `pxf.BigFloat`, and one member of a oneof. |
| `default-literal-unparseable.proto` | `"abc"` as the default of an `int32`. § Default Placement says a literal that does not parse "is a decode-time error raised where the default is applied, not a bind-time rejection", so binding succeeds. Its document sets the field, so the default is never applied and the row accepts. It has no `empty.pxf` row: whether an empty document then fails belongs to decoding, not to this corpus. |
| `group-admitted.proto` | proto2, with a group whose own `string` field carries `pxf.default`, which § Default Placement admits. The `default-on-group` rows are the only proto2 schemas and the only groups in the corpus, so without this row a port that cannot load either passes them by failing to load. |
| `required-false-with-default.proto` | `pxf.required = false` next to `pxf.default`: "requires nothing and does not conflict" (§ Required and Default). |
| `reserved-name-case.proto` | `NULL`, `True` and `FALSE` as field, oneof and enum-value names. The check is case-sensitive, so these are ordinary identifiers (§ Schema Constraints). |
| `wkt-shape-admitted.proto` | `google.protobuf.Duration` redeclared with its own shape, `int64 seconds` and `int32 nanos`: "A schema may declare a message with one of these names itself" (§ Well-Known Type Shapes). The `wkt-shape` rows are the only schemas in package `google.protobuf`, so without this row a port that cannot load a redeclared well-known type passes them by failing to load. |

## Out of scope

The oneof rule that says a member's default MUST NOT be applied over a
present sibling (§ Oneof Members, first bullet) is a rule about decoding,
not binding. A port that breaks it still binds the schema and then decodes
to different bytes, so it belongs in a byte-equivalence check rather than
this one. The ports fixed it under trendvidia/protowire-rust#24,
trendvidia/protowire-java#53 and trendvidia/protowire-typescript#31.
