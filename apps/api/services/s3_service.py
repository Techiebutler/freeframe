import base64
import hashlib
import json
import logging
import os
import re
import time
from functools import lru_cache
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from ..config import settings

logger = logging.getLogger(__name__)

# Short timeouts for the one-off startup bucket check, so a slow or unreachable
# store can't hang app startup for boto3's default ~60s (deploy-test finding #6).
_STARTUP_S3_CONFIG = Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2})

# HeadObject runs on the request path: /upload/complete asks it on every retry and
# /upload/abort on every cancellation, both of which the global rate limiter
# exempts. Boto3's defaults there are ~60s per attempt with five attempts behind
# them, which is minutes of a held threadpool slot and an open transaction for a
# single request, and enough concurrent ones exhaust the connection pool.
#
# The answer is only ever advisory -- every caller has a defined behaviour for
# "could not find out" -- so a check that cannot finish promptly is better
# abandoned than waited on.
_PROBE_S3_CONFIG = Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 2})

# CreateMultipartUpload is the one storage call a user waits on before a single
# byte is sent, so a store that cannot answer must fail in seconds, not in boto3's
# default ~60 s per attempt. It must also be sent exactly once: `max_attempts`
# counts retries *after* the first request, so any value of it would resend a
# non-idempotent call and could leave a second multipart upload behind. Only
# `total_max_attempts` (the first request included) pins it to one. The caller
# turns the failure into a coded 503 and the browser decides whether to retry.
_INITIATE_S3_CONFIG = Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 1})

# AbortMultipartUpload runs on every cancel and discard. On the shared client a
# store that hangs rather than refuses held the request for ~310 s (measured with
# the storage container paused), and a burst of cancels held that many threads
# (#523). The route turns a store it cannot reach into a 503 with Retry-After, so
# this only has to get there in seconds. The first request and one retry: a
# repeat of an abort whose answer was lost finds NoSuchUpload, which the route
# reads as gone.
#
# The stale-upload reaper (tasks/cleanup_tasks.py) aborts through this client
# too, and wraps each call in `_safe`, so a timeout there is logged and swallowed
# rather than ending the sweep. An upload no row owns is listed again and retried
# on the next sweep. A version's own upload is not: its version is soft-deleted
# either way, so the next sweep no longer selects it.
_ABORT_S3_CONFIG = Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 2})

# The storage measurement's prefix listings (`prefix_size_bytes`). One
# ListObjectsV2 per version, called once at the end of a transcode and in a loop
# of thousands by the backfill, so a store that hangs rather than refuses must
# fail the one listing instead of holding a finished transcode, or the whole
# backfill, open for boto3's default ~60 s per attempt with five attempts behind
# it. Every caller has a defined behaviour for "could not find out": the column
# stays NULL, the figure reports the file as unmeasured, and the backfill stops
# after MAX_CONSECUTIVE_LISTING_FAILURES of them. ListObjectsV2 is a read, so
# the first request and two retries are safe to spend on a slow store.
_LISTING_S3_CONFIG = Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 3})

# UploadPart sent by the server itself, for the media import: a part can be a hundred
# megabytes read from a network mount and sent to a store the importer does not control, so
# the read timeout has to outlast a slow one. The importer's own loop decides what to do
# when a part still fails, which is why only one retry is spent here. The checksum options
# keep botocore from adding the CRC32 trailer it sends by default since 1.36: backends
# that predate flexible checksums reject it, and Content-MD5 (see `upload_part`) already
# carries the integrity check every S3-compatible store understands.
_UPLOAD_PART_S3_CONFIG = Config(
    connect_timeout=10,
    read_timeout=300,
    retries={"total_max_attempts": 2},
    request_checksum_calculation="when_required",
    response_checksum_validation="when_required",
)

# S3 Content-Type and Cache-Control mappings
CONTENT_TYPE_MAP = {
    ".m3u8": ("application/vnd.apple.mpegurl", "no-cache"),
    ".ts": ("video/mp2t", "max-age=31536000"),
    ".jpg": ("image/jpeg", "max-age=86400"),
    ".jpeg": ("image/jpeg", "max-age=86400"),
    ".webp": ("image/webp", "max-age=86400"),
    ".mp3": ("audio/mpeg", "max-age=86400"),
    ".json": ("application/json", "max-age=86400"),
    ".png": ("image/png", "max-age=86400"),
}

def _is_aws_s3() -> bool:
    """Check if using AWS S3 (vs MinIO/local). Controlled by S3_STORAGE env var."""
    return settings.s3_storage.lower() == "s3"

