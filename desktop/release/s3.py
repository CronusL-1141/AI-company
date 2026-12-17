"""Path-style R2 transport for desktop releases."""

import http.client
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Self
from urllib.parse import quote, unquote
from xml.etree import ElementTree

from .sigv4 import SigV4

_LOG = logging.getLogger(__name__)
_CREATE_ONLY = {"if-none-match": "*"}
_MANIFEST_LIMIT = 1024 * 1024
_PART_SIZE = 16 * 1024 * 1024
_TIMEOUT_SECONDS = 60
_XML_LIMIT = 8 * 1024 * 1024
_S3_NAMESPACE = "http://s3.amazonaws.com/doc/2006-03-01/"
_R2_ORIGIN = re.compile(r"https://([0-9a-f]{32}(?:\.(?:eu|fedramp))?\.r2\.cloudflarestorage\.com)(?::443)?")
_LOCAL_ORIGIN = re.compile(r"http://(127\.0\.0\.1:([1-9][0-9]{0,4}))")


class S3Error(RuntimeError):
    """The request failed or returned a response that could not be verified."""


class PreconditionFailed(S3Error):  # noqa: N818
    """A conditional write found an existing or changed object."""


def _connection(endpoint: str) -> tuple[str, http.client.HTTPConnection]:
    origin = endpoint.lower().removesuffix("/")
    if match := _R2_ORIGIN.fullmatch(origin):
        host = match[1]
        return host, http.client.HTTPSConnection(host, timeout=_TIMEOUT_SECONDS)
    if (match := _LOCAL_ORIGIN.fullmatch(origin)) and int(match[2]) <= 65535:
        host = match[1]
        return host, http.client.HTTPConnection(host, timeout=_TIMEOUT_SECONDS)
    raise S3Error("Expected an HTTPS R2 endpoint or a loopback HTTP test endpoint")


def _etag(value: str | None) -> str:
    if value is None or re.fullmatch(r'"[\x21\x23-\x7e]+"', value) is None:
        raise S3Error("Expected a quoted S3 ETag")
    return value


def _read_limited(response: http.client.HTTPResponse, limit: int) -> bytes:
    declared = response.length
    if declared is not None and declared > limit:
        raise S3Error("S3 response exceeds the permitted size")
    body = response.read(limit + 1)
    if len(body) > limit:
        raise S3Error("S3 response exceeds the permitted size")
    if declared is not None and len(body) != declared:
        raise S3Error("S3 response was truncated")
    return body


def _is_element(element: ElementTree.Element, name: str) -> bool:
    return element.tag in (name, f"{{{_S3_NAMESPACE}}}{name}")


def _xml(response: http.client.HTTPResponse, root: str, *, conditional: bool = False) -> ElementTree.Element:
    body = _read_limited(response, _XML_LIMIT)
    try:
        element = ElementTree.fromstring(body.lstrip())
    except ElementTree.ParseError:
        raise S3Error(f"Invalid S3 {root} response") from None
    if _is_element(element, "Error"):
        code = element.findtext("{*}Code")
        if conditional and code in ("ConditionalRequestConflict", "PreconditionFailed"):
            raise PreconditionFailed("S3 conditional write failed")
        raise S3Error(f"S3 returned an error for {root}")
    if not _is_element(element, root):
        raise S3Error(f"Expected S3 {root} response")
    return element


def _text(element: ElementTree.Element, name: str) -> str:
    value = element.findtext(f"{{*}}{name}")
    if not value:
        raise S3Error(f"Missing {name} in S3 response")
    return value


def _file_parts(source: BinaryIO, size: int) -> Iterator[bytes]:
    remaining = size
    while True:
        length = min(remaining, _PART_SIZE)
        part = source.read(length)
        remaining -= length
        if len(part) != length or (not remaining and source.read(1)):
            raise S3Error("Upload file size changed during read")
        yield part
        if not remaining:
            return


