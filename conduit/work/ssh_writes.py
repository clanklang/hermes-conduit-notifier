"""Write files on the workspace's SSH machine."""

from __future__ import annotations

import base64
import binascii
import posixpath
import shlex
from typing import TYPE_CHECKING, Any

from .ssh_protocol import _ERROR, _STAT
from .workspace_paths import (
    _SENSITIVE_DIRS,
    _SENSITIVE_FILES,
    DUPLICATE_NAMES_TRIED,
    SAVE_MAX_BYTES,
    UPLOAD_MAX_BYTES,
    WorkspaceError,
    check_name,
    copy_name,
)

if TYPE_CHECKING:
    from .ssh_workspace import SshWorkspace


def _target(self: SshWorkspace, root: str, folder: Any, name: Any) -> str:
    parent = self._check(root, folder)
    target = posixpath.join(parent, check_name(name))
    if self._sensitive(target):
        raise WorkspaceError(403, "Conduit doesn't create files that hold keys or passwords")
    return target


def mkdir(self: SshWorkspace, root_raw: Any, folder: Any, name: Any) -> dict[str, Any]:
    root = self.root(root_raw)
    target = self._target(root, folder, name)
    self._run(
        self._guard(root) + f"t={shlex.quote(target)}\n"
        f'[ -d "$(dirname -- "$t")" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
        f'inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
        f'[ -e "$t" ] || [ -L "$t" ] && {{ echo {_ERROR}EEXIST; exit 1; }}\n'
        f'mkdir -- "$t" || {{ echo {_ERROR}EACCES; exit 1; }}'
    )
    return {"entry": self._entry(target)}


def new_file(
    self: SshWorkspace, root_raw: Any, folder: Any, name: Any, content: str = ""
) -> dict[str, Any]:
    root = self.root(root_raw)
    target = self._target(root, folder, name)
    data = (content or "").encode("utf-8")
    if len(data) > SAVE_MAX_BYTES:
        raise WorkspaceError(413, "That's too much text to save")
    self._write(root, target, data, create=True)
    return {"entry": self._entry(target)}


def _write(
    self: SshWorkspace,
    root: str,
    target: str,
    data: bytes,
    create: bool,
    expected_mtime: float | None = None,
    overwrite: bool = True,
    existing: bool = False,
) -> None:
    """Write ``data`` (sent base64 on stdin) beside ``target``, then move it
    into place. ``existing``: a save, of a file that must be there and lead
    nowhere outside the root."""
    check = (
        f'[ -e "$t" ] || [ -L "$t" ] && {{ echo {_ERROR}EEXIST; exit 1; }}\n'
        if create or not overwrite
        else ""
    )
    if existing:
        check += (
            f'[ -e "$t" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
            f'follows "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
            # Through a link to its file, as this host's save writes: the link stays.
            'if [ -L "$t" ]; then t="$r"; fi\n'
        )
    stale = again = ""
    if expected_mtime is not None:
        # The date is whole seconds: the file as it is now (its inode,
        # size and date to the nanosecond, GNU's stat or BSD's) is what
        # the look right before landing compares.
        stale = (
            _STAT + f'set -- $(meta "$t"); [ "$1" = "{int(expected_mtime)}" ] || '
            f"{{ echo {_ERROR}ESTALE; exit 1; }}\n"
            "snap() { stat -c '%i %s %y %z' -- \"$1\" 2>/dev/null || stat -f '%i %z %Fm %Fc' -- \"$1\" 2>/dev/null"
            ' || ls -lin -- "$1"; }\n'
            'was=$(snap "$t")\n'
        )
        again = f'[ "$(snap "$t")" = "$was" ] || {{ rm -f "$tmp"; echo {_ERROR}ESTALE; exit 1; }}\n'

    self._run(
        self._guard(root) + f"t={shlex.quote(target)}\n"
        f'[ -d "$(dirname -- "$t")" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
        f'inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
        f'[ -d "$t" ] && {{ echo {_ERROR}{"EISDIR" if existing else "EEXIST"}; exit 1; }}\n'
        + check
        + stale
        +
        # A fresh name of mktemp's own: nothing already there is written through.
        f'tmp=$(mktemp "$(dirname -- "$t")/.conduit-XXXXXXXX") || {{ echo {_ERROR}EACCES; exit 1; }}\n'
        # -D on an older macOS, which has no -d.
        f'{{ base64 -d 2>/dev/null || base64 -D; }} > "$tmp" || {{ rm -f "$tmp"; echo {_ERROR}EACCES; exit 1; }}\n'
        # mktemp's file is private: give it the file's own mode, or a new file's.
        'm=$(stat -c %a -- "$t" 2>/dev/null || stat -f %Lp -- "$t" 2>/dev/null)\n'
        'chmod "${m:-$(printf %o $((0666 & ~0$(umask))))}" "$tmp" 2>/dev/null\n' +
        # Looked at again once the text is written, right before it
        # lands: an edit made meanwhile is refused, not lost.
        again
        + (
            f'mv -f -- "$tmp" "$t" || {{ rm -f "$tmp"; echo {_ERROR}EACCES; exit 1; }}'
            if overwrite and not create
            # Never replaces what appeared since the check: mv -n leaves
            # the temp file behind instead.
            else f'mv -n -- "$tmp" "$t" 2>/dev/null; [ -e "$tmp" ] && {{ rm -f "$tmp";'
            f' if [ -e "$t" ] || [ -L "$t" ]; then echo {_ERROR}EEXIST; else echo {_ERROR}EACCES; fi; exit 1; }}; exit 0'
        ),
        stdin=base64.b64encode(data).decode("ascii") + "\n",
    )