# SigV4 everywhere. us-east-1 is the only region whose endpoint metadata lists "s3"
# alongside "s3v4", so with no explicit signature_version botocore registers
# _default_s3_presign_to_sigv2 and silently downgrades *presigned* URLs to SigV2 —
# server-side calls stay SigV4, and client.meta.config.signature_version still reads
# "s3v4", which makes it easy to miss. SigV2 breaks presigned PUTs that carry any
# Content-Type, and modern buckets reject it outright.
_SIGV4_CONFIG = Config(signature_version="s3v4")

# Self-hosted S3 backends (Garage, MinIO, …) commonly sit behind a reverse proxy
# without wildcard bucket DNS, so virtual-host addressing can't resolve — and some
# (Garage) reject SigV2 query auth outright. Path-style is layered on top of the
# SigV4 baseline for non-AWS mode.
_NON_AWS_COMPAT_CONFIG = Config(s3={"addressing_style": "path"}, signature_version="s3v4")

def _build_s3_client(config=None):
    """Construct an S3 client. Selection is driven by S3_STORAGE (see _is_aws_s3):
    - "s3"   -> native AWS S3 (no endpoint_url; S3_ENDPOINT is not used)
    - other  -> S3_ENDPOINT for MinIO or another S3-compatible backend
    Pass `config` (a botocore Config) when you need bounded timeouts (startup check).
    """
    kwargs = {
        "aws_access_key_id": settings.s3_access_key,
        "aws_secret_access_key": settings.s3_secret_key,
        "region_name": settings.s3_region,
    }
    baseline = _SIGV4_CONFIG
    if not _is_aws_s3():
        kwargs["endpoint_url"] = settings.s3_endpoint
        baseline = _NON_AWS_COMPAT_CONFIG
    # botocore's Config.merge lets the *argument* win, so merge onto the caller's
    # config to keep the baseline authoritative (a caller can still add
    # non-conflicting options like the startup timeouts).
    config = config.merge(baseline) if config is not None else baseline
    # botocore 1.44 made "standard" the default retry mode. It gives up after three
    # tries and about a tenth of a second, so a store that restarts for one second
    # fails every call it receives. "legacy" keeps five tries with seconds of backoff.
    # Merged after the baseline and on top of the caller's own dict: Config.merge
    # replaces `retries` whole, so setting it in either baseline config would drop
    # each caller's total_max_attempts (CreateMultipartUpload must be sent once).
    config = config.merge(Config(retries={**(config.retries or {}), "mode": "legacy"}))
    kwargs["config"] = config
    return boto3.client("s3", **kwargs)


@lru_cache(maxsize=1)
def get_s3_client():
    """The shared, cached S3 client for server-side operations (see _build_s3_client)."""
    return _build_s3_client()

@lru_cache(maxsize=1)
def _get_probe_client():
    """Client for bounded, advisory lookups on the request path (see _PROBE_S3_CONFIG).

    Kept separate from `get_s3_client` because its timeouts would be wrong for the
    calls that legitimately take a long time: CompleteMultipartUpload on a large
    object can sit for minutes while the backend assembles it, and cutting that
    off would turn a working upload into a failure.
    """
    return _build_s3_client(_PROBE_S3_CONFIG)

@lru_cache(maxsize=1)
def _get_initiate_client():
    """Client for starting a multipart upload (see _INITIATE_S3_CONFIG).

    Separate from `get_s3_client` for the same reason as the probe client: its
    short, single-shot settings would be wrong for the calls that legitimately take
    minutes, such as completing a large multipart upload.
    """
    return _build_s3_client(_INITIATE_S3_CONFIG)

@lru_cache(maxsize=1)
def _get_abort_client():
    """Client for aborting a multipart upload (see _ABORT_S3_CONFIG).

    Separate from `get_s3_client` for the same reason as the probe client:
    CompleteMultipartUpload stays on the long timeouts it legitimately needs.
    """
    return _build_s3_client(_ABORT_S3_CONFIG)

@lru_cache(maxsize=1)
def _get_upload_part_client():
    """Client for the parts the server sends itself (see _UPLOAD_PART_S3_CONFIG).

    Separate from `get_s3_client` so these long timeouts do not apply to the calls
    that must give up quickly, and so its checksum settings stay out of the others.
    """
    return _build_s3_client(_UPLOAD_PART_S3_CONFIG)

@lru_cache(maxsize=1)
def _get_listing_client():
    """Client for the storage measurement's prefix listings (see _LISTING_S3_CONFIG).

    Separate from `get_s3_client` so bounding these listings does not bound the
    calls that legitimately take minutes, and so the orphan sweep's own listings
    keep the client they have always used.
    """
    return _build_s3_client(_LISTING_S3_CONFIG)

