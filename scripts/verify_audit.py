"""Check an audit log's hash chains: python scripts/verify_audit.py audit.jsonl

Exit code 0 if every chain is intact, 1 at the first deleted, reordered or changed record.
Set FINBOT_AUDIT_KMS_KEY_ID for a log written with the KMS MAC key (the caller needs only
kms:VerifyMac), or FINBOT_AUDIT_KEY for one written with a development HMAC key.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from finbot.auditlog import verify


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__.strip().splitlines()[0])
        return 2
    with open(sys.argv[1]) as f:
        kms_key = os.environ.get("FINBOT_AUDIT_KMS_KEY_ID")
        mac = None
        if kms_key:
            from finbot.keys import KmsAuditMac
            mac = KmsAuditMac(kms_key, region=os.environ.get("AWS_REGION"))
        ok, msg = verify(f, os.environ.get("FINBOT_AUDIT_KEY"), mac=mac)
    print(("OK: " if ok else "TAMPERED: ") + msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
