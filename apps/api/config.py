import os
from pathlib import Path
from urllib.parse import urlparse
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Default S3 endpoint (local MinIO). Shared between the field default and the
# consistency validator so the two can't drift.
DEFAULT_S3_ENDPOINT = "http://minio:9000"

# Every token is signed and checked with JWT_SECRET as a shared HMAC key, so
# only the HMAC algorithms work. PyJWT fails an RS/ES algorithm on the first
# token rather than at startup.
JWT_ALGORITHMS = ("HS256", "HS384", "HS512")

# Storage classes whose objects cannot be read until they are restored.
ARCHIVE_STORAGE_CLASSES = ("GLACIER", "DEEP_ARCHIVE")


def _is_aws_endpoint(url: str) -> bool:
    """True if `url`'s host is an AWS S3 endpoint (an ``*.amazonaws.com`` host)."""
    host = (urlparse(url).hostname or "").lower()
    return host == "amazonaws.com" or host.endswith(".amazonaws.com")

# Find .env file - check current dir, then project root
# __file__ = apps/api/config.py, so parent.parent = project root
def _find_env_file() -> str:
    project_root = Path(__file__).parent.parent.parent  # freeframe/
    candidates = [
        Path(".env"),
        Path(".env.local"),
        project_root / ".env",
        project_root / ".env.local",
    ]
    for p in candidates:
        if p.exists():
            return str(p.resolve())
    return ".env"

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_find_env_file(),
        env_file_encoding="utf-8",
        extra="ignore"  # Ignore extra env vars not in model
    )

    database_url: str
    redis_url: str
    s3_storage: str = "minio"  # "s3" for AWS S3, "minio" for local MinIO
    s3_bucket: str = "freeframe"
    s3_endpoint: str = DEFAULT_S3_ENDPOINT
    s3_access_key: str = "minioadmin"
    s3_secret_key: str = "minioadmin"
    s3_region: str = "us-east-1"
    s3_public_endpoint: str | None = None  # External URL for presigned URLs (e.g. http://localhost:9000 when S3_ENDPOINT is http://minio:9000)
    # Storage class for media: uploaded originals and every transcoder output.
    # Sent when the object is created (CreateMultipartUpload for an original),
    # never by the browser. Unset sends no class, so the bucket default applies;
    # MinIO and Silo refuse everything but STANDARD and REDUCED_REDUNDANCY.
    s3_storage_class: str | None = None
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7
    # Live event streams (GET /events/{project_id}). Authorization is checked
    # again for as long as a stream stays open, not only when it connects, so a
    # subscriber who loses access (removed from the project, deactivated, token
    # expired or revoked, project deleted or made private) stops receiving.
    # An event is never delivered on a check older than SSE_AUTH_MAX_AGE_SECONDS;
    # 0 checks before every single event. An idle stream is checked every
    # SSE_AUTH_RECHECK_SECONDS and sent a keepalive at that interval or every
    # 30 seconds, whichever is shorter. Each check is one indexed query. Token
    # expiry is exact either way: nothing is sent after the token's `exp`.
    sse_auth_max_age_seconds: float = Field(1.0, ge=0)
    sse_auth_recheck_seconds: float = Field(15.0, gt=0)
    frontend_url: str = "http://localhost:3000"
    # Extra browser origins allowed by CORS, comma-separated (in addition to the
    # frontend + localhost defaults). Set to "*" to allow any origin — handy for
    # testing on a LAN via a machine's IP; do not use "*" in production.
    cors_allow_origins: str = ""
    transcoder_engine: str = "ffmpeg"
    # Which rungs of the quality ladder to build, comma-separated. Valid names
    # are the keys of packages.transcoder.ffmpeg_transcoder.QUALITY_MAP; the
    # default is the ladder that was hardcoded before this setting existed.
    # 2160p is opt-in and not part of it.
    #
    # An instance whose reviewers all watch at full size pays for the smaller
    # rungs in encode time and in storage without anyone playing them. Rungs
    # above the source resolution are still dropped, so this cannot be used to
    # ask for more than the source has: a ladder left empty that way builds its
    # smallest rung at the source's own size.
    transcoder_qualities: str = "1080p,720p,360p"

    # Maximum size (bytes) for a single uploaded file. 0 = unlimited (no per-file cap).
    # Note: S3 multipart still caps effective size at ~10,000 parts x chunk size.
    max_upload_bytes: int = 0

    # Reaper: uploads stuck in `uploading`/`failed` longer than this are reclaimed. Hours.
    # A `failed` version whose master is still in storage (a transcode that failed)
    # is kept.
    # A version claimed as `processing` whose transcode never ran is re-dispatched
    # after this long. It must stay comfortably above the transcoder's own 4-hour
    # ceiling, or a legitimately slow encode gets a second worker on top of it.
    # 0 disables the sweep.
    stuck_processing_timeout_hours: int = 6
    # How many times the stuck-processing sweep will re-dispatch one version.
    # Once the cap is reached the version is marked failed, because nothing
    # re-queues a failed version. 0 disables the cap (the previous behaviour).
    stuck_processing_max_requeues: int = 3
    stale_upload_timeout_hours: int = 24

    # Retention GC: rows soft-deleted (deleted_at) longer than this are hard-deleted and their
    # S3 objects reclaimed. Days. 0 (or negative) DISABLES the sweep (matches the reaper convention).
    soft_delete_retention_days: int = 30

    # Orphan S3 sweeper (issue #65 follow-up): reclaim bucket keys under raw/ + processed/ that no
    # MediaFile row owns. 0 = disabled. When > 0, only keys whose S3 LastModified is older than this
    # many hours are considered, so in-flight / just-committed uploads are never mistaken for orphans.
    orphan_sweep_grace_hours: int = 0
    # Report-only by default: when False the sweeper only LOGS what it would delete; set True to delete.
    orphan_sweep_delete: bool = False
    # Refuse to delete when more than this share of the keys scanned look orphaned. A database that
    # is empty, wrong or half-migrated makes the whole bucket look unowned, and that shape is a high
    # orphan ratio rather than a zero-length live-set, so the empty-set check alone does not catch it.
    # Raise it deliberately (1.0 disables the floor) for a first clean-up of a genuinely dirty bucket,
    # after reading the report-only output.
    orphan_sweep_max_orphan_ratio: float = 0.5

    # Watched folders (services/media_source.py, services/media_import.py). The administrator
    # mounts a media folder read-only at this path in the `api` container, which browses it for
    # the project settings picker, and in `maintenance_worker`, which imports from it. Project
    # owners then choose sub-folders of it in the UI, so adding, pausing or removing one never
    # touches Docker. A path that does not exist means nothing is mounted: the picker says so
    # and the importer idles. Only paths relative to this root are ever stored or returned.
    media_source_root: str = "/media-source"
    # Import switch for the worker only; the picker keeps working. false imports nothing.
    media_import_enabled: bool = True
    # Seconds between two scans of the watched folders.
    media_import_scan_interval_seconds: int = Field(30, ge=5)
    # A file is imported only once its size and modification time have stayed the same this
    # long, so a copy still in progress is left alone. 0 trusts the first look.
    media_import_stable_seconds: int = Field(60, ge=0)
    # One scan stops starting new work after this long and carries on at the next one, so an
    # upload of a very large file never holds up the housekeeping tasks that share the queue.
    media_import_slice_seconds: int = Field(120, ge=10)
    # Videos kept track of per watched folder. A folder with more is reported as such and only
    # the first ones (by path) are imported: pick a narrower folder.
    media_import_max_files_per_folder: int = Field(50000, ge=1)

    # Worker concurrency settings
    transcoding_concurrency: int = 2  # Number of concurrent video transcoding jobs
    email_concurrency: int = 2  # Number of concurrent email sending jobs
    
    # Email settings - supports AWS SES or any SMTP server
    # If mail_provider is "ses", uses AWS SES with aws_mail_* credentials
    # If mail_provider is "smtp", uses standard SMTP with smtp_* settings
    mail_provider: str = "ses"  # "ses" or "smtp"
    mail_from_address: str = "noreply@example.com"
    # Blank means "follow the instance branding org name" (see
    # services/branding_service.resolve_org_name). Set it to pin a fixed
    # display name regardless of branding.
    mail_from_name: str = ""

    # Outgoing webhook (tasks/webhook_tasks.py). Unset WEBHOOK_URL = off. Set by
    # whoever controls the instance's environment, never by a user, so it is not
    # a request-forgery primitive for an ordinary account.
    webhook_url: str = ""
    # HMAC-SHA256 key for the X-FreeFrame-Signature header. Blank sends no
    # signature header.
    webhook_secret: str = ""
    # Comma-separated event names to send; see tasks.webhook_tasks.WEBHOOK_EVENT_NAMES.
    webhook_events: str = "transcode_complete,transcode_failed"

    # AWS SES settings
    aws_mail_access_key_id: str | None = None
    aws_mail_secret_access_key: str | None = None
    aws_mail_region: str = "ap-south-1"
    
    # SMTP settings (for non-SES providers like SendGrid, Mailgun, self-hosted)
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_use_tls: bool = True

    @field_validator("s3_storage_class")
    @classmethod
    def _check_s3_storage_class(cls, value: str | None) -> str | None:
        """Normalise S3_STORAGE_CLASS, and refuse a class FreeFrame cannot read.

        Only the archive classes are refused: every object is streamed or
        downloaded directly, and these need a restore before any read. Anything
        else is passed through, because providers name their own tiers.
        """
        value = (value or "").strip().upper()
        if not value:
            return None
        if value in ARCHIVE_STORAGE_CLASSES:
            raise ValueError(
                f"S3_STORAGE_CLASS={value} is an archive class. FreeFrame reads "
                f"media directly, and objects in {value} need a restore before "
                f"they can be read. Leave it unset or pick a class that can be "
                f"read immediately."
            )
        return value

    @field_validator("jwt_secret")
    @classmethod
    def _check_jwt_secret(cls, value: str) -> str:
        """Refuse to start with an empty JWT_SECRET.

        PyJWT rejects an empty HMAC key on every encode and decode, which would
        show up as a 500 on sign-in and on every request carrying a bearer
        token. (python-jose accepted it, so anyone could sign a valid token.)
        """
        if not value.strip():
            raise ValueError(
                "JWT_SECRET is empty. Set it to a long random string, for "
                "example the output of `openssl rand -hex 64`."
            )
        return value

    @field_validator("jwt_algorithm")
    @classmethod
    def _check_jwt_algorithm(cls, value: str) -> str:
        if value not in JWT_ALGORITHMS:
            raise ValueError(
                f"JWT_ALGORITHM must be one of {', '.join(JWT_ALGORITHMS)}, not {value!r}. "
                f"Tokens are signed with JWT_SECRET as a shared key."
            )
        return value

    @model_validator(mode="after")
    def _check_s3_endpoint_consistency(self):
        """Fail loud on `S3_STORAGE=s3` + a real custom (non-AWS) `S3_ENDPOINT`.

        In `s3` mode the client talks to native AWS and S3_ENDPOINT is ignored,
        so pairing it with an R2/B2/MinIO URL would silently route to AWS. An
        untouched default and any `*.amazonaws.com` endpoint are harmless and
        allowed; a custom non-AWS endpoint is a misconfiguration.
        """
        if self.s3_storage.lower() == "s3":
            endpoint = (self.s3_endpoint or "").strip()
            if endpoint and endpoint != DEFAULT_S3_ENDPOINT and not _is_aws_endpoint(endpoint):
                raise ValueError(
                    f"S3_STORAGE=s3 selects native AWS S3 and ignores S3_ENDPOINT, but "
                    f"S3_ENDPOINT is set to a non-AWS URL ({endpoint!r}). To use a custom "
                    f"S3-compatible endpoint (MinIO, Cloudflare R2, Backblaze B2, "
                    f"DigitalOcean Spaces), set S3_STORAGE=minio. To use native AWS S3, "
                    f"leave S3_ENDPOINT unset."
                )
        return self

    @property
    def frontend_origin(self) -> str:
        """`frontend_url` reduced to a bare `scheme://host[:port]` origin.

        A browser's Origin header never carries a path, so a sub-path
        deployment (FRONTEND_URL=https://host/freeframe) has to be matched
        against https://host — using the raw URL means no CORS check ever
        matches. Falls back to the configured value when it isn't parseable
        as an absolute URL.
        """
        from urllib.parse import urlparse
        raw = (self.frontend_url or "").strip()
        parsed = urlparse(raw)
        if not parsed.scheme or not parsed.netloc:
            return raw
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def cors_allows_any_origin(self) -> bool:
        """CORS_ALLOW_ORIGINS contains "*"."""
        return "*" in [o.strip() for o in self.cors_allow_origins.split(",")]

    @property
    def cors_origins(self) -> list[str]:
        """Every browser origin allowed by CORS when `cors_allows_any_origin` is off.

        The single list behind both the API's CORS middleware (main.py) and the
        bucket CORS rules set at startup (s3_service.ensure_bucket_exists), so an
        origin allowed to call the API can also upload and play media. A store
        that enforces bucket CORS (Silo, Garage) refuses every other origin.
        """
        extra = [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]
        candidates = [
            # A sub-path deployment puts a path in FRONTEND_URL; an Origin
            # header never has one, so match against the bare origin.
            self.frontend_origin,
            "http://localhost:3000",
            "http://localhost:3001",
            *extra,
        ]
        return list(dict.fromkeys(o for o in candidates if o))

settings = Settings()
