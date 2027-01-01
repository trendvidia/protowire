#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 TrendVidia, LLC.
"""Rebuild the FileDescriptorSet beside every .proto the bind-time manifest binds.

A port that cannot compile a .proto at run time reads <stem>.binpb beside the
--proto it is handed (as for testdata/adversarial/adversarial.binpb), so each
schema a MANIFEST.jsonl row names ships one, with its imports embedded: the
closure rows are about the imports. protoc compiles them, as it does
adversarial.binpb, because no protowire binding tool would: every reject row is
a schema they refuse.

    python3 testdata/bind-time/generate.py

Idempotent; run it after editing a .proto and commit both. cmd/pxf's
TestBindTime_DescriptorSetsMatchSources fails on a stale one.
"""

import json
import pathlib
import shutil
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
PROTO_ROOT = HERE.parent.parent / "proto"


def main() -> None:
    if not shutil.which("protoc"):
        sys.exit("protoc not on PATH")
    protos = set()
    with open(HERE / "MANIFEST.jsonl") as fh:
        for line in fh:
            if line.strip():
                protos.add(json.loads(line)["proto"])
    for proto in sorted(protos):
        out = HERE / (pathlib.Path(proto).stem + ".binpb")
        run = subprocess.run(
            [
                "protoc",
                f"-I{HERE}",
                f"-I{PROTO_ROOT}",
                "--include_imports",
                f"--descriptor_set_out={out}",
                proto,
            ],
            # The imports-*.proto files import a file they never use, which
            # is what they are for, and protoc warns about each one; its
            # output is shown only when it fails.
            capture_output=True,
            text=True,
        )
        if run.returncode != 0:
            sys.exit(f"protoc {proto} failed:\n{run.stderr}")
        print(f"  wrote {out.name} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
