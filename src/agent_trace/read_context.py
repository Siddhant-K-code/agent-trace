"""Structured read context metadata extraction, redaction scoping, and formatting."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any

from .event_data import CODE_STATE_KEY
from .sensitive_paths import is_sensitive_path
from .models import EventType
from .redact import redact_data_with_status

FILE_READ_TOOLS = frozenset({
    "read",
    "read_file",
    "file_read",
    "view",
    "open_file",
})

WEB_FETCH_TOOLS = frozenset({
    "webfetch",
    "web_fetch",
})

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_OBJECT_ID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

_DIR_LISTING_PREFIXES = (
    "here are the files and directories",
    "directory contents:",
)


# Set by hooks on a tool result or failure whose output was cut: the length,
# in characters, and the SHA-256 of the whole output as text, after secret
# redaction. A test result also gets what its runner summaries counted.
OUTPUT_CHARS_KEY = "output_chars"
OUTPUT_SHA256_KEY = "output_sha256"
OUTPUT_COUNTS_KEY = "output_counts"
_DIGEST_EVENTS = (EventType.TOOL_RESULT, EventType.ERROR)
_CODE_STATE_EVENTS = (EventType.TOOL_CALL, *_DIGEST_EVENTS)


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _is_object_id(value: Any) -> bool:
    return isinstance(value, str) and _OBJECT_ID_RE.fullmatch(value) is not None


def _blank_object_ids(state: Any) -> tuple[Any, tuple[dict[str, str], dict[int, str]] | None]:
    """Blank the git object IDs of a ``code_state`` object, and return them.

    They are ``base``, ``tree`` and the ``blob`` of each entry in ``files``.
    """
    if not isinstance(state, Mapping):
        return state, None
    ids = {key: state[key] for key in ("base", "tree") if _is_object_id(state.get(key))}
    files = state.get("files")
    blobs = {
        index: entry["blob"] for index, entry in enumerate(files)
        if isinstance(entry, Mapping) and _is_object_id(entry.get("blob"))
    } if isinstance(files, list) else {}
    if not ids and not blobs:
        return state, None
    blanked = {**state, **dict.fromkeys(ids, "")}
    if blobs:
        blanked["files"] = [
            {**entry, "blob": ""} if index in blobs else entry for index, entry in enumerate(files)
        ]
    return blanked, (ids, blobs)


def _restore_object_ids(state: Any, saved: tuple[dict[str, str], dict[int, str]]) -> None:
    if not isinstance(state, dict):
        return
    ids, blobs = saved
    state.update(ids)
    files = state.get("files")
    if isinstance(files, list):
        for index, blob in blobs.items():
            if index < len(files) and isinstance(files[index], dict):
                files[index]["blob"] = blob


# read.sha256, output_sha256 and the object IDs of code_state.
SavedDigests = tuple[str | None, str | None, tuple[dict[str, str], dict[int, str]] | None]


def pop_content_digests(
    event_type: EventType,
    data: Any,
) -> tuple[Any, SavedDigests | None]:
    """Temporarily detach the content digests of an event's data.

    The hex-token redactor would strip them. They are ``read.sha256`` on a
    ``tool_result`` event and ``output_sha256`` on a ``tool_result`` or
    ``error`` event. Only a 64-digit lowercase hex value is detached, so
    other keys, and other values under these keys, are redacted as usual.
    The git object IDs in ``code_state`` (``base``, ``tree`` and
    ``files[].blob``), which a ``tool_call`` can have too, are blanked in the
    same way when they are 40 or 64 lowercase hex digits.
    Returns ``data`` itself, uncopied, and ``None`` when there is no digest.
    """
    if event_type not in _CODE_STATE_EVENTS or not isinstance(data, Mapping):
        return data, None
    code_state, object_ids = _blank_object_ids(data.get(CODE_STATE_KEY))
    read_meta = data.get("read")
    read_sha256 = None
    if event_type == EventType.TOOL_RESULT and isinstance(read_meta, Mapping):
        value = read_meta.get("sha256")
        read_sha256 = value if _is_sha256(value) else None
    output_sha256 = data.get(OUTPUT_SHA256_KEY) if event_type in _DIGEST_EVENTS else None
    output_sha256 = output_sha256 if _is_sha256(output_sha256) else None
    if read_sha256 is None and output_sha256 is None and object_ids is None:
        return data, None
    copied = dict(data)
    if read_sha256 is not None:
        new_read = dict(read_meta)
        del new_read["sha256"]
        copied["read"] = new_read
    if output_sha256 is not None:
        del copied[OUTPUT_SHA256_KEY]
    if object_ids is not None:
        copied[CODE_STATE_KEY] = code_state
    return copied, (read_sha256, output_sha256, object_ids)


def restore_content_digests(
    data: Any,
    saved: SavedDigests | None,
) -> Any:
    """Restore the digests :func:`pop_content_digests` detached."""
    if saved is None or not isinstance(data, dict):
        return data
    read_sha256, output_sha256, object_ids = saved
    if read_sha256 is not None and isinstance(data.get("read"), dict):
        data["read"]["sha256"] = read_sha256
    if output_sha256 is not None:
        data[OUTPUT_SHA256_KEY] = output_sha256
    if object_ids is not None:
        _restore_object_ids(data.get(CODE_STATE_KEY), object_ids)
    return data


def _positive_int(value: Any) -> int | None:
    """Return value if it is a positive int (excluding bool), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    return None


