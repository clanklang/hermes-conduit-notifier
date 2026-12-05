"""Write workspace files without trampling concurrent edits."""

from __future__ import annotations

import errno
import math
import os
import secrets
import shutil
import tempfile
import threading
from typing import TYPE_CHECKING, Any

from .workspace_paths import (
    SAVE_MAX_BYTES,
    UPLOAD_MAX_BYTES,
    WorkspaceError,
    copy_name,
)

if TYPE_CHECKING:
    from .local_workspace import LocalWorkspace


def mkdir(self: LocalWorkspace, root_raw: Any, folder: Any, name: Any) -> dict[str, Any]:
    root = self.root(root_raw)
    target = self._new(root, folder, name)
    try:
        os.mkdir(target)
    except FileExistsError:
        raise WorkspaceError(409, "Something with that name is already there") from None
    except PermissionError:
        raise WorkspaceError(403, "Hermes can't write in this folder") from None
    return {"entry": self._entry(target)}


def new_file(
    self: LocalWorkspace, root_raw: Any, folder: Any, name: Any, content: str = ""
) -> dict[str, Any]:
    root = self.root(root_raw)
    target = self._new(root, folder, name)
    data = (content or "").encode("utf-8")
    if len(data) > SAVE_MAX_BYTES:
        raise WorkspaceError(413, "That's too much text to save")
    try:
        with open(target, "xb") as handle:
            handle.write(data)
    except FileExistsError:
        raise WorkspaceError(409, "Something with that name is already there") from None
    except PermissionError:
        raise WorkspaceError(403, "Hermes can't write in this folder") from None
    return {"entry": self._entry(target)}


def save(
    self: LocalWorkspace, root_raw: Any, path: Any, content: str, expected_mtime: float | None
) -> dict[str, Any]:
    """Replace a text file, unless it changed since the editor read it."""
    root = self.root(root_raw)
    target = self._existing(root, path)
    if not os.path.isfile(target):
        raise WorkspaceError(400, "Only files can be edited")
    data = (content or "").encode("utf-8")
    if len(data) > SAVE_MAX_BYTES:
        raise WorkspaceError(413, "That's too much text to save")
    # Saves of one file through the plugin go one at a time, and the file
    # is looked at again once the new text is written beside it, right
    # before it replaces the file: an edit that landed meanwhile (the
    # agent's, say) is refused rather than lost (notifier issue 834).
    with _file_lock(target):
        before = os.stat(target)
        if expected_mtime is not None and (
            not math.isfinite(float(expected_mtime))
            or abs(before.st_mtime - float(expected_mtime)) > 0.001
        ):
            raise WorkspaceError(409, "This file changed since you opened it")
        temp = None
        try:
            temp = _write_temp(os.path.dirname(target), data)
            shutil.copymode(target, temp)
            if expected_mtime is not None and _changed(before, target):
                raise WorkspaceError(409, "This file changed since you opened it")
            os.replace(temp, target)
            temp = None
        except FileNotFoundError:
            raise WorkspaceError(409, "This file changed since you opened it") from None
        except PermissionError:
            raise WorkspaceError(403, "Hermes can't write this file") from None
        finally:
            if temp is not None and os.path.lexists(temp):
                os.unlink(temp)
    return {"entry": self._entry(target)}


def move(
    self: LocalWorkspace, root_raw: Any, path: Any, folder: Any, name: Any, overwrite: bool = False
) -> dict[str, Any]:
    """Rename (same folder) or move (another folder under the root)."""
    root = self.root(root_raw)
    source = self._existing(root, path)
    if source == root:
        raise WorkspaceError(400, "The workspace folder itself can't be moved")
    # A link (checked above to lead inside) moves as the link, as
    # duplicate and delete treat it, never what it points to.
    host = self._host(path)
    link = os.path.join(os.path.realpath(os.path.dirname(host)), os.path.basename(host))
    if os.path.islink(link) and self._inside(root, link):
        source = link
    target = self._new(root, folder, name)
    if target == source:
        return {"entry": self._entry(target)}
    if os.path.isdir(source) and self._inside(source, os.path.realpath(os.path.dirname(target))):
        raise WorkspaceError(400, "A folder can't go inside itself")
    if os.path.lexists(target):
        if not overwrite:
            raise WorkspaceError(409, "Something with that name is already there")
        if os.path.isdir(target) and not os.path.islink(target):
            raise WorkspaceError(409, "A folder with that name is already there")
    try:
        if overwrite:
            os.replace(source, target)
        else:
            _rename_no_replace(source, target)
    except (FileExistsError, IsADirectoryError, NotADirectoryError):
        # A folder onto a file, or a file onto a folder.
        raise WorkspaceError(409, "Something with that name is already there") from None
    except PermissionError:
        raise WorkspaceError(403, "Hermes can't move this") from None
    except OSError as exc:
        if exc.errno == errno.EXDEV:  # another disk under the same root
            self._move_across(source, target, overwrite)
        elif exc.errno == errno.ENOENT:
            raise WorkspaceError(404, "That file or folder isn't there any more") from exc
        else:
            raise WorkspaceError(500, f"Couldn't move this ({exc.strerror or 'error'})") from exc
    return {"entry": self._entry(target)}


