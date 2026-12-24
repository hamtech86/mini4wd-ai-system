"""Read-only diagnostics for an explicitly provisioned G2 object-store root.

This module never creates directories, files, stores, or databases. The configured
root is supplied by the runtime environment; no default path is inferred.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

G2_OBJECT_STORE_ROOT_ENV = "MINI4WD_G2_OBJECT_STORE_ROOT"


@dataclass(frozen=True)
class G2RootDiagnostic:
    configured: bool
    path: Optional[Path]
    absolute: bool
    exists: bool
    directory: bool
    symlink: bool
    readable: bool
    writable: bool
    ready: bool
    reason: str

    def local_message(self) -> str:
        """Return a local-only diagnostic; callers must not publish this verbatim."""
        value = str(self.path) if self.path is not None else "<unset>"
        state = "READY" if self.ready else f"BLOCKED: {self.reason}"
        return (
            f"G2 Object Store root {state}; "
            f"{G2_OBJECT_STORE_ROOT_ENV}={value}; "
            f"absolute={self.absolute}, exists={self.exists}, "
            f"directory={self.directory}, symlink={self.symlink}, "
            f"readable={self.readable}, writable={self.writable}"
        )


def diagnose_g2_object_store_root(value: Optional[str] = None) -> G2RootDiagnostic:
    """Validate the explicit root without writing to or changing the filesystem.

    When value is omitted, the setting is read from the named environment
    variable. A supplied empty value is treated as unset.
    """
    if value is None:
        value = os.environ.get(G2_OBJECT_STORE_ROOT_ENV)
    if value is None or not str(value).strip():
        return G2RootDiagnostic(
            configured=False, path=None, absolute=False, exists=False,
            directory=False, symlink=False, readable=False, writable=False,
            ready=False, reason="setting is not configured",
        )

    path = Path(str(value)).expanduser()
    absolute = path.is_absolute()
    if not absolute:
        return G2RootDiagnostic(
            configured=True, path=path, absolute=False, exists=False,
            directory=False, symlink=False, readable=False, writable=False,
            ready=False, reason="configured path is not absolute",
        )

    try:
        root_stat = path.lstat()
    except FileNotFoundError:
        return G2RootDiagnostic(
            configured=True, path=path, absolute=True, exists=False,
            directory=False, symlink=False, readable=False, writable=False,
            ready=False, reason="configured path does not exist",
        )
    except OSError as exc:
        return G2RootDiagnostic(
            configured=True, path=path, absolute=True, exists=False,
            directory=False, symlink=False, readable=False, writable=False,
            ready=False, reason=f"configured path cannot be inspected ({type(exc).__name__})",
        )

    symlink = stat.S_ISLNK(root_stat.st_mode)
    directory = stat.S_ISDIR(root_stat.st_mode)
    readable = False
    writable = False
    if symlink:
        reason = "configured path is a symlink"
    elif not directory:
        reason = "configured path is not a directory"
    else:
        try:
            flags = os.R_OK | os.X_OK
            write_flags = os.W_OK | os.X_OK
            try:
                readable = os.access(path, flags, effective_ids=True)
                writable = os.access(path, write_flags, effective_ids=True)
            except TypeError:
                readable = os.access(path, flags)
                writable = os.access(path, write_flags)
        except OSError:
            readable = False
            writable = False
        if not readable:
            reason = "configured directory is not readable/searchable"
        elif not writable:
            reason = "configured directory is not writable/searchable"
        else:
            reason = ""

    ready = bool(directory and not symlink and readable and writable)
    return G2RootDiagnostic(
        configured=True, path=path, absolute=True, exists=True,
        directory=directory, symlink=symlink, readable=readable,
        writable=writable, ready=ready,
        reason=reason or ("ready" if ready else "configured root is not usable"),
    )


def create_existing_g2_object_store(diagnostic: Optional[G2RootDiagnostic] = None):
    """Construct a store only after a successful non-mutating root diagnostic."""
    result = diagnostic or diagnose_g2_object_store_root()
    if not result.ready or result.path is None:
        raise RuntimeError(f"G2 Object Store unavailable: {result.reason}")
    from raw_log_v2.immutable_object_store import ImmutableObjectStore

    return ImmutableObjectStore(result.path)


if __name__ == "__main__":
    result = diagnose_g2_object_store_root()
    print(result.local_message())
    raise SystemExit(0 if result.ready else 2)
