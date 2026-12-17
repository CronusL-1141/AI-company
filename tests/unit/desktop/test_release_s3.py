import hashlib
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.request import ProxyHandler, build_opener
from xml.etree import ElementTree

import pytest
from unit.desktop.fake_release_site import FakeReleaseSite

from desktop.release.readback import ReadbackError, Website
from desktop.release.s3 import S3, PreconditionFailed, S3Error
from desktop.release.sigv4 import SigV4


class ScriptedS3:
    def __init__(self) -> None:
        self.endpoint = ""
        self.replies: deque[tuple[int, dict[str, str], bytes]] = deque()
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []

    def client(self) -> S3:
        return S3(self.endpoint, "release-test", "release-test-key", "release-test-secret")

    def reply(self, status: int, body: bytes = b"", **headers: str) -> None:
        headers.setdefault("Content-Length", str(len(body)))
        if status >= 300:
            headers.setdefault("Connection", "close")
        self.replies.append((status, headers, body))


@pytest.fixture
def wire() -> Iterator[ScriptedS3]:
    site = ScriptedS3()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle_request(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            headers = {name.lower(): value for name, value in self.headers.items()}
            site.requests.append((self.command, self.path, headers, body))
            status, response_headers, response_body = site.replies.popleft()
            self.send_response_only(status)
            for name, value in response_headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response_body)

        do_DELETE = do_GET = do_HEAD = do_POST = do_PUT = handle_request  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        site.endpoint = f"http://127.0.0.1:{server.server_port}/"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield site
        finally:
            server.shutdown()
            thread.join()


def test_signature_matches_fixed_r2_vector() -> None:
    # The expected signature was calculated with OpenSSL from the SigV4 canonical request.
    signer = SigV4(
        "0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com",
        "VECTORKEY",
        "vector-test-secret",
    )

    headers = signer.headers(
        "POST",
        "/release/update/a%2Bb%20%E4%B8%AD.tar.xz",
        "uploadId=t%2B%2F%3D",
        b"<CompleteMultipartUpload/>",
        {"content-type": "application/xml", "if-none-match": "*"},
        now=datetime(2013, 5, 24, tzinfo=UTC),
    )

    assert headers["authorization"] == (
        "AWS4-HMAC-SHA256 Credential=VECTORKEY/20130524/auto/s3/aws4_request, "
        "SignedHeaders=content-type;host;if-none-match;x-amz-content-sha256;x-amz-date, "
        "Signature=9d2e3ca264b7c47332832a09234506da8d0507766594fe574a89ef5c89191bb6"
    )


def test_manifest_put_uses_etag_for_conditional_update(wire: ScriptedS3) -> None:
    wire.reply(200)
    wire.reply(200, b'{"version": 1}', ETag='"etag-1"')
    wire.reply(412, b"<Error><Code>PreconditionFailed</Code></Error>")
    wire.reply(200)
    key = "update/beta + 中.json"

    with wire.client() as s3:
        s3.put(key, b'{"version": 1}')
        assert s3.read(key) == (b'{"version": 1}', '"etag-1"')
        with pytest.raises(PreconditionFailed):
            s3.put(key, b'{"version": 2}', etag='"stale"')
        s3.put(key, b'{"version": 2}', etag='"etag-1"')

    path = "/release-test/update/beta%20%2B%20%E4%B8%AD.json"
    assert [(method, target) for method, target, _, _ in wire.requests] == [
        ("PUT", path), ("GET", path), ("PUT", path), ("PUT", path),
    ]
    first = wire.requests[0][2]
    assert first["if-none-match"] == "*"
    assert first["cache-control"] == "no-store"
    assert first["content-type"] == "application/json"
    assert wire.requests[3][2]["if-match"] == '"etag-1"'
    assert "if-none-match" not in wire.requests[3][2]


