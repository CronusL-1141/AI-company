"""Inspect Edge Update's offline runtime resource without executing the installer."""

from __future__ import annotations

import lzma
import mmap
import re
import tarfile
import tempfile
from pathlib import Path
from typing import BinaryIO
from xml.etree import ElementTree

MIN_OFFLINE_SIZE = 32 * 1024 * 1024
_MAX_EXPANDED = 1024 * 1024 * 1024
_CHUNK = 1024 * 1024
_WEBVIEW_APP = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_EDGE_MEMBER = re.compile(rb"MicrosoftEdge_([A-Za-z0-9]+)_(\d+(?:\.\d+){3})\.exe\.\{[0-9a-fA-F-]{36}\}\x00")


def verify(resource: BinaryIO, work: Path) -> None:
    """Check the inner executable and its corresponding WebView2 installation action."""
    with tempfile.TemporaryFile(dir=work) as expanded:
        _expand(resource, expanded)
        with mmap.mmap(expanded.fileno(), 0, access=mmap.ACCESS_READ) as contents:
            version, size = _runtime(contents)
            _check_manifest(contents, version, size)


def _expand(resource: BinaryIO, expanded: BinaryIO) -> None:
    decoder = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE, memlimit=64 * 1024 * 1024)
    while not decoder.eof:
        chunk = resource.read(_CHUNK) if decoder.needs_input else b""
        if decoder.needs_input and not chunk:
            raise ValueError("Truncated compressed resource")
        try:
            block = decoder.decompress(chunk, max_length=_CHUNK)
        except lzma.LZMAError as exc:
            raise ValueError("Invalid LZMA resource") from exc
        if expanded.tell() + len(block) > _MAX_EXPANDED:
            raise ValueError("Expanded resource exceeds 1 GiB")
        expanded.write(block)
    if decoder.unused_data or resource.read(1):
        raise ValueError("Unexpected bytes after compressed resource")
    if expanded.tell() < MIN_OFFLINE_SIZE:
        raise ValueError("Missing offline payload")
    expanded.flush()


def _member(contents: mmap.mmap, offset: int) -> tuple[int, int]:
    # Edge Update's BCJ2 transform changes record offsets but preserves tar headers.
    start = offset + tarfile.BLOCKSIZE
    try:
        member = tarfile.TarInfo.frombuf(contents[offset:start], "ascii", "strict")
    except (tarfile.HeaderError, UnicodeError) as exc:
        raise ValueError("Invalid member header") from exc
    if not member.isfile() or member.size <= 0 or start + member.size > len(contents):
        raise ValueError("Invalid member size or type")
    return start, member.size


def _runtime(contents: mmap.mmap) -> tuple[str, int]:
    match = _EDGE_MEMBER.search(contents)
    if not match or match[1] != b"X64" or _EDGE_MEMBER.search(contents, match.end()):
        raise ValueError("Expected one x64 runtime")
    start, size = _member(contents, match.start())
    if size < MIN_OFFLINE_SIZE or contents[start:start + 2] != b"MZ":
        raise ValueError("Missing runtime executable")
    offset = int.from_bytes(contents[start + 60:start + 64], "little")
    pe = start + offset
    if not 64 <= offset <= size - 6 or contents[pe:pe + 6] != b"PE\0\0\x64\x86":
        raise ValueError("Expected an AMD64 runtime executable")
    return match[2].decode("ascii"), size


def _check_manifest(contents: mmap.mmap, version: str, size: int) -> None:
    # The same executable serves several Edge products. Check the WebView2 app specifically.
    name = b"OfflineManifest.gup\0"
    offset = contents.find(name)
    if offset < 0 or contents.find(name, offset + len(name)) >= 0:
        raise ValueError("Expected one offline update manifest")
    start, length = _member(contents, offset)
    if length > 1024 * 1024:
        raise ValueError("Oversized offline manifest")
    try:
        response = ElementTree.fromstring(contents[start:start + length])
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid offline manifest") from exc
    manifests = response.findall(f"app[@appid='{_WEBVIEW_APP}']/updatecheck/manifest")
    if len(manifests) != 1:
        raise ValueError("Expected one WebView2 application")
    executable = f"MicrosoftEdgeWebview_X64_{version}.exe"
    packages = manifests[0].findall("packages/package")
    actions = manifests[0].findall("actions/action[@event='install']")
    if len(packages) != 1 or packages[0].get("name") != executable or packages[0].get("size") != str(size):
        raise ValueError("WebView2 package differs from the bundled runtime")
    if (len(actions) != 1 or actions[0].get("run") != executable
            or "--msedgewebview" not in actions[0].get("arguments", "").split()):
        raise ValueError("Missing WebView2 installation action")