def _move_across(self: LocalWorkspace, source: str, target: str, overwrite: bool) -> None:
    """A move to another disk: copied beside the target into a private
    folder (shutil.move keeps a link a link), then landed there as on one
    disk, so nothing that appeared meanwhile is replaced or moved into.
    When it can't land, it goes back where it was."""
    if not overwrite and os.path.lexists(target):
        raise WorkspaceError(409, "Something with that name is already there")
    try:
        box = tempfile.mkdtemp(prefix=".conduit-", dir=os.path.dirname(target))
    except PermissionError:
        raise WorkspaceError(403, "Hermes can't write in this folder") from None
    except FileNotFoundError:
        raise WorkspaceError(404, "That folder isn't there any more") from None
    except OSError as exc:
        raise WorkspaceError(500, f"Couldn't move this ({exc.strerror or exc})") from exc
    temp = os.path.join(box, os.path.basename(target))
    try:
        try:
            shutil.move(source, temp)
        except OSError as exc:
            try:  # nothing copied yet, or a file whose source is still whole
                if os.path.isdir(temp) and not os.path.islink(temp):
                    if not os.listdir(temp):
                        os.rmdir(temp)
                elif os.path.lexists(temp) and os.path.lexists(source):
                    os.unlink(temp)
            except OSError:
                pass
            if os.path.lexists(temp):  # a part copied: kept, as the source may be part gone
                raise WorkspaceError(
                    500,
                    "Couldn't move all of this: what was copied is in "
                    + os.path.basename(box)
                    + " beside the target",
                ) from exc
            if isinstance(exc, PermissionError):
                raise WorkspaceError(403, "Hermes can't move this") from exc
            if isinstance(exc, FileNotFoundError):
                raise WorkspaceError(404, "That file or folder isn't there any more") from exc
            raise WorkspaceError(500, f"Couldn't move this ({exc.strerror or exc})") from exc
        try:
            if overwrite and not (os.path.isdir(temp) and not os.path.islink(temp)):
                os.replace(temp, target)
            else:
                _rename_no_replace(temp, target)
            return
        except (FileExistsError, IsADirectoryError, NotADirectoryError):
            failed = WorkspaceError(409, "Something with that name is already there")
        except PermissionError:
            failed = WorkspaceError(403, "Hermes can't move this")
        except OSError as exc:
            failed = WorkspaceError(500, f"Couldn't move this ({exc.strerror or exc})")
        try:
            if os.path.lexists(source):
                raise FileExistsError(source)
            shutil.move(temp, source)  # back where it was
        except OSError:
            raise WorkspaceError(
                500,
                "Couldn't move this, and couldn't put it back: it's in "
                + os.path.basename(box)
                + " beside the target",
            ) from None
        raise failed
    finally:
        if not os.path.lexists(temp):
            shutil.rmtree(box, ignore_errors=True)


def duplicate(self: LocalWorkspace, root_raw: Any, path: Any, to: Any = None) -> dict[str, Any]:
    """A copy beside ``path``, or in the folder ``to`` (Copy, then Paste:
    hermes-conduit#1438), keeping its name there when it's free."""
    root = self.root(root_raw)
    source = self._existing(root, path)
    if source == root:
        raise WorkspaceError(400, "The workspace folder itself can't be duplicated")
    # A link (checked above to lead inside) is copied as the link, beside it.
    host = self._host(path)
    link = os.path.join(os.path.realpath(os.path.dirname(host)), os.path.basename(host))
    if os.path.islink(link) and self._inside(root, link):
        source = link
    folder = os.path.dirname(source)
    if to is not None:
        folder = self._existing(root, to)
        if not os.path.isdir(folder):
            raise WorkspaceError(400, "That's not a folder")
        if os.path.isdir(source) and not os.path.islink(source) and self._inside(source, folder):
            raise WorkspaceError(400, "A folder can't be copied into itself")
    keep = folder != os.path.dirname(source)
    name = copy_name(
        os.path.basename(source),
        lambda candidate: os.path.lexists(os.path.join(folder, candidate)),
        keep_name=keep,
    )
    target = os.path.join(folder, name)
    # Never over something that appeared since the name was picked: the
    # copy is made in a private folder beside it and lands only where
    # nothing is, so one that fails partway leaves nothing behind and
    # removes nothing it didn't make (notifier issue 834).
    try:
        box = tempfile.mkdtemp(prefix=".conduit-", dir=folder)
        try:
            copy = os.path.join(box, "c")
            if os.path.isdir(source) and not os.path.islink(source):
                shutil.copytree(
                    source,
                    copy,
                    symlinks=True,
                    ignore=lambda folder, names: [
                        n for n in names if self._sensitive(os.path.join(folder, n))
                    ],
                )
            else:
                # A link stays a link, as the SSH copy keeps it.
                shutil.copy2(source, copy, follow_symlinks=False)
            _rename_no_replace(copy, target)
        finally:
            shutil.rmtree(box, ignore_errors=True)
    except FileExistsError:
        # Taken between choosing the name and copying.
        raise WorkspaceError(409, "Something with that name is already there") from None
    except PermissionError:
        raise WorkspaceError(403, "Hermes can't write in this folder") from None
    return {"entry": self._entry(target)}


