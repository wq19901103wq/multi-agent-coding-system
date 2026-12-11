"""Identify the Python source tree used to start the MAC service."""

from hashlib import sha256
from pathlib import Path


def source_version(package_dir: Path = Path(__file__).resolve().parent) -> str:
    if not (package_dir / "__init__.py").is_file():
        raise FileNotFoundError(f"MAC package not found in {package_dir}")
    digest = sha256()
    for path in sorted(package_dir.rglob("*.py")):
        if path.is_file():
            digest.update(path.relative_to(package_dir).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(sha256(path.read_bytes()).digest())
    return f"sha256:{digest.hexdigest()}"
