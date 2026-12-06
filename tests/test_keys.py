"""Signing keys that stay in KMS (finbot/keys.py), and the rules that keep shared secrets out of pods.

KMS is faked with a local P-256 key and HMAC key that the code under test never sees directly:
it can only ask the fake to sign, MAC or hand out the public key, as with the real service.
"""
import glob
import hashlib
import hmac
import json
import os
import time
import unittest
from unittest import mock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from finbot import auditlog
from finbot.agent_identity import GrantDenied, GrantIssuer
from finbot.config import Settings
from finbot.keys import HmacSigner, KmsAuditMac, KmsGrantSigner, PublicKeyVerifier
from finbot.security import b64url_decode, b64url_encode

ROOT = os.path.join(os.path.dirname(__file__), "..")


class FakeKms:
    def __init__(self, key_id="arn:aws:kms:us-east-1:111:key/k-1", spec="ECC_NIST_P256", usage="SIGN_VERIFY"):
        self._private = ec.generate_private_key(ec.SECP256R1())
        self._mac_key = os.urandom(32)
        self.key_id, self.spec, self.usage, self.calls = key_id, spec, usage, []

    def get_public_key(self, KeyId):
        der = self._private.public_key().public_bytes(serialization.Encoding.DER,
                                                      serialization.PublicFormat.SubjectPublicKeyInfo)
        return {"KeyId": self.key_id, "PublicKey": der, "KeySpec": self.spec, "KeyUsage": self.usage}

    def sign(self, KeyId, Message, MessageType, SigningAlgorithm):
        assert (MessageType, SigningAlgorithm) == ("RAW", "ECDSA_SHA_256")
        self.calls.append("sign")
        return {"Signature": self._private.sign(Message, ec.ECDSA(hashes.SHA256()))}

    def generate_mac(self, KeyId, Message, MacAlgorithm):
        self.calls.append("generate_mac")
        return {"Mac": hmac.new(self._mac_key, Message, hashlib.sha256).digest()}

    def verify_mac(self, KeyId, Message, MacAlgorithm, Mac):
        return {"MacValid": hmac.compare_digest(hmac.new(self._mac_key, Message, hashlib.sha256).digest(), Mac)}


def _mint(issuer):
    return issuer.mint("u1", "m_100", "m_100.s1", ["read:*"])


def _ok(issuer, token):
    return issuer.verify(token, tool="get_transaction", tenant_id="m_100", session_id="m_100.s1")


