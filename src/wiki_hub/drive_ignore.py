"""Names excluded from drive publication and file intake."""

import re

SHELL_FILES = re.compile(r"(?i)(desktop\.ini|autorun\.inf|.*\.(lnk|url|scf|library-ms|searchconnector-ms))")
IGNORED = re.compile(
    r"(?i)(~\$.*|\..*|(?:eh)?thumbs\.db|.*\.(tmp|bak|swp|swx|download|crdownload|part|partial)"
    r"|.*~|4913|.* \(your edit, conflict [^)]*\)\.md|.* \(your file, conflict [^)]*\)(?:\.[^/]+)?)"
)


def ignored_name(name, *, directory=False):
    return bool(IGNORED.fullmatch(name) or SHELL_FILES.fullmatch(name)
                or (not directory and re.fullmatch(r"(?i)[0-9a-f]{8}", name)))


def ignored_paths(git, repo, revision, paths):
    ignored = {path for path in paths if ignored_name(path.rsplit("/", 1)[-1])}
    if revision is not None:
        ignored |= git.check_ignore(repo, revision, set(paths) - ignored)
    return ignored