def _normalize_tool_name(tool_name: str) -> str:
    normalized = tool_name.strip().lower()
    if normalized in FILE_READ_TOOLS or normalized in WEB_FETCH_TOOLS:
        return normalized
    if normalized.startswith("mcp__") and "__" in normalized[5:]:
        suffix = normalized.split("__")[-1]
        if suffix in FILE_READ_TOOLS or suffix in WEB_FETCH_TOOLS:
            return suffix
    return normalized


def reads_file(tool_name: str) -> bool:
    """Whether *tool_name* is a tool that returns the text of one file."""
    return _normalize_tool_name(tool_name) in FILE_READ_TOOLS


def _extract_read_content(tool_output: Any, keys: tuple[str, ...]) -> str | None:
    """Extract the full text returned by a read or fetch tool before truncation.

    Returns ``None`` when no known text field exists rather than hashing an
    arbitrary response wrapper JSON payload.
    """
    if isinstance(tool_output, str):
        return tool_output
    if isinstance(tool_output, Mapping):
        for key in keys:
            val = tool_output.get(key)
            if isinstance(val, str):
                return val
    return None


def _looks_like_directory_listing(
    normalized_tool: str,
    path: str,
    tool_output: Any,
    file_obj: Mapping[str, Any] | None,
    start_line: int | None,
    content: str | None,
) -> bool:
    if isinstance(tool_output, Mapping) and tool_output.get("type") == "directory":
        return True
    if path.endswith(("/", "\\")):
        return True
    if (
        normalized_tool == "view"
        and file_obj is None
        and start_line is None
        and content is not None
        and content.lstrip().lower().startswith(_DIR_LISTING_PREFIXES)
    ):
        return True
    return False