@lru_cache(maxsize=1)
def _get_presign_client():
    """
    Client for generating presigned URLs. Uses s3_public_endpoint if set,
    so presigned URLs are accessible from the browser (e.g. localhost:9000
    instead of minio:9000 in Docker).
    """
    # AWS S3 mode always uses native presigned URLs; s3_public_endpoint is a
    # MinIO/dev concept (rewrite the internal endpoint to a browser-reachable one)
    # and must never apply to AWS, or presigned URLs would point at the wrong host.
    endpoint = None if _is_aws_s3() else (settings.s3_public_endpoint or settings.s3_endpoint)
    kwargs = {
        "aws_access_key_id": settings.s3_access_key,
        "aws_secret_access_key": settings.s3_secret_key,
        "region_name": settings.s3_region,
    }
    if endpoint:
        kwargs["endpoint_url"] = endpoint
        kwargs["config"] = _NON_AWS_COMPAT_CONFIG
    else:
        kwargs["config"] = _SIGV4_CONFIG
    return boto3.client("s3", **kwargs)

#: The statement every release from v1.0.0 to v1.9.x wrote on a non-AWS bucket.
_OLD_PUBLIC_SID = "PublicReadProcessed"


def _is_old_public_statement(statement) -> bool:
    """Whether this is exactly the statement FreeFrame used to write.

    Stores hand a policy back in their own shape (MinIO and Silo turn the
    principal into `{"AWS": ["*"]}` and the action and resource into lists), so
    both shapes match. Anything else about it being different, a condition
    included, means someone edited it or wrote their own, and it is left alone.
    """
    def is_only(value, expected) -> bool:
        return value == expected or value == [expected]

    if not isinstance(statement, dict):
        return False
    principal = statement.get("Principal")
    if isinstance(principal, dict) and set(principal) == {"AWS"}:
        principal = principal["AWS"]
    return (
        set(statement) == {"Sid", "Effect", "Principal", "Action", "Resource"}
        and statement["Sid"] == _OLD_PUBLIC_SID
        and statement["Effect"] == "Allow"
        and is_only(principal, "*")
        and is_only(statement["Action"], "s3:GetObject")
        and is_only(statement["Resource"], f"arn:aws:s3:::{settings.s3_bucket}/processed/*")
    )


def _remove_old_public_policy(s3) -> None:
    """Take back the public-read policy on processed/* that older releases set.

    It let HLS sub-playlists and segments be fetched without presigned URLs. The
    HLS proxy (routers/hls_proxy.py) has long made it unnecessary, and it made
    every processed object readable by anyone who had seen its key, after the
    share link that gave it out was revoked too. v1.10.0 stopped writing it, but
    a bucket that already had it kept it, so it is removed here.

    Only that statement goes; a policy an operator set stays. Never fatal: a
    store without policies, or a key that may not touch them, starts as before.
    """
    try:
        policy = json.loads(s3.get_bucket_policy(Bucket=settings.s3_bucket)["Policy"])
    except ClientError as e:
        # No policy, no such API on this store, or not this key's business. None
        # of them is worth a warning on every start: a key that may not read the
        # policy could not have written it.
        logger.info("Not checking the bucket policy on %r: %s", settings.s3_bucket, e)
        return
    except (ValueError, TypeError):
        return
    if not isinstance(policy, dict):
        return

    statements = policy.get("Statement")
    if isinstance(statements, dict):
        statements = [statements]
    if not isinstance(statements, list):
        return
    kept = [st for st in statements if not _is_old_public_statement(st)]
    if len(kept) == len(statements):
        return

    try:
        if kept:
            s3.put_bucket_policy(
                Bucket=settings.s3_bucket, Policy=json.dumps({**policy, "Statement": kept}))
        else:
            s3.delete_bucket_policy(Bucket=settings.s3_bucket)
    except ClientError as e:
        logger.warning(
            "The bucket policy on %r still has the statement %r that an older FreeFrame release "
            "wrote, and it could not be removed (%s). Anyone with the URL of an object under "
            "processed/ can read it without signing in. Remove the statement by hand.",
            settings.s3_bucket, _OLD_PUBLIC_SID, e,
        )
        return
    logger.warning(
        "Removed the statement %r, which an older FreeFrame release wrote, from the bucket policy "
        "on %r. It let anyone with the URL of an object under processed/ read it without signing in.",
        _OLD_PUBLIC_SID, settings.s3_bucket,
    )


