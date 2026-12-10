"""
site.py
The site configuration the API reads per request (garden.toml and devices.toml at the repository
root, mounted at /config), kept
OUTSIDE the image and reloaded when a file changes: engineers add zones, soils and devices
without rebuilding or restarting the API. A broken edit keeps the last good version and is
logged, so a typo cannot take the API down.

Written by Diego Revilla on 07-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import hashlib
import logging
import threading
import tomllib
from pathlib import Path
from typing import Callable, Generic, TypeVar

from core import Paths
from garden import GardenError

T = TypeVar("T")


class Fixed(Generic[T]):
    """A value given in code (tests, tools): never reloaded."""

    def __init__(self, value: T) -> None:
        self.value = value

    def get(self) -> T:
        return self.value


class ReloadingFile(Generic[T]):
    """`load(path)`, redone whenever the file's content changes.

    Changes are detected by a hash of the content, not by the modification time: on shared
    folders (Docker Desktop) the time can change before the content does, and a reload would then
    record the new time with the old content and miss the edit for good. A load is only accepted
    when the content did not change while it was being parsed.
    """

    LOG = logging.getLogger("decision-api.site")
    ERRORS = (GardenError, tomllib.TOMLDecodeError, OSError, TypeError, ValueError, KeyError)

    def __init__(self, path: Path, load: Callable[[Path], T]) -> None:
        self.path, self.load = Path(path), load
        self._lock = threading.Lock()

        # the first load must work: the API does not start without its configuration
        try:
            self._digest = self._hash()
        except FileNotFoundError:
            raise FileNotFoundError(f"{self.path} not found: mount the site configuration folder there "
                                    f"(see ML/Dockerfile) or set {Paths.SITE_CONFIG_VARIABLE}") from None
        self.value = load(self.path)

    def _hash(self) -> str:
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def get(self) -> T:
        """the current value; reloads first if the file's content changed since the last load"""

        # a file being replaced may be missing for an instant: keep what we have
        try:
            digest = self._hash()
        except OSError as exc:
            self.LOG.warning("cannot read %s (%s): keeping the loaded version", self.path, exc)
            return self.value

        if digest == self._digest:
            return self.value

        with self._lock:

            # another request may have reloaded it meanwhile
            if digest == self._digest:
                return self.value

            try:
                value = self.load(self.path)
                settled = self._hash() == digest
            except self.ERRORS as exc:

                # remember the broken content, so it is reported once, not on every request
                self._digest = digest
                self.LOG.error("%s changed but is invalid, keeping the previous version: %s", self.path, exc)
                return self.value

            # the file changed again while it was parsed: try again on the next request
            if not settled:
                return self.value

            self._digest, self.value = digest, value
            self.LOG.info("reloaded %s", self.path)

        return self.value