def extract_read_metadata(
    tool_name: Any,
    tool_input: Any,
    tool_output: Any,
    *,
    check_redaction: bool,
    content_redacted: bool | None = None,
) -> dict[str, Any] | None:
    """Extract structured read context metadata before tool output truncation.

    Records line range, byte size, and SHA-256 content hash for file reads, and
    URL, summary marker, byte size, and hash for web fetches. Omits ``sha256``
    when redaction changed the output, when the file path matches a sensitive
    file pattern, when no text content was extracted, or on directory listings.
    """
    if not isinstance(tool_name, str) or not tool_name:
        return None
    normalized = _normalize_tool_name(tool_name)
    inp = tool_input if isinstance(tool_input, Mapping) else {}

    if normalized in FILE_READ_TOOLS:
        file_obj = (
            tool_output.get("file")
            if isinstance(tool_output, Mapping) and isinstance(tool_output.get("file"), Mapping)
            else None
        )

        path = ""
        if file_obj is not None:
            raw_path = file_obj.get("filePath") or file_obj.get("path")
            if isinstance(raw_path, str) and raw_path:
                path = raw_path
        if not path:
            raw_path = inp.get("file_path") or inp.get("path")
            if isinstance(raw_path, str) and raw_path:
                path = raw_path

        if file_obj is not None and isinstance(file_obj.get("content"), str):
            content: str | None = file_obj["content"]
        else:
            content = _extract_read_content(
                tool_output, ("content", "text", "textResultForLlm", "output", "result"),
            )

        start_line: int | None = None
        end_line: int | None = None
        total_lines: int | None = None

        if file_obj is not None:
            start_line = _positive_int(file_obj.get("startLine"))
            num_lines = _positive_int(file_obj.get("numLines"))
            total_lines = _positive_int(file_obj.get("totalLines"))
            if start_line is not None and num_lines is not None:
                end_line = start_line + num_lines - 1

        if start_line is None:
            view_range = inp.get("view_range")
            if isinstance(view_range, (list, tuple)) and len(view_range) >= 2:
                vr_start = _positive_int(view_range[0])
                vr_end = _positive_int(view_range[1])
                if vr_start is not None:
                    start_line = vr_start
                    if vr_end is not None and vr_end >= vr_start:
                        end_line = vr_end
            else:
                offset = _positive_int(inp.get("offset"))
                limit = _positive_int(inp.get("limit"))
                if offset is not None:
                    start_line = offset
                    if limit is not None:
                        end_line = offset + limit - 1
                elif limit is not None:
                    start_line = 1
                    end_line = limit
                else:
                    sl = _positive_int(inp.get("start_line"))
                    el = _positive_int(inp.get("end_line"))
                    if sl is not None:
                        start_line = sl
                        if el is not None and el >= sl:
                            end_line = el

        meta: dict[str, Any] = {}
        if path:
            meta["path"] = path
        if start_line is not None:
            meta["start_line"] = start_line
        if end_line is not None:
            meta["end_line"] = end_line
        if total_lines is not None:
            meta["total_lines"] = total_lines

        is_dir = _looks_like_directory_listing(
            normalized, path, tool_output, file_obj, start_line, content,
        )
        if content is not None:
            raw_bytes = content.encode("utf-8")
            meta["bytes"] = len(raw_bytes)
            if not is_dir:
                is_secret_path = bool(path) and is_sensitive_path(path)
                redacted_flag = content_redacted
                if redacted_flag is None:
                    redacted_flag = False
                    if check_redaction and content:
                        _, redacted_flag = redact_data_with_status(content)
                if not is_secret_path and not redacted_flag:
                    meta["sha256"] = hashlib.sha256(raw_bytes).hexdigest()

        return meta or None

    if normalized in WEB_FETCH_TOOLS:
        url = ""
        raw_url = inp.get("url")
        if isinstance(raw_url, str) and raw_url:
            url = raw_url
        elif isinstance(tool_output, Mapping):
            raw_url = tool_output.get("url")
            if isinstance(raw_url, str) and raw_url:
                url = raw_url

        content = _extract_read_content(
            tool_output, ("result", "text", "content", "textResultForLlm", "output"),
        )
        meta = {}
        if url:
            meta["url"] = url
        meta["summary"] = True

        if content is not None:
            raw_bytes = content.encode("utf-8")
            meta["bytes"] = len(raw_bytes)
            redacted_flag = content_redacted
            if redacted_flag is None:
                redacted_flag = False
                if check_redaction and content:
                    _, redacted_flag = redact_data_with_status(content)
            if not redacted_flag:
                meta["sha256"] = hashlib.sha256(raw_bytes).hexdigest()

        return meta or None

    return None


def format_read_summary(read: Mapping[str, Any]) -> str:
    """Format a ``read`` metadata dict into a compact one-line summary.

    Examples:
        ``read src/app.py L120-180 sha256:ab12cd34``
        ``read https://example.com (summary) sha256:ab12cd34``
    """
    parts = ["read"]
    target = read.get("path") or read.get("url") or ""
    if target:
        parts.append(str(target))
    start_line = read.get("start_line")
    end_line = read.get("end_line")
    if isinstance(start_line, int) and not isinstance(start_line, bool):
        if isinstance(end_line, int) and not isinstance(end_line, bool) and end_line != start_line:
            parts.append(f"L{start_line}-{end_line}")
        else:
            parts.append(f"L{start_line}")
    if read.get("summary") is True:
        parts.append("(summary)")
    digest = read.get("sha256")
    if isinstance(digest, str) and digest:
        parts.append(f"sha256:{digest[:8]}")
    return " ".join(parts)
