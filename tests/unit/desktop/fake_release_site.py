"""In-process S3 and website stand-in for desktop release tests."""

import base64
import hashlib
import hmac
import re
import socket
from contextlib import closing, suppress
from dataclasses import dataclass, field
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler
from threading import Lock, Thread
from typing import Self
from urllib.parse import quote, quote_from_bytes, unquote, unquote_to_bytes, urlsplit
from uuid import uuid4
from xml.etree import ElementTree as ET

_AUTHORIZATION = re.compile(
    r"AWS4-HMAC-SHA256 Credential=([^/]+)/([0-9]{8}/auto/s3/aws4_request),"
    r"\s*SignedHeaders=([a-z0-9;-]+),\s*Signature=([0-9a-f]{64})"
)
_SIGNED_HEADERS = {"host", "x-amz-content-sha256", "x-amz-date"}
_MUTABLE_KEYS = {f"update/{channel}.json" for channel in ("beta", "stable", "rehearsal")}
_ARTIFACT_PREFIX = r"AI-Team-OS-[0-9]+\.[0-9]+\.[0-9]+(?:-beta\.[0-9]+)?-"
_UPDATE_NAME = re.compile(
    _ARTIFACT_PREFIX
    + r"(?:aarch64-apple-darwin|x86_64-apple-darwin|x86_64-pc-windows-msvc|x86_64-unknown-linux-gnu)\.tar\.xz"
)
_INSTALLER_NAME = re.compile(
    _ARTIFACT_PREFIX + r"(?:macos-arm64\.dmg|macos-x64\.dmg|windows-x64-setup\.exe|linux-deb\.deb|linux-rpm\.rpm)"
)
_S3_XML_NAMESPACE = "http://s3.amazonaws.com/doc/2006-03-01/"
_MIN_PART_BYTES = 5 * 1024**2


def _query_fields(query: str) -> list[tuple[str, str]]:
    fields = []
    for item in query.split("&") if query else ():
        name, _, value = item.partition("=")
        fields.append((unquote(name), unquote(value)))
    return fields


def _valid_signature(
    method: str,
    path: str,
    query_fields: list[tuple[str, str]],
    headers: HTTPMessage,
    access_key_id: str,
    secret: str,
) -> bool:
    auth = _AUTHORIZATION.fullmatch(headers.get("Authorization", ""))
    if auth is None:
        return False
    key_id, scope, signed_headers, signature = auth.groups()
    date = headers.get("x-amz-date", "")
    if key_id != access_key_id or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", date) or date[:8] != scope[:8]:
        return False

    names = signed_headers.split(";")
    required = _SIGNED_HEADERS | {name for name in ("if-match", "if-none-match") if name in headers}
    if names != sorted(set(names)) or not required.issubset(names) or any(name not in headers for name in names):
        return False

    canonical_headers = []
    for name in names:
        value = ",".join(" ".join(value.split()) for value in headers.get_all(name, []))
        canonical_headers.append(f"{name}:{value}\n")
    canonical_path = "/".join(quote_from_bytes(unquote_to_bytes(segment), safe="") for segment in path.split("/"))
    encoded_query = sorted((quote(name, safe=""), quote(value, safe="")) for name, value in query_fields)
    request = "\n".join(
        (
            method,
            canonical_path,
            "&".join(f"{name}={value}" for name, value in encoded_query),
            "".join(canonical_headers),
            signed_headers,
            headers["x-amz-content-sha256"],
        )
    )
    to_sign = f"AWS4-HMAC-SHA256\n{date}\n{scope}\n{hashlib.sha256(request.encode()).hexdigest()}"
    signing_key = ("AWS4" + secret).encode()
    for component in scope.split("/"):
        signing_key = hmac.digest(signing_key, component.encode(), "sha256")
    return hmac.compare_digest(hmac.digest(signing_key, to_sign.encode(), "sha256").hex(), signature)


def _etag(data: bytes) -> str:
    return f'"{hashlib.md5(data, usedforsecurity=False).hexdigest()}"'


def _result(root: str, **fields: str) -> ET.Element:
    element = ET.Element(root, xmlns=_S3_XML_NAMESPACE)
    for name, value in fields.items():
        ET.SubElement(element, name).text = value
    return element


