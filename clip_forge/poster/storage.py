"""Temporary video hosting for Instagram.

Instagram's API can't take a file upload - its servers download the video from a
URL at publish time. Clip Forge runs on your PC, so before publishing it uploads
the clip to an S3-compatible bucket (Cloudflare R2, Amazon S3, Backblaze B2...),
hands Instagram a signed link that expires after an hour, and deletes the file
once Instagram is done with it. The bucket itself stays private.

Settings -> Posting -> Instagram has the setup steps.
"""
import os

ENV = {
    "bucket": "IG_STORAGE_BUCKET",
    "key_id": "IG_STORAGE_ACCESS_KEY_ID",
    "secret": "IG_STORAGE_SECRET_ACCESS_KEY",
    "endpoint": "IG_STORAGE_ENDPOINT",   # needed for R2 and other non-AWS providers
    "region": "IG_STORAGE_REGION",       # AWS region; R2 uses "auto"
}
LINK_LIFETIME_SECONDS = 3600


def _env(setting):
    """The value of one storage setting from the environment ("" if unset).
    setting is a key of ENV above, e.g. "bucket"."""
    return (os.environ.get(ENV[setting]) or "").strip()


def configured():
    """True once the bucket name and both access keys are set."""
    return all(_env(setting) for setting in ("bucket", "key_id", "secret"))


def upload_temporary(path, key):
    """Uploads the file and returns (signed_url, delete_fn).
    key is the file's name inside the bucket. Call delete_fn() to remove it."""
    try:
        import boto3
        from botocore.config import Config
    except ImportError as error:
        raise RuntimeError("boto3 isn't installed - run: pip install boto3 (run.bat does this automatically)") from error

    endpoint = _env("endpoint") or None
    # boto3 is Amazon's library, but it works with any S3-compatible storage
    # when given that provider's endpoint URL.
    s3 = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=_env("key_id"),
        aws_secret_access_key=_env("secret"),
        region_name=_env("region") or ("auto" if endpoint else "us-east-1"),
        config=Config(signature_version="s3v4"),
    )
    bucket = _env("bucket")
    s3.upload_file(path, bucket, key, ExtraArgs={"ContentType": "video/mp4"})
    # A "presigned" URL lets anyone holding it download this one file until it
    # expires, without the bucket itself being public.
    url = s3.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key},
                                    ExpiresIn=LINK_LIFETIME_SECONDS)

    # Returned to the caller, who runs it once Instagram has fetched the video.
    # It can still use s3, bucket and key from here (a "closure").
    def delete():
        s3.delete_object(Bucket=bucket, Key=key)

    return url, delete