class S3:
    def __init__(self, endpoint: str, bucket: str, access_key_id: str, secret_access_key: str) -> None:
        if re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket) is None:
            raise S3Error("Invalid R2 bucket name")
        if re.fullmatch(r"[A-Za-z0-9_-]+", access_key_id) is None or not secret_access_key:
            raise S3Error("Invalid R2 credentials")
        host, self._http = _connection(endpoint)
        self._signer = SigV4(host, access_key_id, secret_access_key)
        self._bucket_path = "/" + bucket

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.disconnect()

    def disconnect(self) -> None:
        """Let go of the connection before a long pause, or the server drops it. The next request opens another."""
        self._http.close()

    def _object_path(self, key: str) -> str:
        if not key:
            raise S3Error("Expected a nonempty S3 object key")
        return self._bucket_path + "/" + quote(key, safe="/")

    @contextmanager
    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        statuses: tuple[int, ...] = (200,),
    ) -> Iterator[http.client.HTTPResponse]:
        pairs = sorted((quote(name, safe=""), quote(value, safe="")) for name, value in (query or {}).items())
        canonical_query = "&".join(f"{name}={value}" for name, value in pairs)
        target = path + "?" + canonical_query if canonical_query else path
        signed = self._signer.headers(method, path, canonical_query, body, headers or {})
        conditional = "if-match" in signed or "if-none-match" in signed

        try:
            self._http.request(method, target, body=body or None, headers=signed)
            with self._http.getresponse() as response:
                try:
                    if conditional and response.status in (409, 412):
                        raise PreconditionFailed(f"S3 conditional write failed (HTTP {response.status})")
                    if response.status not in statuses:
                        raise S3Error(f"S3 {method} failed (HTTP {response.status})")
                    yield response
                finally:
                    if not response.isclosed():
                        self._http.close()
        except (OSError, http.client.HTTPException) as error:
            self._http.close()
            raise S3Error(f"S3 {method} failed ({type(error).__name__})") from None

    def read(self, key: str) -> tuple[bytes, str] | None:
        """Read a small manifest and the ETag needed for a conditional replacement."""
        with self._request("GET", self._object_path(key), statuses=(200, 404)) as response:
            if response.status == 404:
                return None
            return _read_limited(response, _MANIFEST_LIMIT), _etag(response.headers.get("ETag"))

    def put(self, key: str, body: bytes, *, etag: str | None = None) -> None:
        """Create a JSON manifest or replace the version identified by its ETag."""
        if len(body) > _MANIFEST_LIMIT:
            raise S3Error("S3 manifest exceeds the permitted size")
        condition = _CREATE_ONLY if etag is None else {"if-match": _etag(etag)}
        headers = {"cache-control": "no-store", "content-type": "application/json", **condition}
        self._put_object(self._object_path(key), body, headers)

    def _put_object(self, path: str, body: bytes, headers: dict[str, str]) -> None:
        with self._request("PUT", path, body=body, headers=headers) as response:
            _read_limited(response, 0)

    def exists(self, key: str) -> bool:
        with self._request("HEAD", self._object_path(key), statuses=(200, 404)) as response:
            _read_limited(response, 0)
            return response.status == 200

    def delete(self, key: str) -> None:
        with self._request("DELETE", self._object_path(key), statuses=(204,)) as response:
            _read_limited(response, 0)

    def keys(self, prefix: str) -> Iterator[str]:
        query = {"encoding-type": "url", "list-type": "2", "prefix": prefix}
        seen_tokens: set[str] = set()
        while True:
            with self._request("GET", self._bucket_path, query=query) as response:
                page = _xml(response, "ListBucketResult")
            truncated = _text(page, "IsTruncated")
            if truncated not in ("true", "false"):
                raise S3Error("Invalid IsTruncated in S3 response")
            encoded = page.findtext("{*}EncodingType") == "url"
            for entry in page.findall("{*}Contents"):
                key = _text(entry, "Key")
                try:
                    decoded = unquote(key, errors="strict") if encoded else key
                except UnicodeDecodeError:
                    raise S3Error("Invalid URL-encoded key in S3 response") from None
                yield decoded
            if truncated == "false":
                return
            token = _text(page, "NextContinuationToken")
            if token in seen_tokens:
                raise S3Error("S3 repeated a continuation token")
            seen_tokens.add(token)
            query["continuation-token"] = token

    def create_file(self, key: str, path: Path) -> None:
        """Upload a file without replacing an object, switching to multipart above 16 MiB."""
        object_path = self._object_path(key)
        try:
            with path.open("rb") as source:
                size = os.fstat(source.fileno()).st_size
                parts = _file_parts(source, size)
                if size > _PART_SIZE:
                    self._multipart(object_path, parts)
                else:
                    self._put_object(
                        object_path, next(parts), {"content-type": "application/octet-stream", **_CREATE_ONLY},
                    )
        except OSError:
            raise S3Error("Could not read the upload file") from None

    def _multipart(self, path: str, parts: Iterator[bytes]) -> None:
        with self._request(
            "POST", path, query={"uploads": ""}, headers={"content-type": "application/octet-stream"},
        ) as response:
            upload_id = _text(_xml(response, "InitiateMultipartUploadResult"), "UploadId")
        query = {"uploadId": upload_id}
        try:
            body = self._upload_parts(path, query, parts)
            with self._request(
                "POST", path, query=query, body=body, headers={"content-type": "application/xml", **_CREATE_ONLY},
            ) as response:
                result = _xml(response, "CompleteMultipartUploadResult", conditional=True)
                _etag(result.findtext("{*}ETag"))
        except BaseException:
            # Interruption or any failed part must leave the original error visible.
            try:
                with self._request("DELETE", path, query=query, statuses=(204, 404)) as response:
                    if response.status == 204:
                        _read_limited(response, 0)
            except S3Error as error:
                _LOG.warning("S3 multipart abort failed: %s", error)
            raise

    def _upload_parts(self, path: str, query: dict[str, str], parts: Iterator[bytes]) -> bytes:
        completed = ElementTree.Element("CompleteMultipartUpload")
        for number, data in enumerate(parts, 1):
            part_number = str(number)
            with self._request("PUT", path, query=query | {"partNumber": part_number}, body=data) as response:
                _read_limited(response, 0)
                etag = _etag(response.headers.get("ETag"))
            part = ElementTree.SubElement(completed, "Part")
            ElementTree.SubElement(part, "PartNumber").text = part_number
            ElementTree.SubElement(part, "ETag").text = etag
        return ElementTree.tostring(completed, encoding="utf-8")
