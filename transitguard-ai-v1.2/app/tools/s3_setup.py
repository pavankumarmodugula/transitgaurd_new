"""Apply the recommended security settings to the TransitGuard S3 bucket, then test it.

Usage (with STORAGE_BACKEND=s3 and S3_* / AWS credentials in .env):
    python -m app.tools.s3_setup            # create (if needed) and configure the bucket
    python -m app.tools.s3_setup --check    # only report current settings and run a read/write test

Settings applied (AWS S3; R2/B2 support a subset and unsupported steps are reported, not fatal):
  * Block all public access
  * Default encryption at rest (SSE-S3, AES-256)
  * Versioning (recover deleted/overwritten records); old versions expire after 30 days
  * Bucket policy rejecting any request that is not HTTPS
  * Lifecycle rule deleting raw GPS (gps/ prefix) after GPS_RETENTION_DAYS (default 90)
"""
from __future__ import annotations

import json
import sys

from ..config import get_settings
from ..services.objectstore import S3Store, health_check


def main(argv: list[str]) -> int:
    settings = get_settings()
    if settings.storage_backend.lower() != "s3":
        print("STORAGE_BACKEND is not 's3' — set STORAGE_BACKEND=s3 and S3_BUCKET in .env first.")
        return 1
    store = S3Store()
    c, bucket, prefix = store.client, store.bucket, store.prefix
    check_only = "--check" in argv
    results = []

    def step(name, fn):
        try:
            fn()
            results.append((name, "OK"))
        except Exception as exc:
            results.append((name, f"NOT APPLIED — {type(exc).__name__}: {str(exc)[:150]}"))

    if not check_only:
        def create():
            try:
                c.head_bucket(Bucket=bucket)
            except Exception:
                kw = {"Bucket": bucket}
                if settings.s3_region != "us-east-1" and not settings.s3_endpoint_url:
                    kw["CreateBucketConfiguration"] = {"LocationConstraint": settings.s3_region}
                c.create_bucket(**kw)
        step("Bucket exists / created", create)
        step("Block all public access", lambda: c.put_public_access_block(Bucket=bucket, PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True}))
        step("Default encryption (AES-256)", lambda: c.put_bucket_encryption(Bucket=bucket, ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}, "BucketKeyEnabled": True}]}))
        step("Versioning", lambda: c.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}))
        policy = {"Version": "2012-10-17", "Statement": [{
            "Sid": "DenyInsecureTransport", "Effect": "Deny", "Principal": "*", "Action": "s3:*",
            "Resource": [f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*"],
            "Condition": {"Bool": {"aws:SecureTransport": "false"}}}]}
        step("HTTPS-only bucket policy", lambda: c.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy)))
        step(f"Lifecycle: delete {prefix}gps/ after {settings.gps_retention_days} days",
             lambda: c.put_bucket_lifecycle_configuration(Bucket=bucket, LifecycleConfiguration={"Rules": [
                 {"ID": "expire-raw-gps", "Status": "Enabled", "Filter": {"Prefix": f"{prefix}gps/"},
                  "Expiration": {"Days": settings.gps_retention_days},
                  "NoncurrentVersionExpiration": {"NoncurrentDays": 1}},
                 {"ID": "expire-old-versions", "Status": "Enabled", "Filter": {"Prefix": prefix},
                  "NoncurrentVersionExpiration": {"NoncurrentDays": 30}}]}))
    else:
        for name, fn in [("Public access block", lambda: c.get_public_access_block(Bucket=bucket)),
                         ("Encryption", lambda: c.get_bucket_encryption(Bucket=bucket)),
                         ("Versioning", lambda: c.get_bucket_versioning(Bucket=bucket)["Status"]),
                         ("Lifecycle", lambda: c.get_bucket_lifecycle_configuration(Bucket=bucket))]:
            step(name, fn)
    hc = health_check()
    results.append(("Write / read / delete test", "OK" if hc.get("ok") else f"FAILED — {hc.get('error')}"))
    print(f"Bucket: {store.describe()}")
    for name, res in results:
        print(f"  {'✔' if res == 'OK' else '✖'} {name}: {res}")
    print("\nAlso recommended (AWS console): MFA on root/admin users, CloudTrail logging, a budget alert, "
          "and an IAM user/role limited to this bucket.")
    return 0 if all(r == "OK" for _, r in results) else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
