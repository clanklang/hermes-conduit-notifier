"""The workspace explorer's file operations (Conduit's Folder tab, #1389).

Conduit browses one root at a time: the open chat's working folder, or a
project folder of the profile. Every operation here takes that root and keeps
to it: a path that resolves outside it (through ``..`` or a symlink) is
refused, and so is any file Hermes' own file routes refuse to show (``.env``,
credential stores). The root itself is the caller's choice: any folder on a
personal install, as Hermes' /api/fs routes allow, and only inside its files
folder (``boundary``) on a hosted or locked one. Reads and previews go through Hermes' own routes
(/api/fs/read-text, read-data-url, download); this adds what those lack:
listings with sizes and dates, search by name and inside files, recent files,
and new folders and files, save with a conflict check, rename and move,
duplicate, delete and upload.

Two backends: this host's files (a Docker profile's container paths
translated to their host mount by the caller's resolver), and an SSH
profile's workspace, through Hermes' own SSH adapter, in plain POSIX shell.
Paths come back the way Hermes' /api/fs/list gives them: host paths for this
host, the SSH machine's paths for SSH.
"""

from .local_workspace import LocalWorkspace as LocalWorkspace
from .ssh_workspace import SshWorkspace as SshWorkspace
from .workspace_paths import (
    DUPLICATE_NAMES_TRIED as DUPLICATE_NAMES_TRIED,
)
from .workspace_paths import (
    HIDDEN_DIRS as HIDDEN_DIRS,
)
from .workspace_paths import (
    MAX_ENTRIES as MAX_ENTRIES,
)
from .workspace_paths import (
    MAX_NAME_BYTES as MAX_NAME_BYTES,
)
from .workspace_paths import (
    MAX_PATH_CHARS as MAX_PATH_CHARS,
)
from .workspace_paths import (
    RECENT_LIMIT as RECENT_LIMIT,
)
from .workspace_paths import (
    SAVE_MAX_BYTES as SAVE_MAX_BYTES,
)
from .workspace_paths import (
    SEARCH_MAX_FILE_BYTES as SEARCH_MAX_FILE_BYTES,
)
from .workspace_paths import (
    SEARCH_MAX_FILES as SEARCH_MAX_FILES,
)
from .workspace_paths import (
    SEARCH_MAX_MATCHES_PER_FILE as SEARCH_MAX_MATCHES_PER_FILE,
)
from .workspace_paths import (
    SEARCH_MAX_OUTPUT_BYTES as SEARCH_MAX_OUTPUT_BYTES,
)
from .workspace_paths import (
    SEARCH_MAX_RESULTS as SEARCH_MAX_RESULTS,
)
from .workspace_paths import (
    SEARCH_TIME_S as SEARCH_TIME_S,
)
from .workspace_paths import (
    SNIPPET_CHARS as SNIPPET_CHARS,
)
from .workspace_paths import (
    SSH_FOLDER_CHECK_TIMEOUT_S as SSH_FOLDER_CHECK_TIMEOUT_S,
)
from .workspace_paths import (
    SSH_STEP_TIMEOUT_S as SSH_STEP_TIMEOUT_S,
)
from .workspace_paths import (
    UPLOAD_MAX_BYTES as UPLOAD_MAX_BYTES,
)
from .workspace_paths import (
    WorkspaceError as WorkspaceError,
)
from .workspace_paths import (
    check_name as check_name,
)
from .workspace_paths import (
    copy_name as copy_name,
)
from .workspace_paths import (
    default_sensitive as default_sensitive,
)
from .workspace_paths import (
    is_sensitive_name as is_sensitive_name,
)
