"""Inspect the executable headers shipped for the supported desktop targets."""

from pathlib import Path

_TARGETS = {
    "aarch64-apple-darwin": ("Mach-O", 0x0100000C),
    "x86_64-apple-darwin": ("Mach-O", 0x01000007),
    "x86_64-pc-windows-msvc": ("PE", 0x8664),
    "x86_64-unknown-linux-gnu": ("ELF", 62),
}


def matches(path: Path, target: str) -> bool:
    expected = _TARGETS.get(target)
    return expected is not None and _architecture(path) == expected


def _architecture(path: Path) -> tuple[str, int] | None:
    with path.open("rb") as stream:
        header = stream.read(64)
        magic = header[:4]
        if len(header) >= 32 and magic in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"):
            order = "little" if magic[0] == 0xCF else "big"
            if int.from_bytes(header[12:16], order) == 2:  # MH_EXECUTE
                return "Mach-O", int.from_bytes(header[4:8], order)
        elif len(header) == 64 and header[:6] == b"\x7fELF\x02\x01":
            if int.from_bytes(header[16:18], "little") in (2, 3):  # ET_EXEC or position-independent ET_DYN
                return "ELF", int.from_bytes(header[18:20], "little")
        elif len(header) == 64 and header.startswith(b"MZ"):
            stream.seek(int.from_bytes(header[60:64], "little"))
            pe = stream.read(26)
            if len(pe) == 26 and pe[:4] == b"PE\0\0" and pe[24:26] == b"\x0b\x02":  # PE32+
                flags = int.from_bytes(pe[22:24], "little")
                if flags & 0x0002 and not flags & 0x2000:  # IMAGE_FILE_EXECUTABLE_IMAGE and IMAGE_FILE_DLL
                    return "PE", int.from_bytes(pe[4:6], "little")
    return None