def test_redirect_is_rejected_without_sending_another_request(wire: ScriptedS3) -> None:
    wire.reply(307, b"release-test-secret", Location=f"{wire.endpoint}other-server")

    with wire.client() as s3, pytest.raises(S3Error, match="307") as error:
        s3.put("update/beta.json", b"{}")

    assert "release-test-key" not in str(error.value)
    assert "release-test-secret" not in str(error.value)
    assert len(wire.requests) == 1


def test_read_treats_missing_object_as_absent(wire: ScriptedS3) -> None:
    wire.reply(404, b"<Error><Code>NoSuchKey</Code></Error>")

    with wire.client() as s3:
        assert s3.read("update/missing.json") is None


@pytest.mark.parametrize(
    ("body", "length", "message"),
    [
        pytest.param(b"{}", "1048577", "permitted size", id="oversized"),
        pytest.param(b"{}", "3", "truncated", id="truncated"),
    ],
)
def test_read_rejects_oversized_or_truncated_manifest(
    wire: ScriptedS3, body: bytes, length: str, message: str,
) -> None:
    wire.reply(200, body, ETag='"e"', Connection="close", **{"Content-Length": length})

    with wire.client() as s3, pytest.raises(S3Error, match=message):
        s3.read("update/beta.json")


def test_head_checks_existence_and_delete_uses_the_exact_object_key(wire: ScriptedS3) -> None:
    wire.reply(200, **{"Content-Length": "100000000"})
    wire.reply(204)
    wire.reply(404)
    key = "installers/../literal.tar.xz"

    with wire.client() as s3:
        assert s3.exists(key)
        s3.delete(key)
        assert not s3.exists(key)

    path = "/release-test/installers/../literal.tar.xz"
    assert [(method, target) for method, target, _, _ in wire.requests] == [
        ("HEAD", path), ("DELETE", path), ("HEAD", path),
    ]


def test_list_objects_follows_opaque_pagination_token(wire: ScriptedS3) -> None:
    wire.reply(200, b'''<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <EncodingType>url</EncodingType>
  <IsTruncated>true</IsTruncated>
  <Contents><Key>update%2Fa%252B</Key></Contents>
  <NextContinuationToken>a+/=&amp;</NextContinuationToken>
</ListBucketResult>''')
    wire.reply(200, b'''<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <EncodingType>url</EncodingType>
  <IsTruncated>false</IsTruncated>
  <Contents><Key>update%2F%2B%20%E4%B8%AD</Key></Contents>
</ListBucketResult>''')

    with wire.client() as s3:
        assert list(s3.keys("update/")) == ["update/a%2B", "update/+ 中"]

    assert [target for _, target, _, _ in wire.requests] == [
        "/release-test?encoding-type=url&list-type=2&prefix=update%2F",
        "/release-test?continuation-token=a%2B%2F%3D%26&encoding-type=url&list-type=2&prefix=update%2F",
    ]


def _artifact(tmp_path: Path, size: int) -> Path:
    path = tmp_path / "release.tar.xz"
    with path.open("wb") as stream:
        stream.truncate(size)
    return path


def _reply_upload_parts(wire: ScriptedS3) -> None:
    wire.reply(
        200,
        b'<InitiateMultipartUploadResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        b"<UploadId>id+/=</UploadId></InitiateMultipartUploadResult>",
    )
    wire.reply(200, ETag='"first"')
    wire.reply(200, ETag='"second"')


def test_file_of_exactly_16_mib_uses_a_conditional_single_put(wire: ScriptedS3, tmp_path: Path) -> None:
    wire.reply(200)
    path = _artifact(tmp_path, 16 * 1024 * 1024)

    with wire.client() as s3:
        s3.create_file("update/release.tar.xz", path)

    [(method, target, headers, body)] = wire.requests
    assert (method, target) == ("PUT", "/release-test/update/release.tar.xz")
    assert headers["if-none-match"] == "*"
    assert len(body) == 16 * 1024 * 1024