def ensure_bucket_exists():
    """Create the S3 bucket if it does not exist (+ configure CORS/policy on non-AWS).

    Uses a short-timeout client so it fails fast rather than blocking for boto3's
    default ~60s if the store is slow/unreachable. Run via run_startup_bucket_setup()
    off the request path at startup — see main.py.
    """
    s3 = _build_s3_client(config=_STARTUP_S3_CONFIG)
    try:
        s3.head_bucket(Bucket=settings.s3_bucket)
    except ClientError as e:
        error_code = e.response["Error"]["Code"]
        if error_code in ("404", "NoSuchBucket"):
            # For AWS S3 in non-us-east-1 regions, need LocationConstraint
            if _is_aws_s3() and settings.s3_region != "us-east-1":
                s3.create_bucket(
                    Bucket=settings.s3_bucket,
                    CreateBucketConfiguration={"LocationConstraint": settings.s3_region}
                )
            else:
                s3.create_bucket(Bucket=settings.s3_bucket)
        elif error_code == "403":
            # Bucket exists but we don't have access, or using wrong credentials
            # For AWS S3, bucket likely already exists - skip creation
            if _is_aws_s3():
                pass  # Assume bucket exists, will fail on actual operations if not
            else:
                raise
        else:
            raise

    # Set CORS for browser-based uploads (presigned PUT)
    if not _is_aws_s3():
        # The same origins the API's CORS allows (settings.cors_origins):
        # a store that enforces bucket CORS (Silo, Garage) refuses uploads and
        # playback from every other origin. MinIO answers PutBucketCors
        # with NotImplemented and allows every origin, which hides any gap.
        if settings.cors_allows_any_origin:
            _allowed_origins = ["*"]
        else:
            _allowed_origins = []
            for _origin in settings.cors_origins:
                # S3 rejects the WHOLE configuration over one bad entry
                # (MalformedXML), and that would take FRONTEND_URL's rule with it.
                if "?" in _origin or _origin.count("*") > 1:
                    logger.warning("Leaving %r out of the bucket CORS rules: S3 does not accept it as an origin.", _origin)
                    continue
                _allowed_origins.append(_origin)
            # S3 allows at most 100 CORS rules per bucket.
            _allowed_origins = _allowed_origins[:100]
        try:
            # One rule per origin: Garage joins a rule's AllowedOrigins into a single
            # comma-separated Access-Control-Allow-Origin response header, which
            # browsers reject — with both origins in one rule, every cross-origin
            # request (HLS segments, presigned uploads) fails CORS in the browser.
            # AWS-style backends echo only the matching origin either way, so
            # per-origin rules behave identically everywhere.
            origins = list(dict.fromkeys(_allowed_origins))
            s3.put_bucket_cors(
                Bucket=settings.s3_bucket,
                CORSConfiguration={
                    "CORSRules": [
                        {
                            # Tighten from ["*"] to only the headers the
                            # browser upload + multipart flows actually send.
                            # Silo and Garage enforce this list: a new header
                            # the browser sends to storage must be added here.
                            # Lowercase only: browsers lowercase every name in
                            # Access-Control-Request-Headers (Fetch spec) and
                            # Garage compares these by plain string equality,
                            # so "Content-Type" never matches the
                            # "content-type" a presigned PUT asks for. A
                            # lowercase name matches what browsers send
                            # whether a store compares exactly or ignoring
                            # case.
                            "AllowedHeaders": [
                                "content-type",
                                "content-md5",
                                "x-amz-content-sha256",
                                "x-amz-date",
                                "x-amz-decoded-content-length",
                            ],
                            # Drop DELETE: no presigned-DELETE flow exists.
                            "AllowedMethods": ["GET", "PUT", "POST", "HEAD"],
                            "AllowedOrigins": [origin],
                            "ExposeHeaders": ["ETag", "Content-Length", "x-amz-request-id"],
                            "MaxAgeSeconds": 3600,
                        }
                        for origin in origins
                    ]
                },
            )
        except ClientError as e:
            # Non-fatal, but surfaced: the browser PUTs each part straight to the
            # bucket, so without CORS allowing this origin no upload can start at
            # all. ExposeHeaders no longer has to include "ETag" -- completion
            # reads the parts from storage rather than from the browser -- but the
            # origin rules still matter, so warn and point at the docs.
            logger.warning(
                "Could not set bucket CORS on %r (%s). Browser uploads PUT directly to "
                "the bucket, so its CORS must allow your FreeFrame origin; configure it "
                "manually on your S3 provider — see docs/deployment.md (External S3 Storage).",
                settings.s3_bucket, e,
            )

        _remove_old_public_policy(s3)


