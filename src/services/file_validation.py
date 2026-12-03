"""
Server-side validation for files uploaded through presigned URLs (CWE-434).

The file bytes go from the client straight to object storage, so validation
happens at two points:

1. When the presigned URL is requested, the extension is checked against an
   allowlist and the object is given a random name.
2. When the uploaded object is attached to an entity, its ownership, size and
   file signature are checked before it is copied to its permanent key. The
   MIME type stored on the permanent object is derived here, never taken from
   the client.
"""

import codecs
import re
import uuid
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import quote

from fastapi import status

from ..configs.redis_config import redis_client
from ..configs.s3_config import s3_client
from ..middlewares.logging import logger
from ..schemas.custom_responses import CustomJSONResponse
from .svg_validation import is_safe_svg

SIGNATURE_READ_BYTES = 8192
ORIGINAL_NAME_TTL_SECONDS = 24 * 60 * 60
MAX_FILE_NAME_LENGTH = 255


class FileValidationError(Exception):
    """Raised when a file name or an uploaded object fails validation."""


def _starts_with(*signatures: bytes) -> Callable[[bytes], bool]:
    return lambda head: head.startswith(signatures)


def _decode_text(head: bytes) -> Optional[str]:
    if b"\x00" in head:
        return None
    try:
        # Incremental, so a character cut off at the end of the range is fine.
        return codecs.getincrementaldecoder("utf-8-sig")().decode(head)
    except UnicodeDecodeError:
        return None


def _is_csv(head: bytes) -> bool:
    text = _decode_text(head)
    # Text formats have no signature; at least refuse binary and markup.
    return text is not None and not text.lstrip().startswith("<")


def _is_json(head: bytes) -> bool:
    text = _decode_text(head)
    return text is not None and text.lstrip().startswith(("{", "["))


def _is_webp(head: bytes) -> bool:
    return head[:4] == b"RIFF" and head[8:12] == b"WEBP"


@dataclass(frozen=True)
class FileType:
    mime_type: str
    matches: Callable[[bytes], bool]
    # Set when the check needs the whole object, not just its first bytes.
    # Only allow such a type under a policy that limits the size.
    needs_full_content: bool = False


_JPEG = FileType("image/jpeg", _starts_with(b"\xff\xd8\xff"))

