"""Exercise the fixture over HTTP with its own fixed SigV4 signing vector."""

import hashlib
import hmac
from http.client import HTTPConnection
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree as ET

from unit.desktop.fake_release_site import FakeReleaseSite

_DATE = "20260101T000000Z"
_SCOPE = "20260101/auto/s3/aws4_request"
# The SigV4 signing key for the fixture secret and the fixed scope above.
_SIGNING_KEY = bytes.fromhex("308daaf9c89975576df89f9b4353a6cd3f0c4db92ca023b968dbc29a8ba36359")


def _http(site, method, target, *, body=b"", headers=None):
    port = urlsplit(site.origin).port
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, target, body=body, headers={"User-Agent": "fixture-test", **(headers or {})})
        response = connection.getresponse()
        return response.status, response.headers, response.read()
    finally:
        connection.close()


def _signed_headers(method, canonical_target, body, conditions=None):
    # Test targets already use the expected wire encoding and query order.
    path, _, query = canonical_target.partition("?")
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {
        "host": "s3.test",
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": _DATE,
        **(conditions or {}),
    }
    names = sorted(headers)
    header_block = "".join(f"{name}:{headers[name]}\n" for name in names)
    signed = ";".join(names)
    request = f"{method}\n{path}\n{query}\n{header_block}\n{signed}\n{payload_hash}"
    to_sign = f"AWS4-HMAC-SHA256\n{_DATE}\n{_SCOPE}\n{hashlib.sha256(request.encode()).hexdigest()}"
    signature = hmac.digest(_SIGNING_KEY, to_sign.encode(), "sha256").hex()
    headers["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential=fake-access-key/{_SCOPE}, SignedHeaders={signed}, Signature={signature}"
    )
    return headers


def test_s3_validates_auth_and_payload_before_storing():
    with FakeReleaseSite() as site:
        target = f"/{site.bucket}/update/a%20b%2B%E4%B8%AD.tar.xz"
        payload = b"release bytes"
        headers = _signed_headers("PUT", target, payload, {"if-none-match": "*"})
        wrong_signature = dict(headers)
        wrong_signature["Authorization"] = headers["Authorization"][:-64] + "0" * 64

        assert _http(site, "PUT", target, body=payload)[0] == 403
        assert _http(site, "PUT", target, body=payload, headers=wrong_signature)[0] == 403
        assert _http(site, "PUT", target, body=b"wrong bytes", headers=headers)[0] == 400
        assert _http(site, "GET", target, headers=_signed_headers("GET", target, b""))[0] == 404

        status, response_headers, _ = _http(site, "PUT", target, body=payload, headers=headers)
        assert status == 200
        status, read_headers, downloaded = _http(site, "GET", target, headers=_signed_headers("GET", target, b""))
        assert (status, downloaded) == (200, payload)
        assert read_headers["ETag"] == response_headers["ETag"]


def test_website_serves_only_public_update_files_and_invited_installers():
    with FakeReleaseSite() as site:
        update = "/update/AI-Team-OS-1.19.0-beta.3-aarch64-apple-darwin.tar.xz"
        installer = "AI-Team-OS-1.19.0-beta.3-macos-arm64.dmg"
        site.objects.update({
            update[1:]: b"package",
            f"installers/{installer}": b"installer",
            "update/beta.json": b"beta",
            "update/stable.json": b"stable",
            "update/rehearsal.json": b"rehearsal",
            "update/latest.json": b"private",
            "update/AI-Team-OS-1.19.0-beta.3-unapproved.tar.xz": b"private",
            "manifests/1.19.0-beta.3.json": b"private",
        })

        for channel in ("beta", "stable", "rehearsal"):
            status, headers, body = _http(site, "GET", f"/update/{channel}.json")
            assert (status, headers["Cache-Control"], body) == (200, "no-store", channel.encode())
        assert _http(site, "GET", update)[::2] == (200, b"package")
        assert _http(site, "GET", f"/i/{site.invite}/{installer}")[::2] == (200, b"installer")
        for private_or_missing in (
            f"/i/invalid/{installer}",
            f"/i/{site.invite}/AI-Team-OS-9.9.9-macos-arm64.dmg",
            f"/installers/{installer}",
            f"/update/{installer}",
            "/update/latest.json",
            "/update/AI-Team-OS-1.19.0-beta.3-unapproved.tar.xz",
            "/update/AI-Team-OS-9.9.9-aarch64-apple-darwin.tar.xz",
            "/manifests/1.19.0-beta.3.json",
        ):
            assert _http(site, "GET", private_or_missing)[0] == 404, private_or_missing

        site.readback[update] = b"corrupt"
        site.errors[("GET", "/update/beta.json")] = 503
        assert _http(site, "GET", update)[::2] == (200, b"corrupt")
        assert _http(site, "GET", "/update/beta.json")[0] == 503
        del site.objects["update/rehearsal.json"]
        status, headers, _ = _http(site, "GET", "/update/rehearsal.json")
        assert (status, headers["Cache-Control"]) == (404, "no-store")


def _s3(site, method, path, *, body=b"", conditions=None):
    target = f"/{site.bucket}{path}"
    headers = _signed_headers(method, target, body, conditions)
    return _http(site, method, target, body=body, headers=headers)


def _start_upload(site, path):
    status, _, response = _s3(site, "POST", f"{path}?uploads=")
    assert status == 200
    upload_id = ET.fromstring(response).findtext("{*}UploadId")
    assert upload_id
    return upload_id


def _upload_part(site, path, upload_id, number, payload):
    status, headers, _ = _s3(site, "PUT", f"{path}?partNumber={number}&uploadId={upload_id}", body=payload)
    assert status == 200
    return headers["ETag"]


