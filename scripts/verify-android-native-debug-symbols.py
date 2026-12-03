#!/usr/bin/env python3
"""Verify per-library native debug metadata in the exact Android App Bundle."""

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import stat
import struct
import sys
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib


ABI_ELF = {
    "armeabi-v7a": (1, 40),
    "arm64-v8a": (2, 183),
    "x86": (1, 3),
    "x86_64": (2, 62),
}
LIBRARY = r"lib[A-Za-z0-9_.+-]{1,124}\.so"
MODULE = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"
RUNTIME_PATH = re.compile(rf"({MODULE})/lib/([^/]+)/({LIBRARY})")
METADATA_PATH = "BUNDLE-METADATA/com.android.tools.build.debugsymbols"
SYMBOL_PATH = re.compile(rf"([^/]+)/({LIBRARY})\.(sym|dbg)")
MAX_ZIP_ENTRIES = 50_000
MAX_NATIVE_ENTRIES = 1_024
MAX_NATIVE_MEMBER = 512 * 1024 * 1024
MAX_NATIVE_TOTAL = 4 * 1024 * 1024 * 1024
MAX_ELF_TABLE = 64 * 1024 * 1024
MAX_ELF_NOTE = 64 * 1024


class VerificationError(ValueError):
    """The bundle cannot be associated safely with the reported symbols."""


@dataclass(frozen=True)
class Section:
    name: int
    kind: int
    flags: int
    offset: int
    size: int
    link: int
    info: int
    entry_size: int


@dataclass(frozen=True)
class ElfEvidence:
    build_id: str | None
    static_symbols: bool
    dwarf: bool


def read_at(file, member_size, offset, size):
    if offset < 0 or size < 0 or offset + size > member_size:
        raise VerificationError("ELF data points outside the archive member")
    file.seek(offset)
    data = file.read(size)
    if len(data) != size:
        raise VerificationError("ELF data is truncated")
    return data


def read_segment(file, member_size, offset, size):
    if not 0 < size <= MAX_ELF_NOTE:
        raise VerificationError("ELF note size is invalid")
    return read_at(file, member_size, offset, size)


def gnu_build_ids(data, alignment=4):
    ids = set()
    offset = 0
    while offset + 12 <= len(data):
        name_size, desc_size, kind = struct.unpack_from("<III", data, offset)
        name_start = offset + 12
        desc_start = (name_start + name_size + alignment - 1) & -alignment
        offset = (desc_start + desc_size + alignment - 1) & -alignment
        if offset > len(data):
            raise VerificationError("ELF note is truncated")
        if kind == 3 and data[name_start:name_start + name_size] == b"GNU\0":
            desc = data[desc_start:desc_start + desc_size]
            if not 0 < desc_size <= 128 or not any(desc):
                raise VerificationError("ELF GNU build ID is invalid")
            ids.add(desc.hex())
    return ids


