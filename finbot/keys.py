"""Signing keys that never leave KMS: grants signed with an asymmetric key, audit records MACed.

docs/security.md section 5 sets the rule: no static keys and no shared secret in a pod. Two
keys used to break it, both long-lived values read from environment variables:

    FINBOT_GRANT_KEY   HMAC key that signs per-turn delegation grants
    FINBOT_AUDIT_KEY   HMAC key for the audit hash chain

In production they are replaced by KMS keys the pods can use but never read:

    KmsGrantSigner   ES256 with an ECC_NIST_P256 SIGN_VERIFY key. Workers may kms:Sign; anyone
                     who verifies (the bot, remote tool services) needs only the public key, so a
                     breached tool service holds nothing that can mint a grant.
    KmsAuditMac      HMAC-SHA256 with an HMAC_256 GENERATE_VERIFY_MAC key. Writers may
                     kms:GenerateMac; the verifier may kms:VerifyMac. Nobody holds the key.

Rotation: the audit HMAC key and a new grant key are created in KMS; a grant's header names the
key that signed it (kid), and verifiers keep the previous public key for the grant lifetime.
The env-var forms stay for development and tests (HmacSigner, plain HMAC in auditlog), and
FINBOT_REQUIRE_KMS_KEYS=1 refuses to start a pod that would fall back to them.
"""
from __future__ import annotations

import hashlib
import hmac
from typing import Any, Protocol


class Signer(Protocol):
    alg: str
    kid: str

    def sign(self, data: bytes) -> bytes: ...

    def verify(self, data: bytes, signature: bytes) -> bool: ...


class HmacSigner:
    """HS256 with a key held in memory. Development, tests and a single in-process worker."""
    alg = "HS256"

    def __init__(self, key: bytes, kid: str = "g1"):
        if len(key) < 32:
            raise ValueError("FINBOT_GRANT_KEY must be at least 32 bytes")
        self._key, self.kid = key, kid

    def sign(self, data: bytes) -> bytes:
        return hmac.new(self._key, data, hashlib.sha256).digest()

    def verify(self, data: bytes, signature: bytes) -> bool:
        return hmac.compare_digest(self.sign(data), signature)


def _raw_to_der(raw: bytes) -> bytes:
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    if len(raw) != 64:
        raise ValueError("ES256 signature must be 64 bytes")
    return encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))


def _der_to_raw(der: bytes) -> bytes:
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    r, s = decode_dss_signature(der)
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


class PublicKeyVerifier:
    """ES256 verification with a P-256 public key (DER SubjectPublicKeyInfo, as KMS GetPublicKey
    returns it). This is all a tool service needs; it cannot sign."""
    alg = "ES256"

    def __init__(self, public_key_der: bytes, kid: str):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import load_der_public_key
        key = load_der_public_key(public_key_der)
        if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
            raise ValueError("grant verification key must be an ECC_NIST_P256 public key")
        self._key, self.kid = key, kid

    def sign(self, data: bytes) -> bytes:
        raise PermissionError("a public key cannot sign grants")

    def verify(self, data: bytes, signature: bytes) -> bool:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        try:
            self._key.verify(_raw_to_der(signature), data, ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, ValueError):
            return False
        return True


class KmsGrantSigner:
    """Signs with kms:Sign (ECDSA_SHA_256); verifies locally with the key's public half, fetched
    once with kms:GetPublicKey. The private key never leaves KMS."""
    alg = "ES256"

    def __init__(self, key_id: str, client: Any = None, region: str | None = None):
        if not key_id:
            raise ValueError("FINBOT_GRANT_KMS_KEY_ID is required")
        if client is None:
            import boto3
            client = boto3.client("kms", region_name=region)
        self.key_id, self.kms = key_id, client
        r = client.get_public_key(KeyId=key_id)
        if r.get("KeySpec") != "ECC_NIST_P256" or r.get("KeyUsage") != "SIGN_VERIFY":
            raise ValueError("grant key must be an ECC_NIST_P256 SIGN_VERIFY KMS key")
        # kid names the key version that signed, so verifiers can pick the right public key.
        self.kid = r["KeyId"].rsplit("/", 1)[-1]
        self._public = PublicKeyVerifier(bytes(r["PublicKey"]), self.kid)

    def public_key_der(self) -> bytes:
        return bytes(self.kms.get_public_key(KeyId=self.key_id)["PublicKey"])

    def sign(self, data: bytes) -> bytes:
        r = self.kms.sign(KeyId=self.key_id, Message=data, MessageType="RAW", SigningAlgorithm="ECDSA_SHA_256")
        return _der_to_raw(bytes(r["Signature"]))

    def verify(self, data: bytes, signature: bytes) -> bool:
        return self._public.verify(data, signature)


class KmsAuditMac:
    """HMAC-SHA256 computed inside KMS (GenerateMac / VerifyMac) for the audit hash chain."""

    def __init__(self, key_id: str, client: Any = None, region: str | None = None):
        if not key_id:
            raise ValueError("FINBOT_AUDIT_KMS_KEY_ID is required")
        if client is None:
            import boto3
            client = boto3.client("kms", region_name=region)
        self.key_id, self.kms = key_id, client

    def mac(self, data: bytes) -> str:
        r = self.kms.generate_mac(KeyId=self.key_id, Message=data, MacAlgorithm="HMAC_SHA_256")
        return bytes(r["Mac"]).hex()

    def verify(self, data: bytes, mac_hex: str) -> bool:
        try:
            r = self.kms.verify_mac(KeyId=self.key_id, Message=data, MacAlgorithm="HMAC_SHA_256",
                                    Mac=bytes.fromhex(mac_hex))
        except Exception:  # noqa: BLE001 - KMSInvalidMacException means "does not match"
            return False
        return bool(r.get("MacValid"))
