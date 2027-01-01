from functools import lru_cache
import os
from pathlib import Path
import subprocess

BASE_DIR = Path(__file__).resolve().parent.parent
FALLBACK_VERSION = 'unknown'


def _read_git_version(repo_dir: Path) -> str | None:
    for cmd in (
        ['git', 'describe', '--tags', '--exact-match'],
        ['git', 'describe', '--tags', '--always'],
    ):
        try:
            out = subprocess.check_output(
                cmd,
                cwd=repo_dir,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            ).strip()
            if out:
                return out
        except (OSError, subprocess.SubprocessError):
            continue
    return None


@lru_cache(maxsize=1)
def get_version() -> str:
    """Resolve the running WebCash version.

    Resolution order:
    1. ``WEBCASH_VERSION`` environment variable
    2. ``VERSION`` file at the repository root
    3. ``git describe`` (exact tag on tagged releases, else tag + commit hash)
    4. Fallback ``'unknown'``
    """
    env_ver = os.environ.get('WEBCASH_VERSION', '').strip()
    if env_ver:
        return env_ver

    version_file = BASE_DIR / 'VERSION'
    try:
        if version_file.is_file():
            file_ver = version_file.read_text(encoding='utf-8').strip()
            if file_ver:
                return file_ver
    except OSError:
        pass

    git_ver = _read_git_version(BASE_DIR)
    if git_ver:
        return git_ver

    return FALLBACK_VERSION