def inspect_elf(file, member_size, abi, inspect_symbols):
    ident = read_at(file, member_size, 0, 16)
    expected_class, expected_machine = ABI_ELF[abi]
    if ident[:4] != b"\x7fELF" or ident[4:7] != bytes((expected_class, 1, 1)):
        raise VerificationError("ELF class or byte order does not match the Android ABI")

    is_64_bit = expected_class == 2
    header = struct.Struct("<HHIQQQIHHHHHH" if is_64_bit else "<HHIIIIIHHHHHH")
    program_layout = struct.Struct("<IIQQQQQQ" if is_64_bit else "<IIIIIIII")
    section_layout = struct.Struct("<IIQQQQIIQQ" if is_64_bit else "<IIIIIIIIII")
    kind, machine, version, _, program_offset, section_offset, _, header_size, program_size, program_count, section_size, section_count, strings_index = header.unpack(
        read_at(file, member_size, 16, header.size)
    )
    if kind != 3 or machine != expected_machine or version != 1 or header_size != header.size + 16:
        raise VerificationError("ELF shared-library header does not match the Android ABI")

    def section_record(data):
        name, section_kind, flags, _, offset, size, link, info, _, entry_size = section_layout.unpack(data)
        return Section(name, section_kind, flags, offset, size, link, info, entry_size)

    sections = []
    if section_offset:
        if section_size != section_layout.size:
            raise VerificationError("ELF section table has an invalid entry size")
        section_zero = section_record(read_at(file, member_size, section_offset, section_size))
        section_count = section_count or section_zero.size
        if not 0 < section_count <= 65_536:
            raise VerificationError("ELF section table has an invalid entry count")
        if strings_index == 0xFFFF:
            strings_index = section_zero.link
        if program_count == 0xFFFF:
            program_count = section_zero.info
        table = read_at(file, member_size, section_offset, section_count * section_size)
        sections = [section_record(table[start:start + section_size]) for start in range(0, len(table), section_size)]
    elif section_count or strings_index:
        raise VerificationError("ELF section table is missing")

    named_sections = {}
    if strings_index:
        if strings_index >= len(sections):
            raise VerificationError("ELF section-name table index is invalid")
        strings = sections[strings_index]
        if strings.kind != 3 or not 0 < strings.size <= MAX_ELF_TABLE:
            raise VerificationError("ELF section-name table is invalid")
        names = read_at(file, member_size, strings.offset, strings.size)
        for section in sections:
            end = names.find(b"\0", section.name)
            if end < 0:
                raise VerificationError("ELF section name is out of bounds or unterminated")
            name = names[section.name:end]
            if name == b".note.gnu.build-id" and name in named_sections:
                raise VerificationError("ELF contains duplicate GNU build ID sections")
            named_sections[name] = section

    ids = set()
    note = named_sections.get(b".note.gnu.build-id")
    if note is not None:
        if note.kind != 7:
            raise VerificationError("ELF GNU build ID section is not a note")
        ids = gnu_build_ids(read_segment(file, member_size, note.offset, note.size))
        if not ids:
            raise VerificationError("ELF GNU build ID section has no valid identifier")
    if program_count:
        if not program_offset or program_size != program_layout.size or program_count > 4_096:
            raise VerificationError("ELF program table is invalid")
        programs = read_at(file, member_size, program_offset, program_size * program_count)
        for entry in program_layout.iter_unpack(programs):
            if entry[0] == 4 and entry[5 if is_64_bit else 4]:
                offset = entry[2 if is_64_bit else 1]
                size = entry[5 if is_64_bit else 4]
                alignment = 8 if entry[-1] == 8 else 4
                ids.update(gnu_build_ids(read_segment(file, member_size, offset, size), alignment))
    if len(ids) > 1:
        raise VerificationError("ELF contains conflicting GNU build IDs")
    build_id = ids.pop() if ids else None
    if not inspect_symbols:
        return ElfEvidence(build_id, False, False)
    if build_id is None:
        raise VerificationError("native debug metadata ELF has no GNU build ID to verify")
    return ElfEvidence(
        build_id,
        has_static_functions(file, member_size, sections, is_64_bit),
        has_dwarf_info(file, member_size, named_sections, is_64_bit),
    )


def has_static_functions(file, member_size, sections, is_64_bit):
    layout = struct.Struct("<IBBHQQ" if is_64_bit else "<IIIBBH")
    for section in sections:
        # SHT_DYNSYM alone is the dynamic linker's export table, not debug coverage.
        if section.kind != 2 or not section.size:
            continue
        if (section.entry_size != layout.size or section.size % layout.size or
                section.size > MAX_ELF_TABLE or section.link >= len(sections)):
            raise VerificationError("ELF static symbol table is invalid")
        strings = sections[section.link]
        if strings.kind != 3 or not 0 < strings.size <= MAX_ELF_TABLE:
            raise VerificationError("ELF static symbol string table is invalid")
        table = read_at(file, member_size, section.offset, section.size)
        names = read_at(file, member_size, strings.offset, strings.size)
        for entry in layout.iter_unpack(table):
            name_index = entry[0]
            info, index = (entry[1], entry[3]) if is_64_bit else (entry[3], entry[5])
            if (info & 0xF in (2, 10) and 0 < index < len(sections) and sections[index].flags & 4 and
                    0 < name_index < len(names) and names[name_index] and names.find(b"\0", name_index) >= 0):
                return True
    return False