def save(
    self: SshWorkspace, root_raw: Any, path: Any, content: str, expected_mtime: float | None
) -> dict[str, Any]:
    root = self.root(root_raw)
    target = self._check(root, path)
    data = (content or "").encode("utf-8")
    if len(data) > SAVE_MAX_BYTES:
        raise WorkspaceError(413, "That's too much text to save")
    self._write(root, target, data, create=False, expected_mtime=expected_mtime, existing=True)
    return {"entry": self._entry(target)}


def move(
    self: SshWorkspace, root_raw: Any, path: Any, folder: Any, name: Any, overwrite: bool = False
) -> dict[str, Any]:
    root = self.root(root_raw)
    source = self._check(root, path)
    if source == root:
        raise WorkspaceError(400, "The workspace folder itself can't be moved")
    target = self._target(root, folder, name)
    if target == source:
        return {"entry": self._entry(target)}
    if self._inside(source, posixpath.dirname(target)):
        raise WorkspaceError(400, "A folder can't go inside itself")
    exists = (
        "" if overwrite else f'[ -e "$t" ] || [ -L "$t" ] && {{ echo {_ERROR}EEXIST; exit 1; }}\n'
    )
    self._run(
        self._guard(root) + f"s={shlex.quote(source)}; t={shlex.quote(target)}\n"
        f'inside "$s" && inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
        f'[ -e "$s" ] || [ -L "$s" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
        # A link that leads out isn't moved, as on this host.
        f'[ -L "$s" ] && ! follows "$s" && {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
        f'[ -d "$t" ] && [ ! -L "$t" ] && {{ echo {_ERROR}EEXIST; exit 1; }}\n'
        # A folder never replaces a file either.
        f'[ -d "$s" ] && [ ! -L "$s" ] && {{ [ -e "$t" ] || [ -L "$t" ]; }} && {{ echo {_ERROR}EEXIST; exit 1; }}\n'
        + exists
        + f'mv {"-f" if overwrite else "-n"} -- "$s" "$t" || {{ echo {_ERROR}EACCES; exit 1; }}\n'
        f'[ -e "$s" ] || [ -L "$s" ] && {{ echo {_ERROR}EEXIST; exit 1; }}; exit 0'
    )
    return {"entry": self._entry(target)}


