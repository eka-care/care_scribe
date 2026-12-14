"""A Vaarta handoff: a key pair the note is encrypted to, and a one-time state that brings it back.

The private key lives only in the cache, under the state, until the return uses it up.
"""

import base64
import binascii
import hashlib
import json
import secrets
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
from authlib.jose import JsonWebEncryption, JsonWebKey
from authlib.jose.errors import JoseError
from django.conf import settings
from django.core.cache import cache

CACHE_PREFIX = "care_scribe:vaarta_handoff:"
ALG = "RSA-OAEP-256"
ENC = "A256GCM"
KEY_BITS = 2048
FETCH_TIMEOUT_SECONDS = 10
MAX_NOTE_BYTES = 5 * 1024 * 1024

DEFAULTS = {
    "VAARTA_HANDOFF_TTL": 3600,
    # Origins a doc_url may point at: Vaarta itself and the blob store it presigns on.
    "VAARTA_DOC_ORIGINS": [
        "https://vtt1.nha.gov.in",
        "https://cdacchndstvals3arc.ipstorage.tatacommunications.com",
    ],
    "VAARTA_QUESTIONNAIRE": "nha_vtt_v2",
    # Empty: core CURRENT_DOMAIN.
    "FRONTEND_URL": "",
    # Empty: the URL the handoff request came in on.
    "CALLBACK_BASE_URL": "",
}


def plugin_setting(name: str):
    return settings.PLUGIN_CONFIGS.get("care_scribe", {}).get(name, DEFAULTS[name])


class HandoffError(Exception):
    """A return that cannot be filed; reason is a stable code for logs and the frontend."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Handoff:
    kid: str
    private_jwk: dict
    user_id: int
    encounter_id: int


def state_ref(state: str) -> str:
    """A short hash of the state, safe to log; the state itself is a credential."""
    return hashlib.sha256(state.encode()).hexdigest()[:12]


def start_handoff(user, encounter) -> tuple[dict, str]:
    """Makes the key pair and state, keeps the private half in the cache; returns (public JWK, state)."""
    key = JsonWebKey.generate_key("RSA", KEY_BITS, is_private=True)
    public = key.as_dict()
    kid = public["kid"]
    state = secrets.token_urlsafe(32)
    cache.set(
        CACHE_PREFIX + state,
        {
            "kid": kid,
            "private_jwk": key.as_dict(is_private=True),
            "user_id": user.id,
            "encounter_id": encounter.id,
        },
        timeout=int(plugin_setting("VAARTA_HANDOFF_TTL")),
    )
    return {"kty": public["kty"], "n": public["n"], "e": public["e"], "kid": kid}, state


def take_handoff(state: str) -> Handoff | None:
    """The handoff for this state, used up on the first call; None when unknown, expired or already used."""
    if not state:
        return None
    data = cache.get(CACHE_PREFIX + state)
    # Only the caller whose delete removes the entry gets it, so two returns cannot both use one state.
    if data is None or not cache.delete(CACHE_PREFIX + state):
        return None
    return Handoff(**data)


def doc_origin_allowed(doc_url: str) -> bool:
    parts = urlsplit(doc_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    return origin in plugin_setting("VAARTA_DOC_ORIGINS")


def doc_host(doc_url: str) -> str:
    return urlsplit(doc_url).netloc


def fetch_note(doc_url: str) -> str:
    """The note at doc_url as text; only allowed origins, no redirects, size capped."""
    if not doc_origin_allowed(doc_url):
        raise HandoffError("doc_host_not_allowed", doc_host(doc_url))
    try:
        with requests.get(
            doc_url,
            timeout=FETCH_TIMEOUT_SECONDS,
            allow_redirects=False,
            stream=True,
        ) as res:
            if res.status_code != 200:
                raise HandoffError("doc_fetch_failed", f"status {res.status_code}")
            body = res.raw.read(MAX_NOTE_BYTES + 1, decode_content=True)
    except requests.RequestException as e:
        raise HandoffError("doc_fetch_failed", type(e).__name__) from e
    if len(body) > MAX_NOTE_BYTES:
        raise HandoffError("doc_too_large", f"over {MAX_NOTE_BYTES} bytes")
    return body.decode().strip()


def decrypt_note(token: str, handoff: Handoff) -> dict:
    """The FHIR bundle inside a compact JWE made for this handoff's key."""
    if token.startswith("{"):
        raise HandoffError("note_not_encrypted")
    try:
        segment = token.split(".")[0]
        header = json.loads(
            base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
        )
    except (ValueError, binascii.Error) as e:
        raise HandoffError("decrypt_failed", type(e).__name__) from e
    if not isinstance(header, dict):
        raise HandoffError("decrypt_failed", "header not an object")
    if header.get("kid") != handoff.kid:
        raise HandoffError("key_mismatch")
    if header.get("alg") != ALG or header.get("enc") != ENC:
        raise HandoffError("decrypt_failed", "unexpected alg or enc")
    try:
        key = JsonWebKey.import_key(handoff.private_jwk)
        plaintext = JsonWebEncryption().deserialize_compact(token, key)["payload"]
        bundle = json.loads(plaintext)
    except (JoseError, ValueError) as e:
        raise HandoffError("decrypt_failed", type(e).__name__) from e
    if not isinstance(bundle, dict):
        raise HandoffError("bundle_invalid", "not a JSON object")
    return bundle


def frontend_url() -> str:
    url = plugin_setting("FRONTEND_URL") or settings.CURRENT_DOMAIN
    if "://" not in url:
        local = url.startswith(("localhost", "127.0.0.1"))
        url = ("http://" if local else "https://") + url
    return url.rstrip("/")


def encounter_path(encounter) -> str:
    return (
        f"{frontend_url()}/facility/{encounter.facility.external_id}"
        f"/patient/{encounter.patient.external_id}/encounter/{encounter.external_id}"
    )