def dwarf_prefix(file, member_size, section, legacy, is_64_bit):
    prefix_size = 24
    if not section.flags & 0x800 and not legacy:
        return read_at(file, member_size, section.offset, min(section.size, prefix_size)), section.size
    # GNU .zdebug and SHF_COMPRESSED sections both support bounded zlib decoding.
    data = read_at(file, member_size, section.offset, min(section.size, 64 * 1024))
    if legacy:
        if len(data) < 12 or data[:4] != b"ZLIB":
            raise VerificationError("ELF GNU compressed debug section is invalid")
        unpacked_size = int.from_bytes(data[4:12], "big")
        start = 12
    else:
        compression = struct.Struct("<IIQQ" if is_64_bit else "<III")
        if len(data) < compression.size:
            raise VerificationError("ELF compressed debug section is truncated")
        kind, *values = compression.unpack_from(data)
        if kind != 1:
            return b"", 0
        unpacked_size = values[-2]
        start = compression.size
    try:
        return zlib.decompressobj().decompress(data[start:], prefix_size), unpacked_size
    except zlib.error as exc:
        raise VerificationError("ELF compressed debug section is unreadable") from exc


def has_dwarf_info(file, member_size, named_sections, is_64_bit):
    info = named_sections.get(b".debug_info") or named_sections.get(b".zdebug_info")
    abbrev = named_sections.get(b".debug_abbrev") or named_sections.get(b".zdebug_abbrev")
    if not info or not abbrev or info.kind != 1 or abbrev.kind != 1 or not abbrev.size:
        return False
    data, size = dwarf_prefix(file, member_size, info, b".debug_info" not in named_sections, is_64_bit)
    if len(data) < 4:
        return False
    unit_length = int.from_bytes(data[:4], "little")
    offset_size, start = 4, 4
    if unit_length == 0xFFFFFFFF:
        if len(data) < 12:
            return False
        offset_size, start = 8, 12
        unit_length = int.from_bytes(data[4:12], "little")
    if len(data) < start + 2 or not 0 < unit_length <= size - start:
        return False
    version = int.from_bytes(data[start:start + 2], "little")
    if version == 5:
        size_index, min_header = start + 3, 4 + offset_size
        if len(data) <= size_index or data[start + 2] not in range(1, 7):
            return False
    elif 2 <= version <= 4:
        size_index, min_header = start + 2 + offset_size, 3 + offset_size
    else:
        return False
    return unit_length > min_header and len(data) > size_index and data[size_index] == (8 if is_64_bit else 4)


def inspect_member(bundle, entry, abi, inspect_symbols):
    if not 0 < entry.file_size <= MAX_NATIVE_MEMBER:
        raise VerificationError("native archive member has an invalid uncompressed size")
    if (stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG) or entry.flag_bits & 1 or
            entry.compress_type not in (ZIP_DEFLATED, ZIP_STORED)):
        raise VerificationError("native archive member must be a regular unencrypted ZIP file")
    with bundle.open(entry) as file:
        return inspect_elf(file, entry.file_size, abi, inspect_symbols)


def bundle_entries(bundle):
    entries = bundle.infolist()
    if len(entries) > MAX_ZIP_ENTRIES:
        raise VerificationError("bundle has too many archive members")
    runtimes = {}
    symbols = {}
    native_size = 0
    for entry in entries:
        name = entry.filename
        if name == METADATA_PATH or name.startswith(METADATA_PATH + "/"):
            if entry.is_dir() and (name == METADATA_PATH + "/" or
                                   name.removeprefix(METADATA_PATH + "/").removesuffix("/") in ABI_ELF):
                continue
            match = SYMBOL_PATH.fullmatch(name.removeprefix(METADATA_PATH + "/"))
            if not match or match.group(1) not in ABI_ELF:
                raise VerificationError("unrecognized Android native debug metadata path")
            abi, library, suffix = match.groups()
            key = (abi, library)
            if key in symbols:
                raise VerificationError(f"duplicate native debug metadata for {abi}/{library}")
            symbols[key] = (entry, suffix)
        else:
            parts = name.split("/")
            if len(parts) < 3 or parts[1] != "lib" or not name.endswith(".so"):
                continue
            match = RUNTIME_PATH.fullmatch(name)
            if not match or match.group(2) not in ABI_ELF:
                raise VerificationError("unrecognized Android native library path or ABI")
            module, abi, library = match.groups()
            key = (module, abi, library)
            if key in runtimes:
                raise VerificationError(f"duplicate Android native library {module}/{abi}/{library}")
            runtimes[key] = entry
        native_size += entry.file_size
        if len(runtimes) + len(symbols) > MAX_NATIVE_ENTRIES or native_size > MAX_NATIVE_TOTAL:
            raise VerificationError("bundle exceeds the bounded native debug verification workload")
    return runtimes, symbols


