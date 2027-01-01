// SPDX-License-Identifier: MIT
// Copyright (c) 2026 TrendVidia, LLC.

package main

import (
	"bufio"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/reflect/protodesc"
	"google.golang.org/protobuf/reflect/protoreflect"
	"google.golang.org/protobuf/reflect/protoregistry"
	"google.golang.org/protobuf/types/descriptorpb"

	"github.com/trendvidia/protocompile"
	"github.com/trendvidia/protocompile/reporter"
	"github.com/trendvidia/protowire-go/encoding/pxf"
)

// testdata/bind-time/ holds the schemas a PXF tool MUST NOT bind (#231), each
// run by scripts/cross_security_check.sh against every port. These tests hold
// the corpus to what its README says: every row's verdict is the reference's
// (protowire-go), a rejection is a bind-time one and not something the
// document did, and every .binpb is the one its .proto compiles to.

const bindTimeDir = testdataRoot + "/bind-time"

type bindTimeRow struct {
	File       string   `json:"file"`
	Format     string   `json:"format"`
	Schema     string   `json:"schema"`
	Proto      string   `json:"proto"`
	Expect     string   `json:"expect"`
	Class      string   `json:"class"`
	Reason     string   `json:"reason"`
	Skip       []string `json:"skip"`
	SkipReason string   `json:"skip_reason"`
}

func (r bindTimeRow) name() string { return r.Proto + "/" + r.File }

// closure reports whether the row binds an importer whose only link to the
// offending schema is the import (draft -01 § Scope of Bind-Time Checks).
func (r bindTimeRow) closure() bool { return strings.HasPrefix(r.Proto, "imports-") }

// bindTimeKinds is the Violation kind protowire-go reports for each error
// class of the corpus README. A row whose class is missing here fails, so a
// new class is mapped when it is added.
var bindTimeKinds = map[string]pxf.ViolationKind{
	"default-on-repeated":      pxf.ViolationDefaultOption,
	"default-on-map":           pxf.ViolationDefaultOption,
	"default-on-group":         pxf.ViolationDefaultOption,
	"default-on-message":       pxf.ViolationDefaultOption,
	"two-defaults-in-oneof":    pxf.ViolationDefaultOption,
	"required-on-oneof-member": pxf.ViolationRequiredOption,
	"required-and-default":     pxf.ViolationRequiredOption,
	"key-not-repeated-message": pxf.ViolationKeyOption,
	"key-not-string-field":     pxf.ViolationKeyOption,
	"key-unknown-field":        pxf.ViolationKeyOption,
	"reserved-field-name":      pxf.ViolationField,
	"reserved-oneof":           pxf.ViolationOneof,
	"reserved-enum-value":      pxf.ViolationEnumValue,
	"wkt-shape":                pxf.ViolationWellKnownShape,
}