def run_startup_bucket_setup(attempts: int = 5, base_delay: float = 3.0, _sleep=time.sleep) -> None:
    """App-startup entrypoint for bucket setup that NEVER raises.

    A slow or unreachable object store must not crash or block app startup, so this
    swallows every error and logs a clear warning instead. It retries a transient
    failure a few times with linear backoff, so a store that comes up shortly after
    the app self-heals without a manual restart (that self-heal was previously a
    side effect of the crash-loop that finding #6 intentionally removed). Call it off
    the request path (a daemon thread from the FastAPI lifespan) — see main.py.

    `_sleep` is injectable so tests can run the retry loop without real delays.
    """
    for attempt in range(1, attempts + 1):
        try:
            ensure_bucket_exists()
            return
        except Exception as e:  # noqa: BLE001 - startup must survive any storage failure
            where = "AWS" if _is_aws_s3() else settings.s3_endpoint
            if attempt < attempts:
                delay = base_delay * attempt
                logger.warning(
                    "S3/object-storage setup attempt %d/%d failed (S3_STORAGE=%s, endpoint=%s); "
                    "retrying in %.0fs: %s",
                    attempt, attempts, settings.s3_storage, where, delay, e,
                )
                _sleep(delay)
            else:
                logger.warning(
                    "S3/object-storage setup failed after %d attempts — uploads and streaming "
                    "will not work until storage is reachable and the app is restarted "
                    "(S3_STORAGE=%s, endpoint=%s): %s",
                    attempts, settings.s3_storage, where, e,
                )


def get_content_type(key: str) -> tuple[str, str]:
    """Return (content_type, cache_control) for a given S3 key."""
    import os
    ext = os.path.splitext(key)[1].lower()
    return CONTENT_TYPE_MAP.get(ext, ("application/octet-stream", "no-cache"))

def media_storage_class_args() -> dict:
    """`{"StorageClass": ...}` for a media write when S3_STORAGE_CLASS is set, else `{}`.

    Server-side writes only. A class in a browser presigned URL becomes a signed
    `x-amz-storage-class` header the browser does not send.
    """
    return {"StorageClass": settings.s3_storage_class} if settings.s3_storage_class else {}

def create_multipart_upload(s3_key: str, content_type: str) -> str:
    """Initiate a multipart upload and return the upload_id.

    The storage class is fixed here, for the whole object: the part uploads the
    browser sends afterwards carry none.
    """
    s3 = _get_initiate_client()
    response = s3.create_multipart_upload(
        Bucket=settings.s3_bucket,
        Key=s3_key,
        ContentType=content_type,
        **media_storage_class_args(),
    )
    return response["UploadId"]

def presign_upload_part(s3_key: str, upload_id: str, part_number: int, expires_in: int = 3600) -> str:
    """Return a presigned URL for uploading a single part."""
    s3 = _get_presign_client()
    return s3.generate_presigned_url(
        "upload_part",
        Params={
            "Bucket": settings.s3_bucket,
            "Key": s3_key,
            "UploadId": upload_id,
            "PartNumber": part_number,
        },
        ExpiresIn=expires_in,
    )

def upload_part(s3_key: str, upload_id: str, part_number: int, body: bytes) -> str:
    """Send one part of a multipart upload from the server and return its ETag.

    For uploads the server makes itself, such as the media import; a browser sends its
    parts straight to a presigned URL instead. The part travels with its MD5, so the store
    refuses one that was damaged on the way rather than assembling it.
    """
    digest = base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode("ascii")
    response = _get_upload_part_client().upload_part(
        Bucket=settings.s3_bucket,
        Key=s3_key,
        UploadId=upload_id,
        PartNumber=part_number,
        Body=body,
        ContentMD5=digest,
    )
    return response["ETag"]

def complete_multipart_upload(s3_key: str, upload_id: str, parts: list[dict]) -> None:
    """Complete a multipart upload. `parts` is a list of {"PartNumber": int, "ETag": str}."""
    s3 = get_s3_client()
    s3.complete_multipart_upload(
        Bucket=settings.s3_bucket,
        Key=s3_key,
        UploadId=upload_id,
        MultipartUpload={"Parts": parts},
    )

def abort_multipart_upload(s3_key: str, upload_id: str) -> None:
    """Abort a multipart upload and clean up uploaded parts."""
    s3 = _get_abort_client()
    s3.abort_multipart_upload(
        Bucket=settings.s3_bucket,
        Key=s3_key,
        UploadId=upload_id,
    )


class MultipartUploadGone(Exception):
    """The multipart upload no longer exists.

    Either it was already completed — the usual cause is a retry after the
    response to the first CompleteMultipartUpload was lost — or the stale-upload
    reaper aborted it. HeadObject on the key tells the two apart.
    """


class ObjectSizeUnavailable(Exception):
    """HeadObject succeeded but reported no size, so nothing can be compared.

    Distinct from "the object is not there": the object may well be complete, we
    simply cannot confirm it. Callers that treat this as absence either delete a
    finished upload or report a missing one as done.
    """


class MultipartListingUnsupported(Exception):
    """The storage backend does not implement ListParts.

    Every backend we test against does, but "S3-compatible" is a wide claim and
    the upload must still complete on one that does not, so callers fall back to
    the parts list the client reported.
    """