class KmsGrants(unittest.TestCase):
    def setUp(self):
        self.kms = FakeKms()
        self.signer = KmsGrantSigner(self.kms.key_id, client=self.kms)
        self.issuer = GrantIssuer(signer=self.signer)

    def test_grant_is_es256_signed_inside_kms(self):
        token = _mint(self.issuer)
        header = json.loads(b64url_decode(token.split(".")[0]))
        self.assertEqual((header["alg"], header["kid"]), ("ES256", "k-1"))
        self.assertEqual(self.kms.calls, ["sign"])
        self.assertEqual(_ok(self.issuer, token).subject, "u1")

    def test_a_tool_service_verifies_with_the_public_key_and_cannot_mint(self):
        public = PublicKeyVerifier(self.signer.public_key_der(), self.signer.kid)
        service = GrantIssuer(signer=public)
        self.assertEqual(_ok(service, _mint(self.issuer)).tenant_id, "m_100")
        with self.assertRaises(PermissionError):
            _mint(service)

    def test_forged_and_confused_grants_are_refused(self):
        token = _mint(self.issuer)
        head, payload, sig = token.split(".")
        claims = json.loads(b64url_decode(payload))
        claims["scope"] = "write:*"
        forged = f"{head}.{b64url_encode(json.dumps(claims).encode())}.{sig}"
        with self.assertRaisesRegex(GrantDenied, "signature"):
            _ok(self.issuer, forged)
        # HS256 with the public key as the HMAC secret: the classic algorithm-confusion attack.
        h = b64url_encode(json.dumps({"alg": "HS256", "kid": "k-1"}).encode())
        mac = hmac.new(self.signer.public_key_der(), f"{h}.{payload}".encode(), hashlib.sha256).digest()
        with self.assertRaisesRegex(GrantDenied, "algorithm"):
            _ok(self.issuer, f"{h}.{payload}.{b64url_encode(mac)}")
        none = b64url_encode(json.dumps({"alg": "none", "kid": "k-1"}).encode())
        with self.assertRaises(GrantDenied):
            _ok(self.issuer, f"{none}.{payload}.")

    def test_rotation_keeps_the_previous_key_for_grants_already_issued(self):
        old = _mint(self.issuer)
        new_kms = FakeKms(key_id="arn:aws:kms:us-east-1:111:key/k-2")
        rotated = GrantIssuer(signer=KmsGrantSigner(new_kms.key_id, client=new_kms), previous=[self.signer])
        self.assertEqual(_ok(rotated, old).subject, "u1")
        self.assertIn('"kid":"k-2"', b64url_decode(_mint(rotated).split(".")[0]).decode().replace(" ", ""))
        with self.assertRaisesRegex(GrantDenied, "unknown"):
            _ok(GrantIssuer(signer=KmsGrantSigner(new_kms.key_id, client=new_kms)), old)

    def test_only_a_p256_signing_key_is_accepted(self):
        with self.assertRaisesRegex(ValueError, "ECC_NIST_P256"):
            KmsGrantSigner("k", client=FakeKms(spec="RSA_2048"))
        with self.assertRaisesRegex(ValueError, "ECC_NIST_P256"):
            KmsGrantSigner("k", client=FakeKms(usage="ENCRYPT_DECRYPT"))

    def test_development_hmac_signer_still_works(self):
        issuer = GrantIssuer(signer=HmacSigner(b"k" * 32))
        self.assertEqual(_ok(issuer, _mint(issuer)).subject, "u1")


class KmsAudit(unittest.TestCase):
    def setUp(self):
        self.kms = FakeKms(spec="HMAC_256", usage="GENERATE_VERIFY_MAC")
        self.mac = KmsAuditMac("alias/finbot-audit-mac", client=self.kms)
        self.path = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"audit-{os.getpid()}-{id(self)}.jsonl")
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))
        auditlog.configure(mac=self.mac)
        self.addCleanup(auditlog.configure, None)

    def test_chain_is_maced_in_kms_and_verified_without_the_key(self):
        for i in range(3):
            auditlog.write(self.path, "turn", {"n": i})
        self.assertEqual(self.kms.calls.count("generate_mac"), 3)
        with open(self.path) as f:
            lines = f.readlines()
        self.assertTrue(auditlog.verify(lines, mac=self.mac)[0])
        self.assertFalse(auditlog.verify(lines)[0])          # plain SHA-256 cannot vouch for it
        changed = lines[1].replace('"n": 1', '"n": 9')
        rehashed = json.loads(changed)                        # an attacker recomputing with SHA-256
        rehashed.pop("hash")
        body = json.dumps(rehashed, sort_keys=True, separators=(",", ":"))
        rehashed["hash"] = hashlib.sha256((rehashed["prev"] + body).encode()).hexdigest()
        ok, where = auditlog.verify([lines[0], json.dumps(rehashed) + "\n", lines[2]], mac=self.mac)
        self.assertFalse(ok)
        self.assertIn("line 2", where)


BASE_PROD = {"FINBOT_AUTH": "jwks", "FINBOT_ENCRYPTION": "kms", "FINBOT_KMS_KEY_ID": "alias/finbot-data",
             "FINBOT_GRANT_KMS_KEY_ID": "alias/finbot-grants", "FINBOT_AUDIT_KMS_KEY_ID": "alias/finbot-audit-mac",
             "FINBOT_REQUIRE_KMS_KEYS": "1", "FINBOT_PLATFORM_TENANT": "ops",
             "FINBOT_ENCRYPTION_REQUIRED": "1"}


