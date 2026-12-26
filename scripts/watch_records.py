"""Bounded, newest-first samples from watch logs, for display and liveness.

Only for readers that deliberately tolerate malformed rows. A tail sample
cannot prove a session boundary or a committed recording or transcript.
"""
import json
import os


def recent_rows(path, limit, *, objects_only=False, skip_errors=ValueError, strip=True):
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - limit))
            tail = stream.read(limit).decode("utf-8", "replace")
    except OSError:
        return
    for line in reversed(tail.splitlines()):
        if strip:
            line = line.strip()
        if not line or objects_only and not line.lstrip(" \t").startswith("{"):
            continue
        try:
            value = json.loads(line)
        except skip_errors:
            continue
        if not objects_only or isinstance(value, dict):
            yield value
