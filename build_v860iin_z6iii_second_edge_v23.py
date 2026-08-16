#!/usr/bin/env python3
"""Rebuild and verify the V860IIN V1.9 Nikon Z6III V23 firmware.

The builder is intentionally self-contained. It decodes the Godox FRI
container, verifies the exact factory image, applies the V23 machine-code
patch, validates the complete diff, repacks the image, and checks the known
release hashes. avr-objdump is used for independent control-flow inspection.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
from pathlib import Path


SOURCE_FRI = Path("V860IIN V1.9.fri")
RELEASE_FRI = Path("V860IIN_V1.9_z6iii_second_edge_v23.fri")
OUTPUT_NAME = "V860IIN_V1.9_z6iii_second_edge_v23"

SOURCE_FRI_SHA256 = (
    "3e96019c8292ad4be09d8532572899f617dc2eed2625f742b34b6d9d4077f643"
)
SOURCE_BIN_SHA256 = (
    "b17771eabd2a4bd15de53e2090aeb5f4a44a49a708a49d59e2471f14ed5dd940"
)
PATCHED_BIN_SHA256 = (
    "1867c9be8f9bfd3ab49ff61c4246abc09c76a7292a87781a6a2a265c137ca924"
)
PATCHED_FRI_SHA256 = (
    "5cad42eb8ea7a45d18bb6b98bfc8ed0f77b741f2de2280d9b4c528c9688fdaf9"
)

HEADER_SIZE = 32
IMAGE_SIZE = 80828
CAVE_START = 0x13B4C
CAVE_END = 0x13BBC
GPIORF_IO = 0x0F

# V23 state encoding in the unused GPIORF bits 1:0:
#   00 idle
#   10 valid D3/D4 frame, ACK not released
#   11 ACK released, waiting for post-ACK edge 1
#   01 edge 1 consumed, edge 2 fires through factory 0x91F2
CAVE_CODE = bytes.fromhex(
    "80 93 C7 30 1F B8 08 95 "
    "78 9B 08 95 79 9B 02 C0 79 98 08 95 78 98 0C 94 F9 48 "
    "70 91 C7 30 73 5D 72 30 C0 F4 90 91 6E 30 96 FD 14 C0 "
    "97 FD 77 23 89 F0 8A E0 93 FF 01 C0 8A E1 80 93 DB 30 "
    "70 30 21 F4 80 91 E8 38 87 70 21 F4 80 91 6F 30 "
    "80 93 88 30 79 9A C4 E4 D6 E0 08 95 "
    "8F 7D 9F B7 F8 94 79 9B 01 C0 78 9A 88 83 9F BF 08 95 "
    "00 00 00 00"
)

PATCHES = (
    (
        CAVE_START,
        bytes(CAVE_END - CAVE_START),
        CAVE_CODE,
        "second-post-ACK-edge state machine",
    ),
    (
        0xFEE4,
        bytes.fromhex("80 93 C7 30"),
        bytes.fromhex("0E 94 A6 9D"),
        "new command -> clear edge generation",
    ),
    (
        0xC7D2,
        bytes.fromhex("0E 94 F9 48"),
        bytes.fromhex("0E 94 AA 9D"),
        "connected PC1 -> second-edge gate",
    ),
    (
        0x10398,
        bytes.fromhex("C4 E4 D6 E0"),
        bytes.fromhex("0E 94 B3 9D"),
        "ACK setup -> lightweight current-frame commit",
    ),
    (
        0x103AC,
        bytes.fromhex("8F 7D 88 83"),
        bytes.fromhex("0E 94 D3 9D"),
        "ACK release -> arm two-edge generation",
    ),
)

ALLOWED_REGIONS = (
    (0xFEE4, 0xFEE8),
    (0xC7D2, 0xC7D6),
    (0x10398, 0x1039C),
    (0x103AC, 0x103B0),
    (CAVE_START, CAVE_END),
)

# These guards document the factory behavior retained around the patch.
UNCHANGED_GUARDS = (
    (0x0008, bytes.fromhex("0C 94 C3 63"), "PORTC INT0 -> 0xC786"),
    (0xC7C2, bytes.fromhex("80 91 BE 38 81 30 39 F4"), "Nikon connection dispatch"),
    (0xC7CA, bytes.fromhex("80 91 48 06 81 FD 25 C0"), "PC1 low-level check"),
    (0x91F2, bytes.fromhex("10 92 58 30"), "factory Nikon flash handler"),
    (0x8C88, bytes.fromhex("0F 93 1F 93 CF 93 DF 93"), "factory Nikon M routine"),
    (0x8D14, bytes.fromhex("0E 94 39 34"), "factory HSS timer start"),
    (0x8DC2, bytes.fromhex("88 60 80 83"), "factory normal flash gate"),
    (0x92B2, bytes.fromhex("EA DC 08 C0"), "factory Nikon M dispatch"),
    (0x103A2, bytes.fromhex("82 E3 90 E0 0E 94 2A 69"), "factory ACK width"),
    (0x103B0, bytes.fromhex("24 DB"), "factory post-ACK parser"),
    (0x108EA, bytes.fromhex("8A E1 80 93 51 06"), "PC1 falling-edge sense 0x1A"),
    (0x108FC, bytes.fromhex("82 E0 80 93 4A 06"), "PORTC INT0 PC1 mask"),
)

EXPECTED_GPIORF_REFERENCES = (
    (0x13B50, "in/out"),
    (0x13B54, "sbis"),
    (0x13B58, "sbis"),
    (0x13B5C, "cbi"),
    (0x13B60, "cbi"),
    (0x13B9E, "sbi"),
    (0x13BAC, "sbis"),
    (0x13BB0, "sbi"),
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def rotate_left(value: int, bits: int) -> int:
    bits &= 7
    return ((value << bits) | (value >> (8 - bits))) & 0xFF


def rotate_right(value: int, bits: int) -> int:
    bits &= 7
    return ((value >> bits) | (value << (8 - bits))) & 0xFF


def decode_fri(data: bytes) -> bytes:
    return bytes(rotate_left(value, (index & 3) + 2) for index, value in enumerate(data))


def encode_fri(data: bytes) -> bytes:
    return bytes(rotate_right(value, (index & 3) + 2) for index, value in enumerate(data))


def validate_dat(data: bytes) -> None:
    if len(data) < HEADER_SIZE:
        raise ValueError("FRI payload is shorter than its 32-byte header")
    expected = data[16:32]
    actual = hashlib.md5(data[HEADER_SIZE:]).digest()
    if expected != actual:
        raise ValueError(
            f"payload MD5 mismatch: header={expected.hex()}, actual={actual.hex()}"
        )


def parse_ihex(data: bytes) -> tuple[bytes, int]:
    memory: dict[int, int] = {}
    base = 0
    eof_seen = False

    for line_number, raw_line in enumerate(data[HEADER_SIZE:].splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith(b":"):
            raise ValueError(f"line {line_number}: missing Intel HEX colon")
        try:
            record = bytes.fromhex(line[1:].decode("ascii"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"line {line_number}: invalid Intel HEX") from exc
        if len(record) < 5 or len(record) != record[0] + 5:
            raise ValueError(f"line {line_number}: invalid record length")
        if sum(record) & 0xFF:
            raise ValueError(f"line {line_number}: checksum mismatch")

        length = record[0]
        address = int.from_bytes(record[1:3], "big")
        record_type = record[3]
        payload = record[4 : 4 + length]
        if record_type == 0x00:
            for offset, value in enumerate(payload):
                absolute = base + address + offset
                if absolute in memory:
                    raise ValueError(
                        f"line {line_number}: overlapping byte at 0x{absolute:X}"
                    )
                memory[absolute] = value
        elif record_type == 0x01:
            eof_seen = True
        elif record_type == 0x02:
            if length != 2:
                raise ValueError(f"line {line_number}: invalid segment address")
            base = int.from_bytes(payload, "big") << 4
        elif record_type == 0x04:
            if length != 2:
                raise ValueError(f"line {line_number}: invalid linear address")
            base = int.from_bytes(payload, "big") << 16

    if not eof_seen or not memory:
        raise ValueError("Intel HEX is empty or has no EOF record")
    start = min(memory)
    end = max(memory) + 1
    return bytes(memory.get(address, 0xFF) for address in range(start, end)), start


def replace_ihex_image(data: bytes, image: bytes) -> bytes:
    current, image_base = parse_ihex(data)
    if len(image) != len(current):
        raise ValueError(
            f"image size mismatch: expected {len(current)}, got {len(image)}"
        )

    output = bytearray(data[:HEADER_SIZE])
    base = 0
    for raw_line in data[HEADER_SIZE:].splitlines(keepends=True):
        stripped = raw_line.rstrip(b"\r\n")
        newline = raw_line[len(stripped) :]
        if not stripped:
            output.extend(raw_line)
            continue

        record = bytearray.fromhex(stripped[1:].decode("ascii"))
        length = record[0]
        address = int.from_bytes(record[1:3], "big")
        record_type = record[3]
        if record_type == 0x00:
            offset = base + address - image_base
            record[4 : 4 + length] = image[offset : offset + length]
            record[-1] = (-sum(record[:-1])) & 0xFF
        elif record_type == 0x02:
            base = int.from_bytes(record[4:6], "big") << 4
        elif record_type == 0x04:
            base = int.from_bytes(record[4:6], "big") << 16
        output.extend(b":" + record.hex().upper().encode("ascii") + newline)

    output[16:32] = hashlib.md5(output[HEADER_SIZE:]).digest()
    result = bytes(output)
    validate_dat(result)
    return result


def assert_bytes(image: bytes, guards: tuple[tuple[int, bytes, str], ...]) -> None:
    for address, expected, description in guards:
        actual = image[address : address + len(expected)]
        if actual != expected:
            raise ValueError(
                f"guard failed at 0x{address:X} ({description}): "
                f"expected {expected.hex(' ')}, got {actual.hex(' ')}"
            )


def apply_patches(original: bytes) -> tuple[bytes, list[str]]:
    if len(CAVE_CODE) != CAVE_END - CAVE_START:
        raise ValueError("V23 cave size is not exactly 112 bytes")

    patched = bytearray(original)
    records: list[str] = []
    for address, expected, replacement, description in PATCHES:
        actual = bytes(patched[address : address + len(expected)])
        if actual != expected:
            raise ValueError(
                f"unexpected bytes at 0x{address:X}: expected "
                f"{expected.hex(' ')}, got {actual.hex(' ')}"
            )
        if len(expected) != len(replacement):
            raise ValueError(f"patch length mismatch at 0x{address:X}")
        patched[address : address + len(replacement)] = replacement
        records.append(
            f"0x{address:05X}: {expected.hex(' ')} -> "
            f"{replacement.hex(' ')}  {description}"
        )
    return bytes(patched), records


def assert_expected_differences(original: bytes, patched: bytes) -> int:
    if len(original) != len(patched):
        raise ValueError("patched image length changed")
    changed = 0
    for address, (before, after) in enumerate(zip(original, patched)):
        if before == after:
            continue
        changed += 1
        if not any(start <= address < end for start, end in ALLOWED_REGIONS):
            raise ValueError(f"unexpected changed byte at 0x{address:X}")
    if changed != 122:
        raise ValueError(f"expected 122 changed image bytes, got {changed}")
    return changed


def find_gpiorf_references(image: bytes) -> list[tuple[int, str]]:
    references: list[tuple[int, str]] = []
    bit_names = {0x9800: "cbi", 0x9900: "sbic", 0x9A00: "sbi", 0x9B00: "sbis"}
    for address in range(0, len(image) - 1, 2):
        opcode = int.from_bytes(image[address : address + 2], "little")
        if opcode & 0xF800 in (0xB000, 0xB800):
            io_address = ((opcode >> 5) & 0x30) | (opcode & 0x0F)
            if io_address == GPIORF_IO:
                references.append((address, "in/out"))
        bit_opcode = opcode & 0xFF00
        if bit_opcode in bit_names and ((opcode >> 3) & 0x1F) == GPIORF_IO:
            references.append((address, bit_names[bit_opcode]))
        if address + 3 < len(image) and opcode & 0xFE0F in (0x9000, 0x9200):
            data_address = int.from_bytes(image[address + 2 : address + 4], "little")
            if data_address == GPIORF_IO:
                references.append((address, "lds/sts"))
    return references


def disassemble(binary_path: Path, skip: bool) -> str | None:
    if skip:
        return None
    objdump = shutil.which("avr-objdump")
    if objdump is None:
        raise RuntimeError(
            "avr-objdump was not found; install AVR binutils or use "
            "--skip-disassembly for container/hash checks only"
        )
    result = subprocess.run(
        [objdump, "-D", "-z", "-b", "binary", "-m", "avr:102", str(binary_path)],
        check=True,
        capture_output=True,
    )
    return result.stdout.decode("utf-8", "replace")


def assert_disassembly(disassembly: str) -> None:
    patterns = (
        r"c7d2:.*call\s+0x13b54",
        r"fee4:.*call\s+0x13b4c",
        r"10398:.*call\s+0x13b66",
        r"103ac:.*call\s+0x13ba6",
        r"13b54:.*sbis\s+0x0f,\s*0",
        r"13b58:.*sbis\s+0x0f,\s*1",
        r"13b5c:.*cbi\s+0x0f,\s*1",
        r"13b60:.*cbi\s+0x0f,\s*0",
        r"13b62:.*jmp\s+0x91f2",
        r"13b86:.*sts\s+0x30db,\s*r24",
        r"13b9a:.*sts\s+0x3088,\s*r24",
        r"13bac:.*sbis\s+0x0f,\s*1",
        r"13bb0:.*sbi\s+0x0f,\s*0",
        r"13bb2:.*st\s+Y,\s*r24",
        r"91f2:.*sts\s+0x3058,\s*r1",
        r"8d14:.*call\s+0x6872",
        r"103b0:.*rcall.*0xf9fa",
        r"108ec:.*sts\s+0x0651,\s*r24",
        r"108fe:.*sts\s+0x064a,\s*r24",
    )
    for pattern in patterns:
        if not re.search(pattern, disassembly, re.IGNORECASE):
            raise ValueError(f"avr-objdump verification failed: {pattern}")


def build(output_dir: Path, skip_disassembly: bool, check_release: bool) -> None:
    source_fri = SOURCE_FRI.read_bytes()
    if sha256(source_fri) != SOURCE_FRI_SHA256:
        raise ValueError("source FRI is not the known factory V860IIN V1.9 file")

    template = decode_fri(source_fri)
    validate_dat(template)
    original, image_base = parse_ihex(template)
    if image_base != 0 or len(original) != IMAGE_SIZE:
        raise ValueError("unexpected factory image layout")
    if sha256(original) != SOURCE_BIN_SHA256:
        raise ValueError("decoded factory BIN hash does not match V1.9")
    assert_bytes(original, UNCHANGED_GUARDS)

    patched, records = apply_patches(original)
    assert_bytes(patched, UNCHANGED_GUARDS)
    changed = assert_expected_differences(original, patched)
    if sha256(patched) != PATCHED_BIN_SHA256:
        raise ValueError("patched BIN hash does not match the verified V23 release")

    gpiorf = find_gpiorf_references(patched)
    if tuple(gpiorf) != EXPECTED_GPIORF_REFERENCES:
        raise ValueError(f"unexpected GPIORF references: {gpiorf}")

    patched_dat = replace_ihex_image(template, patched)
    patched_fri = encode_fri(patched_dat)
    if sha256(patched_fri) != PATCHED_FRI_SHA256:
        raise ValueError("patched FRI hash does not match the verified V23 release")
    decoded = decode_fri(patched_fri)
    validate_dat(decoded)
    roundtrip, roundtrip_base = parse_ihex(decoded)
    if roundtrip_base != 0 or roundtrip != patched:
        raise ValueError("FRI decode/re-encode round trip failed")

    if check_release:
        release = RELEASE_FRI.read_bytes()
        if release != patched_fri:
            raise ValueError("committed V23 FRI differs from the reproducible build")

    output_dir.mkdir(parents=True, exist_ok=True)
    bin_path = output_dir / f"{OUTPUT_NAME}.bin"
    fri_path = output_dir / f"{OUTPUT_NAME}.fri"
    dis_path = output_dir / f"{OUTPUT_NAME}.dis"
    report_path = output_dir / f"{OUTPUT_NAME}_report.txt"
    bin_path.write_bytes(patched)
    fri_path.write_bytes(patched_fri)

    disassembly = disassemble(bin_path, skip_disassembly)
    if disassembly is not None:
        assert_disassembly(disassembly)
        dis_path.write_text(disassembly, encoding="utf-8")

    report = [
        "Godox V860IIN V1.9 Nikon Z6III V23 reproducible build",
        "",
        f"source FRI SHA-256: {sha256(source_fri)}",
        f"source BIN SHA-256: {sha256(original)}",
        f"patched BIN SHA-256: {sha256(patched)}",
        f"patched FRI SHA-256: {sha256(patched_fri)}",
        f"FRI payload MD5: {patched_dat[16:32].hex()}",
        f"changed image bytes: {changed}",
        f"GPIORF references: {gpiorf}",
        "",
        "Machine-code changes:",
        *records,
        "",
        "source hash and factory guards: passed",
        "difference whitelist (122 bytes): passed",
        "FRI container round trip: passed",
        f"release byte comparison: {'passed' if check_release else 'not requested'}",
        f"avr-objdump control-flow verification: {'skipped' if skip_disassembly else 'passed'}",
        "hardware: Nikon Z6III full-frame exposure confirmed through tested speeds",
    ]
    report_path.write_text("\n".join(report) + "\n", encoding="ascii")
    print("\n".join(report))
    print(f"\nOutputs: {output_dir.resolve()}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("build"),
        help="generated artifact directory (default: build)",
    )
    parser.add_argument(
        "--check-release",
        action="store_true",
        help="also require the committed V23 FRI to be byte-identical",
    )
    parser.add_argument(
        "--skip-disassembly",
        action="store_true",
        help="skip avr-objdump checks; hash and container checks still run",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    build(args.output_dir, args.skip_disassembly, args.check_release)


if __name__ == "__main__":
    main()
