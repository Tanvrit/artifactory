"""Synthetic ZIP and ELF tests. Never contacts Play or changes release artifacts."""

import hashlib
import json
from pathlib import Path
import runpy
import struct
import subprocess
import sys
import tempfile
import unittest
import warnings
from zipfile import ZIP_DEFLATED, ZipFile
import zlib


SCRIPT = Path(__file__).with_name("verify-android-native-debug-symbols.py").resolve()
VERIFIER = runpy.run_path(SCRIPT)
PREFIX = VERIFIER["METADATA_PATH"]
CHECK = VERIFIER["verify_bundle"]
VERIFICATION_ERROR = VERIFIER["VerificationError"]
BUILD_ID = bytes.fromhex("0123456789abcdef1122334455667788")


def elf(abi="arm64-v8a", identifier=BUILD_ID, symbols=None, dwarf=False, compressed=False):
    elf_class, machine = VERIFIER["ABI_ELF"][abi]
    is_64_bit = elf_class == 2
    ident = b"\x7fELF" + bytes((elf_class, 1, 1)) + b"\0" * 9
    header = struct.Struct("<HHIQQQIHHHHHH" if is_64_bit else "<HHIIIIIHHHHHH")
    section = struct.Struct("<IIQQQQIIQQ" if is_64_bit else "<IIIIIIIIII")
    symbol = struct.Struct("<IBBHQQ" if is_64_bit else "<IIIBBH")
    header_size = len(ident) + header.size
    definitions = [
        (b"", 0, 0, b"", 0, 0),
        (b".text", 1, 6, b"\x00" * 16, 0, 0),
    ]
    if identifier is not None:
        note = struct.pack("<III", 4, len(identifier), 3) + b"GNU\0" + identifier
        note += b"\0" * ((-len(note)) % 4)
        definitions.append((b".note.gnu.build-id", 7, 2, note, 0, 0))
    if symbols:
        string_index = len(definitions)
        definitions.append((b".strtab", 3, 0, b"\0work\0", 0, 0))
        entry = (1, 0x12, 0, 1, 0, 16) if is_64_bit else (1, 0, 16, 0x12, 0, 1)
        if symbols == "undefined":
            entry = (1, 0x12, 0, 0, 0, 16) if is_64_bit else (1, 0, 16, 0x12, 0, 0)
        if symbols == "dynamic":
            name, kind = b".dynsym", 11
        else:
            name, kind = b".symtab", 2
        definitions.append((name, kind, 0, b"\0" * symbol.size + symbol.pack(*entry), string_index, symbol.size))
    if dwarf:
        unit = struct.pack("<HBBI", 5, 1, 8 if is_64_bit else 4, 0) + b"\x01\0"
        info = struct.pack("<I", len(unit)) + unit
        if compressed:
            packing = struct.pack("<IIQQ", 1, 0, len(info), 1) if is_64_bit else struct.pack("<III", 1, len(info), 1)
            info = packing + zlib.compress(info)
        definitions.append((b".debug_info", 1, 0x800 if compressed else 0, info, 0, 0))
        definitions.append((b".debug_abbrev", 1, 0, b"\x01\x11\x00\x00\x00\x00", 0, 0))
    name_offsets = {}
    names = b""
    for name, *_ in definitions + [(b".shstrtab",)]:
        name_offsets[name] = len(names)
        names += name + b"\0"
    definitions.append((b".shstrtab", 3, 0, names, 0, 0))
    contents = bytearray()
    sections = bytearray()
    for name, kind, flags, data, link, entry_size in definitions:
        start = header_size + len(contents) if name else 0
        contents.extend(data)
        sections.extend(section.pack(name_offsets[name], kind, flags, 0, start, len(data), link, 0, 1, entry_size))
    encoded = header.pack(3, machine, 1, 0, 0, header_size + len(contents), 0, header_size,
                          0, 0, section.size, len(definitions), len(definitions) - 1)
    return ident + encoded + contents + sections


