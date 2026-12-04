"""Protection against HTML injection (CWE-80).

Every string in a JSON write request is treated as plain text and rejected if it
contains markup, unless its field is listed in RICH_TEXT_FIELDS. Those fields
accept formatting and are reduced to an allowlist of elements and attributes.
New fields are therefore plain text until someone decides otherwise.

Time fields must be written as dates or ISO 8601 date-times.

Security response headers, including a Content Security Policy, are added to
every response.
"""

import html
import json
import re

import nh3

# Long-form fields whose editors send HTML or markdown.
RICH_TEXT_FIELDS = frozenset(
    {
        "content",
        "comment",
        "comments",
        "reply",
        "overview",
        "description",
        "detailed_description",
        "constraints",
        "evaluation_criteria_definition",
        "submission_file_definition",
        "evaluation_criteria",
        "submission_criteria",
        "other_resources",
        "prize_pool_description",
        "rules_and_guidelines",
        "dataset_description",
    }
)

TIME_FIELDS = frozenset(
    {
        "submission_starts_at",
        "submission_ends_at",
        "evaluation_ends_at",
        "publish_schedule",
    }
)

# Values under these keys name things to delete. They must stay usable for
# records that were stored before this check existed.
REFERENCE_FIELDS = frozenset({"remove"})

_MARKUP = re.compile(r"<[A-Za-z/!?]")

_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?",
    re.ASCII,
)

_ALLOWED_TAGS = {
    "a", "b", "blockquote", "br", "code", "del", "div", "em", "h1", "h2", "h3",
    "h4", "h5", "h6", "hr", "i", "img", "li", "ol", "p", "pre", "s", "span",
    "strong", "sub", "sup", "table", "tbody", "td", "th", "thead", "tr", "u",
    "ul",
}  # fmt: skip

_ALLOWED_ATTRIBUTES = {
    "*": {"style"},
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "height"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
}

_ALLOWED_STYLES = {"color", "background-color", "text-align"}

# Markdown links are not HTML, so the sanitizer does not see them.
_SCRIPT_LINK = re.compile(
    r"(\]\(|^[ \t]{0,3}\[[^\]\n]+\]:)\s*<?\s*(javascript|vbscript|data)\s*:",
    re.IGNORECASE | re.MULTILINE,
)

_QUOTE_MARKER = re.compile(r"^[ \t]{0,3}(?:&gt;[ \t]?)+", re.MULTILINE)


class ContentRejected(ValueError):
    pass


def sanitize_rich_text(value: str) -> str:
    """Returns value with everything outside the allowlist removed. Text without
    markup is returned unchanged, so plain text and markdown are not rewritten.
    """
    decoded = html.unescape(value).replace("\\", "")
    if _SCRIPT_LINK.search(decoded):
        raise ContentRejected("Links with this URL scheme are not allowed.")

    if not _MARKUP.search(value):
        return value

    cleaned = nh3.clean(
        value,
        tags=_ALLOWED_TAGS,
        clean_content_tags={"script", "style"},
        attributes=_ALLOWED_ATTRIBUTES,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer nofollow",
        filter_style_properties=_ALLOWED_STYLES,
    )
    # Keep markdown block quotes working. A ">" in text cannot open a tag.
    cleaned = _QUOTE_MARKER.sub(lambda m: m.group().replace("&gt;", ">"), cleaned)

    if not cleaned.strip():
        raise ContentRejected("No allowed content remains after removing HTML.")
    return cleaned


def clean_payload(value, field: str = "", path: str = "body"):
    """Validates a decoded JSON body and returns it with rich text sanitized.
    Raises ContentRejected with the offending field's path as second argument.
    """
    if field in TIME_FIELDS and value is not None:
        if not isinstance(value, str) or (value and not _TIME.fullmatch(value)):
            raise ContentRejected(
                "Expected a date (YYYY-MM-DD) or an ISO 8601 date-time.", path
            )
        return value

    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if _MARKUP.search(key):
                raise ContentRejected("HTML is not allowed in this field.", path)
            if key in REFERENCE_FIELDS:
                result[key] = item
            else:
                result[key] = clean_payload(item, key, f"{path}.{key}")
        return result

    if isinstance(value, list):
        return [clean_payload(item, field, f"{path}.{i}") for i, item in enumerate(value)]

    if isinstance(value, str):
        if field in RICH_TEXT_FIELDS:
            try:
                return sanitize_rich_text(value)
            except ContentRejected as exc:
                raise ContentRejected(str(exc), path) from None
        if _MARKUP.search(value):
            raise ContentRejected("HTML is not allowed in this field.", path)

    return value


class ContentSanitizerMiddleware:
    """Applies clean_payload to the JSON body of every write request."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)

        chunks = []
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)

        # The declared content type is not trusted: whatever parses as JSON is
        # checked. Anything else is left for the application to reject.
        try:
            payload = json.loads(body)
            cleaned = clean_payload(payload)
        except ContentRejected as exc:
            field = exc.args[1] if len(exc.args) > 1 else "body"
            return await self._reject(send, field, exc.args[0])
        except RecursionError:
            return await self._reject(send, "body", "Request body is nested too deeply.")
        except ValueError:
            payload = cleaned = None

        if cleaned != payload:
            body = json.dumps(cleaned).encode()
            headers = [(k, v) for k, v in scope["headers"] if k != b"content-length"]
            headers.append((b"content-length", str(len(body)).encode()))
            scope = {**scope, "headers": headers}

        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)

    @staticmethod
    async def _reject(send, field: str, reason: str):
        body = json.dumps(
            {
                "success": False,
                "status_code": 422,
                "message": "Validation Error(s)",
                "data": None,
                "error": {
                    "code": "VALIDATION_ERROR",
                    "details": [{"field": field, "error": reason}],
                },
                "meta": None,
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 422,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


_API_POLICY = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"

# The interactive API docs load their assets from a CDN and use an inline script.
_DOCS_POLICY = (
    "default-src 'none'; "
    "script-src 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
    "worker-src blob:; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)

_DOCS_PATHS = ("/docs", "/docs/oauth2-redirect", "/redoc")


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        is_docs = scope["path"].rstrip("/").endswith(_DOCS_PATHS)
        policy = _DOCS_POLICY if is_docs else _API_POLICY

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (b"content-security-policy", policy.encode()),
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"no-referrer"),
                    ],
                }
            await send(message)

        await self.app(scope, receive, send_with_headers)
