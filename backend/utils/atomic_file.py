"""
Visual Mapper - Atomic File Writes

Write a file so that a crash or a full disk leaves either the old content or
the new content, never a half-written mix.
"""

import os
import shutil
import uuid
from pathlib import Path


def write_bytes_atomic(path: Path, content: bytes) -> None:
    """
    Write content to a temp file next to path, then move it into place.

    Raises OSError on failure, in which case path is untouched.
    """
    if os.name == "nt" and ":" in path.name:
        # Windows stores such a name as a stream inside another file, which
        # cannot be moved into place. Affects development setups only.
        path.write_bytes(content)
        return

    # Leading dot: must not match globs such as sensors_*.json
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(temp_path, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            shutil.copymode(path, temp_path)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)
