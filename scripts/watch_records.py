"""Log tail samples for display and liveness, never proof of a full session."""
import json
import os


def committed_rows(path, limit, *, barriers=False, object_pairs_hook=None):
    """Read complete lines newest first. A probe must not bridge gaps in history."""
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            offset = max(0, size - limit)
            stream.seek(offset)
            # The probe pins the original EOF. The live reader accepts new bytes up to its cap.
            data = stream.read(size - offset if barriers else limit)
    except FileNotFoundError:
        return
    except OSError:
        if barriers:
            yield None
        return
    for line in reversed(data.split(b"\n")[1 if offset else 0:-1]):
        if not line.strip():
            continue
        try:
            row = json.loads(line, object_pairs_hook=object_pairs_hook)
        except ValueError:
            row = None
        if isinstance(row, dict):
            yield row
        elif barriers:
            yield None


def recent_rows(path, limit, *, objects_only=False, skip_errors=ValueError, strip=True):
    """Limit the lookback, but include rows appended after locating the tail."""
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - limit))
            tail = stream.read().decode("utf-8", "replace")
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
