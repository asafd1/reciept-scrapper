"""
String utilities — port of Utils.gs
"""
import re
import os


def sanitize_string(s: str, pattern: str, replacement: str = "") -> str:
    """Replace characters matching *pattern* with *replacement* and strip whitespace."""
    if not s:
        return ""
    result = re.sub(pattern, replacement, s)
    return re.sub(r"\s+", " ", result).strip()


def get_extension(filename: str) -> str:
    """Return the lowercase extension including the dot, or empty string."""
    if not filename:
        return ""
    _, ext = os.path.splitext(filename)
    return ext.lower()


def truncate_with_extension(s: str, max_length: int, extension: str) -> str:
    """Truncate *s* to *max_length* while preserving *extension*."""
    if not s or len(s) <= max_length:
        return s
    ext_len = len(extension) if extension else 0
    available = max_length - ext_len
    if available <= 0:
        return extension or ""
    return s[:available] + (extension or "")
