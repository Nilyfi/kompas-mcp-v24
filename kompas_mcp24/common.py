"""Values shared by the protocol, planner and executors. No CAD dependencies."""

import hashlib
import json
from pathlib import Path


class CadError(ValueError):
    def __init__(self, code: str, message: str, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = {} if details is None else details

    def as_dict(self):
        return {"status": self.code, "code": self.code, "message": self.message,
                "details": self.details}


def digest(value) -> str:
    data = json.dumps(value, allow_nan=False, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def inside(root: Path, candidate: str | Path) -> Path:
    """Resolve an input path, including symlinks and Windows junctions."""
    base = root.resolve()
    path = (base / candidate).resolve()
    if path == base or not path.is_relative_to(base):
        raise CadError("outside_workspace", "Путь выходит за границы рабочей папки.")
    return path