def verify_bundle(path, required_libraries):
    if path.is_symlink() or not path.is_file():
        raise VerificationError("the App Bundle must be a regular local file")
    libraries = []
    required_missing = set(required_libraries)
    with path.open("rb") as artifact:
        with ZipFile(artifact) as bundle:
            runtimes, symbols = bundle_entries(bundle)
            for abi, library in sorted(symbols.keys() - {(abi, library) for _, abi, library in runtimes}):
                raise VerificationError(f"orphaned native debug metadata for {abi}/{library}")

            metadata = {}
            for (abi, library), (entry, suffix) in sorted(symbols.items()):
                evidence = inspect_member(bundle, entry, abi, inspect_symbols=True)
                if not (evidence.static_symbols or evidence.dwarf):
                    raise VerificationError(f"native debug metadata for {abi}/{library} has no usable static symbols or DWARF")
                metadata[abi, library] = (entry.filename, suffix, evidence)

            for (module, abi, library), entry in sorted(runtimes.items()):
                evidence = inspect_member(bundle, entry, abi, inspect_symbols=False)
                row = {
                    "module": module,
                    "abi": abi,
                    "library": library,
                    "buildId": evidence.build_id,
                    "required": library in required_libraries,
                    "symbols": None,
                }
                if (abi, library) in metadata:
                    name, suffix, verified = metadata[abi, library]
                    if evidence.build_id is None:
                        raise VerificationError(f"cannot match native debug metadata for {module}/{abi}/{library} without a runtime GNU build ID")
                    if verified.build_id != evidence.build_id:
                        raise VerificationError(f"native debug metadata build ID mismatch for {module}/{abi}/{library}")
                    row["symbols"] = {
                        "path": name,
                        "format": suffix,
                        "staticSymbols": verified.static_symbols,
                        "dwarf": verified.dwarf,
                    }
                libraries.append(row)
                required_missing.discard(library)
        artifact.seek(0)
        bundle_sha256 = hashlib.sha256()
        for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
            bundle_sha256.update(chunk)

    covered = sum(record["symbols"] is not None for record in libraries)
    total = len(libraries)
    if not total:
        status = "no-native-code"
    elif covered == total:
        status = "complete"
    elif covered:
        status = "partial"
    else:
        status = "symbols-missing"
    return {
        "schemaVersion": 1,
        "bundleSha256": bundle_sha256.hexdigest(),
        "status": status,
        "nativeLibraryCount": total,
        "embeddedMetadataCount": len(metadata),
        "coveredLibraryCount": covered,
        "missingLibraryCount": total - covered,
        "requiredLibrariesAbsent": sorted(required_missing),
        "requiredLibrariesWithoutSymbols": [
            f"{record['module']}/{record['abi']}/{record['library']}"
            for record in libraries if record["required"] and record["symbols"] is None
        ],
        "libraries": libraries,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True, help="Path to the signed Android App Bundle")
    parser.add_argument("--require-library", action="append", default=[], help="Require matching symbols for every packaged ABI of this library")
    parser.add_argument("--report", type=Path, help="Write an exact-bundle JSON receipt at a new path")
    args = parser.parse_args()
    required = set(args.require_library)
    if len(required) > MAX_NATIVE_ENTRIES or not all(re.fullmatch(LIBRARY, name) for name in required):
        parser.error("--require-library must identify a valid lib*.so basename")
    try:
        report = verify_bundle(args.bundle, required)
        if args.report is not None:
            with args.report.open("x", encoding="utf-8") as output:
                json.dump(report, output, indent=2, sort_keys=True)
                output.write("\n")
    except (BadZipFile, OSError, RuntimeError, VerificationError, zlib.error) as exc:
        message = str(exc) if isinstance(exc, VerificationError) else "could not read the bundle or write its report"
        print(f"Android native debug verification failed: {message}", file=sys.stderr)
        return 1

    covered, total = report["coveredLibraryCount"], report["nativeLibraryCount"]
    print(f"Android native debug metadata: {report['status']} ({covered}/{total} packaged libraries covered)")
    missing = report["requiredLibrariesAbsent"] + report["requiredLibrariesWithoutSymbols"]
    if missing:
        print("Required native libraries missing symbols: " + ", ".join(missing[:8]), file=sys.stderr)
        return 1
    if covered != total:
        print("Uncovered native libraries may still trigger Google Play's debug-symbol warning. Inspect the per-library report.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