func readBindTimeManifest(t *testing.T) []bindTimeRow {
	t.Helper()
	f, err := os.Open(filepath.Join(bindTimeDir, "MANIFEST.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	var rows []bindTimeRow
	sc := bufio.NewScanner(f)
	for n := 1; sc.Scan(); n++ {
		dec := json.NewDecoder(strings.NewReader(sc.Text()))
		dec.DisallowUnknownFields()
		var r bindTimeRow
		if err := dec.Decode(&r); err != nil {
			t.Fatalf("MANIFEST.jsonl:%d: %v", n, err)
		}
		rows = append(rows, r)
	}
	if err := sc.Err(); err != nil {
		t.Fatal(err)
	}
	if len(rows) == 0 {
		t.Fatal("MANIFEST.jsonl has no rows")
	}
	return rows
}

// loadBindTimeSchema binds the row's schema from the .binpb beside its
// .proto, as the ports without a runtime compiler do.
func loadBindTimeSchema(t *testing.T, r bindTimeRow) protoreflect.MessageDescriptor {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(bindTimeDir, strings.TrimSuffix(r.Proto, ".proto")+".binpb"))
	if err != nil {
		t.Fatal(err)
	}
	var fds descriptorpb.FileDescriptorSet
	if err := proto.Unmarshal(raw, &fds); err != nil {
		t.Fatal(err)
	}
	files, err := protodesc.NewFiles(&fds)
	if err != nil {
		t.Fatal(err)
	}
	d, err := files.FindDescriptorByName(protoreflect.FullName(r.Schema))
	if err != nil {
		t.Fatalf("%s: %v", r.Proto, err)
	}
	md, ok := d.(protoreflect.MessageDescriptor)
	if !ok {
		t.Fatalf("%s names a %T, not a message", r.Schema, d)
	}
	if got := md.ParentFile().Path(); got != r.Proto {
		t.Fatalf("%s is declared in %s, not in the row's proto %s", r.Schema, got, r.Proto)
	}
	return md
}

// TestBindTime_Corpus checks every row's verdict against the reference.
// A rejected row must be rejected for the class it names, by a violation
// attributed to the file that declares the offending element, and the same
// document must decode once the bind-time checks are skipped: otherwise the
// row would pass in a port that lacks the check, for some other reason.
func TestBindTime_Corpus(t *testing.T) {
	for _, r := range readBindTimeManifest(t) {
		t.Run(r.name(), func(t *testing.T) {
			if r.Format != "pxf" {
				t.Fatalf("format %q: this corpus is bound through pxf", r.Format)
			}
			md := loadBindTimeSchema(t, r)
			doc, err := os.ReadFile(filepath.Join(bindTimeDir, r.File))
			if err != nil {
				t.Fatal(err)
			}
			vs := pxf.ValidateDescriptor(md)
			_, decodeErr := pxf.UnmarshalDescriptor(doc, md)
			_, _, fullErr := pxf.UnmarshalFullDescriptor(doc, md)

			switch r.Expect {
			case "accept":
				if r.Class != "control" {
					t.Errorf("an accept row's class is %q, want control", r.Class)
				}
				for _, v := range vs {
					t.Errorf("violation: %s", v)
				}
				if decodeErr != nil {
					t.Errorf("UnmarshalDescriptor: %v", decodeErr)
				}
				if fullErr != nil {
					t.Errorf("UnmarshalFullDescriptor: %v", fullErr)
				}
			case "reject":
				want, ok := bindTimeKinds[r.Class]
				if !ok {
					t.Fatalf("class %q has no entry in bindTimeKinds", r.Class)
				}
				// The file that declares the offending element: the row's
				// own for a direct row, the imported one for a closure row.
				declaring := strings.TrimPrefix(r.Proto, "imports-")
				if !slices.ContainsFunc(vs, func(v pxf.Violation) bool {
					return v.Kind == want && v.File == declaring
				}) {
					t.Errorf("no %s violation in %s; got %v", want, declaring, vs)
				}
				for _, v := range vs {
					if v.File != declaring {
						t.Errorf("violation attributed to %s, want %s: %s", v.File, declaring, v)
					}
				}
				if decodeErr == nil {
					t.Error("UnmarshalDescriptor decoded a schema that must not bind")
				}
				if fullErr == nil {
					t.Error("UnmarshalFullDescriptor decoded a schema that must not bind")
				}
				skip := pxf.UnmarshalOptions{SkipValidate: true}
				if _, err := skip.UnmarshalDescriptor(doc, md); err != nil {
					t.Errorf("with the bind-time checks skipped the document still fails, so the row does not isolate them: %v", err)
				}
			default:
				t.Fatalf("expect %q", r.Expect)
			}
		})
	}
}

// TestBindTime_ValidateCommand runs `pxf validate` on every row: the CLI is
// a tool that binds descriptors for PXF use, and it compiles the .proto
// itself rather than reading the .binpb.
func TestBindTime_ValidateCommand(t *testing.T) {
	rows := readBindTimeManifest(t)
	// -p resolves a schema's imports from the working directory, and the
	// closure variants import their neighbours by bare name.
	t.Chdir(bindTimeDir)
	for _, r := range rows {
		t.Run(r.name(), func(t *testing.T) {
			_, err := runCLI(t, "validate", "-p", r.Proto, "-m", r.Schema, r.File)
			switch {
			case r.Expect == "accept" && err != nil:
				t.Errorf("validate refused a schema that binds: %v", err)
			case r.Expect == "reject" && err == nil:
				t.Error("validate accepted a schema that must not bind")
			}
		})
	}
}

// TestBindTime_ManifestCoversCorpus keeps the corpus and its manifest in
// step: every file a row names exists, every schema and document on disk
// is used, and each rejected schema carries the four rows the README
// promises.
func TestBindTime_ManifestCoversCorpus(t *testing.T) {
	rows := readBindTimeManifest(t)
	usedProto := map[string]bool{}
	usedDoc := map[string]bool{}
	rowsOf := map[string][]bindTimeRow{}
	for _, r := range rows {
		for _, p := range []string{r.File, r.Proto, strings.TrimSuffix(r.Proto, ".proto") + ".binpb"} {
			if _, err := os.Stat(filepath.Join(bindTimeDir, p)); err != nil {
				t.Errorf("%s: %v", r.name(), err)
			}
		}
		usedProto[r.Proto] = true
		usedDoc[r.File] = true
		rowsOf[r.Proto] = append(rowsOf[r.Proto], r)
	}

	protos, _ := filepath.Glob(filepath.Join(bindTimeDir, "*.proto"))
	for _, p := range protos {
		name := filepath.Base(p)
		// conformant-closure.proto imports this one; nothing binds it directly.
		if name == "conformant-dependency.proto" {
			continue
		}
		if !usedProto[name] {
			t.Errorf("%s: no manifest row binds it", name)
		}
	}
	binpbs, _ := filepath.Glob(filepath.Join(bindTimeDir, "*.binpb"))
	for _, b := range binpbs {
		if !usedProto[strings.TrimSuffix(filepath.Base(b), ".binpb")+".proto"] {
			t.Errorf("%s: no manifest row binds its .proto", filepath.Base(b))
		}
	}
	docs, _ := filepath.Glob(filepath.Join(bindTimeDir, "pxf", "*.pxf"))
	for _, d := range docs {
		if !usedDoc["pxf/"+filepath.Base(d)] {
			t.Errorf("pxf/%s: no manifest row reads it", filepath.Base(d))
		}
	}

	for proto, rs := range rowsOf {
		if rs[0].Expect != "reject" || strings.HasPrefix(proto, "imports-") {
			continue
		}
		stem := strings.TrimSuffix(proto, ".proto")
		want := []string{
			proto + "/pxf/empty.pxf",
			proto + "/pxf/" + stem + ".pxf",
			"imports-" + proto + "/pxf/empty.pxf",
			"imports-" + proto + "/pxf/imports.pxf",
		}
		var got []string
		for _, r := range append(slices.Clone(rs), rowsOf["imports-"+proto]...) {
			if r.Expect != "reject" || r.Class != rs[0].Class {
				t.Errorf("%s: expect %s class %s, want reject class %s", r.name(), r.Expect, r.Class, rs[0].Class)
			}
			got = append(got, r.name())
		}
		slices.Sort(got)
		slices.Sort(want)
		if !slices.Equal(got, want) {
			t.Errorf("%s: rows %v, want %v", proto, got, want)
		}
	}
}

// bindTimePortRepos is the repository of each port scripts/cross_security_check.sh
// runs. java-lite has none of its own: it is built from protowire-java.
var bindTimePortRepos = map[string]string{
	"go": "protowire-go", "cpp": "protowire-cpp", "ts": "protowire-typescript",
	"java": "protowire-java", "java-lite": "protowire-java", "rust": "protowire-rust",
	"swift": "protowire-swift", "dart": "protowire-dart", "csharp": "protowire-csharp",
	"python": "protowire-python",
}

// TestBindTime_SkipsSayWhy holds every skipped port to a stated cause: an
// issue in its repository named after "skipped until" in the reason, for a
// gap the port is to close, or a skip_reason starting "<port>:", for a
// property of the port. A skip with neither is a failing row nobody is
// tracking.
func TestBindTime_SkipsSayWhy(t *testing.T) {
	for _, r := range readBindTimeManifest(t) {
		_, until, _ := strings.Cut(r.Reason, "skipped until ")
		for _, port := range r.Skip {
			repo, ok := bindTimePortRepos[port]
			switch {
			case !ok:
				t.Errorf("%s: skips %q, which the harness does not run", r.name(), port)
			case strings.HasPrefix(r.SkipReason, port+": "):
			case !strings.Contains(until, "trendvidia/"+repo+"#"):
				t.Errorf("%s: skips %s without naming a trendvidia/%s issue after \"skipped until\" or a skip_reason for it", r.name(), port, repo)
			}
		}
		if r.SkipReason != "" {
			port, _, _ := strings.Cut(r.SkipReason, ":")
			if !slices.Contains(r.Skip, port) {
				t.Errorf("%s: skip_reason is for %q, which the row does not skip", r.name(), port)
			}
		}
	}
}

// TestBindTime_DescriptorSetsMatchSources fails when a .binpb is stale:
// when its .proto, or a pxf/ schema it imports, changed and generate.py was
// not rerun. The sets are built by protoc; this rebuilds each with
// protocompile, which needs no protoc on the runner, and compares every
// file but the google/protobuf/ ones, which are whatever the compiler at
// hand bundles.
func TestBindTime_DescriptorSetsMatchSources(t *testing.T) {
	binpbs, err := filepath.Glob(filepath.Join(bindTimeDir, "*.binpb"))
	if err != nil || len(binpbs) == 0 {
		t.Fatalf("no descriptor sets under %s (%v)", bindTimeDir, err)
	}
	for _, bp := range binpbs {
		src := strings.TrimSuffix(filepath.Base(bp), ".binpb") + ".proto"
		t.Run(src, func(t *testing.T) {
			got := compileBindTimeSource(t, src)
			raw, err := os.ReadFile(bp)
			if err != nil {
				t.Fatal(err)
			}
			var fds descriptorpb.FileDescriptorSet
			if err := proto.Unmarshal(raw, &fds); err != nil {
				t.Fatal(err)
			}
			var names []string
			for _, want := range fds.File {
				name := want.GetName()
				if strings.HasPrefix(name, "google/protobuf/") {
					continue
				}
				names = append(names, name)
				g, ok := got[name]
				if !ok {
					t.Errorf("%s: in the .binpb, not in what %s compiles to", name, src)
					continue
				}
				if !proto.Equal(canonicalFile(t, g), canonicalFile(t, want)) {
					t.Errorf("%s differs from its source; rerun testdata/bind-time/generate.py", name)
				}
			}
			for name := range got {
				if !strings.HasPrefix(name, "google/protobuf/") && !slices.Contains(names, name) {
					t.Errorf("%s: %s imports it, the .binpb lacks it", name, src)
				}
			}
		})
	}
}

// compileBindTimeSource compiles src and returns every file of its closure.
// protocompile refuses required-and-default.proto at compile time, as a
// compiler may (the rule is a bind-time one either way), so that one
// diagnostic is reported and compilation goes on; any other fails the test.
func compileBindTimeSource(t *testing.T, src string) map[string]*descriptorpb.FileDescriptorProto {
	t.Helper()
	rep := reporter.NewReporter(func(e reporter.ErrorWithPos) error {
		if strings.Contains(e.Error(), "`required` and `default` on one field") &&
			strings.HasSuffix(src, "required-and-default.proto") {
			return nil
		}
		return e
	}, nil)
	comp := protocompile.Compiler{
		Resolver: protocompile.WithStandardImports(&protocompile.SourceResolver{
			ImportPaths: []string{bindTimeDir, filepath.Join(testdataRoot, "..", "proto")},
		}),
		Reporter: rep,
	}
	res, err := comp.Compile(context.Background(), src)
	if len(res) == 0 {
		t.Fatalf("compile %s: %v", src, err)
	}
	out := map[string]*descriptorpb.FileDescriptorProto{}
	var walk func(fd protoreflect.FileDescriptor)
	walk = func(fd protoreflect.FileDescriptor) {
		if _, seen := out[fd.Path()]; seen {
			return
		}
		out[fd.Path()] = protodesc.ToFileDescriptorProto(fd)
		for i := 0; i < fd.Imports().Len(); i++ {
			walk(fd.Imports().Get(i).FileDescriptor)
		}
	}
	for _, fd := range res {
		walk(fd)
	}
	return out
}

// canonicalFile drops source info and reparses f with the linked extension
// types, so an annotation compares the same whether it arrived as a known
// extension (protoc's set, read here) or as unknown bytes (protocompile's
// descriptor, whose options were never reparsed).
func canonicalFile(t *testing.T, f *descriptorpb.FileDescriptorProto) *descriptorpb.FileDescriptorProto {
	t.Helper()
	c := proto.Clone(f).(*descriptorpb.FileDescriptorProto)
	c.SourceCodeInfo = nil
	raw, err := proto.MarshalOptions{Deterministic: true}.Marshal(c)
	if err != nil {
		t.Fatal(err)
	}
	out := new(descriptorpb.FileDescriptorProto)
	if err := (proto.UnmarshalOptions{Resolver: protoregistry.GlobalTypes}).Unmarshal(raw, out); err != nil {
		t.Fatal(err)
	}
	return out
}