class NoSharedSecretsInPods(unittest.TestCase):
    def _settings(self, **env):
        with mock.patch.dict(os.environ, {**BASE_PROD, **env}, clear=True):
            return Settings()

    def test_production_settings_start(self):
        s = self._settings()
        self.assertTrue(s.require_kms_keys)

    def test_env_keys_and_shared_secrets_are_refused(self):
        for env, msg in (({"FINBOT_GRANT_KEY": "x" * 32}, "not both"),
                         ({"FINBOT_AUDIT_KEY": "x" * 32}, "not both"),
                         ({"FINBOT_GRANT_KMS_KEY_ID": ""}, "FINBOT_GRANT_KMS_KEY_ID"),
                         ({"FINBOT_AUDIT_KMS_KEY_ID": ""}, "FINBOT_AUDIT_KMS_KEY_ID"),
                         ({"FINBOT_AUTH": "hmac", "FINBOT_AUTH_SECRET": "s" * 40}, "jwks"),
                         ({"FINBOT_AUTH_PREVIOUS_SECRETS": "old:" + "s" * 40}, "shared auth secret"),
                         ({"FINBOT_ENCRYPTION": "local", "FINBOT_LOCAL_KEYS": "k1:abc"}, "ENCRYPTION=kms")):
            with self.subTest(env=sorted(env)), self.assertRaisesRegex(ValueError, msg):
                self._settings(**env)

    def test_no_manifest_carries_a_secret(self):
        secret_like = ("SECRET", "PASSWORD", "LOCAL_KEYS", "_TOKEN")
        for path in glob.glob(os.path.join(ROOT, "deploy", "k8s", "*.yaml")):
            with open(path) as f:
                text = f.read()
            for line in text.splitlines():
                name = line.strip().split(":", 1)[0]
                if not name.startswith("FINBOT_"):
                    continue
                with self.subTest(path=os.path.basename(path), name=name):
                    self.assertFalse(any(m in name for m in secret_like))
                    self.assertFalse(name.endswith("_KEY"), "a key belongs in KMS; only key ids go here")
            self.assertNotIn("kind: Secret\n", text)

    def test_reference_config_requires_kms_keys(self):
        with open(os.path.join(ROOT, "deploy", "k8s", "config.yaml")) as f:
            text = f.read()
        self.assertIn('FINBOT_REQUIRE_KMS_KEYS: "1"', text)
        self.assertIn("FINBOT_AUTH_JWKS_URL: s3://", text)   # no internet route for the pods

    def test_container_uses_the_kms_signer(self):
        from finbot.container import Container
        kms = FakeKms()
        c = Container(overrides={"grant_signer": KmsGrantSigner(kms.key_id, client=kms)})
        self.assertEqual(c.grants.signer.alg, "ES256")
        self.assertIsInstance(Container().grants.signer, HmacSigner)   # development default


try:
    import jwt  # noqa: F401
except ImportError:  # pragma: no cover
    jwt = None


@unittest.skipIf(jwt is None, "pyjwt not installed")
class S3JwksMirror(unittest.TestCase):
    def setUp(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        self.now = [1000.0]
        self.keys = {"a": rsa.generate_private_key(public_exponent=65537, key_size=2048)}
        self.loads = 0

    def _jwks(self):
        self.loads += 1
        out = []
        for kid, k in self.keys.items():
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(k.public_key()))
            out.append({**jwk, "kid": kid, "use": "sig", "alg": "RS256"})
        return {"keys": out}

    def _token(self, kid):
        return jwt.encode({"sub": "u1", "tenant_id": "m_100", "role": "merchant", "iss": "https://idp/",
                           "aud": "finbot", "iat": int(time.time()), "exp": int(time.time()) + 900},
                          self.keys[kid], "RS256", headers={"kid": kid})

    def test_keys_come_from_the_mirror_and_refresh_on_rotation(self):
        from finbot.security import JwksJwtVerifier
        v = JwksJwtVerifier("s3://mirror/jwks.json", "https://idp/", "finbot", s3_loader=self._jwks)
        self.assertEqual(v.verify(self._token("a")).subject, "u1")
        from cryptography.hazmat.primitives.asymmetric import rsa
        self.keys["b"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.assertEqual(v.verify(self._token("b")).subject, "u1")   # unknown kid: refetched once
        self.assertEqual(self.loads, 2)


if __name__ == "__main__":
    unittest.main()