def test_multipart_completes_with_ordered_parts_and_the_atomic_condition(wire: ScriptedS3, tmp_path: Path) -> None:
    _reply_upload_parts(wire)
    wire.reply(200, b' \n<?xml version="1.0"?><CompleteMultipartUploadResult>'
               b'<ETag>"done"</ETag></CompleteMultipartUploadResult>')
    path = _artifact(tmp_path, 16 * 1024 * 1024 + 7)

    with wire.client() as s3:
        s3.create_file("update/release.tar.xz", path)

    target = "/release-test/update/release.tar.xz"
    assert [(method, uri) for method, uri, _, _ in wire.requests] == [
        ("POST", f"{target}?uploads="),
        ("PUT", f"{target}?partNumber=1&uploadId=id%2B%2F%3D"),
        ("PUT", f"{target}?partNumber=2&uploadId=id%2B%2F%3D"),
        ("POST", f"{target}?uploadId=id%2B%2F%3D"),
    ]
    assert [len(request[3]) for request in wire.requests[1:3]] == [16 * 1024 * 1024, 7]
    headers, xml = wire.requests[3][2:]
    assert headers["if-none-match"] == "*"
    assert "if-none-match" in headers["authorization"].split("SignedHeaders=")[1].split(",")[0]
    parts = ElementTree.fromstring(xml).findall("Part")
    assert [(part.findtext("PartNumber"), part.findtext("ETag")) for part in parts] == [
        ("1", '"first"'), ("2", '"second"'),
    ]


@pytest.mark.parametrize(
    ("status", "response", "error"),
    [
        pytest.param(409, b"", PreconditionFailed, id="conflict"),
        pytest.param(412, b"", PreconditionFailed, id="existing-object"),
        pytest.param(
            200, b" \n<Error><Code>PreconditionFailed</Code></Error>",
            PreconditionFailed, id="embedded-condition",
        ),
        pytest.param(200, b"<Error><Code>InternalError</Code></Error>", S3Error, id="embedded-error"),
        pytest.param(200, b"<CompleteMultipartUploadResult>", S3Error, id="incomplete-xml"),
    ],
)
def test_failed_multipart_completion_is_aborted(
    wire: ScriptedS3, tmp_path: Path, status: int, response: bytes, error: type[S3Error],
) -> None:
    _reply_upload_parts(wire)
    wire.reply(status, response)
    wire.reply(204)

    with wire.client() as s3, pytest.raises(error) as raised:
        s3.create_file("update/release.tar.xz", _artifact(tmp_path, 16 * 1024 * 1024 + 1))

    assert type(raised.value) is error
    assert wire.requests[-1][:2] == ("DELETE", "/release-test/update/release.tar.xz?uploadId=id%2B%2F%3D")


def test_failed_part_is_aborted_without_trying_to_complete(wire: ScriptedS3, tmp_path: Path) -> None:
    wire.reply(200, b"<InitiateMultipartUploadResult><UploadId>upload</UploadId></InitiateMultipartUploadResult>")
    wire.reply(403, b"<Error><Code>AccessDenied</Code></Error>")
    wire.reply(204)

    with wire.client() as s3, pytest.raises(S3Error, match="403"):
        s3.create_file("installers/linux.deb", _artifact(tmp_path, 16 * 1024 * 1024 + 1))

    assert [(method, target) for method, target, _, _ in wire.requests] == [
        ("POST", "/release-test/installers/linux.deb?uploads="),
        ("PUT", "/release-test/installers/linux.deb?partNumber=1&uploadId=upload"),
        ("DELETE", "/release-test/installers/linux.deb?uploadId=upload"),
    ]


@pytest.mark.parametrize(
    "origin",
    [
        "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com.example.net",
        "http://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com",
        "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com/bucket",
        "http://localhost:54321",
        "http://127.0.0.1",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:54321?redirect=example.net",
    ],
)
def test_endpoint_must_be_a_trusted_origin(origin: str) -> None:
    with pytest.raises(S3Error, match="endpoint"):
        S3(origin, "release-test", "release-test-key", "release-test-secret")