def delete(self: LocalWorkspace, root_raw: Any, path: Any) -> dict[str, Any]:
    root = self.root(root_raw)
    # The link itself, not what it points to: a symlink is removed, never its target.
    host = self._host(path)
    parent = os.path.realpath(os.path.dirname(host))
    target = os.path.join(parent, os.path.basename(host))
    if target == root or os.path.realpath(target) == root:
        raise WorkspaceError(400, "The workspace folder itself can't be deleted")
    if not self._inside(root, parent) or not self._inside(root, target):
        raise WorkspaceError(403, "That's outside this workspace")
    if self._sensitive(target):
        raise WorkspaceError(403, "Conduit doesn't touch files that hold keys or passwords")
    if not os.path.lexists(target):
        raise WorkspaceError(404, "That file is no longer there")
    try:
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        else:
            os.unlink(target)
    except PermissionError:
        raise WorkspaceError(403, "Hermes can't delete this") from None
    return {"ok": True, "path": target}


def upload(
    self: LocalWorkspace,
    root_raw: Any,
    folder: Any,
    name: Any,
    data: bytes,
    overwrite: bool = False,
) -> dict[str, Any]:
    root = self.root(root_raw)
    target = self._new(root, folder, name)
    if len(data) > UPLOAD_MAX_BYTES:
        raise WorkspaceError(413, "That file is too large to upload")
    if os.path.isdir(target):
        raise WorkspaceError(409, "A folder with that name is already there")
    if os.path.lexists(target) and not overwrite:
        raise WorkspaceError(409, "Something with that name is already there")
    temp = None
    try:
        temp = _write_temp(os.path.dirname(target), data)
        if overwrite:
            if os.path.lexists(target):
                shutil.copymode(target, temp)  # as save keeps it
            os.replace(temp, target)
        else:
            _rename_no_replace(temp, target)
        temp = None
    except FileExistsError:
        raise WorkspaceError(409, "Something with that name is already there") from None
    except PermissionError:
        raise WorkspaceError(403, "Hermes can't write in this folder") from None
    finally:
        if temp is not None and os.path.lexists(temp):
            os.unlink(temp)
    return {"entry": self._entry(target)}


def _write_temp(folder: str, data: bytes) -> str:
    """``data`` in a new file of its own in ``folder``: a random name, created
    exclusively and never through a link, so nothing already there is written."""
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    for _ in range(8):
        temp = os.path.join(folder, f".conduit-{secrets.token_hex(8)}.tmp")
        try:
            fd = os.open(temp, flags, 0o666)  # the umask applies, as for any new file
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            os.unlink(temp)
            raise
        return temp
    raise WorkspaceError(500, "Couldn't write a temporary file here")


_FILE_LOCKS = tuple(threading.Lock() for _ in range(64))


def _file_lock(path: str) -> threading.Lock:
    """The lock this process's writes of ``path`` share."""
    return _FILE_LOCKS[hash(path) % len(_FILE_LOCKS)]


def _changed(before: os.stat_result, path: str) -> bool:
    """Whether ``path`` is no longer the file ``before`` describes."""
    after = os.stat(path)
    # The change time too: an edit of the same length whose writer put the
    # old date back still moves it. (On Windows st_ctime is when the file
    # was made, so there the check is the inode, size and date alone.)
    return (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
        before.st_ctime_ns,
    )


def _rename_exclusive(source: str, target: str) -> bool:
    """Rename that never replaces: the kernel's own no-replace rename
    (Linux renameat2, macOS renamex_np). False where neither is there."""
    import ctypes
    import ctypes.util
    import sys

    if not sys.platform.startswith("linux") and sys.platform != "darwin":
        return False
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
        src, dst = os.fsencode(source), os.fsencode(target)
        if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
        elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
            result = libc.renamex_np(src, dst, 0x4)  # RENAME_EXCL
        else:
            return False
    except (OSError, AttributeError):
        return False
    if result == 0:
        return True
    code = ctypes.get_errno()
    if code == errno.EEXIST:
        raise FileExistsError(errno.EEXIST, os.strerror(code), target)
    if code in (errno.ENOSYS, errno.EINVAL, getattr(errno, "ENOTSUP", errno.EINVAL)):
        return False  # a filesystem without it
    raise OSError(code, os.strerror(code), source)


def _rename_no_replace(source: str, target: str) -> None:
    """Rename, failing when ``target`` appears meanwhile (the kernel's
    no-replace rename, else a hard link then an unlink, where the
    filesystem has them)."""
    if _rename_exclusive(source, target):
        return
    if os.path.isdir(source) and not os.path.islink(source):
        if os.path.lexists(target):
            raise FileExistsError(target)
        try:
            os.rename(source, target)
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST):  # a folder that appeared just now
                raise FileExistsError(target) from error
            raise
        return
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        raise
    except (OSError, NotImplementedError):
        if os.path.lexists(target):
            raise FileExistsError(target) from None
        os.rename(source, target)
        return
    os.unlink(source)