class _ProtocolError(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code


@dataclass
class _Upload:
    key: str
    parts: dict[int, bytes] = field(default_factory=dict)

    def assemble(self, body: bytes) -> bytes:
        try:
            root = ET.fromstring(body)
            if root.tag not in ("CompleteMultipartUpload", f"{{{_S3_XML_NAMESPACE}}}CompleteMultipartUpload"):
                raise ValueError
            entries = [
                (int(part.findtext("{*}PartNumber", "")), part.findtext("{*}ETag"))
                for part in root
                if part.tag in ("Part", f"{{{_S3_XML_NAMESPACE}}}Part")
            ]
            if not entries or len(entries) != len(root):
                raise ValueError
        except (ET.ParseError, ValueError) as error:
            raise _ProtocolError(400, "MalformedXML") from error

        numbers = [number for number, _ in entries]
        if numbers != sorted(set(numbers)):
            raise _ProtocolError(400, "InvalidPartOrder")
        pieces = []
        for number, etag in entries:
            data = self.parts.get(number)
            if data is None or etag != _etag(data):
                raise _ProtocolError(400, "InvalidPart")
            pieces.append(data)
        if len(pieces) > 1:
            part_size = len(pieces[0])
            if part_size < _MIN_PART_BYTES:
                raise _ProtocolError(400, "EntityTooSmall")
            if any(len(part) != part_size for part in pieces[:-1]) or len(pieces[-1]) > part_size:
                raise _ProtocolError(400, "InvalidPart")
        return b"".join(pieces)


class _ClientSocket(socket.socket):
    def setsockopt(self, level, *args) -> None:
        if level != socket.IPPROTO_TCP:  # http.client asks for TCP_NODELAY
            super().setsockopt(level, *args)


class _IdleConnections:
    """Open S3 connections, each with the number of site requests served since its last use."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._lock = Lock()
        self._waited: dict[socket.socket, int] = {}

    def used(self, connection: socket.socket) -> None:
        with self._lock:
            self._waited[connection] = 0

    def site_served(self) -> None:
        with self._lock:
            self._waited = {connection: waited + 1 for connection, waited in self._waited.items()}
            for connection in [c for c, waited in self._waited.items() if waited >= self._limit]:
                del self._waited[connection]
                with suppress(OSError):  # The client let go of it first.
                    connection.shutdown(socket.SHUT_RDWR)


class FakeReleaseSite:
    """Serve seeded objects over HTTP and record method and request target.

    Clients dial `origin` as usual and get one end of a socket pair. The tests open thousands of
    connections, and a packet filter on the machine may stall or drop a few of those over loopback.

    Faults use the wire target as a key, including any query string. ETags are
    opaque, consistent values across fake S3 and site reads.

    S3 keeps connections open and drops one left unused for too long, as R2 does. Here that is
    while the site serves `idle_limit` requests, fewer than the nine files of one release.
    """

    bucket = "ai-team-os-desktop"
    access_key_id = "fake-access-key"
    secret_access_key = "fake-secret-key"
    invite = "test-invite"
    _address = ("127.0.0.1", 1)
    origin = endpoint = "http://127.0.0.1:1"

    def __init__(
        self, *, max_request_bytes: int = 16 * 1024**2, page_size: int = 1000, idle_limit: int = 5,
    ) -> None:
        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be between 1 and 1000")
        self.max_request_bytes = max_request_bytes
        self.page_size = page_size
        self.objects: dict[str, bytes] = {}
        self.events: list[tuple[str, str]] = []
        self.errors: dict[tuple[str, str], int] = {}
        self.readback: dict[str, bytes] = {}
        self._uploads: dict[str, _Upload] = {}
        self._idle = _IdleConnections(idle_limit)

    def __enter__(self) -> Self:
        self._dial = socket.create_connection
        socket.create_connection = self._connect
        return self

    def __exit__(self, *_) -> None:
        socket.create_connection = self._dial

    def _connect(self, address: tuple[str, int], timeout: float, source_address: None = None) -> socket.socket:
        if address != self._address:
            return self._dial(address, timeout, source_address)
        client, server = socket.socketpair()
        Thread(target=self._serve, args=(server,), daemon=True).start()
        client = _ClientSocket(fileno=client.detach())
        client.settimeout(timeout)
        return client

    def _serve(self, connection: socket.socket) -> None:
        with closing(connection), suppress(ConnectionError):  # A client hangs up once it has seen an error status.
            _ReleaseHandler(self, connection, self._address, None)


class _ReleaseHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60  # Only a guard against a stuck client. `idle_limit` decides when a connection is dropped.

    def __init__(self, site, *args):
        self.site = site
        super().__init__(*args)

    def log_message(self, *_):
        pass

    def _dispatch(self) -> None:
        self.site.events.append((self.command, self.path))
        target = urlsplit(self.path)
        bucket, _, key = target.path[1:].partition("/")
        if bucket != self.site.bucket:
            self.site._idle.site_served()
            self._website(unquote(target.path))
            return
        self.site._idle.used(self.connection)
        body = None
        try:
            query_fields = _query_fields(target.query)
            body = self._authenticated_body(target.path, query_fields)
            self._injected_error()
            query = dict(query_fields)
            if len(query) != len(query_fields):
                raise _ProtocolError(400, "InvalidRequest")
            self._s3_request(unquote(key), query, body)
        except _ProtocolError as error:
            if body is None:
                self.close_connection = True  # The unread body would pass for the next request.
            self._xml(error.status, _result("Error", Code=error.code))
            if body is None:
                self._drain()

    def _drain(self) -> None:
        """Like a real server's lingering close: a client still sending its body gets to read the refusal."""
        with suppress(OSError):
            self.connection.shutdown(socket.SHUT_WR)
            while self.rfile.read1():
                pass

    # BaseHTTPRequestHandler dispatches to these exact HTTP method names.
    do_GET = do_HEAD = do_PUT = do_POST = do_DELETE = _dispatch  # noqa: N815

    def _website(self, path: str) -> None:
        if "User-Agent" not in self.headers:
            self._send(403)  # Cloudflare's browser integrity check
            return
        key = self._website_key(path)
        if key is None or self.command not in {"GET", "HEAD"}:
            self._send(404)
            return
        headers = {"Cache-Control": "no-store"} if key in _MUTABLE_KEYS else {}
        try:
            self._injected_error()
            self._read(key, headers=headers)
        except _ProtocolError as error:
            self._send(error.status, headers=headers)

    def _website_key(self, path: str) -> str | None:
        route, _, name = path[1:].partition("/")
        key = path[1:]
        if route == "update" and (key in _MUTABLE_KEYS or _UPDATE_NAME.fullmatch(name)):
            return key
        invite, _, installer = name.partition("/")
        if route == "i" and invite == self.site.invite and _INSTALLER_NAME.fullmatch(installer):
            return f"installers/{installer}"
        return None

    def _injected_error(self) -> None:
        status = self.site.errors.get((self.command, self.path))
        if status is not None:
            raise _ProtocolError(status, "InjectedError")

    def _authenticated_body(self, path: str, query_fields: list[tuple[str, str]]) -> bytes:
        lengths = self.headers.get_all("Content-Length", ["0"])
        if "Transfer-Encoding" in self.headers or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,19}", lengths[0]):
            raise _ProtocolError(400, "InvalidRequest")
        size = int(lengths[0])
        if size > self.site.max_request_bytes:
            raise _ProtocolError(413, "EntityTooLarge")
        if not _valid_signature(
            self.command, path, query_fields, self.headers, self.site.access_key_id, self.site.secret_access_key
        ):
            raise _ProtocolError(403, "SignatureDoesNotMatch")

        body = self.rfile.read(size)
        if len(body) != size:
            raise _ProtocolError(400, "IncompleteBody")
        if hashlib.sha256(body).hexdigest() != self.headers["x-amz-content-sha256"]:
            raise _ProtocolError(400, "XAmzContentSHA256Mismatch")
        return body

    def _s3_request(self, key: str, query: dict[str, str], body: bytes) -> None:
        if not key:
            if self.command == "GET" and query.get("list-type") == "2":
                self._list_objects(query)
                return
            raise _ProtocolError(400, "InvalidRequest")
        if query:
            self._multipart(key, query, body)
            return
        if self.command == "PUT":
            self._write(key, body)
            self._send(200, headers={"ETag": _etag(body)})
            return
        if self.command in {"GET", "HEAD"}:
            self._read(key)
            return
        if self.command == "DELETE":
            self.site.objects.pop(key, None)
            self._send(204)
            return
        raise _ProtocolError(405, "MethodNotAllowed")

    def _list_objects(self, query: dict[str, str]) -> None:
        prefix = query.get("prefix", "")
        token = query.get("continuation-token", "")
        encoding = query.get("encoding-type", "")
        max_keys = query.get("max-keys", "1000")
        if encoding not in {"", "url"} or not re.fullmatch(r"[0-9]{1,4}", max_keys) or int(max_keys) > 1000:
            raise _ProtocolError(400, "InvalidArgument")
        try:
            cursor = base64.b64decode(token, altchars=b"-_", validate=True).decode()
        except ValueError as error:
            raise _ProtocolError(400, "InvalidArgument") from error

        keys = sorted(key for key in self.site.objects if key.startswith(prefix) and key > cursor)
        limit = min(int(max_keys), self.site.page_size)
        page = keys[:limit]
        truncated = bool(page) and len(page) < len(keys)
        root = _result(
            "ListBucketResult",
            Name=self.site.bucket,
            Prefix=quote(prefix, safe="") if encoding else prefix,
            KeyCount=str(len(page)),
            MaxKeys=max_keys,
            IsTruncated=str(truncated).lower(),
        )
        if encoding:
            ET.SubElement(root, "EncodingType").text = encoding
        if token:
            ET.SubElement(root, "ContinuationToken").text = token
        if truncated:
            ET.SubElement(root, "NextContinuationToken").text = base64.urlsafe_b64encode(page[-1].encode()).decode()
        for key in page:
            content = self.site.objects[key]
            object_info = ET.SubElement(root, "Contents")
            ET.SubElement(object_info, "Key").text = quote(key, safe="") if encoding else key
            ET.SubElement(object_info, "ETag").text = _etag(content)
            ET.SubElement(object_info, "Size").text = str(len(content))
        self._xml(200, root)

    def _multipart(self, key: str, query: dict[str, str], body: bytes) -> None:
        if self.command == "POST" and query == {"uploads": ""}:
            upload_id = uuid4().hex
            self.site._uploads[upload_id] = _Upload(key)
            result = _result("InitiateMultipartUploadResult", Bucket=self.site.bucket, Key=key, UploadId=upload_id)
            self._xml(200, result)
            return
        upload_id = query.get("uploadId", "")
        upload = self.site._uploads.get(upload_id)
        if upload is None or upload.key != key:
            raise _ProtocolError(404, "NoSuchUpload")

        if self.command == "PUT" and query.keys() == {"partNumber", "uploadId"}:
            self._upload_part(upload, query["partNumber"], body)
            return
        if query.keys() == {"uploadId"}:
            if self.command == "POST":
                content = upload.assemble(body)
                self._write(key, content)
                del self.site._uploads[upload_id]
                result = _result("CompleteMultipartUploadResult", Bucket=self.site.bucket, Key=key, ETag=_etag(content))
                self._xml(200, result)
                return
            if self.command == "DELETE":
                del self.site._uploads[upload_id]
                self._send(204)
                return
        raise _ProtocolError(400, "InvalidRequest")

    def _upload_part(self, upload: _Upload, number: str, body: bytes) -> None:
        if not re.fullmatch(r"[0-9]{1,5}", number) or not 1 <= int(number) <= 10000:
            raise _ProtocolError(400, "InvalidArgument")
        upload.parts[int(number)] = body
        self._send(200, headers={"ETag": _etag(body)})

    def _read(self, key: str, *, headers: dict[str, str] | None = None) -> None:
        stored = self.site.objects.get(key)
        if stored is None:
            raise _ProtocolError(404, "NoSuchKey")
        self._send(200, self.site.readback.get(self.path, stored), headers={"ETag": _etag(stored), **(headers or {})})

    def _write(self, key: str, body: bytes) -> None:
        old = self.site.objects.get(key)
        if key in _MUTABLE_KEYS and old is not None:
            matches = self.headers.get("If-Match") == _etag(old) and "If-None-Match" not in self.headers
        else:
            matches = old is None and self.headers.get("If-None-Match") == "*" and "If-Match" not in self.headers
        if not matches:
            raise _ProtocolError(412, "PreconditionFailed")
        self.site.objects[key] = body

    def _xml(self, status: int, element: ET.Element) -> None:
        self._send(status, ET.tostring(element), headers={"Content-Type": "application/xml"})

    def _send(self, status: int, body: bytes = b"", *, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