FILE_TYPES: dict[str, FileType] = {
    "pdf": FileType("application/pdf", _starts_with(b"%PDF-")),
    "png": FileType("image/png", _starts_with(b"\x89PNG\r\n\x1a\n")),
    "jpg": _JPEG,
    "jpeg": _JPEG,
    "gif": FileType("image/gif", _starts_with(b"GIF87a", b"GIF89a")),
    "webp": FileType("image/webp", _is_webp),
    "svg": FileType("image/svg+xml", is_safe_svg, needs_full_content=True),
    "zip": FileType("application/zip", _starts_with(b"PK\x03\x04", b"PK\x05\x06")),
    "doc": FileType(
        "application/msword", _starts_with(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    ),
    "docx": FileType(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        _starts_with(b"PK\x03\x04"),
    ),
    "csv": FileType("text/csv", _is_csv),
    "json": FileType("application/json", _is_json),
}

IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg"})
COVER_IMAGE_EXTENSIONS = IMAGE_EXTENSIONS | {"gif", "webp", "svg"}
# SVG is left out: opened directly, it is a document rather than a picture.
INLINE_EXTENSIONS = IMAGE_EXTENSIONS | {"gif", "webp"}


@dataclass(frozen=True)
class UploadPolicy:
    extensions: frozenset[str]
    source_prefix: str
    max_bytes: Optional[int] = None


_MB = 1024 * 1024

DISCUSSION_ATTACHMENT = UploadPolicy(
    frozenset({"pdf"}) | IMAGE_EXTENSIONS, "private", 5 * _MB
)
CHALLENGE_ATTACHMENT = UploadPolicy(
    frozenset({"pdf", "doc", "docx", "csv", "json", "zip"}) | IMAGE_EXTENSIONS,
    "temp",
)
CHALLENGE_IMAGE = UploadPolicy(COVER_IMAGE_EXTENSIONS, "temp", 5 * _MB)
CHALLENGE_RULES = UploadPolicy(frozenset({"pdf", "doc", "docx"}), "temp", 10 * _MB)


def get_allowed_extension(file_name: str, allowed: frozenset[str]) -> str:
    """Returns the lower-cased extension of file_name if it is allowlisted."""
    if len(file_name) > MAX_FILE_NAME_LENGTH or not file_name.isprintable():
        raise FileValidationError("Invalid file name.")

    stem, dot, extension = file_name.rpartition(".")
    extension = extension.lower()

    if not stem or not dot or extension not in allowed:
        raise FileValidationError(
            f"File type not allowed. Allowed types: {', '.join(sorted(allowed))}."
        )

    return extension


def random_file_name(extension: str) -> str:
    return f"{uuid.uuid4().hex}.{extension}"


def _name_cache_key(bucket: str, object_key: str) -> str:
    return f"upload-name:{bucket}:{object_key}"


async def remember_original_name(bucket: str, object_key: str, file_name: str) -> None:
    """Keeps the client's file name for display; it never becomes part of a key."""
    base_name = re.split(r"[/\\]", file_name)[-1]
    try:
        await redis_client.set(
            _name_cache_key(bucket, object_key),
            base_name,
            ex=ORIGINAL_NAME_TTL_SECONDS,
        )
    except Exception as exc:
        logger.warning(f"Could not cache original file name: {exc}")


async def _recall_original_name(bucket: str, object_key: str) -> str:
    fallback = object_key.rsplit("/", 1)[-1]
    try:
        return await redis_client.get(_name_cache_key(bucket, object_key)) or fallback
    except Exception as exc:
        logger.warning(f"Could not read original file name: {exc}")
        return fallback


async def promote_upload(
    *,
    bucket: str,
    source_key: str,
    destination_key: str,
    user_id: uuid.UUID,
    policy: UploadPolicy,
    metadata: Optional[dict] = None,
) -> str:
    """
    Validates an uploaded object and copies it to its permanent key.

    Returns the file name to display. Updates metadata, when given, with the
    verified MIME type. Raises FileValidationError if the object is rejected;
    a rejected object that belongs to the caller is also deleted.
    """
    # Only objects this service named, uploaded by this user, may be attached.
    key_pattern = (
        rf"{re.escape(policy.source_prefix)}/{re.escape(str(user_id))}"
        r"/[0-9a-f-]{36}/[0-9a-f]{32}\.([a-z]+)"
    )
    match = re.fullmatch(key_pattern, source_key)
    if not match:
        raise FileValidationError("Invalid attachment key.")

    head_response = s3_client.head_object(Bucket=bucket, Key=source_key)
    size = head_response["ContentLength"]
    etag = head_response["ETag"]
    extension = match.group(1)

    reason = None
    if extension not in policy.extensions:
        reason = "File type not allowed here."
    elif size == 0:
        reason = "File is empty."
    elif policy.max_bytes and size > policy.max_bytes:
        reason = f"File exceeds the {policy.max_bytes // _MB} MB limit."
    else:
        read_range = {}
        if not FILE_TYPES[extension].needs_full_content:
            read_range["Range"] = f"bytes=0-{SIGNATURE_READ_BYTES - 1}"
        response = s3_client.get_object(
            Bucket=bucket, Key=source_key, IfMatch=etag, **read_range
        )
        with response["Body"] as body:
            head = body.read()
        if not FILE_TYPES[extension].matches(head):
            reason = "File content does not match its extension."

    if reason:
        s3_client.delete_object(Bucket=bucket, Key=source_key)
        raise FileValidationError(reason)

    file_name = await _recall_original_name(bucket, source_key)
    mime_type = FILE_TYPES[extension].mime_type
    disposition = "inline" if extension in INLINE_EXTENSIONS else "attachment"

    # CopySourceIfMatch: fail if the object was overwritten after validation.
    s3_client.copy_object(
        Bucket=bucket,
        CopySource={"Bucket": bucket, "Key": source_key},
        CopySourceIfMatch=etag,
        Key=destination_key,
        MetadataDirective="REPLACE",
        ContentType=mime_type,
        ContentDisposition=f"{disposition}; filename*=UTF-8''{quote(file_name, safe='')}",
    )

    if metadata is not None:
        metadata["content_type"] = mime_type
        if "file_name" in metadata:
            metadata["file_name"] = file_name

    return file_name


def invalid_file_response(error: FileValidationError) -> CustomJSONResponse:
    return CustomJSONResponse(
        success=False,
        status_code=status.HTTP_400_BAD_REQUEST,
        message="Bad Request",
        error={"code": "INVALID_FILE", "details": str(error)},
    )