@pytest.mark.parametrize("key", ["", None], ids=["empty", "null"])
def test_object_delete_requires_a_key(wire: ScriptedS3, key: str | None) -> None:
    wire.reply(204)
    with wire.client() as s3, pytest.raises(S3Error, match="nonempty S3 object key"):
        s3.delete(key)

    assert not wire.requests


def test_release_round_trip_with_independent_s3_and_website(tmp_path: Path) -> None:
    key = "update/AI-Team-OS-1.19.0-beta.1-aarch64-apple-darwin.tar.xz"
    manifest = "update/beta.json"
    path = _artifact(tmp_path, 16 * 1024 * 1024 + 1)
    with path.open("rb") as source:
        original = hashlib.file_digest(source, "sha256").hexdigest()

    with FakeReleaseSite(page_size=1) as site:
        credentials = (site.endpoint, site.bucket, site.access_key_id, site.secret_access_key)
        with S3(*credentials) as publisher:
            publisher.create_file(key, path)
            publisher.put(manifest, b'{"version": 1}')
        with S3(*credentials) as publisher:
            assert publisher.exists(key)
            assert list(publisher.keys("update/")) == [key, manifest]
            previous = publisher.read(manifest)
            assert previous is not None and previous[0] == b'{"version": 1}'
            publisher.put(manifest, b'{"version": 2}', etag=previous[1])
            with pytest.raises(PreconditionFailed):
                publisher.put(manifest, b'{"version": 3}', etag=previous[1])
            with path.open("r+b") as replacement:
                replacement.write(b"z")
            with pytest.raises(PreconditionFailed):
                publisher.create_file(key, path)

        client = build_opener(ProxyHandler({}))
        with client.open(f"{site.origin}/{key}", timeout=5) as download:
            assert hashlib.file_digest(download, "sha256").hexdigest() == original
        with client.open(f"{site.origin}/{manifest}", timeout=5) as download:
            assert download.read() == b'{"version": 2}'
            assert download.headers["Cache-Control"] == "no-store"
        with S3(*credentials) as publisher:
            publisher.delete(key)
            assert not publisher.exists(key)
            assert list(publisher.keys("update/")) == [manifest]


def test_idle_connection_is_dropped_unless_released_first() -> None:
    with FakeReleaseSite(idle_limit=1) as site:
        site.objects["update/beta.json"] = b"{}"
        pages = Website(site.invite, origin=site.origin)
        with S3(site.endpoint, site.bucket, site.access_key_id, site.secret_access_key) as store:
            assert store.read("update/beta.json") is not None
            pages.channel("update/beta.json", b"{}")
            with pytest.raises(S3Error, match="RemoteDisconnected|ConnectionResetError|BrokenPipeError"):
                store.read("update/beta.json")
            assert store.read("update/beta.json") is not None
            store.disconnect()
            pages.channel("update/beta.json", b"{}")
            assert store.read("update/beta.json") is not None


def test_site_readback_names_the_tool_and_nothing_else(wire):
    wire.reply(200, b"{}", **{"Cache-Control": "no-store"})
    Website("fixture", origin=wire.endpoint.rstrip("/")).channel("update/beta.json", b"{}")
    headers = wire.requests[0][2]
    assert headers.pop("user-agent") == "desktop-release/1"
    assert headers.keys() == {"host", "accept-encoding", "cache-control"}


@pytest.mark.parametrize("policy", ["", "no-cache", "public, max-age=60", "foo-no-store"])
def test_user_manifest_readback_requires_no_store(wire, policy):
    raw = b'{"version": "1.19.0"}'
    wire.reply(200, raw, **{"Cache-Control": policy})
    site = Website("fixture", origin=wire.endpoint.rstrip("/"))
    with pytest.raises(ReadbackError, match="no-store"):
        site.channel("update/beta.json", raw)