def elf_with_program_note():
    """ELF64 shared libraries may ship without a section header table."""
    ident = b"\x7fELF\x02\x01\x01" + b"\0" * 9
    note = struct.pack("<III", 4, len(BUILD_ID), 3) + b"GNU\0" + BUILD_ID
    header = struct.pack("<HHIQQQIHHHHHH", 3, 183, 1, 0, 64, 0, 0, 64, 56, 1, 0, 0, 0)
    program = struct.pack("<IIQQQQQQ", 4, 4, 120, 0, 0, len(note), len(note), 4)
    return ident + header + program + note


class NativeDebugMetadataTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bundle = Path(self.directory.name) / "test.aab"

    def vendor_sidecar(self, entries, *libraries):
        path = self.bundle.with_name("vendor.zip")
        self.write_zip(path, entries)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return VERIFIER["VendorSidecar"](path, digest, frozenset(libraries), self.bundle.with_name("combined.zip"))

    def write_bundle(self, *entries):
        self.write_zip(self.bundle, entries)

    @staticmethod
    def write_zip(path, entries):
        with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                for name, contents in entries:
                    archive.writestr(name, contents)

    def test_java_only_bundle_needs_no_symbols(self):
        self.write_bundle(("base/dex/classes.dex", b"native-free"))
        report = CHECK(self.bundle, set())
        self.assertEqual(report["status"], "no-native-code")
        self.assertEqual(report["bundleSha256"], hashlib.sha256(self.bundle.read_bytes()).hexdigest())

    def test_associates_static_symbols_for_all_four_abis(self):
        entries = []
        for abi in VERIFIER["ABI_ELF"]:
            entries.extend(((f"base/lib/{abi}/libtest.so", elf(abi)),
                            (f"{PREFIX}/{abi}/libtest.so.sym", elf(abi, symbols="static"))))
        self.write_bundle(*entries)
        report = CHECK(self.bundle, {"libtest.so"})
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["coveredLibraryCount"], 4)
        self.assertFalse(report["requiredLibrariesWithoutSymbols"])
        self.assertTrue(all(item["symbols"]["staticSymbols"] for item in report["libraries"]))

    def test_dwarf_can_cover_runtime_without_a_section_table(self):
        self.write_bundle(("feature/lib/arm64-v8a/libtest.so", elf_with_program_note()),
                          (f"{PREFIX}/arm64-v8a/libtest.so.dbg", elf(dwarf=True, compressed=True)))
        report = CHECK(self.bundle, set())
        self.assertEqual(report["status"], "complete")
        self.assertTrue(report["libraries"][0]["symbols"]["dwarf"])
        self.assertFalse(report["libraries"][0]["symbols"]["staticSymbols"])

    def test_partial_coverage_is_reported_without_guessing_native_ownership(self):
        self.write_bundle(("base/lib/arm64-v8a/libtest.so", elf()),
                          ("feature/lib/arm64-v8a/libunknown.so", elf()),
                          (f"{PREFIX}/arm64-v8a/libtest.so.sym", elf(symbols="static")))
        report = CHECK(self.bundle, set())
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["missingLibraryCount"], 1)
        self.assertIsNone(report["libraries"][1]["symbols"])
        self.assertFalse(report["libraries"][1]["required"])

    def test_required_library_is_gated_per_abi_and_for_absent_names(self):
        self.write_bundle(("base/lib/arm64-v8a/libtest.so", elf()),
                          ("base/lib/x86_64/libtest.so", elf("x86_64")),
                          (f"{PREFIX}/arm64-v8a/libtest.so.sym", elf(symbols="static")))
        receipt = self.bundle.with_name("report.json")
        process = subprocess.run([sys.executable, str(SCRIPT), "--bundle", str(self.bundle),
                                  "--require-library", "libtest.so", "--require-library", "libabsent.so",
                                  "--report", str(receipt)], text=True, capture_output=True, check=False)
        self.assertEqual(process.returncode, 1)
        report = json.loads(receipt.read_text())
        self.assertEqual(report["requiredLibrariesAbsent"], ["libabsent.so"])
        self.assertEqual(report["requiredLibrariesWithoutSymbols"], ["base/x86_64/libtest.so"])

    def test_all_missing_is_success_only_as_report_mode(self):
        self.write_bundle(("base/lib/arm64-v8a/libtest.so", elf()))
        process = subprocess.run([sys.executable, str(SCRIPT), "--bundle", str(self.bundle)],
                                 text=True, capture_output=True, check=False)
        self.assertEqual(process.returncode, 0)
        self.assertIn("symbols-missing (0/1", process.stdout)
        self.assertIn("may still trigger", process.stderr)

    def test_rejects_copied_stripped_libraries_and_non_symbol_tables(self):
        for kind in (None, "dynamic", "undefined"):
            with self.subTest(symbols=kind):
                self.write_bundle(("base/lib/arm64-v8a/libtest.so", elf()),
                                  (f"{PREFIX}/arm64-v8a/libtest.so.sym", elf(symbols=kind)))
                with self.assertRaisesRegex(VERIFICATION_ERROR, "no usable static symbols or DWARF"):
                    CHECK(self.bundle, set())

    def test_rejects_wrong_build_id_or_abi(self):
        for contents, problem in ((elf(identifier=b"other", symbols="static"), "build ID mismatch"),
                                  (elf("x86_64", symbols="static"), "does not match the Android ABI")):
            with self.subTest(problem=problem):
                self.write_bundle(("base/lib/arm64-v8a/libtest.so", elf()),
                                  (f"{PREFIX}/arm64-v8a/libtest.so.sym", contents))
                with self.assertRaisesRegex(VERIFICATION_ERROR, problem):
                    CHECK(self.bundle, set())

    def test_reports_uncovered_runtime_without_a_build_id_and_rejects_any_attachment(self):
        library = ("base/lib/arm64-v8a/libtest.so", elf(identifier=None))
        self.write_bundle(library)
        report = CHECK(self.bundle, {"libtest.so"})
        self.assertEqual(report["status"], "symbols-missing")
        self.assertIsNone(report["libraries"][0]["buildId"])
        self.assertEqual(report["requiredLibrariesWithoutSymbols"], ["base/arm64-v8a/libtest.so"])

        self.write_bundle(library, (f"{PREFIX}/arm64-v8a/libtest.so.sym", elf(symbols="static")))
        with self.assertRaisesRegex(VERIFICATION_ERROR, "without a runtime GNU build ID"):
            CHECK(self.bundle, set())
        self.write_bundle((library[0], elf()),
                          (f"{PREFIX}/arm64-v8a/libtest.so.sym", elf(identifier=None, symbols="static")))
        with self.assertRaisesRegex(VERIFICATION_ERROR, "metadata ELF has no GNU build ID"):
            CHECK(self.bundle, set())

    def test_rejects_runtime_library_with_invalid_build_id(self):
        for identifier in (b"", b"\0" * 16):
            with self.subTest(build_id=identifier):
                self.write_bundle(("base/lib/arm64-v8a/libtest.so", elf(identifier=identifier)))
                with self.assertRaisesRegex(VERIFICATION_ERROR, "build ID is invalid"):
                    CHECK(self.bundle, set())

    def test_rejects_mismatched_symbols_when_two_modules_package_the_same_name(self):
        self.write_bundle(("base/lib/arm64-v8a/libtest.so", elf()),
                          ("feature/lib/arm64-v8a/libtest.so", elf(identifier=b"other")),
                          (f"{PREFIX}/arm64-v8a/libtest.so.sym", elf(symbols="static")))
        with self.assertRaisesRegex(VERIFICATION_ERROR, "build ID mismatch for feature"):
            CHECK(self.bundle, set())

    def test_rejects_orphan_duplicate_and_unsafe_entries(self):
        library = ("base/lib/arm64-v8a/libtest.so", elf())
        symbol = (f"{PREFIX}/arm64-v8a/libtest.so.sym", elf(symbols="static"))
        cases = [
            ((symbol,), "orphaned"),
            ((library, library), "duplicate Android native library"),
            ((library, symbol, symbol), "duplicate native debug metadata"),
            ((library, symbol, (f"{PREFIX}/arm64-v8a/libtest.so.dbg", elf(dwarf=True))), "duplicate native debug metadata"),
            ((("base/lib/strange/libtest.so", elf()),), "unrecognized Android native library"),
            ((library, (f"{PREFIX}/../arm64-v8a/libtest.so.sym", elf())), "unrecognized Android native debug metadata"),
        ]
        for entries, problem in cases:
            with self.subTest(problem=problem):
                self.write_bundle(*entries)
                with self.assertRaisesRegex(VERIFICATION_ERROR, problem):
                    CHECK(self.bundle, set())

    def test_combines_mixed_embedded_formats_with_exact_supplier_symbols(self):
        static = elf(symbols="static")
        dwarf = elf(dwarf=True, compressed=True)
        self.write_bundle(("base/lib/arm64-v8a/libstatic.so", elf()),
                          ("base/lib/arm64-v8a/libdwarf.so", elf()),
                          ("base/lib/arm64-v8a/libsupplier.so", elf()),
                          ("base/lib/x86_64/libsupplier.so", elf("x86_64")),
                          ("base/lib/arm64-v8a/libunknown.so", elf()),
                          (f"{PREFIX}/arm64-v8a/libstatic.so.sym", static),
                          (f"{PREFIX}/arm64-v8a/libdwarf.so.dbg", dwarf))
        vendor = self.vendor_sidecar((("arm64-v8a/libsupplier.so", static),
                                      ("x86_64/libsupplier.so", elf("x86_64", symbols="static"))), "libsupplier.so")
        report = CHECK(self.bundle, {"libstatic.so"}, vendor)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["coveredLibraryCount"], 4)
        self.assertEqual(report["embeddedMetadataCount"], 2)
        self.assertEqual(report["vendorSidecar"]["coveredLibraryCount"], 2)
        self.assertEqual(report["vendorSidecar"]["bundleSha256"], report["bundleSha256"])
        self.assertEqual(report["vendorSidecar"]["playSymbolsSha256"], hashlib.sha256(vendor.output.read_bytes()).hexdigest())
        self.assertEqual(report["vendorSidecar"]["playSymbolsSize"], vendor.output.stat().st_size)
        self.assertEqual({row["symbols"].get("source") for row in report["libraries"] if row["symbols"]}, {None, "vendor-sidecar"})
        with ZipFile(vendor.output) as combined:
            self.assertIsNone(combined.testzip())
            self.assertEqual(combined.namelist(), ["arm64-v8a/libdwarf.so", "arm64-v8a/libstatic.so",
                                                  "arm64-v8a/libsupplier.so", "x86_64/libsupplier.so"])
            self.assertEqual(combined.read("arm64-v8a/libdwarf.so"), dwarf)
            self.assertEqual(combined.read("arm64-v8a/libstatic.so"), static)
            self.assertEqual(combined.read("arm64-v8a/libsupplier.so"), static)
        with self.assertRaises(FileExistsError):
            CHECK(self.bundle, set(), vendor)
        self.assertEqual(hashlib.sha256(vendor.output.read_bytes()).hexdigest(), report["vendorSidecar"]["playSymbolsSha256"])

    def test_vendor_sidecar_rejects_stale_pin_and_leaves_no_output(self):
        self.write_bundle(("base/lib/arm64-v8a/libsupplier.so", elf()))
        vendor = self.vendor_sidecar((("arm64-v8a/libsupplier.so", elf(symbols="static")),), "libsupplier.so")
        stale = VERIFIER["VendorSidecar"](vendor.path, "0" * 64, vendor.libraries, vendor.output)
        with self.assertRaisesRegex(VERIFICATION_ERROR, "SHA-256"):
            CHECK(self.bundle, set(), stale)
        self.assertFalse(vendor.output.exists())

    def test_vendor_sidecar_rejects_incomplete_extra_duplicate_and_unsafe_entries(self):
        static = ("arm64-v8a/libsupplier.so", elf(symbols="static"))
        x86 = ("x86_64/libsupplier.so", elf("x86_64", symbols="static"))
        self.write_bundle(("base/lib/arm64-v8a/libsupplier.so", elf()),
                          ("base/lib/x86_64/libsupplier.so", elf("x86_64")))
        for entries, problem in [((static,), "omits 1"), ((static, x86, static), "duplicate"),
                                 ((static, x86, ("x86/libsupplier.so", elf("x86"))), "unexpected"),
                                 ((static, x86, ("../arm64-v8a/libsupplier.so", elf())), "only ABI/library.so")]:
            with self.subTest(problem=problem):
                vendor = self.vendor_sidecar(entries, "libsupplier.so")
                with self.assertRaisesRegex(VERIFICATION_ERROR, problem):
                    CHECK(self.bundle, set(), vendor)
                self.assertFalse(vendor.output.exists())
        vendor = self.vendor_sidecar((static, x86), "libsupplier.so", "libnotpresent.so")
        with self.assertRaisesRegex(VERIFICATION_ERROR, "absent from the signed bundle"):
            CHECK(self.bundle, set(), vendor)

    def test_vendor_sidecar_rejects_bad_runtime_matches_or_unusable_payloads(self):
        entries = (("base/lib/arm64-v8a/libsupplier.so", elf()),)
        for runtime, payload, problem in [
            (entries, elf(identifier=b"another build", symbols="static"), "build ID mismatch"),
            (entries, elf("x86_64", symbols="static"), "does not match the Android ABI"),
            (entries, elf(symbols="dynamic"), "no usable static symbols or DWARF"),
            (entries, elf(identifier=None, symbols="static"), "ELF has no GNU build ID"),
            (((entries[0][0], elf(identifier=None)),), elf(symbols="static"), "without a runtime GNU build ID"),
            (entries + (("different/lib/arm64-v8a/libsupplier.so", elf(identifier=b"other")),),
             elf(symbols="static"), "build ID mismatch for different"),
        ]:
            with self.subTest(problem=problem):
                self.write_bundle(*runtime)
                vendor = self.vendor_sidecar((("arm64-v8a/libsupplier.so", payload),), "libsupplier.so")
                with self.assertRaisesRegex(VERIFICATION_ERROR, problem):
                    CHECK(self.bundle, set(), vendor)
                self.assertFalse(vendor.output.exists())

    def test_vendor_sidecar_cannot_replace_embedded_or_cover_missing_owned_libraries(self):
        runtime = ("base/lib/arm64-v8a/libsupplier.so", elf())
        static = elf(symbols="static")
        vendor = self.vendor_sidecar((("arm64-v8a/libsupplier.so", static),), "libsupplier.so")
        self.write_bundle(runtime, (f"{PREFIX}/arm64-v8a/libsupplier.so.sym", static))
        with self.assertRaisesRegex(VERIFICATION_ERROR, "overlap embedded metadata"):
            CHECK(self.bundle, set(), vendor)
        self.write_bundle(runtime)
        with self.assertRaisesRegex(VERIFICATION_ERROR, "owned libraries need embedded metadata"):
            CHECK(self.bundle, {"libsupplier.so"}, vendor)
        self.assertFalse(vendor.output.exists())

    def test_vendor_cli_requires_all_four_options_and_a_receipt(self):
        result = subprocess.run([sys.executable, str(SCRIPT), "--bundle", str(self.bundle),
                                 "--vendor-sidecar", "vendor.zip"], text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("all vendor sidecar options and --report are required together", result.stderr)


if __name__ == "__main__":
    unittest.main()
