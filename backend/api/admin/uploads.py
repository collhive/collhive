"""A bounded multipart file upload for the admin routes (definitions: the
Assistant's files).

The routes declare no ``File``/``Form`` parameters, so FastAPI reads nothing before the admin
dependency has run, and the body is bounded BEFORE any multipart parsing (which spools to disk
past a size): a declared ``Content-Length`` over the cap is refused 413 untouched; the body is
then read through a running byte count that aborts with 413 the moment it is exceeded (a chunked
body included). Only the bounded bytes reach the multipart parser. Refusals are
``HTTPException`` with the structured ``{code, field, message}`` detail the definition routes use.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import HTTPException, Request, status
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

#: The multipart framing around the file (boundaries, headers, the text fields).
FORM_OVERHEAD_BYTES = 64 * 1024


@dataclass
class Upload:
    data: bytes
    filename: str | None
    content_type: str | None
    fields: dict[str, str] = field(default_factory=dict)


def refused_upload(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code, detail={"code": code, "field": None, "message": message}
    )


async def read_upload(request: Request, *, max_file_bytes: int, too_large: str) -> Upload:
    """The ``file`` part of a multipart request (at most *max_file_bytes*; *too_large* is the 413
    message) and its text fields."""

    def _too_large() -> HTTPException:
        return refused_upload(status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large", too_large)

    def _missing() -> HTTPException:
        return refused_upload(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "file_missing", "No file was uploaded."
        )

    limit = max_file_bytes + FORM_OVERHEAD_BYTES
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise _too_large()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise _too_large()
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise _missing()

    async def replay():
        yield bytes(body)

    try:
        form = await MultiPartParser(request.headers, replay()).parse()
    except MultiPartException as exc:
        raise _missing() from exc
    try:
        part = form.get("file")
        if not isinstance(part, UploadFile):
            raise _missing()
        # One byte past the bound is enough for the caller to refuse it.
        data = await part.read(max_file_bytes + 1)
        fields = {k: v for k, v in form.items() if isinstance(v, str)}
        return Upload(data, part.filename, part.content_type, fields)
    finally:
        await form.close()