def duplicate(self: SshWorkspace, root_raw: Any, path: Any, to: Any = None) -> dict[str, Any]:
    root = self.root(root_raw)
    source = self._check(root, path)
    if source == root:
        raise WorkspaceError(400, "The workspace folder itself can't be duplicated")
    folder = posixpath.dirname(source)
    if to is not None:
        # The script's resolved check (EINTO) decides a folder into
        # itself, so a link inside the source to elsewhere still works.
        folder = self._check(root, to)
    keep = folder != posixpath.dirname(source)
    # The first free copy name, picked on the host itself (whatever the
    # folder's size) right before the copy.
    candidates: list[str] = []

    def offered(candidate: str) -> bool:
        candidates.append(candidate)
        return len(candidates) < DUPLICATE_NAMES_TRIED

    copy_name(posixpath.basename(source), offered, keep_name=keep)
    quoted = " ".join(shlex.quote(candidate) for candidate in candidates)
    # The copy keeps links as links and leaves out what holds keys or
    # passwords, as this host's duplicate does.
    secrets_in_copy = " -o ".join(
        [f"-iname {shlex.quote(name)}" for name in sorted(_SENSITIVE_FILES | _SENSITIVE_DIRS)]
        + ["-iname '.env.*'"]
    )
    lines = self._run(
        self._guard(root) + f"s={shlex.quote(source)}; f={shlex.quote(folder)}; t=\n"
        f'follows "$s" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
        f'[ -d "$f" ] || {{ if [ -e "$f" ]; then echo {_ERROR}ENOTDIR; else echo {_ERROR}ENOENT; fi; exit 1; }}\n'
        # Through links too: a folder never into itself or a folder in it.
        'if [ -d "$s" ] && [ ! -L "$s" ]; then rs=$(cd "$s" && pwd -P); rf=$(cd "$f" && pwd -P);'
        f' case "$rf/" in "$rs"/*) echo {_ERROR}EINTO; exit 1;; esac; fi\n'
        f'for n in {quoted}; do [ -e "$f/$n" ] || [ -L "$f/$n" ] || {{ t="$f/$n"; break; }}; done\n'
        f'[ -n "$t" ] || {{ echo {_ERROR}EEXIST; exit 1; }}\n'
        f'inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
        "printf '%s' \"$t\" | base64 | tr -d '\\r\\n'; echo\n"
        # Made in a private folder beside it, where a copy that
        # fails partway, or can't lose its secrets, goes, and landed
        # with mv -n: never over something that appeared since the
        # name was picked, and nothing the copy didn't make is
        # removed (notifier issue 834).
        f'd=$(mktemp -d "$f/.conduit-XXXXXXXX") || {{ echo {_ERROR}EACCES; exit 1; }}\n'
        'if [ -d "$s" ] && [ ! -L "$s" ]; then\n'
        f'  mkdir -- "$d/c" && cp -R -P -p -- "$s"/. "$d/c"/ || {{ rm -rf -- "$d"; echo {_ERROR}EACCES; exit 1; }}\n'
        f'  find "$d/c" -mindepth 1 \\( {secrets_in_copy} \\) -prune -exec rm -rf -- {{}} +\n'
        f'  [ -z "$(find "$d/c" -mindepth 1 \\( {secrets_in_copy} \\) -print 2>/dev/null | head -n 1)" ] ||'
        f' {{ rm -rf -- "$d"; echo {_ERROR}EACCES; exit 1; }}\n'
        "else\n"
        f'  cp -P -p -- "$s" "$d/c" || {{ rm -rf -- "$d"; echo {_ERROR}EACCES; exit 1; }}\n'
        "fi\n"
        # mv -n into a folder that appeared would move the copy
        # inside it: a name taken by then is refused first.
        f'if [ -e "$t" ] || [ -L "$t" ]; then rm -rf -- "$d"; echo {_ERROR}EEXIST; exit 1; fi\n'
        "i=$(ls -di -- \"$d/c\" | awk 'NR==1{print $1}')\n"
        'mv -n -- "$d/c" "$t" 2>/dev/null\n'
        f'if [ -e "$d/c" ] || [ -L "$d/c" ]; then rm -rf -- "$d"; echo {_ERROR}EEXIST; exit 1; fi\n'
        # (The first line only: ls prints the name too, and a
        # name may hold a line break.)
        # A folder that appeared between that look and the move
        # took the copy in as its "c": what's under the name isn't
        # the copy, so the copy comes back out and goes.
        'if [ "$(ls -di -- "$t" 2>/dev/null | awk \'NR==1{print $1}\')" != "$i" ]; then\n'
        '  [ "$(ls -di -- "$t/c" 2>/dev/null | awk \'NR==1{print $1}\')" = "$i" ] && mv -- "$t/c" "$d/c"\n'
        f'  rm -rf -- "$d"; echo {_ERROR}EEXIST; exit 1\n'
        "fi\n"
        'rm -rf -- "$d"; exit 0'
    )
    try:
        target = base64.b64decode(
            next(line for line in lines if line.strip()).strip(), validate=True
        ).decode("utf-8")
    except (StopIteration, ValueError, binascii.Error):
        raise WorkspaceError(500, "The SSH workspace couldn't say where the copy went") from None
    return {"entry": self._entry(target)}


def delete(self: SshWorkspace, root_raw: Any, path: Any) -> dict[str, Any]:
    root = self.root(root_raw)
    # Only the link goes, never what it points to: one to a secret can
    # be removed, as on this host.
    target = self._check(root, path, resolve=False)
    if target == root:
        raise WorkspaceError(400, "The workspace folder itself can't be deleted")
    self._run(
        self._guard(root) + f"t={shlex.quote(target)}\n"
        f'inside "$t" || {{ echo {_ERROR}EOUTSIDE; exit 1; }}\n'
        f'[ -e "$t" ] || [ -L "$t" ] || {{ echo {_ERROR}ENOENT; exit 1; }}\n'
        f'[ "$(cd "$t" 2>/dev/null && pwd -P)" = "$root" ] && {{ echo {_ERROR}EACCES; exit 1; }}\n'
        f'rm -rf -- "$t" || {{ echo {_ERROR}EACCES; exit 1; }}'
    )
    return {"ok": True, "path": target}


def upload(
    self: SshWorkspace, root_raw: Any, folder: Any, name: Any, data: bytes, overwrite: bool = False
) -> dict[str, Any]:
    root = self.root(root_raw)
    target = self._target(root, folder, name)
    if len(data) > UPLOAD_MAX_BYTES:
        raise WorkspaceError(413, "That file is too large to upload")
    self._write(root, target, data, create=False, overwrite=overwrite)
    return {"entry": self._entry(target)}
