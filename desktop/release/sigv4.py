"""Sign path-style R2 requests with AWS Signature Version 4."""

import hashlib
import hmac
from datetime import UTC, datetime

from aiteam.clock import utc_now

_ALGORITHM = "AWS4-HMAC-SHA256"
_SCOPE_SUFFIX = "auto/s3/aws4_request"


class SigV4:
    def __init__(self, host: str, access_key_id: str, secret_access_key: str) -> None:
        self._host = host
        self._access_key_id = access_key_id
        self._secret = ("AWS4" + secret_access_key).encode()

    def headers(
        self,
        method: str,
        path: str,
        query: str,
        body: bytes,
        headers: dict[str, str],
        *,
        now: datetime | None = None,
    ) -> dict[str, str]:
        timestamp = (now or utc_now()).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        scope = f"{timestamp[:8]}/{_SCOPE_SUFFIX}"
        payload_hash = hashlib.sha256(body).hexdigest()
        signed = {name.lower(): " ".join(value.split()) for name, value in headers.items()}
        signed.update({"host": self._host, "x-amz-content-sha256": payload_hash, "x-amz-date": timestamp})
        names = sorted(signed)
        signed_names = ";".join(names)
        canonical_headers = "".join(f"{name}:{signed[name]}\n" for name in names)
        canonical_request = "\n".join((method, path, query, canonical_headers, signed_names, payload_hash))
        request_hash = hashlib.sha256(canonical_request.encode()).hexdigest()
        string_to_sign = "\n".join((_ALGORITHM, timestamp, scope, request_hash))

        key = self._secret
        for component in scope.split("/"):
            key = hmac.digest(key, component.encode(), "sha256")
        signature = hmac.digest(key, string_to_sign.encode(), "sha256").hex()
        signed["authorization"] = (
            f"{_ALGORITHM} Credential={self._access_key_id}/{scope}, "
            f"SignedHeaders={signed_names}, Signature={signature}"
        )
        return signed