def _complete(site, path, upload_id, *etags):
    xml = ET.Element("CompleteMultipartUpload")
    for number, etag in enumerate(etags, 1):
        part = ET.SubElement(xml, "Part")
        ET.SubElement(part, "PartNumber").text = str(number)
        ET.SubElement(part, "ETag").text = etag
    return _s3(
        site, "POST", f"{path}?uploadId={upload_id}", body=ET.tostring(xml), conditions={"if-none-match": "*"}
    )


def test_multipart_is_invisible_until_all_parts_and_final_condition_pass():
    first = b"a" * (5 * 1024**2)
    last = b"final part"
    path = "/installers/AI-Team-OS-1.19.0-beta.3-windows-x64-setup.exe"
    with FakeReleaseSite(max_request_bytes=len(first)) as site:
        upload = _start_upload(site, path)
        etag1 = _upload_part(site, path, upload, 1, first)
        etag2 = _upload_part(site, path, upload, 2, last)
        assert _s3(site, "HEAD", path)[0] == 404
        assert _complete(site, path, upload, etag1, '"wrong"')[0] == 400

        status, _, response = _complete(site, path, upload, etag1, etag2)
        assert status == 200
        completed = ET.fromstring(response)
        assert completed.tag.endswith("CompleteMultipartUploadResult")
        status, headers, payload = _s3(site, "GET", path)
        assert (status, payload) == (200, first + last)
        assert headers["ETag"] == completed.findtext("{*}ETag")

        replacement = _start_upload(site, path)
        replacement_etag = _upload_part(site, path, replacement, 1, b"replacement")
        assert _complete(site, path, replacement, replacement_etag)[0] == 412
        assert _s3(site, "DELETE", f"{path}?uploadId={replacement}")[0] == 204
        assert _complete(site, path, replacement, replacement_etag)[0] == 404
        assert _s3(site, "GET", path)[::2] == (200, first + last)


def test_lists_encoded_keys_across_pages_after_a_delete():
    with FakeReleaseSite(page_size=1) as site:
        site.objects.update({"update/a +中": b"a", "update/b": b"b", "other/c": b"c"})
        canonical = f"/{site.bucket}?encoding-type=url&list-type=2&prefix=update%2F"
        request_target = f"/{site.bucket}?prefix=update%2F&list-type=2&encoding-type=url"
        status, _, response = _http(site, "GET", request_target, headers=_signed_headers("GET", canonical, b""))
        assert status == 200
        page = ET.fromstring(response)
        assert page.findtext("{*}IsTruncated") == "true"
        assert page.findtext("{*}EncodingType") == "url"
        assert [item.text for item in page.findall("{*}Contents/{*}Key")] == ["update%2Fa%20%2B%E4%B8%AD"]
        token = page.findtext("{*}NextContinuationToken")
        assert token

        assert _s3(site, "DELETE", "/update/a%20%2B%E4%B8%AD")[0] == 204
        assert _s3(site, "HEAD", "/update/a%20%2B%E4%B8%AD")[0] == 404
        status, _, response = _s3(
            site, "GET", f"?continuation-token={quote(token, safe='')}&encoding-type=url&list-type=2&prefix=update%2F"
        )
        assert status == 200
        page = ET.fromstring(response)
        assert page.findtext("{*}IsTruncated") == "false"
        assert not page.findtext("{*}NextContinuationToken")
        assert [item.text for item in page.findall("{*}Contents/{*}Key")] == ["update%2Fb"]


def test_put_requires_creation_condition_and_does_not_replace_an_immutable_object():
    with FakeReleaseSite(max_request_bytes=16) as site:
        path = "/installers/immutable"
        create_only = {"if-none-match": "*"}
        first = b"x" * 16
        assert _s3(site, "PUT", path, body=first)[0] == 412
        assert _s3(site, "PUT", path, body=first + b"x", conditions=create_only)[0] == 413
        assert _s3(site, "HEAD", path)[0] == 404
        assert _s3(site, "PUT", path, body=first, conditions=create_only)[0] == 200
        status, headers, payload = _s3(site, "HEAD", path)
        assert (status, headers["Content-Length"], payload) == (200, "16", b"")
        assert _s3(site, "PUT", path, body=b"replace", conditions=create_only)[0] == 412
        assert _s3(site, "PUT", path, body=b"replace", conditions={"if-match": headers["ETag"]})[0] == 412
        assert _s3(site, "GET", path)[::2] == (200, first)


def test_default_body_limit_rejects_oversize_before_reading_request_body():
    with FakeReleaseSite() as site:
        target = f"/{site.bucket}/installers/oversized"
        headers = _signed_headers("PUT", target, b"", {"if-none-match": "*"})
        headers["Content-Length"] = str(16 * 1024**2 + 1)
        assert _http(site, "PUT", target, headers=headers)[0] == 413


def test_manifest_changes_require_the_current_etag_signed_with_the_request():
    with FakeReleaseSite() as site:
        path = "/update/stable.json"
        create_only = {"if-none-match": "*"}
        assert _s3(site, "PUT", path, body=b"old", conditions=create_only)[0] == 200
        status, headers, _ = _s3(site, "HEAD", path)
        assert status == 200
        old_etag = headers["ETag"]
        target = f"/{site.bucket}{path}"
        unsigned_condition = _signed_headers("PUT", target, b"new") | {"if-match": old_etag}
        assert _http(site, "PUT", target, body=b"new", headers=unsigned_condition)[0] == 403
        assert _s3(site, "PUT", path, body=b"new", conditions={"if-match": old_etag})[0] == 200
        assert _s3(site, "PUT", path, body=b"stale", conditions={"if-match": old_etag})[0] == 412
        assert _http(site, "GET", path)[::2] == (200, b"new")