# `NoSuchKey` and a bare 404 are here because backends disagree about which one
# an unknown UploadId produces; tusd special-cases the same set for the same reason.
UPLOAD_GONE_CODES = {"NoSuchUpload", "NoSuchKey", "404", "NotFound"}
# Deliberately narrow. A generic 400 such as `InvalidRequest` is not a statement about
# what a backend implements, and treating it as one would quietly downgrade a malformed
# request into trusting a parts list we cannot verify.
_LISTING_UNSUPPORTED_CODES = {"NotImplemented", "MethodNotAllowed"}


def list_upload_parts(s3_key: str, upload_id: str) -> list[dict]:
    """Every part the backend currently holds for an in-progress multipart upload.

    Returns dicts of PartNumber / ETag / Size, ascending by part number, paginated
    to exhaustion. At the 10 MB chunk size one page covers ~9.8 GB on AWS, but
    "no size cap by default" means more is reachable, and page size is a backend
    decision (MinIO defaults to 10000 per page where AWS uses 1000), so the loop
    is not optional.

    Raises MultipartUploadGone or MultipartListingUnsupported; see those docstrings.
    """
    s3 = get_s3_client()
    parts: list[dict] = []
    previous_marker = None
    kwargs = {"Bucket": settings.s3_bucket, "Key": s3_key, "UploadId": upload_id}
    while True:
        try:
            resp = s3.list_parts(**kwargs)
        except ClientError as e:
            code = str(e.response.get("Error", {}).get("Code", ""))
            if code in UPLOAD_GONE_CODES:
                raise MultipartUploadGone(s3_key) from e
            if code in _LISTING_UNSUPPORTED_CODES:
                raise MultipartListingUnsupported(code) from e
            raise
        for p in resp.get("Parts", []):
            parts.append({
                "PartNumber": p["PartNumber"],
                "ETag": p["ETag"],
                "Size": p.get("Size"),
            })
        if not resp.get("IsTruncated"):
            break
        marker = resp.get("NextPartNumberMarker")
        # Only ever echo back the backend's own marker. MinIO resolves a marker
        # naming a part number it does not hold to an empty page rather than to
        # the next part, so a synthesized one silently truncates the listing —
        # and concurrent uploads produce exactly the gaps that would trigger it.
        #
        # The marker must also strictly advance. A backend that keeps setting
        # IsTruncated while handing back the same marker would otherwise spin inside
        # a request handler indefinitely; refusing to stand still costs nothing.
        if marker in (None, "", 0):
            break
        if previous_marker is not None and marker <= previous_marker:
            logger.warning(
                "list_parts for %s stopped early: marker %r did not advance past %r",
                s3_key, marker, previous_marker,
            )
            break
        previous_marker = marker
        kwargs["PartNumberMarker"] = marker
    parts.sort(key=lambda p: p["PartNumber"])
    return parts


def head_object_size(s3_key: str) -> int | None:
    """ContentLength of an object, or None if it does not exist.

    Used to tell an already-completed upload from a reaped one, and to check what
    was assembled against what the client said it was sending. Size is the only
    integrity signal that is portable: the completed object's ETag is a composite
    whose form is not guaranteed off AWS.
    """
    s3 = _get_probe_client()
    try:
        resp = s3.head_object(Bucket=settings.s3_bucket, Key=s3_key)
    except ClientError as e:
        code = str(e.response.get("Error", {}).get("Code", ""))
        if code in UPLOAD_GONE_CODES:
            return None
        raise
    size = resp.get("ContentLength")
    if size is None:
        # HeadObjectOutput has no required members, so botocore simply omits the key
        # when the header is absent -- which happens behind proxies that strip or
        # chunk-encode HEAD responses. Subscripting raised KeyError, which is neither
        # a ClientError nor a BotoCoreError and so escaped every caller's handling as
        # a 500. "The object is there but I cannot size it" is an unanswered question,
        # not a missing object, so it must not collapse into the None above.
        raise ObjectSizeUnavailable(
            f"storage reported no ContentLength for {s3_key}"
        )
    return size

# Extensions a display name may have inherited from the file it was created
# from, and which are therefore safe to replace with the extension of the bytes
# being served. Deliberately an allowlist: an asset name is free text, so
# "Scene 2.5" must keep all of itself rather than be read as a name plus a ".5"
# extension.
_REPLACEABLE_EXTENSIONS = frozenset({
    # video containers
    ".mp4", ".m4v", ".mov", ".avi", ".mkv", ".webm", ".mpg", ".mpeg", ".m2v",
    ".mts", ".m2ts", ".ts", ".mxf", ".wmv", ".flv", ".3gp", ".ogv",
    # audio
    ".wav", ".wave", ".mp3", ".aac", ".m4a", ".flac", ".aif", ".aiff", ".ogg",
    ".oga", ".opus", ".wma", ".caf",
    # stills
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic",
    ".heif", ".avif",
})


def build_download_filename(
    display_name: str,
    served_key: str | None,
    original_filename: str | None = None,
) -> str:
    """Name a download after the bytes it actually carries.

    `served_key` is the S3 key being handed out, so its extension is the only
    one that describes the file the user receives. This used to be taken from
    the upload's own filename instead, which is right only while the two are the
    same file: audio is served as the MP3 the transcode produced and a still as
    the WebP, so a `Mix.wav` upload downloaded as `Mix.wav` carrying MP3 bytes,
    and most image tools and several players refuse that outright.

    `original_filename` is never used for the extension, only as a fallback when
    the served key has none of its own (a video's processed key is an HLS
    prefix). The stem is the display name, since that is what the user
    recognises, with a media extension it inherited from a filename dropped
    rather than kept in front of the real one — `Mix.mp3`, not `Mix.wav.mp3`.
    """
    ext = os.path.splitext(served_key or "")[1]
    if not ext:
        ext = os.path.splitext(original_filename or "")[1]
    if not ext:
        return display_name
    if display_name.lower().endswith(ext.lower()):
        return display_name

    stem, stale_ext = os.path.splitext(display_name)
    upload_ext = os.path.splitext(original_filename or "")[1]
    replaceable = stale_ext.lower() in _REPLACEABLE_EXTENSIONS or (
        upload_ext and stale_ext.lower() == upload_ext.lower()
    )
    if not (stem and replaceable):  # not an extension, or nothing left without it
        stem = display_name
    return f"{stem}{ext}"


MAX_DOWNLOAD_FILENAME_LEN = 200

# Control characters plus the bidirectional overrides. The latter matter here:
# a right-to-left override can visually reverse the tail of a name, so
# "invoice‮gnp.exe" is displayed to the user as "invoice exe.png".
_UNSAFE_FILENAME_CHARS = re.compile(
    r'[\x00-\x1f\x7f-\x9f‎‏‪-‮⁦-⁩]'
)


def build_content_disposition(download_filename: str) -> str:
    """Build a Content-Disposition value for a caller-supplied filename.

    The name reaches us unvalidated (a comment attachment's original_filename
    is whatever the uploader sent), so it is stripped of control and bidi
    characters, flattened of path separators and length-capped before use.
    Both forms defined by RFC 6266 are emitted: a quoted ASCII `filename=` that
    every client understands, and `filename*=` for the real UTF-8 name, since a
    non-ASCII name has no representation in the quoted form.
    """
    from urllib.parse import quote

    name = _UNSAFE_FILENAME_CHARS.sub('', download_filename)
    name = name.replace('\\', '_').replace('/', '_').strip()
    name = name[:MAX_DOWNLOAD_FILENAME_LEN].strip() or "download"
    ascii_fallback = name.encode('ascii', 'replace').decode('ascii').replace('"', "'")
    return (
        f'attachment; filename="{ascii_fallback}"; '
        f"filename*=UTF-8''{quote(name, safe='')}"
    )


def generate_presigned_put_url(s3_key: str, content_type: str | None = None, expires_in: int = 3600) -> str:
    """Generate a presigned PUT URL for browser-based upload.

    Uses s3_public_endpoint so the URL is reachable from the browser
    (e.g. https://public-host instead of http://localhost:9000).
    """
    s3 = _get_presign_client()
    params: dict = {"Bucket": settings.s3_bucket, "Key": s3_key}
    if content_type:
        params["ContentType"] = content_type
    return s3.generate_presigned_url("put_object", Params=params, ExpiresIn=expires_in)


def generate_presigned_get_url(s3_key: str, expires_in: int = 3600, download_filename: str | None = None) -> str:
    """Generate a presigned GET URL for an object.

    Args:
        s3_key: The S3 object key.
        expires_in: URL expiry in seconds.
        download_filename: If set, adds Content-Disposition: attachment header
                          so the browser downloads with this filename.
    """
    s3 = _get_presign_client()
    params: dict = {"Bucket": settings.s3_bucket, "Key": s3_key}
    if download_filename:
        params["ResponseContentDisposition"] = build_content_disposition(download_filename)
    return s3.generate_presigned_url(
        "get_object",
        Params=params,
        ExpiresIn=expires_in,
    )

def generate_internal_presigned_get_url(s3_key: str, expires_in: int = 3600) -> str:
    """Generate a presigned GET URL using the API's configured S3 endpoint.

    Unlike browser-facing URLs, this uses the server-side endpoint so consumers
    running inside the API environment can reach the object store.
    """
    s3 = _get_probe_client()
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.s3_bucket, "Key": s3_key},
        ExpiresIn=expires_in,
    )


def put_object(
    s3_key: str, body: bytes, content_type: str | None = None, cache_control: str | None = None,
    media: bool = False,
) -> None:
    """Upload a small object directly (for processed files like thumbnails).

    `media=True` writes it in S3_STORAGE_CLASS; anything else (a project
    poster) stays on the bucket default.
    """
    s3 = get_s3_client()
    kwargs = {"Bucket": settings.s3_bucket, "Key": s3_key, "Body": body}
    if content_type:
        kwargs["ContentType"] = content_type
    if cache_control:
        kwargs["CacheControl"] = cache_control
    if media:
        kwargs.update(media_storage_class_args())
    s3.put_object(**kwargs)

def delete_object(s3_key: str) -> None:
    s3 = get_s3_client()
    s3.delete_object(Bucket=settings.s3_bucket, Key=s3_key)


def list_stale_multipart_uploads(cutoff):
    """Return (key, upload_id) for in-progress multipart uploads initiated before `cutoff`."""
    s3 = get_s3_client()
    stale = []
    kwargs = {"Bucket": settings.s3_bucket}
    while True:
        resp = s3.list_multipart_uploads(**kwargs)
        for up in resp.get("Uploads", []):
            if up["Initiated"] < cutoff:
                stale.append((up["Key"], up["UploadId"]))
        if resp.get("IsTruncated"):
            kwargs["KeyMarker"] = resp.get("NextKeyMarker")
            kwargs["UploadIdMarker"] = resp.get("NextUploadIdMarker")
        else:
            break
    return stale


def list_keys(prefix: str, client=None):
    """Yield (key, last_modified, size) for every object under `prefix`, paginated.

    `client` overrides the shared client, for a caller that needs bounded
    timeouts; the orphan sweep keeps the shared one it has always used.
    """
    s3 = client if client is not None else get_s3_client()
    kwargs = {"Bucket": settings.s3_bucket, "Prefix": prefix}
    while True:
        resp = s3.list_objects_v2(**kwargs)
        for o in resp.get("Contents", []):
            yield o["Key"], o["LastModified"], o["Size"]
        if resp.get("IsTruncated"):
            kwargs["ContinuationToken"] = resp.get("NextContinuationToken")
        else:
            break


def prefix_size_bytes(prefix: str) -> int:
    """Total bytes of every object under `prefix` (a single key is its own prefix).

    One listing, which is the whole point: the transcode calls this once when a
    job finishes and the figure is stored on the media file, so the storage
    overview never lists the bucket on a page view. Also used by the backfill
    task for rows written before that column existed.

    On the bounded listing client (`_LISTING_S3_CONFIG`), because both callers
    can carry on without an answer and neither can afford to wait on a store
    that hangs: the transcode has already written its output, and the backfill
    has thousands more rows behind this one.
    """
    return sum(
        size for _key, _modified, size
        in list_keys(prefix, client=_get_listing_client())
    )


def _delete_batch(s3, objects: list[dict]) -> list[str]:
    """Delete these objects; the keys storage reports it could not delete are returned."""
    try:
        resp = s3.delete_objects(Bucket=settings.s3_bucket, Delete={"Objects": objects})
        errors = resp.get("Errors") if isinstance(resp, dict) else None
        return [e["Key"] for e in errors or [] if isinstance(e, dict) and e.get("Key")]
    except ClientError as e:
        # botocore >=1.36 sends a CRC32 data-integrity checksum on batch DeleteObjects
        # instead of the legacy Content-MD5 header. S3-compatible backends that predate
        # AWS flexible checksums (older MinIO/Ceph/etc.) reject it with MissingContentMD5.
        # Fall back to per-key deletes, which require no checksum, so cleanup still works.
        err = e.response.get("Error", {})
        if err.get("Code") == "MissingContentMD5" or "content-md5" in err.get("Message", "").lower():
            for obj in objects:
                s3.delete_object(Bucket=settings.s3_bucket, Key=obj["Key"])
            return []
        raise


def delete_prefix(prefix: str) -> None:
    """Delete every object whose key starts with `prefix` (works for a single key too —
    a key is its own prefix). Used to reclaim HLS folders and single processed keys."""
    s3 = get_s3_client()
    kwargs = {"Bucket": settings.s3_bucket, "Prefix": prefix}
    while True:
        resp = s3.list_objects_v2(**kwargs)
        objects = [{"Key": o["Key"]} for o in resp.get("Contents", [])]
        if objects:
            _delete_batch(s3, objects)
        if resp.get("IsTruncated"):
            kwargs["ContinuationToken"] = resp.get("NextContinuationToken")
        else:
            break


def delete_keys(keys: list[str]) -> list[str]:
    """Delete exactly these objects, a thousand per request (what DeleteObjects takes), and
    return the keys storage could not delete."""
    s3 = get_s3_client()
    failed: list[str] = []
    for start in range(0, len(keys), 1000):
        failed += _delete_batch(s3, [{"Key": key} for key in keys[start:start + 1000]])
    return failed
