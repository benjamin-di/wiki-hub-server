"""Git/LFS accepted state and isolated ingest copies, using normal Git merges."""

import errno
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import tempfile
from collections import OrderedDict
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path, PurePosixPath
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

from .seed import initial_files

CONTENT_DIRS = {"wiki", "raw", "reference", "output"}
SLUG = re.compile(r"[a-z][a-z0-9-]{0,62}")
REVISION = re.compile(r"[0-9a-f]{7,40}")
LFS_POINTER_HEADER = b"version https://git-lfs.github.com/spec/v1"
LFS_POINTER = re.compile(LFS_POINTER_HEADER + rb"\noid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n")
log = logging.getLogger(__name__)


def is_lfs_pointer(data: bytes) -> bool:
    return len(data) <= 1024 and data.splitlines()[:1] == [LFS_POINTER_HEADER]


class ContentError(ValueError):
    pass


class GitError(Exception):
    pass


class PushRejected(GitError):
    """Git received an explicit rejection for the requested remote ref."""


PACK_LIMITS = {"pack.threads": "2", "index.threads": "2", "pack.windowMemory": "64m",
               "pack.deltaCacheSize": "32m", "core.bigFileThreshold": "16m"}
# Prune nested checkout paths approaching Linux PATH_MAX (4096) or RLIMIT_NOFILE
# via dir_fd before invoking `git worktree remove --force` so Git cannot fail with
# ENAMETOOLONG or EMFILE after removing the worktree registration and strand files on disk.
SAFE_GIT_PATH_BYTES = 3072
SAFE_GIT_DEPTH = 16
# Per-instance secret marker file written inside managed_workspace() directories so
# preview/merge cleanup and purge can prove directory identity even on filesystems
# without inode generation counters (e.g. tmpfs).
_MANAGED_MARKER = ".wiki-hub-workspace"


def _is_empty_only(token: str) -> bool:
    return token == "EMPTY_ONLY" or token.startswith("EMPTY_ONLY:")


def _is_managed_token(token: str) -> bool:
    return token.startswith(("MANAGED:", "PENDING_MANAGED:"))


_GIT_ADMIN_FILES = frozenset({
    "HEAD", "ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
    "COMMIT_EDITMSG", "MERGE_MSG", "MERGE_MODE", "SQUASH_MSG", "AUTO_MERGE",
    "commondir", "gitdir", "locked", "index", "index.lock", "logs", "refs", "modules",
    "shallow", "packed-refs", "config", "info", "rebase-merge", "rebase-apply",
    "lfs", "sequencer", "hooks",
})


_ACTIVE_FOREIGN_IDENT_SQL = "(work_device >= 0 OR work_device IN (-3, -5, -7))"
_PRUNING_TOKEN_SQL = (
    "(meta_token = 'PRUNING_STUB' OR meta_token LIKE 'PRUNING_STUB:%' "
    "OR meta_token LIKE 'PRUNING_MID:%' OR meta_token LIKE 'PURGING_ADMIN:%')"
)


def _is_pruning_stub(token: str) -> bool:
    return token == "PRUNING_STUB" or token.startswith(("PRUNING_STUB:", "PRUNING_MID:", "PURGING_ADMIN:"))


def _is_adding_worktree(token: str) -> bool:
    return token == "ADDING_WORKTREE"


def _parse_pruning_admin(token: str) -> tuple[str, str, tuple[int, int, int | None] | None] | None:
    """Parse ``<KIND>:<admin_name>[:<dev>:<ino>:<gen>]`` into ``(kind, admin_name, admin_id)``."""
    for prefix in ("PRUNING_STUB:", "PRUNING_MID:", "PURGING_ADMIN:"):
        if token.startswith(prefix):
            kind = prefix[:-1]
            rest = token[len(prefix):]
            if not rest:
                return None
            rparts = rest.rsplit(":", 3)
            if len(rparts) == 4 and rparts[0]:
                try:
                    dev = int(rparts[1])
                    ino = int(rparts[2])
                    gen = None if rparts[3] == "None" else int(rparts[3])
                except ValueError:
                    pass
                else:
                    return kind, rparts[0], (dev, ino, gen)
            return kind, rest, None
    return None


def _format_pruning_admin(kind: str, admin_name: str, admin_id: tuple[int, int, int | None]) -> str:
    return f"{kind}:{admin_name}:{admin_id[0]}:{admin_id[1]}:{admin_id[2]}"


def _pruning_stub_admin(token: str) -> str:
    parsed = _parse_pruning_admin(token)
    return parsed[1] if parsed is not None else ""


def _managed_nonce(token: str) -> str:
    if token.startswith("MANAGED:"):
        return token[len("MANAGED:"):]
    if token.startswith("PENDING_MANAGED:"):
        return token[len("PENDING_MANAGED:"):]
    return ""


def _managed_tmp_name(nonce: str) -> str:
    return f"{_MANAGED_MARKER}.tmp.{nonce[:16]}"


def _deferred_markers_for_meta(meta_token: str) -> tuple[str, ...]:
    """Return ONLY the marker filename supplying ownership evidence for ``meta_token``."""
    if _is_managed_token(meta_token) or meta_token.startswith("EMPTY_ONLY:MANAGED:"):
        return (_MANAGED_MARKER,)
    if meta_token == "EMPTY_ONLY:NONE":
        return ()
    return (".git",)


def validate_slug(slug):
    if not isinstance(slug, str) or not SLUG.fullmatch(slug):
        raise ContentError("Use a wiki name beginning with a lowercase letter, followed by letters, digits or hyphens.")
    return slug


def content_path(path):
    if not isinstance(path, str) or "\\" in path or "\x00" in path:
        raise ContentError("Invalid content path.")
    value = PurePosixPath(path)
    if value.is_absolute() or ".." in value.parts or not value.parts or value.parts[0] not in CONTENT_DIRS:
        raise ContentError("Only wiki, raw, reference and output content is accessible.")
    if any(part.startswith(".") or ":" in part for part in value.parts):
        raise ContentError("Hidden files and platform-specific paths are unsupported.")
    return str(value)


_POSIX_ASKPASS_SCRIPT = """#!/bin/sh
set -eu

[ "$#" -ge 1 ] || exit 1
[ "${WIKI_GIT_USERNAME+x}" = x ] || exit 1
[ "${WIKI_GIT_TOKEN+x}" = x ] || exit 1
[ "${WIKI_GIT_ALLOWED_URLS+x}" = x ] || exit 1

prompt=$1
case "$prompt" in
  "Username for '"*) kind=user; rest=${prompt#"Username for '"} ;;
  "Password for '"*) kind=pass; rest=${prompt#"Password for '"} ;;
  *) exit 1 ;;
esac

url=${rest%%\\'*}
[ "$url" != "$rest" ] || exit 1
[ -n "$url" ] || exit 1
suffix=${rest#"$url"}
case "$suffix" in
  "':"*) trail=${suffix#"':"} ;;
  *) exit 1 ;;
esac

nl='
'
cr=$(printf '\\r')
tab=$(printf '\\t')
case "$url" in
  *"$nl"*|*"$cr"*) exit 1 ;;
esac
while [ -n "$trail" ]; do
  case "$trail" in
    ' '*) trail=${trail#' '} ;;
    "$tab"*) trail=${trail#"$tab"} ;;
    *) exit 1 ;;
  esac
done

normalize_origin() {
  u=$1
  scheme=${u%%://*}
  [ "$scheme" != "$u" ] || return 1
  u_rest=${u#*://}
  case "$scheme" in
    [Hh][Tt][Tt][Pp]) scheme=http; default_port=80 ;;
    [Hh][Tt][Tt][Pp][Ss]) scheme=https; default_port=443 ;;
    *) return 1 ;;
  esac
  auth=${u_rest%%/*}
  auth=${auth%%\\?*}
  auth=${auth%%#*}
  [ -n "$auth" ] || return 1
  hostport=${auth##*@}
  [ -n "$hostport" ] || return 1
  case "$hostport" in
    \\[*\\]*)
      host=${hostport%%\\]*}
      [ "$host" != "$hostport" ] || return 1
      after=${hostport#"$host]"}
      host=${host#\\[}
      [ -n "$host" ] || return 1
      case "$after" in
        "") port=$default_port ;;
        :*) port=${after#:} ;;
        *) return 1 ;;
      esac
      ;;
    *:*:*) return 1 ;;
    *:*)
      host=${hostport%:*}
      port=${hostport##*:}
      ;;
    *)
      host=$hostport
      port=$default_port
      ;;
  esac
  [ -n "$host" ] || return 1
  case "$host" in
    *[[:space:]]*|*\\[*|*\\]*|*"$nl"*|*"$cr"*) return 1 ;;
  esac
  if [ -z "$port" ]; then
    port=$default_port
  else
    case "$port" in
      *[!0-9]*) return 1 ;;
    esac
    while [ "${#port}" -gt 1 ] && [ "${port#0}" != "$port" ]; do
      port=${port#0}
    done
    [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || return 1
  fi
  case "$host" in
    *[A-Z]*) host=$(printf '%s' "$host" | tr 'A-Z' 'a-z') ;;
  esac
  ORIGIN="${scheme}://${host}:${port}"
}

trim_ws() {
  v=$1
  while [ -n "$v" ]; do
    case "$v" in
      ' '*) v=${v#' '} ;;
      "$tab"*) v=${v#"$tab"} ;;
      "$nl"*) v=${v#"$nl"} ;;
      "$cr"*) v=${v#"$cr"} ;;
      *) break ;;
    esac
  done
  while [ -n "$v" ]; do
    case "$v" in
      *' ') v=${v%' '} ;;
      *"$tab") v=${v%"$tab"} ;;
      *"$nl") v=${v%"$nl"} ;;
      *"$cr") v=${v%"$cr"} ;;
      *) break ;;
    esac
  done
  TRIMMED=$v
}

normalize_origin "$url" || exit 1
target_origin=$ORIGIN

trim_ws "$WIKI_GIT_ALLOWED_URLS"
arr=$TRIMMED
case "$arr" in
  \\[*\\]) arr=${arr#\\[}; arr=${arr%\\]} ;;
  *) exit 1 ;;
esac

trim_ws "$arr"
arr=$TRIMMED
matched=0
while [ -n "$arr" ]; do
  case "$arr" in
    \\"* ) arr=${arr#\\"} ;;
    *) exit 1 ;;
  esac
  item=${arr%%\\"*}
  [ "$item" != "$arr" ] || exit 1
  case "$item" in
    *\\\\*) exit 1 ;;
  esac
  arr=${arr#"$item\\""}
  if [ -n "$item" ]; then
    normalize_origin "$item" || exit 1
    if [ "$ORIGIN" = "$target_origin" ]; then
      matched=1
    fi
  fi
  trim_ws "$arr"
  arr=$TRIMMED
  if [ -n "$arr" ]; then
    case "$arr" in
      ,*) arr=${arr#,}; trim_ws "$arr"; arr=$TRIMMED; [ -n "$arr" ] || exit 1 ;;
      *) exit 1 ;;
    esac
  fi
done

[ "$matched" = 1 ] || exit 1
if [ "$kind" = user ]; then
  printf '%s\\n' "$WIKI_GIT_USERNAME"
else
  printf '%s\\n' "$WIKI_GIT_TOKEN"
fi
"""


class GitStore:
    def __init__(self, settings, forgejo):
        self.settings, self.forgejo = settings, forgejo
        self._ignore_lock = Lock()
        self._ignore_results = OrderedDict()
        self._ignore_rules = lru_cache(maxsize=64)(self._read_ignore_rules)
        self._ignore_blob = lru_cache(maxsize=256)(self._read_ignore_blob)
        self.root = settings.state_dir / "repos"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        settings.workspace_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.askpass = settings.state_dir / "git-askpass"
        self.askpass.write_text(_POSIX_ASKPASS_SCRIPT, encoding="utf-8")
        self.askpass.chmod(0o700)
        # Separate from the catalog: failed/uncertain jobs and anonymous
        # rollback/undo copies retain their removal obligation across restarts.
        self.worktree_ledger = settings.state_dir / "worktree-ownership.db"
        with closing(self._worktree_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS worktrees ("
                       "root TEXT NOT NULL, name TEXT NOT NULL, wiki TEXT NOT NULL, "
                       "device INTEGER NOT NULL, inode INTEGER NOT NULL, PRIMARY KEY(root,name))")
            # Separate creation-time ledger populated only by GitStore.run("worktree", "add")
            # so previously backfilled operator checkouts in `worktrees` never count as app-created,
            # and bound to the created checkout's (work_dev, work_ino, gitfile_ino, gitfile_ctime_ns)
            # once `worktree add` completes so a later operator checkout reusing the path never inherits it.
            db.execute("CREATE TABLE IF NOT EXISTS app_worktrees ("
                       "root TEXT NOT NULL, name TEXT NOT NULL, wiki TEXT NOT NULL, "
                       "device INTEGER NOT NULL, inode INTEGER NOT NULL, "
                       "work_dev INTEGER, work_ino INTEGER, "
                       "gitfile_ino INTEGER, gitfile_ctime_ns INTEGER, "
                       "PRIMARY KEY(root,name))")
            # Separate table keeps the 5-column worktrees schema rollback-compatible
            # while binding each owned checkout directory's (st_dev, st_ino, fs_gen) and
            # Git admin metadata token per wiki so a tombstoned wiki's sentinel can never
            # block another wiki's binding at the same path.
            db.execute("CREATE TABLE IF NOT EXISTS worktree_identities ("
                       "root TEXT NOT NULL, name TEXT NOT NULL, wiki TEXT NOT NULL, "
                       "work_device INTEGER NOT NULL, work_inode INTEGER NOT NULL, "
                       "work_gen INTEGER, meta_token TEXT NOT NULL DEFAULT '', "
                       "root_device INTEGER, root_inode INTEGER, "
                       "app_seal TEXT NOT NULL DEFAULT '', "
                       "PRIMARY KEY(root,name,wiki))")
            info_rows = db.execute("PRAGMA table_info(worktree_identities)").fetchall()
            cols = {row[1] for row in info_rows}
            pk_cols = tuple(row[1] for row in sorted((r for r in info_rows if r[5]), key=lambda r: r[5]))
            if (
                "meta_token" not in cols
                or "work_gen" not in cols
                or "root_device" not in cols
                or "root_inode" not in cols
                or "app_seal" not in cols
                or pk_cols != ("root", "name", "wiki")
            ):
                meta_expr = "i.meta_token" if "meta_token" in cols else "''"
                gen_expr = "i.work_gen" if "work_gen" in cols else "NULL"
                rdev_expr = "i.root_device" if "root_device" in cols else "w.device"
                rino_expr = "i.root_inode" if "root_inode" in cols else "w.inode"
                seal_expr = "i.app_seal" if "app_seal" in cols else "''"
                db.execute("DROP TABLE IF EXISTS worktree_identities_v2")
                db.execute(
                    "CREATE TABLE worktree_identities_v2 ("
                    "root TEXT NOT NULL, name TEXT NOT NULL, wiki TEXT NOT NULL, "
                    "work_device INTEGER NOT NULL, work_inode INTEGER NOT NULL, "
                    "work_gen INTEGER, meta_token TEXT NOT NULL DEFAULT '', "
                    "root_device INTEGER, root_inode INTEGER, "
                    "app_seal TEXT NOT NULL DEFAULT '', "
                    "PRIMARY KEY(root,name,wiki))"
                )
                db.execute(
                    f"INSERT OR IGNORE INTO worktree_identities_v2"
                    f"(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode,app_seal) "
                    f"SELECT i.root,i.name,i.wiki,i.work_device,i.work_inode,{gen_expr},{meta_expr},"
                    f"{rdev_expr},{rino_expr},{seal_expr} "
                    f"FROM worktree_identities i "
                    f"LEFT JOIN worktrees w ON w.root=i.root AND w.name=i.name AND w.wiki=i.wiki"
                )
                db.execute("DROP TABLE worktree_identities")
                db.execute("ALTER TABLE worktree_identities_v2 RENAME TO worktree_identities")

    def run(self, path, *args, check=True, timeout=120, input_data=None, smudge=False, config=None, output_file=None,
            ok_exit_codes=(0,)):
        created_work = None
        adding_worktree = None
        if args[:2] == ("worktree", "add"):
            # Cover every application caller, including Drive's direct Git call.
            # Commit ownership BEFORE Git can create even a partial checkout.
            if len(args) != 5 or args[2] != "--detach":
                raise ContentError("Unsupported application worktree creation.")
            repo, work = Path(path).absolute(), Path(args[3]).absolute()
            self._canonical_repo(repo.name, repo)
            root, root_dev, root_ino = self._workspace_identity()
            if work.parent != Path(root):
                raise ContentError("Only application worktrees can be created.")
            if work.exists() or work.is_symlink():
                raise ContentError("Application worktree already exists; inspect before retrying.")
            # Never overwrite an unreconciled live obligation or bound identity at (root, work.name)
            # (e.g. a checkout that was moved or stranded before cleanup). A pre-Git ADDING_WORKTREE
            # reservation from a crash before Git created either the checkout or its admin directory
            # may be reclaimed only after verifying no admin entry and no unaccounted own checkout.
            with closing(self._worktree_db()) as db:
                existing_row = db.execute(
                    "SELECT wiki,device,inode FROM worktrees WHERE root=? AND name=?",
                    (root, work.name),
                ).fetchone()
                existing_ident = db.execute(
                    "SELECT work_device,work_inode,meta_token,root_device,root_inode "
                    "FROM worktree_identities WHERE root=? AND name=? AND wiki=?",
                    (root, work.name, repo.name),
                ).fetchone()
                foreign_blocked = self._has_active_foreign_obligation(db, root, work.name, repo.name)
                detached_reserved = (root, work.name) in self._detached_intent_paths(db)
            if foreign_blocked or detached_reserved:
                raise ContentError(
                    "Unreconciled worktree obligation already exists for this path; inspect before retrying."
                )
            if existing_row is not None or (
                existing_ident is not None
                and not (existing_ident["work_device"] == -1 and existing_ident["meta_token"] == "CLEANED")
            ):
                recoverable_add = (
                    (existing_row is None or tuple(existing_row) == (repo.name, root_dev, root_ino))
                    and existing_ident is not None
                    and existing_ident["work_device"] == -7
                    and _is_adding_worktree(existing_ident["meta_token"])
                    and existing_ident["root_device"] == root_dev
                    and existing_ident["root_inode"] == root_ino
                    and not self._has_worktree_admin_entry(repo, work)
                )
                if not recoverable_add or not self._is_absent_add_safe(repo.name):
                    raise ContentError(
                        "Unreconciled worktree obligation already exists for this path; inspect before retrying."
                    )
            self._remember_worktree(repo.name, work, app_created=True, adding_worktree=True)
            created_work = (repo.name, work)
            adding_worktree = (repo, repo.name, work)
        env = os.environ.copy()
        env.update(
            GIT_ASKPASS=str(self.askpass.resolve()),
            GIT_TERMINAL_PROMPT="0",
            GIT_LFS_SKIP_SMUDGE="1",
            WIKI_GIT_USERNAME=self.settings.forgejo_username,
            WIKI_GIT_TOKEN=self.settings.forgejo_password,
            WIKI_GIT_ALLOWED_URLS=json.dumps([getattr(self.settings, name, "")
                                            for name in ("forgejo_url", "forgejo_public_url")]),
            LC_ALL="C",
        )
        if smudge:
            env.pop("GIT_LFS_SKIP_SMUDGE", None)
        verify_add = False
        add_interrupted = False
        launch_failed = False
        add_failed_cleanly = False
        try:
            result = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "core.autocrlf=false",
                    "-c",
                    "credential.helper=",
                    # Bound packing memory inside the container: one delta thread per CPU over large,
                    # similar JSON files exceeded a 512 MiB limit. Larger files are stored without deltas.
                    *[part for key, value in PACK_LIMITS.items() for part in ("-c", f"{key}={value}")],
                    *[part for key, value in (config or {}).items() for part in ("-c", f"{key}={value}")],
                    *args,
                ],
                cwd=path,
                env=env,
                stdout=output_file if output_file is not None else subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                input=input_data,
            )
            verify_add = result.returncode in ok_exit_codes
            add_failed_cleanly = not verify_add
        except subprocess.TimeoutExpired as exc:
            # Bind on timeout only if Git already created valid bidirectional worktree links
            # for slug; never blindly bind an unrelated directory that raced in before Git ran.
            verify_add = True
            raise GitError(f"Git {args[0]} could not complete. Inspect the repository/job before retrying.") from exc
        except OSError as exc:
            # Real kernel launch failures (ENOENT, EACCES, E2BIG, ENOMEM, etc.) always
            # carry a non-None errno and mean Git never ran; never bind a raced directory.
            if exc.errno is None:
                add_interrupted = True
            else:
                launch_failed = True
            raise GitError(f"Git {args[0]} could not complete. Inspect the repository/job before retrying.") from exc
        finally:
            if adding_worktree is not None:
                add_repo, slug, work = adding_worktree
                # Bind checkout identity only when Git produced a verified bidirectional
                # worktree for slug (atomic fd-verified inode), or on a synthetic errno-less
                # interruption. Never bind an unrelated directory that raced in before Git ran.
                bound_add = False
                if verify_add:
                    try:
                        owner, metadata, work_id = self._legacy_worktree_owner(work, return_details=True)
                        if owner == slug:
                            meta_token = self._git_metadata_token(metadata)
                            self._bind_worktree_identity(
                                slug, work, replace_existing=True, identity=work_id, meta_token=meta_token
                            )
                            bound_add = True
                    except (ContentError, FileNotFoundError, OSError):
                        pass
                if add_interrupted:
                    try:
                        if not work.is_symlink() and work.is_dir() and not (work / ".git").exists():
                            self._bind_managed_directory(slug, work, replace_existing=True)
                        else:
                            self._bind_worktree_identity(slug, work, replace_existing=True)
                    except (ContentError, FileNotFoundError, OSError):
                        pass
                elif (
                    not bound_add
                    and (launch_failed or add_failed_cleanly or verify_add)
                    and not work.exists()
                    and not work.is_symlink()
                    and not self._has_worktree_admin_entry(add_repo, work)
                ):
                    # Confirmed failure that left neither a checkout nor a Git admin entry;
                    # drop the tentative worktrees/app_worktrees rows so retrying after fixing
                    # the cause is not blocked, and record CLEANED in worktree_identities so
                    # this post-upgrade job name can never be adopted as a pre-ledger catalog dir.
                    with closing(self._worktree_db()) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(
                            "DELETE FROM worktrees WHERE root=? AND name=? AND wiki=?",
                            (str(work.parent), work.name, slug),
                        )
                        db.execute(
                            "DELETE FROM app_worktrees WHERE root=? AND name=? AND wiki=?",
                            (str(work.parent), work.name, slug),
                        )
                        db.execute(
                            "UPDATE worktree_identities SET work_device=-1, work_inode=-1, work_gen=NULL, "
                            "meta_token='CLEANED', app_seal='' "
                            "WHERE root=? AND name=? AND wiki=? AND work_device=-7 "
                            "AND meta_token='ADDING_WORKTREE'",
                            (str(work.parent), work.name, slug),
                        )
                elif (
                    not bound_add
                    and (launch_failed or add_failed_cleanly or verify_add)
                    and work.exists()
                    and not work.is_symlink()
                    and work.is_dir()
                    and not (work / ".git").exists()
                    and not self._has_worktree_admin_entry(add_repo, work)
                ):
                    # Failed or pre-admin timed-out add where an unrelated directory already
                    # occupied the target path: record FAILED_ADD so purge refuses deleting the
                    # unrelated directory while present, yet retires the obligation cleanly once
                    # an operator removes it.
                    self._bind_worktree_identity(
                        slug,
                        work,
                        workspace=work.parent,
                        replace_existing=True,
                        identity=(-4, -4, None),
                        meta_token="FAILED_ADD",
                    )
        if check and result.returncode not in ok_exit_codes:
            if args[0] == "push" and "--porcelain" in args:
                for line in result.stdout.splitlines():
                    fields = line.split(b"\t", 2)
                    if (len(fields) == 3 and fields[0] == b"!"
                            and fields[2].startswith((b"[rejected]", b"[remote rejected]"))):
                        raise PushRejected("Git rejected publication; inspect the retained working copy.")
            # Raw subprocess errors may contain server material; return a bounded operation label only.
            raise GitError(
                f"Git {args[0]} failed (exit {result.returncode}). Inspect the repository/job before retrying."
            )
        if created_work is not None and result.returncode == 0:
            self._seal_app_worktree(*created_work)
        return result.stdout or b""

    def lfs(self, path, wiki, *args, extra_config=None, **kwargs):
        # A writer's .lfsconfig must not redirect privileged server requests to
        # another repository or host. File remotes are only used by offline tests.
        url = self.forgejo.repository_url(wiki["repo_owner"], wiki["slug"])
        config = {}
        if urlsplit(url).scheme in ("http", "https"):
            endpoint = url.rstrip("/") + "/info/lfs"
            config = dict.fromkeys(("lfs.url", "lfs.pushurl", "remote.origin.lfsurl", "remote.origin.lfspushurl"),
                                   endpoint)
            config.update({"lfs.remote.autodetect": "false", "lfs.remote.searchall": "false"})
            if getattr(self.settings, "forgejo_public_url", ""):
                public = self.forgejo.repository_url(wiki["repo_owner"], wiki["slug"], public=True)
                if public != url and urlsplit(public).scheme in ("http", "https"):
                    # Forgejo may advertise its public origin in object actions.
                    # Keep both LFS path forms on this repository's backend URL.
                    config["lfs.transfer.enablehrefrewrite"] = "true"
                    for suffix in (".git/info/lfs/", "/info/lfs/"):
                        internal = url.removesuffix(".git") + suffix
                        external = public.removesuffix(".git") + suffix
                        config[f"url.{internal}.insteadOf"] = external
                        config[f"url.{internal}.pushInsteadOf"] = external
        config.update(extra_config or {})
        return self.run(path, "lfs", *args, config=config, **kwargs)

    def repo(self, slug):
        return self.root / validate_slug(slug)

    def seed(self, wiki, purpose=""):
        repo = self.repo(wiki["slug"])
        if not repo.exists():
            self.run(self.root, "clone", self.forgejo.repository_url(wiki["repo_owner"], wiki["slug"]), str(repo))
        self.run(repo, "config", "user.name", "Wiki Hub")
        self.run(repo, "config", "user.email", "wiki-hub@localhost")
        self.run(repo, "lfs", "install", "--local", "--skip-smudge", "--skip-repo")
        if self.run(repo, "rev-parse", "--verify", "HEAD", check=False).strip():
            if not self.run(repo, "ls-remote", "--heads", "origin", "refs/heads/main").strip():
                # A failed first push must be retried before creation is declared ready.
                self.run(repo, "push", "-u", "origin", "HEAD:main")
            else:
                self.sync(wiki)
            return
        self.run(repo, "checkout", "-B", "main")
        for name in CONTENT_DIRS:
            (repo / name).mkdir(exist_ok=True)
        for name, content in initial_files(wiki["title"], purpose).items():
            (repo / name).write_text(content, encoding="utf-8")
        self.run(repo, "add", "AGENTS.md", ".gitattributes", "wiki/index.md")
        self.run(repo, "commit", "-m", "Create wiki")
        self.run(repo, "push", "-u", "origin", "HEAD:main")

    def sync(self, wiki):
        repo = self.repo(wiki["slug"])
        self.run(repo, "fetch", "origin", "main")
        self.run(repo, "merge", "--ff-only", "origin/main")
        return repo

    def revision(self, repo):
        return self.run(repo, "rev-parse", "HEAD").decode().strip()

    def list_files(self, repo, revision="HEAD"):
        # Git paths are bytes; an undecodable name must not break listing or search.
        return [p.decode(errors="surrogateescape")
                for p in self.run(repo, "ls-tree", "-r", "--name-only", "-z", revision).split(b"\0") if p]

    def tree_manifest(self, repo, revision="HEAD"):
        """Return [{path, size, sha256, lfs}] for every regular content blob at `revision` without smudging LFS."""
        entries = []
        for entry in self.run(repo, "ls-tree", "-r", "-l", "-z", revision).split(b"\0"):
            if not entry:
                continue
            metadata, raw_path = entry.split(b"\t", 1)
            parts = metadata.split()
            if len(parts) != 4 or parts[1] != b"blob" or parts[0] not in (b"100644", b"100755"):
                continue
            try:
                path = content_path(raw_path.decode("utf-8"))
            except (UnicodeDecodeError, ContentError):
                continue
            oid = parts[2].decode("ascii")
            git_size = int(parts[3]) if parts[3].isdigit() else 0
            entries.append((path, oid, git_size))
        hashed = self.hash_blobs(repo, [oid for _, oid, _ in entries])
        files = []
        for path, oid, git_size in entries:
            info = hashed.get(oid)
            if info is None:
                continue
            blob_sha256, lfs_sha256, lfs_size = info
            if lfs_sha256 is not None and path.startswith(("raw/", "output/")):
                files.append({"path": path, "size": lfs_size, "sha256": lfs_sha256, "lfs": True})
            else:
                files.append({"path": path, "size": git_size, "sha256": blob_sha256, "lfs": False})
        files.sort(key=lambda item: item["path"])
        return files

    def _read_ignore_rules(self, repo, revision):
        rules = []
        for entry in self.run(repo, "ls-tree", "-r", "-z", revision).split(b"\0"):
            if entry:
                metadata, path = entry.split(b"\t", 1)
                if path.rsplit(b"/", 1)[-1] == b".gitignore" and metadata.startswith((b"100644 ", b"100755 ")):
                    rules.append((os.fsdecode(path), metadata.split()[2].decode()))
        return tuple(rules)

    def _read_ignore_blob(self, repo, oid):
        return self.run(repo, "cat-file", "blob", oid)

    def hash_blobs(self, repo, oids):
        """Stream Git blobs via `cat-file --batch` and return {oid: (sha256, lfs_sha256, lfs_size)}."""
        valid = [oid for oid in dict.fromkeys(oids) if isinstance(oid, str) and re.fullmatch(r"[0-9a-f]{40,64}", oid)]
        if not valid:
            return {}
        env = os.environ.copy()
        env.update(
            GIT_ASKPASS=str(self.askpass.resolve()),
            GIT_TERMINAL_PROMPT="0",
            GIT_LFS_SKIP_SMUDGE="1",
            LC_ALL="C",
        )
        cmd = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.autocrlf=false",
            "-c",
            "credential.helper=",
            *[part for key, value in PACK_LIMITS.items() for part in ("-c", f"{key}={value}")],
            "cat-file",
            "--batch",
        ]
        results = {}
        chunk_size = 256
        for idx in range(0, len(valid), chunk_size):
            batch = valid[idx : idx + chunk_size]
            payload = ("\n".join(batch) + "\n").encode("ascii")
            proc = subprocess.Popen(
                cmd,
                cwd=repo,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                proc.stdin.write(payload)
                proc.stdin.close()
                for _ in batch:
                    header = proc.stdout.readline()
                    if not header:
                        raise GitError("Git cat-file ended unexpectedly while hashing blobs.")
                    parts = header.split()
                    if len(parts) == 2 and parts[1] == b"missing":
                        continue
                    if len(parts) != 3 or not parts[2].isdigit():
                        raise GitError("Unexpected header from git cat-file --batch.")
                    obj_oid = parts[0].decode("ascii")
                    obj_type = parts[1]
                    remaining = int(parts[2])
                    size = remaining
                    hasher = hashlib.sha256()
                    small = bytearray() if size <= 1024 else None
                    while remaining > 0:
                        data = proc.stdout.read(min(65536, remaining))
                        if not data:
                            raise GitError("Git cat-file truncated blob payload.")
                        hasher.update(data)
                        if small is not None:
                            small.extend(data)
                        remaining -= len(data)
                    sep = proc.stdout.read(1)
                    if sep != b"\n":
                        raise GitError("Unexpected record delimiter from git cat-file --batch.")
                    if obj_type == b"blob":
                        lfs_sha256 = None
                        lfs_size = None
                        if small is not None:
                            match = LFS_POINTER.fullmatch(bytes(small))
                            if match:
                                lfs_sha256 = match[1].decode("ascii")
                                lfs_size = int(match[2])
                        results[obj_oid] = (hasher.hexdigest(), lfs_sha256, lfs_size)
                proc.stdout.close()
                proc.stderr.read(4096)
                proc.stderr.close()
                rc = proc.wait(timeout=120)
                if rc != 0:
                    raise GitError(f"Git cat-file failed (exit {rc}). Inspect the repository before retrying.")
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise GitError("Git cat-file could not complete. Inspect the repository before retrying.") from exc
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        return results

    def check_ignore(self, repo, revision, paths):
        paths = set(paths)
        if not paths:
            return set()
        repo = Path(repo)
        if not re.fullmatch(r"[0-9a-f]{40,64}", revision):
            revision = self.run(repo, "rev-parse", "--verify", revision).decode().strip()
        rules = self._ignore_rules(repo, revision)
        if not rules:
            return set()
        key = (repo, rules)
        with self._ignore_lock:
            known = self._ignore_results.setdefault(key, {})
            self._ignore_results.move_to_end(key)
            if len(self._ignore_results) > 32:
                self._ignore_results.popitem(last=False)
            missing = paths - known.keys()
            ignored = {path for path in paths - missing if known[path]}
        if not missing:
            return ignored
        with tempfile.TemporaryDirectory(dir=self.settings.state_dir) as directory:
            tree = Path(directory)
            self.run(tree, "init", "--template=", "-q")
            for path, oid in rules:
                target = tree / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(self._ignore_blob(repo, oid))
            raw = self.run(tree, "check-ignore", "--no-index", "--stdin", "-z",
                           input_data=b"\0".join(map(os.fsencode, missing)) + b"\0",
                           config={"core.excludesFile": os.devnull}, ok_exit_codes=(0, 1))
        omitted = {os.fsdecode(path) for path in raw.split(b"\0") if path}
        with self._ignore_lock:
            known.update((path, path in omitted) for path in missing)
            if self._ignore_results.get(key) is known and len(known) > max(16_384, len(paths)):
                self._ignore_results[key] = {path: known[path] for path in paths}
        return ignored | omitted

    def blobs(self, repo, revision="HEAD"):
        """File paths only: submodule entries have no content to read."""
        return [path for path, _ in self.blob_ids(repo, revision)]

    def blob_ids(self, repo, revision="HEAD"):
        """Each file path with its Git blob, which changes exactly when the file's bytes do."""
        result = []
        for entry in self.run(repo, "ls-tree", "-r", "-z", revision).split(b"\0"):
            if entry:
                meta, path = entry.split(b"\t", 1)
                _, kind, oid = meta.split()
                if kind == b"blob":
                    result.append((path.decode(errors="surrogateescape"), oid.decode()))
        return result

    def accepted_revision(self, repo, revision=None):
        if revision is None:
            return self.revision(repo)
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ContentError("Use a full Git commit hash from this wiki's accepted history.")
        try:
            self.run(repo, "merge-base", "--is-ancestor", revision, "HEAD")
        except GitError:
            raise ContentError("This revision is not in the wiki's accepted history.") from None
        return revision

    def read(self, repo, path, revision=None):
        target = self.accepted_revision(repo, revision) if revision is not None else "HEAD"
        return self.run(repo, "show", target + ":" + content_path(path))

    def texts(self, repo, paths, revision):
        # One Git process, with output spooled to disk rather than retaining the
        # whole collection in application memory. NUL inputs preserve filenames.
        if not paths:
            return
        requests = b"\0".join((revision + ":" + content_path(path)).encode() for path in paths) + b"\0"
        with tempfile.TemporaryFile(dir=self.settings.state_dir) as stream:
            self.run(repo, "cat-file", "--batch", "-z", input_data=requests, output_file=stream)
            stream.seek(0)
            for path in paths:
                line = stream.readline()
                header = line.split()
                if line.endswith(b" missing\n"):
                    # A submodule or other non-blob entry has no searchable text.
                    yield path, None
                    continue
                if len(header) != 3 or not header[2].isdigit():
                    raise ContentError("Git returned an unexpected searchable entry.")
                data = stream.read(int(header[2]))
                if stream.read(1) != b"\n":
                    raise ContentError("Git returned incomplete searchable content.")
                if header[1] != b"blob":
                    yield path, None
                    continue
                try:
                    yield path, data.decode("utf-8")
                except UnicodeError:
                    # A direct Git push may add non-UTF-8 text; skip it rather than disabling search.
                    yield path, None

    def accepted(self, wiki, revision):
        repo = self.repo(wiki["slug"])
        self.run(repo, "fetch", "origin", "main")
        return self.run(repo, "merge-base", revision, "origin/main").decode().strip() == revision

    def worktree(self, wiki, job_id):
        repo = self.sync(wiki)
        if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
            raise ContentError("Invalid job identifier.")
        path = self.settings.workspace_dir / job_id
        self.run(repo, "worktree", "add", "--detach", str(path.absolute()), "HEAD")
        for name in CONTENT_DIRS:
            # A pushed symlink here would redirect the server's source writes outside this worktree.
            if (path / name).is_symlink() or ((path / name).exists() and not (path / name).is_dir()):
                raise ContentError(f"The wiki's {name}/ folder must be a real directory, not a link or file.")
            (path / name).mkdir(exist_ok=True)
        return repo, path, self.revision(repo)

    def _worktree_db(self):
        from .lifecycle import _directory

        descriptor = _directory(self.settings.state_dir)
        os.close(descriptor)
        if self.worktree_ledger.is_symlink():
            raise ContentError("Worktree ownership ledger must not be a symlink.")
        db = sqlite3.connect(self.worktree_ledger, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA journal_mode=WAL")
        return db

    def _workspace_identity(self, root=None):
        from .lifecycle import _directory

        root = (root if root is not None else self.settings.workspace_dir).absolute()
        descriptor = _directory(root)
        try:
            info = os.fstat(descriptor)
            return str(root), info.st_dev, info.st_ino
        finally:
            os.close(descriptor)

    def _canonical_repo(self, slug, repo=None):
        from .lifecycle import _directory

        canonical = self.repo(slug).absolute()
        if repo is not None and repo != canonical:
            raise ContentError("Worktree ownership requires its canonical wiki repository.")
        descriptor = _directory(canonical / ".git")
        os.close(descriptor)
        return canonical

    def _is_absent_add_safe(self, slug) -> bool:
        """Return True iff no unaccounted relocated Git checkout for `slug` exists under any known root."""
        from .lifecycle import safe_children

        try:
            self._validate_all_workspace_roots()
        except (ContentError, OSError):
            return False
        repo = self._canonical_repo(slug)
        root = self.settings.workspace_dir.absolute()
        with closing(self._worktree_db()) as db:
            all_scan_roots = sorted(
                {
                    root,
                    *(
                        Path(r["root"])
                        for r in db.execute(
                            "SELECT DISTINCT root FROM worktrees "
                            "UNION SELECT DISTINCT root FROM app_worktrees "
                            "UNION SELECT DISTINCT root FROM worktree_identities WHERE root != ''"
                        ).fetchall()
                    ),
                }
            )
        live_own_git: dict[Path, Path] = {}
        worktrees_dir = repo / ".git/worktrees"
        if worktrees_dir.is_symlink():
            return False
        if worktrees_dir.is_dir():
            for existing_admin in safe_children(worktrees_dir):
                existing_meta = worktrees_dir / existing_admin
                if existing_meta.is_symlink() or not existing_meta.is_dir():
                    continue
                try:
                    existing_link = self._metadata_path(existing_meta, self._local_metadata(existing_meta / "gitdir"))
                except (ContentError, FileNotFoundError, OSError):
                    continue
                if (
                    existing_link.name != ".git"
                    or not existing_link.parent.exists()
                    or existing_link.parent.is_symlink()
                ):
                    continue
                try:
                    back = self._local_metadata(existing_link)
                except (ContentError, FileNotFoundError, OSError):
                    continue
                if back.startswith("gitdir: ") and self._metadata_path(existing_link.parent, back[8:]) == existing_meta:
                    live_own_git[Path(os.path.abspath(str(existing_link.parent)))] = Path(
                        os.path.abspath(str(existing_meta))
                    )
        try:
            self._scan_nested_relocations(
                slug,
                all_scan_roots,
                (),
                (),
                accounted_paths=(),
                scan_own_git=True,
                exempt_live_git=live_own_git,
            )
        except (ContentError, OSError):
            return False
        return True

    @staticmethod
    def _detached_intent_paths(db, *, exclude_wiki: str | None = None) -> set[tuple[str, str]]:
        """Return ``(root, work_name)`` targets reserved by detached ``-8`` prune intents."""
        if exclude_wiki is None:
            rows = db.execute("SELECT app_seal FROM worktree_identities WHERE root='' AND work_device=-8").fetchall()
        else:
            rows = db.execute(
                "SELECT app_seal FROM worktree_identities WHERE root='' AND work_device=-8 AND wiki!=?",
                (exclude_wiki,),
            ).fetchall()
        paths: set[tuple[str, str]] = set()
        for row in rows:
            snap = row["app_seal"] or ""
            if not snap.startswith("{"):
                continue
            try:
                snap_obj = json.loads(snap)
            except (TypeError, ValueError):
                continue
            if isinstance(snap_obj, dict) and snap_obj.get("root") and snap_obj.get("work_name"):
                paths.add((str(snap_obj["root"]), str(snap_obj["work_name"])))
        return paths

    def _has_committed_purge_tombstone(self, other_wiki: str) -> bool:
        """Return True iff ``wiki-hub.db`` records a committed purge tombstone for ``other_wiki``."""
        from urllib.parse import quote

        state_db = self.settings.state_dir / "wiki-hub.db"
        if not state_db.is_file() or state_db.is_symlink():
            return False
        try:
            uri = f"file:{quote(str(state_db.absolute()), safe='/:')}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=30)) as sdb:
                row = sdb.execute(
                    "SELECT 1 FROM purge_tombstones WHERE slug=? LIMIT 1", (other_wiki,)
                ).fetchone()
                return row is not None
        except sqlite3.Error:
            return False

    def _wiki_has_in_progress_purge(self, db, other_wiki: str) -> bool:
        """Return True iff ``other_wiki`` is not finalized and still has active/unpurged state."""
        if self._has_committed_purge_tombstone(other_wiki):
            return False
        repo_path = self.root / other_wiki
        if repo_path.exists() or repo_path.is_symlink():
            return True
        if db.execute("SELECT 1 FROM worktrees WHERE wiki=? LIMIT 1", (other_wiki,)).fetchone() is not None:
            return True
        if db.execute("SELECT 1 FROM app_worktrees WHERE wiki=? LIMIT 1", (other_wiki,)).fetchone() is not None:
            return True
        return (
            db.execute(
                "SELECT 1 FROM worktree_identities "
                f"WHERE wiki=? AND ({_ACTIVE_FOREIGN_IDENT_SQL} OR work_device IN (-2, -6, -8) "
                f"OR {_PRUNING_TOKEN_SQL} OR meta_token LIKE 'PURGED_MANAGED:%') LIMIT 1",
                (other_wiki,),
            ).fetchone()
            is not None
        )

    def _has_active_foreign_obligation(self, db, root: str, name: str, slug: str) -> bool:
        """Return True iff another wiki holds an active obligation or in-progress purge sentinel at (root, name)."""
        if (
            db.execute(
                "SELECT 1 FROM worktree_identities "
                f"WHERE root=? AND name=? AND wiki!=? AND {_ACTIVE_FOREIGN_IDENT_SQL}",
                (root, name, slug),
            ).fetchone()
            is not None
        ):
            return True
        sentinel_rows = db.execute(
            "SELECT DISTINCT wiki FROM worktree_identities "
            "WHERE root=? AND name=? AND wiki!=? AND work_device = -1 AND meta_token != 'CLEANED'",
            (root, name, slug),
        ).fetchall()
        return any(self._wiki_has_in_progress_purge(db, row["wiki"]) for row in sentinel_rows)

    def _remember_worktree(
        self, slug, work, *, workspace=None, app_created=False, creating_managed=False, adding_worktree=False
    ):
        root, device, inode = self._workspace_identity(workspace)
        if (work.parent != Path(root) or not re.fullmatch(r"[A-Za-z0-9_-]+", work.name)):
            raise ContentError("Only application worktrees can be removed or created.")
        validate_slug(slug)
        with closing(self._worktree_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT wiki,device,inode FROM worktrees WHERE root=? AND name=?",
                             (root, work.name)).fetchone()
            if old and tuple(old) != (slug, device, inode):
                raise ContentError("Original worktree ownership or workspace root changed; inspect before cleanup.")
            if (
                self._has_active_foreign_obligation(db, root, work.name, slug)
                or (root, work.name) in self._detached_intent_paths(db, exclude_wiki=slug)
            ):
                raise ContentError(
                    "Unreconciled worktree obligation already exists for this path; inspect before retrying."
                    if (creating_managed or adding_worktree)
                    else "Original worktree ownership or workspace root changed; inspect before cleanup."
                )
            if (creating_managed or adding_worktree) and (root, work.name) in self._detached_intent_paths(db):
                raise ContentError(
                    "Unreconciled worktree obligation already exists for this path; inspect before retrying."
                )
            db.execute("INSERT OR IGNORE INTO worktrees VALUES(?,?,?,?,?)", (root, work.name, slug, device, inode))
            if creating_managed:
                res = db.execute(
                    "INSERT OR IGNORE INTO worktree_identities"
                    "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (root, work.name, slug, -3, -3, None, "CREATING_MANAGED", device, inode),
                )
                if res.rowcount != 1:
                    raise ContentError(
                        "Unreconciled worktree obligation already exists for this path; inspect before retrying."
                    )
            if adding_worktree:
                res = db.execute(
                    "INSERT INTO worktree_identities"
                    "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode,app_seal) "
                    "VALUES(?,?,?,?,?,?,?,?,?,'') ON CONFLICT(root,name,wiki) DO UPDATE SET "
                    "work_device=-7, work_inode=-7, work_gen=NULL, meta_token='ADDING_WORKTREE', "
                    "root_device=excluded.root_device, root_inode=excluded.root_inode, app_seal='' "
                    "WHERE (worktree_identities.work_device = -1 AND worktree_identities.meta_token = 'CLEANED') "
                    "OR (worktree_identities.work_device = -7 "
                    "AND worktree_identities.meta_token = 'ADDING_WORKTREE' "
                    "AND worktree_identities.root_device = excluded.root_device "
                    "AND worktree_identities.root_inode = excluded.root_inode)",
                    (root, work.name, slug, -7, -7, None, "ADDING_WORKTREE", device, inode),
                )
                if res.rowcount != 1:
                    raise ContentError(
                        "Unreconciled worktree obligation already exists for this path; inspect before retrying."
                    )
            if app_created:
                old_app = db.execute("SELECT wiki,device,inode FROM app_worktrees WHERE root=? AND name=?",
                                     (root, work.name)).fetchone()
                if old_app and tuple(old_app) != (slug, device, inode):
                    raise ContentError("Original worktree ownership or workspace root changed; inspect before cleanup.")
                db.execute(
                    "INSERT OR IGNORE INTO app_worktrees "
                    "(root,name,wiki,device,inode,work_dev,work_ino,gitfile_ino,gitfile_ctime_ns) "
                    "VALUES(?,?,?,?,?,NULL,NULL,NULL,NULL)",
                    (root, work.name, slug, device, inode),
                )

    def _seal_app_worktree(self, slug, work):
        """Bind a completed app worktree row to its exact checkout and `.git` file identity."""
        work = Path(work).absolute()
        gitfile = work / ".git"
        work_info = work.lstat()
        gitfile_info = gitfile.lstat()
        if not stat.S_ISDIR(work_info.st_mode) or not stat.S_ISREG(gitfile_info.st_mode):
            return
        root = str(work.parent)
        with closing(self._worktree_db()) as db, db:
            db.execute(
                "UPDATE app_worktrees "
                "SET work_dev=?, work_ino=?, gitfile_ino=?, gitfile_ctime_ns=? "
                "WHERE root=? AND name=? AND wiki=? AND work_dev IS NULL",
                (
                    work_info.st_dev,
                    work_info.st_ino,
                    gitfile_info.st_ino,
                    gitfile_info.st_ctime_ns,
                    root,
                    work.name,
                    slug,
                ),
            )
            db.execute(
                "UPDATE worktree_identities SET app_seal=? "
                "WHERE root=? AND name=? AND wiki=? AND work_device=? AND work_inode=?",
                (
                    f"{gitfile_info.st_ino}:{gitfile_info.st_ctime_ns}",
                    root,
                    work.name,
                    slug,
                    work_info.st_dev,
                    work_info.st_ino,
                ),
            )

    def _bind_worktree_identity(
        self, slug, work, *, workspace=None, replace_existing=False, identity=None, meta_token=""
    ):
        """Record the checkout directory's (st_dev, st_ino, fs_gen) and Git admin metadata token."""
        from .lifecycle import _dir_identity, _directory, _identity_matches

        work = Path(work).absolute()
        root, root_device, root_inode = self._workspace_identity(workspace if workspace is not None else work.parent)
        if work.parent != Path(root):
            return
        if identity is None:
            parent_fd = _directory(Path(root))
            try:
                try:
                    work_fd = os.open(work.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                except OSError:
                    return
                try:
                    work_device, work_inode, work_gen = _dir_identity(work_fd)
                finally:
                    os.close(work_fd)
            finally:
                os.close(parent_fd)
        else:
            work_device, work_inode = identity[:2]
            work_gen = identity[2] if len(identity) >= 3 else None
        new_id = (work_device, work_inode, work_gen)
        with closing(self._worktree_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if replace_existing:
                # If a rollback-era path reuse is replacing a distinct prior positive
                # binding (e.g. a moved/stranded checkout whose original path was reused
                # by an older binary), archive the displaced identity so purge can still
                # discover and remove the moved/stranded copy.
                prev = db.execute(
                    "SELECT work_device,work_inode,work_gen,meta_token,root_device,root_inode "
                    "FROM worktree_identities WHERE root=? AND name=? AND wiki=?",
                    (root, work.name, slug),
                ).fetchone()
                if (
                    prev is not None
                    and prev["work_device"] >= 0
                    and not _identity_matches(new_id, (prev["work_device"], prev["work_inode"], prev["work_gen"]))
                ):
                    db.execute(
                        "INSERT INTO worktree_identities"
                        "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            root,
                            ".displaced-" + uuid4().hex,
                            slug,
                            prev["work_device"],
                            prev["work_inode"],
                            prev["work_gen"],
                            prev["meta_token"],
                            prev["root_device"] if prev["root_device"] is not None else root_device,
                            prev["root_inode"] if prev["root_inode"] is not None else root_inode,
                        ),
                    )
                db.execute(
                    "INSERT INTO worktree_identities"
                    "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(root,name,wiki) DO UPDATE SET "
                    "work_device=excluded.work_device, work_inode=excluded.work_inode, "
                    "work_gen=excluded.work_gen, meta_token=excluded.meta_token, "
                    "root_device=excluded.root_device, root_inode=excluded.root_inode, "
                    "app_seal=CASE "
                    "WHEN worktree_identities.work_device=excluded.work_device "
                    "AND worktree_identities.work_inode=excluded.work_inode "
                    "AND worktree_identities.work_gen IS excluded.work_gen "
                    "THEN worktree_identities.app_seal ELSE '' END",
                    (root, work.name, slug, work_device, work_inode, work_gen, meta_token, root_device, root_inode),
                )
            else:
                db.execute(
                    "INSERT OR IGNORE INTO worktree_identities"
                    "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (root, work.name, slug, work_device, work_inode, work_gen, meta_token, root_device, root_inode),
                )

    def _worktree_identities(self, slug):
        with closing(self._worktree_db()) as db:
            rows = db.execute(
                "SELECT root,name,work_device,work_inode,work_gen,meta_token,app_seal "
                "FROM worktree_identities WHERE wiki=? AND root != ''",
                (slug,),
            ).fetchall()
        return {
            (row["root"], row["name"]): (
                row["work_device"],
                row["work_inode"],
                row["work_gen"],
                row["meta_token"],
                row["app_seal"],
            )
            for row in rows
        }

    def _purge_phase_done(self, slug):
        with closing(self._worktree_db()) as db:
            row = db.execute(
                "SELECT 1 FROM worktree_identities "
                "WHERE root='' AND name=? AND wiki=? AND work_device=-2 AND work_inode=-2",
                (slug, slug),
            ).fetchone()
        return row is not None

    def _mark_worktree_empty(self, slug, root, name, expected_id, prev_meta=""):
        """Record that ``(root, name)`` is empty right before final marker unlink + rmdir."""
        expected_gen = expected_id[2] if len(expected_id) >= 3 else None
        if prev_meta and not _is_empty_only(prev_meta):
            token = "EMPTY_ONLY:" + prev_meta
        elif prev_meta:
            token = prev_meta
        else:
            token = "EMPTY_ONLY:STRANDED"
        with closing(self._worktree_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO worktree_identities(root,name,wiki,work_device,work_inode,work_gen,meta_token) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(root,name,wiki) DO UPDATE SET "
                "work_device=excluded.work_device, work_inode=excluded.work_inode, "
                "work_gen=excluded.work_gen, meta_token=excluded.meta_token, app_seal=''",
                (root, name, slug, expected_id[0], expected_id[1], expected_gen, token),
            )

    def _check_git_worktree_identity(
        self, owner, work, work_id, meta_token, *, identities=None, metadata=None
    ):
        """Reject replaced checkouts under either the same path or the same Git admin metadata."""
        from .lifecycle import _dir_identity, _directory, _entry_birthtime_ns, _fd_birthtime_ns, _identity_matches

        def matches_app_seal(app_row, candidate_id):
            if candidate_id[:2] != (app_row["work_dev"], app_row["work_ino"]):
                return False
            parent_fd = _directory(work.parent)
            try:
                try:
                    wfd = os.open(work.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                except OSError:
                    return False
                try:
                    if _dir_identity(wfd)[:2] != candidate_id[:2]:
                        return False
                    try:
                        gf = os.stat(".git", dir_fd=wfd, follow_symlinks=False)
                    except OSError:
                        return False
                    if not stat.S_ISREG(gf.st_mode):
                        return False
                    if (gf.st_ino, gf.st_ctime_ns) == (app_row["gitfile_ino"], app_row["gitfile_ctime_ns"]):
                        return True
                    # A genuine `git worktree move` (including a round trip back to the
                    # original path) preserves BOTH directory and `.git` inodes AND their
                    # kernel-immutable birth times (`stx_btime <= app_row.gitfile_ctime_ns`)
                    # while rewriting `work/.git` and `metadata/gitdir` after the original
                    # seal timestamp. Any deletion + inode reuse after that move creates new
                    # inodes with `stx_btime > app_row.gitfile_ctime_ns`.
                    if metadata is None or gf.st_ino != app_row["gitfile_ino"]:
                        return False
                    w_btime = _fd_birthtime_ns(wfd)
                    gf_btime = _entry_birthtime_ns(wfd, ".git")
                    if w_btime is None or gf_btime is None:
                        return False
                    try:
                        gd = (metadata / "gitdir").lstat()
                    except OSError:
                        return False
                    return (
                        stat.S_ISREG(gd.st_mode)
                        and w_btime <= app_row["gitfile_ctime_ns"]
                        and gf_btime <= app_row["gitfile_ctime_ns"]
                        and gf.st_ctime_ns > app_row["gitfile_ctime_ns"]
                        and gd.st_ctime_ns > app_row["gitfile_ctime_ns"]
                    )
                finally:
                    os.close(wfd)
            finally:
                os.close(parent_fd)

        if identities is None:
            identities = self._worktree_identities(owner)
        bound = identities.get((str(work.parent), work.name))
        meta_matches = (
            [wid[:3] for wid in identities.values() if wid[3] == meta_token] if meta_token else []
        )
        if meta_matches and not any(_identity_matches(work_id, candidate) for candidate in meta_matches):
            raise ContentError("Working copy identity changed; inspect before purging.")
        if bound is not None:
            if (bound[:2] == (-1, -1) and bound[3] != "CLEANED") or _is_empty_only(bound[3]):
                raise ContentError("Working copy identity changed; inspect before purging.")
            if (
                bound[:2] != (-1, -1)
                and not _identity_matches(work_id, bound[:3])
                and (not bound[3] or bound[3] == meta_token)
            ):
                raise ContentError("Working copy identity changed; inspect before purging.")
        def is_same_old_app_seal(app_row):
            return (
                bound is not None
                and bound[:2] == (app_row["work_dev"], app_row["work_ino"])
                and bool(bound[4])
                and bound[4] == f"{app_row['gitfile_ino']}:{app_row['gitfile_ctime_ns']}"
            )

        matched_same_binding = bool(meta_matches) or (
            bound is not None and bound[0] >= 0 and (not bound[3] or bound[3] == meta_token)
        )
        ambiguous_no_gen = matched_same_binding and (
            work_id[2] is None
            or any(candidate[2] is None for candidate in meta_matches)
            or (bound is not None and bound[0] >= 0 and bound[2] is None)
        )
        if ambiguous_no_gen:
            # Without filesystem inode generation (e.g. tmpfs), inode equality alone cannot
            # distinguish a recycled-inode replacement carrying a copied `.git` pointer to the
            # surviving admin dir. Verify any available app_worktrees `.git` seal before accepting.
            with closing(self._worktree_db()) as db:
                sealed_row = db.execute(
                    "SELECT root,name,work_dev,work_ino,gitfile_ino,gitfile_ctime_ns FROM app_worktrees "
                    "WHERE root=? AND name=? AND wiki=? AND work_dev IS NOT NULL",
                    (str(work.parent), work.name, owner),
                ).fetchone()
                moved_seals = []
                if sealed_row is None and metadata is not None:
                    admin_names = {metadata.name}
                    trimmed = metadata.name
                    while len(trimmed) > 1 and trimmed[-1].isdigit():
                        trimmed = trimmed[:-1]
                        admin_names.add(trimmed)
                    placeholders = ",".join("?" for _ in admin_names)
                    moved_seals = list(
                        db.execute(
                            f"SELECT root,name,work_dev,work_ino,gitfile_ino,gitfile_ctime_ns "
                            f"FROM app_worktrees WHERE wiki=? AND work_dev=? AND work_ino=? "
                            f"AND name IN ({placeholders})",
                            (owner, work_id[0], work_id[1], *sorted(admin_names)),
                        )
                    )
            if sealed_row is not None and not matches_app_seal(sealed_row, work_id):
                raise ContentError("Working copy identity changed; inspect before purging.")
            if moved_seals and not any(matches_app_seal(candidate_row, work_id) for candidate_row in moved_seals):
                raise ContentError("Working copy identity changed; inspect before purging.")

        if not meta_matches and (bound is None or bound[:2] == (-1, -1) or (bound[3] and bound[3] != meta_token)):
            # Upgrading from v6.2.4/v6.2.5 (or re-upgrading after rollback recreated a checkout
            # at a CLEANED or previously bound path with a new Git admin token): a sealed
            # app_worktrees row already pins the current checkout directory inode before
            # worktree_identities catches up, including across `git worktree move`.
            with closing(self._worktree_db()) as db:
                app_row = db.execute(
                    "SELECT root,name,work_dev,work_ino,gitfile_ino,gitfile_ctime_ns FROM app_worktrees "
                    "WHERE root=? AND name=? AND wiki=? AND work_dev IS NOT NULL",
                    (str(work.parent), work.name, owner),
                ).fetchone()
                moved_rows = []
                if app_row is None and metadata is not None:
                    admin_names = {metadata.name}
                    trimmed = metadata.name
                    while len(trimmed) > 1 and trimmed[-1].isdigit():
                        trimmed = trimmed[:-1]
                        admin_names.add(trimmed)
                    placeholders = ",".join("?" for _ in admin_names)
                    moved_rows = list(
                        db.execute(
                            f"SELECT root,name,work_dev,work_ino,gitfile_ino,gitfile_ctime_ns "
                            f"FROM app_worktrees WHERE wiki=? AND work_dev IS NOT NULL "
                            f"AND name IN ({placeholders})",
                            (owner, *sorted(admin_names)),
                        )
                    )
            if app_row is not None and not is_same_old_app_seal(app_row) and not matches_app_seal(app_row, work_id):
                raise ContentError("Working copy identity changed; inspect before purging.")
            if moved_rows:
                unsatisfied = []
                for candidate_row in moved_rows:
                    if is_same_old_app_seal(candidate_row):
                        continue
                    orig_work = Path(candidate_row["root"]) / candidate_row["name"]
                    try:
                        orig_info = orig_work.lstat()
                    except OSError:
                        unsatisfied.append(candidate_row)
                    else:
                        if (orig_info.st_dev, orig_info.st_ino) != (
                            candidate_row["work_dev"],
                            candidate_row["work_ino"],
                        ):
                            unsatisfied.append(candidate_row)
                if unsatisfied and not any(
                    matches_app_seal(r, work_id) for r in unsatisfied
                ):
                    raise ContentError("Working copy identity changed; inspect before purging.")

    def _owned_worktrees(self, slug):
        with closing(self._worktree_db()) as db:
            rows = list(db.execute("SELECT * FROM worktrees WHERE wiki=? ORDER BY root,name", (slug,)))
            ident_roots = list(
                db.execute(
                    "SELECT DISTINCT root, root_device AS device, root_inode AS inode "
                    "FROM worktree_identities "
                    "WHERE wiki=? AND root != '' AND (work_device >= 0 OR work_device IN (-3, -5, -7)) "
                    "AND root_device IS NOT NULL AND root_inode IS NOT NULL "
                    "ORDER BY root",
                    (slug,),
                )
            )
            detached_roots = list(
                db.execute(
                    "SELECT app_seal, root_device AS device, root_inode AS inode "
                    "FROM worktree_identities "
                    "WHERE wiki=? AND root = '' AND work_device = -8 "
                    "AND root_device IS NOT NULL AND root_inode IS NOT NULL",
                    (slug,),
                )
            )
        for row in rows:
            if (row["root"], row["device"], row["inode"]) != self._workspace_identity(Path(row["root"])):
                raise ContentError("Original worktree workspace root is missing or changed; restore it before cleanup.")
        for row in ident_roots:
            if (row["root"], row["device"], row["inode"]) != self._workspace_identity(Path(row["root"])):
                raise ContentError("Original worktree workspace root is missing or changed; restore it before cleanup.")
        for row in detached_roots:
            snap = row["app_seal"] or ""
            snap_root = ""
            if snap.startswith("{"):
                try:
                    parsed = json.loads(snap)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    snap_root = str(parsed.get("root") or "")
            if snap_root and (snap_root, row["device"], row["inode"]) != self._workspace_identity(Path(snap_root)):
                raise ContentError("Original worktree workspace root is missing or changed; restore it before cleanup.")
        return rows

    def _validate_all_workspace_roots(self):
        """Fail closed if ANY wiki's ledger detects that a recorded workspace root changed or unmounted."""
        with closing(self._worktree_db()) as db:
            roots = list(
                db.execute(
                    "SELECT DISTINCT root, device, inode FROM worktrees "
                    "UNION SELECT DISTINCT root, device, inode FROM app_worktrees "
                    "UNION SELECT DISTINCT root, root_device AS device, root_inode AS inode "
                    "FROM worktree_identities "
                    "WHERE root != '' AND (work_device >= 0 OR work_device IN (-3, -5, -7)) "
                    "AND root_device IS NOT NULL AND root_inode IS NOT NULL "
                    "ORDER BY root"
                )
            )
            detached_roots = list(
                db.execute(
                    "SELECT app_seal, root_device AS device, root_inode AS inode "
                    "FROM worktree_identities "
                    "WHERE root = '' AND work_device = -8 "
                    "AND root_device IS NOT NULL AND root_inode IS NOT NULL"
                )
            )
        for row in roots:
            if (row["root"], row["device"], row["inode"]) != self._workspace_identity(Path(row["root"])):
                raise ContentError("Original worktree workspace root is missing or changed; restore it before cleanup.")
        for row in detached_roots:
            snap = row["app_seal"] or ""
            snap_root = ""
            if snap.startswith("{"):
                try:
                    parsed = json.loads(snap)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    snap_root = str(parsed.get("root") or "")
            if snap_root and (snap_root, row["device"], row["inode"]) != self._workspace_identity(Path(snap_root)):
                raise ContentError("Original worktree workspace root is missing or changed; restore it before cleanup.")

    def _app_owned_worktrees(self, slug):
        self._validate_all_workspace_roots()
        with closing(self._worktree_db()) as db:
            rows = list(db.execute("SELECT * FROM app_worktrees WHERE wiki=? ORDER BY root,name", (slug,)))
        for row in rows:
            if (row["root"], row["device"], row["inode"]) != self._workspace_identity(Path(row["root"])):
                raise ContentError("Original worktree workspace root is missing or changed; restore it before cleanup.")
        return rows

    def _matches_sealed_app_worktree(self, slug, work, work_info) -> bool:
        """Return True iff `work` (already lstat'd as `work_info`) matches its sealed app_worktrees row."""
        try:
            gitfile_info = (work / ".git").lstat()
        except OSError:
            return False
        if not stat.S_ISDIR(work_info.st_mode) or not stat.S_ISREG(gitfile_info.st_mode):
            return False
        root = str(work.parent)
        for row in self._app_owned_worktrees(slug):
            if row["root"] == root and row["name"] == work.name:
                return (
                    row["work_dev"] is not None
                    and (
                        row["work_dev"],
                        row["work_ino"],
                        row["gitfile_ino"],
                        row["gitfile_ctime_ns"],
                    )
                    == (
                        work_info.st_dev,
                        work_info.st_ino,
                        gitfile_info.st_ino,
                        gitfile_info.st_ctime_ns,
                    )
                )
        return False

    def is_app_created_worktree(self, slug, work) -> bool:
        """Return True iff `work` matches the exact checkout sealed by GitStore.run('worktree', 'add')."""
        work = Path(work).absolute()
        if work.is_symlink() or work.parent != self.settings.workspace_dir.absolute():
            return False
        try:
            work_info = work.lstat()
        except OSError:
            return False
        return self._matches_sealed_app_worktree(slug, work, work_info)

    def _has_worktree_admin_entry(self, repo, work) -> bool:
        """Return True if ``repo/.git/worktrees`` has any entry matching ``work`` (or cannot be read)."""
        from .lifecycle import safe_children

        worktrees_dir = repo / ".git/worktrees"
        if not worktrees_dir.exists() and not worktrees_dir.is_symlink():
            return False
        try:
            names = safe_children(worktrees_dir)
        except (ContentError, OSError):
            return True
        name_pattern = re.compile(re.escape(work.name) + r"[0-9]*")
        for admin_name in names:
            is_name_match = bool(name_pattern.fullmatch(admin_name))
            metadata = worktrees_dir / admin_name
            if metadata.is_symlink() or not metadata.is_dir():
                if is_name_match:
                    return True
                continue
            try:
                link = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
            except (ContentError, FileNotFoundError, OSError):
                if is_name_match:
                    return True
                continue
            if link == work / ".git":
                return True
            if is_name_match:
                # Ignore a basename or numbered collision only when bidirectional Git links prove
                # this admin directory belongs to a different live checkout (e.g. `git worktree move`).
                other_work = link.parent
                if link.name != ".git" or other_work.is_symlink() or not other_work.is_dir():
                    return True
                try:
                    back = self._local_metadata(link)
                except (ContentError, FileNotFoundError, OSError):
                    return True
                if not (back.startswith("gitdir: ") and self._metadata_path(other_work, back[8:]) == metadata):
                    return True
        return False

    @staticmethod
    def _write_managed_marker_fd(wfd, nonce: str) -> None:
        """Atomically publish ``.wiki-hub-workspace`` with the complete nonce without overwriting."""
        tmp_name = _managed_tmp_name(nonce)
        try:
            tfd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=wfd,
            )
        except FileExistsError:
            # Clean up a stale partial temp file from a crash before linking the marker,
            # only if it is a regular file with the exact nonce-derived temp name.
            try:
                st = os.stat(tmp_name, dir_fd=wfd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    raise ContentError("Working copy identity changed; inspect before purging.") from None
                os.unlink(tmp_name, dir_fd=wfd)
            except OSError as exc:
                raise ContentError("Working copy identity changed; inspect before purging.") from exc
            tfd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=wfd,
            )
        try:
            try:
                with os.fdopen(tfd, "wb", closefd=False) as stream:
                    stream.write(nonce.encode("ascii"))
                    stream.flush()
            finally:
                os.close(tfd)
            try:
                os.link(tmp_name, _MANAGED_MARKER, src_dir_fd=wfd, dst_dir_fd=wfd, follow_symlinks=False)
            except FileExistsError:
                raise ContentError("Working copy identity changed; inspect before purging.") from None
        finally:
            try:
                os.unlink(tmp_name, dir_fd=wfd)
            except OSError:
                pass

    @staticmethod
    def _stamp_managed_marker(work, *, expected_id=None, token=None) -> str:
        """Write a per-instance 256-bit secret marker inside ``work`` (O_NOFOLLOW) and return ``MANAGED:<nonce>``."""
        from .lifecycle import _dir_identity, _directory, _identity_matches

        if token is not None:
            nonce = _managed_nonce(token)
            token = "MANAGED:" + nonce
        else:
            nonce = secrets.token_hex(32)
            token = "MANAGED:" + nonce
        parent_fd = _directory(work.parent)
        try:
            wfd = os.open(work.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                if expected_id is not None and not _identity_matches(_dir_identity(wfd), expected_id):
                    raise ContentError("Working copy identity changed; inspect before purging.")
                GitStore._write_managed_marker_fd(wfd, nonce)
            finally:
                os.close(wfd)
        finally:
            os.close(parent_fd)
        return token

    def _bind_managed_directory(self, slug, work, *, workspace=None, replace_existing=False):
        """Bind a `.git`-less directory with a crash-safe SQLite-first PENDING_MANAGED -> MANAGED transition."""
        from .lifecycle import _dir_identity, _directory

        parent_fd = _directory(work.parent)
        try:
            wfd = os.open(work.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                work_id = _dir_identity(wfd)
            finally:
                os.close(wfd)
        finally:
            os.close(parent_fd)
        nonce = secrets.token_hex(32)
        pending_token = "PENDING_MANAGED:" + nonce
        managed_token = "MANAGED:" + nonce
        self._bind_worktree_identity(
            slug, work, workspace=workspace, replace_existing=replace_existing,
            identity=work_id, meta_token=pending_token,
        )
        self._stamp_managed_marker(work, expected_id=work_id, token=managed_token)
        self._bind_worktree_identity(
            slug, work, workspace=workspace, replace_existing=True,
            identity=work_id, meta_token=managed_token,
        )
        return managed_token

    def _verify_open_worktree_fd(self, root_fd, slug, root_path, name, expected_id, plan_meta):
        """Re-verify ownership proof directly on the already-open ``root_fd`` before any unlink."""
        if plan_meta.startswith("MANAGED:"):
            if not self._matches_managed_marker_fd(root_fd, plan_meta):
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            return
        if _is_empty_only(plan_meta):
            orig_meta = plan_meta[len("EMPTY_ONLY:"):] if plan_meta.startswith("EMPTY_ONLY:") else ""
            entries = os.listdir(root_fd)
            if _MANAGED_MARKER in entries:
                if not orig_meta.startswith("MANAGED:") or not self._matches_managed_marker_fd(root_fd, orig_meta):
                    raise ContentError("Working copy identity changed; inspect before cleanup.")
            if ".git" in entries:
                try:
                    raw = self._local_metadata_at(root_fd, ".git")
                except OSError as exc:
                    if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENXIO):
                        raise
                    raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
                except ContentError as exc:
                    raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
                if not raw.startswith("gitdir: "):
                    raise ContentError("Working copy identity changed; inspect before cleanup.")
                metadata = self._metadata_path(root_path / name, raw.removeprefix("gitdir: ").strip())
                expected_parent = self.repo(slug).absolute() / ".git/worktrees"
                if metadata.parent != expected_parent:
                    raise ContentError("Working copy identity changed; inspect before cleanup.")
                if orig_meta.startswith("EARLY_STUB:"):
                    expected_admin = orig_meta[len("EARLY_STUB:"):]
                    if (
                        metadata.name != expected_admin
                        or self._early_worktree_owner(root_path / name, propagate_io_errors=True) != slug
                    ):
                        raise ContentError("Working copy identity changed; inspect before cleanup.")
                elif orig_meta and orig_meta != "STRANDED" and not orig_meta.startswith("MANAGED:"):
                    if not metadata.is_dir() or self._git_metadata_token(metadata) != orig_meta:
                        raise ContentError("Working copy identity changed; inspect before cleanup.")
                elif expected_id[2] is None:
                    raise ContentError("Working copy identity changed; inspect before cleanup.")
            return
        if plan_meta.startswith("EARLY_STUB:"):
            # Early-initializing stub checkout carrying `.git` before `commondir` exists.
            try:
                raw = self._local_metadata_at(root_fd, ".git")
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENXIO):
                    raise
                raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
            except ContentError as exc:
                raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
            if not raw.startswith("gitdir: "):
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            work = root_path / name
            metadata = self._metadata_path(work, raw.removeprefix("gitdir: ").strip())
            expected_admin = plan_meta[len("EARLY_STUB:"):]
            if (
                metadata.parent != self.repo(slug).absolute() / ".git/worktrees"
                or metadata.name != expected_admin
                or self._early_worktree_owner(work, propagate_io_errors=True) != slug
                or not self._is_early_checkout_dir(work, metadata, propagate_io_errors=True)
            ):
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            return
        if plan_meta:
            # Live Git worktree: re-verify bidirectional Git links and metadata token on root_fd.
            try:
                raw = self._local_metadata_at(root_fd, ".git")
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENXIO):
                    raise
                raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
            except ContentError as exc:
                raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
            if not raw.startswith("gitdir: "):
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            work = root_path / name
            metadata = self._metadata_path(work, raw.removeprefix("gitdir: ").strip())
            repo = self.repo(slug).absolute()
            if metadata.parent != repo / ".git/worktrees" or not metadata.is_dir():
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            try:
                common = self._metadata_path(metadata, self._local_metadata(metadata / "commondir"))
                back = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENXIO):
                    raise
                raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
            except ContentError as exc:
                raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
            if common != repo / ".git" or back != work / ".git":
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            if self._git_metadata_token(metadata) != plan_meta:
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            return
        # Unbound or stranded checkout with empty plan_meta: on filesystems without inode
        # generation, never enter recursive deletion without a verified .git pointer to slug.
        if expected_id[2] is None:
            try:
                raw = self._local_metadata_at(root_fd, ".git")
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENXIO):
                    raise
                raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
            except ContentError as exc:
                raise ContentError("Working copy identity changed; inspect before cleanup.") from exc
            if not raw.startswith("gitdir: "):
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            metadata = self._metadata_path(root_path / name, raw.removeprefix("gitdir: ").strip())
            if metadata.parent != self.repo(slug).absolute() / ".git/worktrees":
                raise ContentError("Working copy identity changed; inspect before cleanup.")

    @staticmethod
    def _matches_managed_file_fd(work_fd, filename, meta_token, *, allow_prefix: bool = False) -> bool:
        """Return True iff ``work_fd`` has regular ``filename`` matching ``meta_token``'s nonce."""
        nonce = _managed_nonce(meta_token)
        if not nonce:
            return False
        expected = nonce.encode("ascii")
        try:
            mfd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=work_fd)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENXIO):
                raise
            return False
        try:
            if not stat.S_ISREG(os.fstat(mfd).st_mode):
                return False
            with os.fdopen(mfd, "rb", closefd=False) as stream:
                data = stream.read(129)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, errno.ENXIO):
                raise
            return False
        finally:
            os.close(mfd)
        if allow_prefix:
            return len(data) <= len(expected) and hmac.compare_digest(data, expected[:len(data)])
        return hmac.compare_digest(data, expected)

    @classmethod
    def _matches_managed_marker_fd(cls, work_fd, meta_token) -> bool:
        """Return True iff ``work_fd`` has a regular ``.wiki-hub-workspace`` matching the nonce."""
        return cls._matches_managed_file_fd(work_fd, _MANAGED_MARKER, meta_token)

    @classmethod
    def _assert_no_matching_managed_markers(
        cls,
        dir_fd: int,
        entries: list[str],
        tokens: list[str],
        *,
        symlink_msg: str,
        unreadable_msg: str,
        match_msg: str,
    ) -> None:
        """Reject any final or pending temporary managed-workspace marker matching ``tokens``."""
        if not tokens:
            return
        entry_set = set(entries)
        if _MANAGED_MARKER in entry_set:
            try:
                mst = os.stat(_MANAGED_MARKER, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                mst = None
            except OSError as exc:
                raise ContentError(unreadable_msg) from exc
            if mst is not None and stat.S_ISLNK(mst.st_mode):
                raise ContentError(symlink_msg)
            if mst is not None and stat.S_ISREG(mst.st_mode):
                try:
                    matched = any(cls._matches_managed_file_fd(dir_fd, _MANAGED_MARKER, tok) for tok in tokens)
                except OSError as exc:
                    raise ContentError(unreadable_msg) from exc
                if matched:
                    raise ContentError(match_msg)
        for tok in tokens:
            nonce = _managed_nonce(tok)
            if not nonce:
                continue
            tmp_name = _managed_tmp_name(nonce)
            if tmp_name not in entry_set:
                continue
            try:
                tst = os.stat(tmp_name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ContentError(unreadable_msg) from exc
            if stat.S_ISLNK(tst.st_mode):
                raise ContentError(symlink_msg)
            if stat.S_ISREG(tst.st_mode):
                try:
                    matched_tmp = cls._matches_managed_file_fd(dir_fd, tmp_name, tok, allow_prefix=True)
                except OSError as exc:
                    raise ContentError(unreadable_msg) from exc
                if matched_tmp:
                    raise ContentError(match_msg)

    @contextmanager
    def managed_workspace(self, slug, purpose):
        """Own transient source storage before writing, including across crashes.

        The same ledger lets purge find non-Git previews/converter/merge copies.
        Failed cleanup retains the obligation; no global temporary sweep is safe.
        """
        from . import lifecycle
        from .lifecycle import _dir_identity, _directory

        if purpose not in {"preview", "merge"}:
            raise ContentError("Unknown temporary workspace purpose.")
        work = self.settings.workspace_dir.absolute() / (purpose + "-" + uuid4().hex)
        self._remember_worktree(slug, work, creating_managed=True)
        row = next(row for row in self._owned_worktrees(slug)
                   if row["root"] == str(work.parent) and row["name"] == work.name)

        def drop_tentative():
            with closing(self._worktree_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "DELETE FROM worktrees WHERE root=? AND name=? AND wiki=? AND device=? AND inode=?",
                    (row["root"], row["name"], row["wiki"], row["device"], row["inode"]),
                )
                db.execute(
                    "DELETE FROM worktree_identities "
                    "WHERE root=? AND name=? AND wiki=? AND meta_token='CREATING_MANAGED'",
                    (row["root"], row["name"], row["wiki"]),
                )

        nonce = secrets.token_hex(32)
        pending_token = "PENDING_MANAGED:" + nonce
        managed_token = "MANAGED:" + nonce
        descriptor = _directory(work.parent)
        try:
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) != (row["device"], row["inode"]):
                raise ContentError("Original workspace root changed before creation.")
            try:
                os.mkdir(work.name, mode=0o700, dir_fd=descriptor)
            except FileExistsError:
                # We never created this directory; remove the tentative ledger row so
                # purge cannot treat an unrelated pre-existing directory as a legacy workspace.
                drop_tentative()
                raise
            bound_pending = False
            try:
                work_fd = os.open(work.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                try:
                    # A directory we just created via os.mkdir must be empty; refuse a
                    # concurrent replacement swapped in between mkdir and stat.
                    if os.listdir(work_fd):
                        raise ContentError("Working copy identity changed; inspect before cleanup.")
                    created_id = _dir_identity(work_fd)
                    # Commit PENDING_MANAGED:<nonce> to SQLite BEFORE writing the marker file
                    # so a crash at any point between SQLite and disk remains recoverable.
                    self._bind_worktree_identity(
                        slug,
                        work,
                        workspace=work.parent,
                        replace_existing=True,
                        identity=created_id,
                        meta_token=pending_token,
                    )
                    bound_pending = True
                    self._write_managed_marker_fd(work_fd, nonce)
                finally:
                    os.close(work_fd)
                self._bind_worktree_identity(
                    slug,
                    work,
                    workspace=work.parent,
                    replace_existing=True,
                    identity=created_id,
                    meta_token=managed_token,
                )
            except BaseException:
                if not bound_pending:
                    try:
                        cur = os.stat(work.name, dir_fd=descriptor, follow_symlinks=False)
                        if stat.S_ISDIR(cur.st_mode):
                            os.rmdir(work.name, dir_fd=descriptor)
                    except OSError:
                        pass
                    drop_tentative()
                raise
        finally:
            os.close(descriptor)
        try:
            yield work
        finally:
            # Validate the original root, directory identity, foreign-storage boundaries,
            # and per-instance secret marker directly on the removal fd before unlinking
            # so recycled inodes and nested foreign workspaces fail closed.
            self._owned_worktrees(slug)
            self._assert_no_nested_foreign_storage(slug, [work])
            if lifecycle.safe_remove is lifecycle._DEFAULT_SAFE_REMOVE:
                lifecycle.safe_remove_verified(
                    work.parent,
                    work.name,
                    created_id,
                    require_present=True,
                    on_empty=lambda: self._mark_worktree_empty(
                        slug, str(work.parent), work.name, created_id, prev_meta=managed_token
                    ),
                    verify_fd=lambda fd: self._verify_open_worktree_fd(
                        fd, slug, work.parent, work.name, created_id, managed_token
                    ),
                    deferred_markers=(_MANAGED_MARKER,),
                )
            else:
                lifecycle.safe_remove(work.parent, work.name)
            self._retire_removed_worktree(row, sentinel_mode="delete")

    @staticmethod
    def _local_metadata_at(parent_fd, name):
        """Read bounded local ownership evidence directly from an already-open dir fd."""
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ContentError("Ambiguous legacy worktree ownership; inspect before purging.")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                data = stream.read(16385)
        finally:
            os.close(descriptor)
        if len(data) > 16384:
            raise ContentError("Ambiguous legacy worktree ownership; inspect before purging.")
        return data.decode("utf-8", errors="surrogateescape").rstrip("\n")

    @classmethod
    def _local_metadata(cls, path):
        """Read bounded local ownership evidence without following any symlink."""
        from .lifecycle import _directory

        parent = _directory(path.parent)
        try:
            return cls._local_metadata_at(parent, path.name)
        finally:
            os.close(parent)

    @staticmethod
    def _metadata_path(parent, value):
        # Normalize dot components lexically, never resolve filesystem links.
        return Path(os.path.abspath(parent / value))

    @staticmethod
    def _git_metadata_token(metadata):
        """Fingerprint a Git worktree admin directory per incarnation.

        Uses ``(st_dev, st_ino, fs_gen)`` when ``FS_IOC_GETVERSION`` is available
        (e.g. ext4). On filesystems without inode generation (e.g. tmpfs), falls
        back to immutable directory birth time or the static ``commondir`` file's
        ``(st_ino, st_ctime_ns)`` (written once by ``git worktree add`` and never
        modified by moves/locks/commits) so a recreated admin directory recycling
        the same inode never matches a stale binding.
        """
        from .lifecycle import _dir_generation, _directory, _fd_birthtime_ns

        meta_fd = _directory(metadata)
        try:
            meta_info = os.fstat(meta_fd)
            meta_gen = _dir_generation(meta_fd)
            if meta_gen is not None:
                return f"{meta_info.st_dev}:{meta_info.st_ino}:{meta_gen}"
            meta_btime = _fd_birthtime_ns(meta_fd)
            if meta_btime is not None:
                return f"{meta_info.st_dev}:{meta_info.st_ino}:btime:{meta_btime}"
            try:
                cd_st = os.stat("commondir", dir_fd=meta_fd, follow_symlinks=False)
            except OSError:
                cd_st = None
            if cd_st is not None and stat.S_ISREG(cd_st.st_mode):
                return f"{meta_info.st_dev}:{meta_info.st_ino}:cd:{cd_st.st_ino}:{cd_st.st_ctime_ns}"
            return f"{meta_info.st_dev}:{meta_info.st_ino}:None"
        finally:
            os.close(meta_fd)

    def _legacy_worktree_owner(self, work, *, return_metadata=False, return_details=False):
        """Require both directions of Git's local canonical ownership links.

        Reads ``work/.git`` directly from an ``O_NOFOLLOW | O_DIRECTORY`` fd on ``work``
        so the returned ``(st_dev, st_ino)`` is atomically bound to the verified directory.
        A copied/forged .git pointer alone cannot authorize deleting a directory.
        In particular, never execute Git from an unverified retained copy.
        """
        from .lifecycle import _dir_identity, _directory

        work = Path(work).absolute()
        parent_fd = _directory(work.parent)
        try:
            work_fd = os.open(work.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        try:
            work_id = _dir_identity(work_fd)
            pointer = self._local_metadata_at(work_fd, ".git")
        finally:
            os.close(work_fd)
        if not pointer.startswith("gitdir: "):
            raise ContentError("Ambiguous legacy worktree ownership; inspect before purging.")
        metadata = self._metadata_path(work, pointer[8:])
        try:
            slug, dotgit, worktrees, identifier = metadata.relative_to(self.root.absolute()).parts
        except ValueError:
            raise ContentError("Legacy worktree does not identify a canonical local wiki repository.") from None
        if dotgit != ".git" or worktrees != "worktrees" or not identifier:
            raise ContentError("Legacy worktree does not identify a canonical local wiki repository.")
        repo = self._canonical_repo(slug)
        common = self._metadata_path(metadata, self._local_metadata(metadata / "commondir"))
        backlink = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
        if common != repo / ".git" or backlink != work / ".git":
            raise ContentError("Ambiguous legacy worktree ownership; inspect before purging.")
        if return_details:
            return slug, metadata, work_id
        return (slug, metadata) if return_metadata else slug

    def _is_bidirectional_git_worktree(self, work) -> bool:
        """Return True iff ``work/.git`` points to a live admin dir whose ``gitdir`` points back to ``work/.git``."""
        try:
            pointer = self._local_metadata(work / ".git")
        except (ContentError, FileNotFoundError, OSError):
            return False
        if not pointer.startswith("gitdir: "):
            return False
        metadata = self._metadata_path(work, pointer[8:])
        try:
            if metadata.is_symlink() or not metadata.is_dir() or (metadata / "gitdir").is_symlink():
                return False
            return self._metadata_path(metadata, self._local_metadata(metadata / "gitdir")) == work / ".git"
        except (ContentError, FileNotFoundError, OSError):
            return False

    def _stranded_worktree_owner(self, work):
        """Return ``(slug, work_id)`` only for a bound ledger-owned checkout whose admin dir is absent.

        Fails closed (returns ``None``) for pre-upgrade unbound checkouts so a copied
        one-way ``.git`` pointer can never authorize deleting an unrelated directory.
        Reads ``.git`` directly from ``work_fd`` so ``work_id`` is atomically tied to it.
        """
        from .lifecycle import _dir_identity, _directory, _identity_matches

        work = Path(work).absolute()
        try:
            root, device, inode = self._workspace_identity(work.parent)
            if work.parent != Path(root):
                return None
            parent_fd = _directory(Path(root))
        except (ContentError, FileNotFoundError, OSError):
            return None
        try:
            try:
                work_fd = os.open(work.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            except OSError:
                return None
        finally:
            os.close(parent_fd)
        try:
            work_id = _dir_identity(work_fd)
            try:
                pointer = self._local_metadata_at(work_fd, ".git")
            except (ContentError, FileNotFoundError, OSError):
                return None
        finally:
            os.close(work_fd)
        if not pointer.startswith("gitdir: "):
            return None
        metadata = self._metadata_path(work, pointer[8:])
        try:
            target_slug, dotgit, worktrees, identifier = metadata.relative_to(self.root.absolute()).parts
        except ValueError:
            return None
        if dotgit != ".git" or worktrees != "worktrees" or not identifier:
            return None
        if metadata.is_symlink():
            return None
        if metadata.exists():
            # A live bidirectionally-linked checkout (whose admin gitdir still points back to
            # work/.git) is NOT stranded and must go through _legacy_worktree_owner().
            # If the admin directory name was reused by another checkout (gitdir points
            # elsewhere), this bound checkout IS still stranded.
            try:
                if (
                    metadata.is_dir()
                    and not (metadata / "gitdir").is_symlink()
                    and self._metadata_path(metadata, self._local_metadata(metadata / "gitdir")) == work / ".git"
                ):
                    return None
            except (ContentError, FileNotFoundError, OSError):
                return None
        with closing(self._worktree_db()) as db:
            ident_rows = db.execute(
                "SELECT root,name,work_device,work_inode,work_gen "
                "FROM worktree_identities "
                "WHERE wiki=? AND root != '' AND work_device=? AND work_inode=? "
                "AND meta_token NOT LIKE 'EMPTY_ONLY%' "
                "AND meta_token NOT LIKE 'MANAGED:%' "
                "AND meta_token NOT LIKE 'PENDING_MANAGED:%'",
                (target_slug, work_id[0], work_id[1]),
            ).fetchall()
        for ident in ident_rows:
            if not _identity_matches(work_id, (ident["work_device"], ident["work_inode"], ident["work_gen"])):
                continue
            has_gen = work_id[2] is not None and ident["work_gen"] is not None
            return target_slug, work_id, has_gen
        return None

    def inventory_worktrees(self, slug, job_ids=()):
        """Backfill trustworthy legacy evidence before any ownership is removed.

        Git paths are evidence to verify, never arbitrary deletion targets. Only
        current storage and identity-bound ledger roots can authorize paths.
        Copied links and unknown rollback/undo directories fail closed.
        Catalog job identifiers also cover interrupted pre-Git job directories.
        """
        rows, _, _ = self._collect_inventory(slug, job_ids)
        return rows

    def _collect_inventory(self, slug, job_ids=()):
        from .lifecycle import (
            _dir_identity,
            _directory,
            _entry_birthtime_ns,
            _identity_matches,
            _open_writable_dir,
            safe_children,
        )

        job_ids = tuple(job_ids)
        observed_live: set[tuple[str, str]] = set()

        def match_live_identity(parent_fd, name, workspace_str, candidates):
            try:
                st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError:
                return None
            if not stat.S_ISDIR(st.st_mode):
                return None
            shortlist = [
                r for r in candidates
                if (r["work_device"], r["work_inode"]) == (st.st_dev, st.st_ino)
            ]
            if not shortlist:
                return None
            orig_mode = stat.S_IMODE(st.st_mode)
            try:
                wfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            except PermissionError:
                # Repair mode-000 directories only when (st_dev, st_ino, fs_gen) or a
                # verified MANAGED:<nonce> marker proves identity; restore exact mode
                # bits on mismatch or when the match belongs to another wiki.
                for r in shortlist:
                    if r["work_gen"] is None:
                        if r["wiki"] != slug:
                            # Preserve ambiguous foreign match on non-generation FS (e.g. tmpfs)
                            # without modifying permissions so catalog backfill cannot adopt it.
                            return r["wiki"], (st.st_dev, st.st_ino, None), r["meta_token"]
                        if _is_managed_token(r["meta_token"]):
                            req = (r["work_device"], r["work_inode"], None)
                            try:
                                wfd = _open_writable_dir(parent_fd, name, require_id=req)
                            except (ContentError, OSError):
                                continue
                            try:
                                if self._matches_managed_marker_fd(wfd, r["meta_token"]):
                                    return r["wiki"], _dir_identity(wfd), "MANAGED:" + _managed_nonce(r["meta_token"])
                                if r["meta_token"].startswith("PENDING_MANAGED:"):
                                    entries = os.listdir(wfd)
                                    tmp_name = _managed_tmp_name(_managed_nonce(r["meta_token"]))
                                    if not entries or (
                                        entries == [tmp_name]
                                        and stat.S_ISREG(os.stat(tmp_name, dir_fd=wfd, follow_symlinks=False).st_mode)
                                    ):
                                        return r["wiki"], _dir_identity(wfd), r["meta_token"]
                                raise ContentError(
                                    "Working copy identity cannot be verified without inode generation; "
                                    "inspect before purging."
                                )
                            except BaseException:
                                try:
                                    os.fchmod(wfd, orig_mode)
                                except OSError:
                                    pass
                                raise
                            finally:
                                os.close(wfd)
                        raise ContentError(
                            "Working copy identity cannot be verified without inode generation; "
                            "inspect before purging."
                        ) from None
                    req = (r["work_device"], r["work_inode"], r["work_gen"])
                    try:
                        wfd = _open_writable_dir(parent_fd, name, require_id=req)
                    except (ContentError, OSError):
                        continue
                    try:
                        cand_id = _dir_identity(wfd)
                        if r["wiki"] != slug:
                            os.fchmod(wfd, orig_mode)
                            return r["wiki"], cand_id, r["meta_token"]
                        if _is_empty_only(r["meta_token"]):
                            raise ContentError("Working copy was relocated; inspect before purging.")
                        if _is_managed_token(r["meta_token"]):
                            if self._matches_managed_marker_fd(wfd, r["meta_token"]):
                                return r["wiki"], cand_id, "MANAGED:" + _managed_nonce(r["meta_token"])
                            if (
                                r["meta_token"].startswith("PENDING_MANAGED:")
                                and _MANAGED_MARKER not in os.listdir(wfd)
                            ):
                                return r["wiki"], cand_id, r["meta_token"]
                            raise ContentError("Working copy identity changed; inspect before purging.")
                        return r["wiki"], cand_id, r["meta_token"]
                    except BaseException:
                        try:
                            os.fchmod(wfd, orig_mode)
                        except OSError:
                            pass
                        raise
                    finally:
                        os.close(wfd)
                return None
            except OSError:
                return None
            try:
                cand_id = _dir_identity(wfd)
                for r in shortlist:
                    if cand_id[:2] != (r["work_device"], r["work_inode"]):
                        continue
                    if cand_id[2] is None or r["work_gen"] is None:
                        # Without both filesystem inode generations, inode equality alone
                        # cannot distinguish a relocated checkout from a recycled inode.
                        # Preserve foreign matches in `other_owned` to veto catalog adoption;
                        # allow own-wiki managed workspaces only via their 256-bit secret marker.
                        if r["wiki"] != slug:
                            return r["wiki"], cand_id, r["meta_token"]
                        if _is_managed_token(r["meta_token"]):
                            repaired = (orig_mode & 0o500) != 0o500
                            if repaired:
                                os.fchmod(wfd, orig_mode | 0o700)
                            try:
                                if self._matches_managed_marker_fd(wfd, r["meta_token"]):
                                    return r["wiki"], cand_id, "MANAGED:" + _managed_nonce(r["meta_token"])
                            except BaseException:
                                if repaired:
                                    try:
                                        os.fchmod(wfd, orig_mode)
                                    except OSError:
                                        pass
                                raise
                            if repaired:
                                os.fchmod(wfd, orig_mode)
                        if (r["root"], r["name"]) == (workspace_str, name) and (workspace_str, name) in owned_keys:
                            return None
                        raise ContentError(
                            "Working copy identity cannot be verified without inode generation; "
                            "inspect before purging."
                        )
                    if cand_id[2] != r["work_gen"]:
                        continue
                    if r["wiki"] == slug and _is_empty_only(r["meta_token"]):
                        raise ContentError("Working copy was relocated; inspect before purging.")
                    # Mode-0400 directories open with O_RDONLY without execute/search
                    # permission, blocking .git/marker reads; repair owner rwx once verified.
                    repaired = r["wiki"] == slug and (orig_mode & 0o500) != 0o500
                    if repaired:
                        os.fchmod(wfd, orig_mode | 0o700)
                    if r["wiki"] == slug and _is_managed_token(r["meta_token"]):
                        try:
                            if self._matches_managed_marker_fd(wfd, r["meta_token"]):
                                return r["wiki"], cand_id, "MANAGED:" + _managed_nonce(r["meta_token"])
                            if r["meta_token"].startswith("PENDING_MANAGED:") and _MANAGED_MARKER not in os.listdir(
                                wfd
                            ):
                                return r["wiki"], cand_id, r["meta_token"]
                            raise ContentError("Working copy identity changed; inspect before purging.")
                        except BaseException:
                            if repaired:
                                try:
                                    os.fchmod(wfd, orig_mode)
                                except OSError:
                                    pass
                            raise
                    return r["wiki"], cand_id, r["meta_token"]
            finally:
                os.close(wfd)
            return None

        def dir_id_if_empty_dir(path, *, allowed_markers=()):
            if path.is_symlink() or not path.is_dir():
                return None
            parent_fd = _directory(path.parent)
            try:
                try:
                    fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                except OSError:
                    return None
                try:
                    entries = os.listdir(fd)
                    if entries:
                        if not allowed_markers or any(e not in allowed_markers for e in entries):
                            return None
                        for entry in entries:
                            try:
                                if not stat.S_ISREG(os.stat(entry, dir_fd=fd, follow_symlinks=False).st_mode):
                                    return None
                            except OSError:
                                return None
                    return _dir_identity(fd)
                finally:
                    os.close(fd)
            finally:
                os.close(parent_fd)

        owned = self._owned_worktrees(slug)  # Validate original roots before considering new storage.
        owned_keys = {(row["root"], row["name"]) for row in owned}
        identities = self._worktree_identities(slug)
        phase_done = self._purge_phase_done(slug)
        root = self.settings.workspace_dir.absolute()
        roots = {root, *(Path(row["root"]) for row in owned)}
        self._workspace_identity()  # Refuse symlinked current storage even when the ledger names older roots.
        # Snapshot all live positive checkout identities across wikis directly from
        # worktree_identities (even if a rolled-back older binary removed a worktrees row)
        # and other validated workspace roots before inspecting Git registrations.
        with closing(self._worktree_db()) as db:
            live_ident_rows = db.execute(
                "SELECT wiki,root,name,work_device,work_inode,work_gen,meta_token "
                "FROM worktree_identities "
                "WHERE root != '' AND work_device >= 0"
            ).fetchall()
            foreign_stub_ident_rows = db.execute(
                "SELECT wiki,root,name,work_device,app_seal "
                "FROM worktree_identities "
                "WHERE wiki != ? AND work_device IN (-5, -8)",
                (slug,),
            ).fetchall()
            extra_root_rows = db.execute(
                "SELECT DISTINCT root FROM worktrees "
                "UNION SELECT DISTINCT root FROM app_worktrees "
                "UNION SELECT DISTINCT root FROM worktree_identities WHERE root != ''"
            ).fetchall()
            active_worktree_roots = {
                Path(r["root"]) for r in db.execute("SELECT DISTINCT root FROM worktrees").fetchall()
            }
            other_app_rows = db.execute(
                "SELECT root,name,work_dev,work_ino,gitfile_ctime_ns FROM app_worktrees WHERE wiki != ?",
                (slug,),
            ).fetchall()
        live_idents = list(live_ident_rows)
        for r in foreign_stub_ident_rows:
            ew = self._parse_empty_work_identity(r["app_seal"])
            if ew is None:
                continue
            ew_root, ew_name = r["root"], r["name"]
            if r["work_device"] == -8:
                snap = r["app_seal"] or ""
                if snap.startswith("{"):
                    try:
                        snap_obj = json.loads(snap)
                    except (TypeError, ValueError):
                        snap_obj = None
                    if isinstance(snap_obj, dict):
                        ew_root = str(snap_obj.get("root") or "")
                        ew_name = str(snap_obj.get("work_name") or "")
            live_idents.append(
                {
                    "wiki": r["wiki"],
                    "root": ew_root,
                    "name": ew_name,
                    "work_device": ew[0],
                    "work_inode": ew[1],
                    "work_gen": ew[2],
                    "meta_token": "",
                }
            )
        other_app_paths = {(r["root"], r["name"]) for r in other_app_rows}
        other_app_seals: dict[tuple[int, int], int] = {}
        for r in other_app_rows:
            if r["work_dev"] is not None:
                key_ino = (r["work_dev"], r["work_ino"])
                prev_ct = other_app_seals.get(key_ino)
                if prev_ct is None or r["gitfile_ctime_ns"] > prev_ct:
                    other_app_seals[key_ino] = r["gitfile_ctime_ns"]

        def matches_other_app_seal(workspace_path, entry_name, entry_st):
            if (str(workspace_path), entry_name) in other_app_paths:
                return True
            if entry_st is None or not stat.S_ISDIR(entry_st.st_mode):
                return False
            seal_ct = other_app_seals.get((entry_st.st_dev, entry_st.st_ino))
            if seal_ct is None:
                return False
            pfd = _directory(workspace_path)
            try:
                btime = _entry_birthtime_ns(pfd, entry_name)
            finally:
                os.close(pfd)
            return btime is None or btime <= seal_ct
        extra_roots = sorted(
            {Path(r["root"]) for r in extra_root_rows if Path(r["root"]) not in roots}
        )
        active_other_roots = active_worktree_roots - roots
        repo = self.repo(slug).absolute()
        unsealed_app_by_name: dict[str, list[Path]] = {}
        if not phase_done and repo.name in safe_children(self.root):
            for app_row in self._app_owned_worktrees(slug):
                if app_row["work_dev"] is None:
                    unsealed_app_by_name.setdefault(app_row["name"], []).append(Path(app_row["root"]))
        # Enforce every retained (-1, -1) purge/cleaned sentinel across both current and
        # former workspace roots even after worktrees rows have been removed and phase_done is set.
        for (sentinel_root, sentinel_name), bound in identities.items():
            if bound[:2] != (-1, -1):
                continue
            sentinel_root_path = Path(sentinel_root)
            if not sentinel_root_path.exists() and not sentinel_root_path.is_symlink():
                continue
            parent_fd = _directory(sentinel_root_path)
            try:
                try:
                    info = os.stat(sentinel_name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
            finally:
                os.close(parent_fd)
            if bound[3] == "CLEANED":
                # A cleaned job path may only be re-adopted if a rolled-back older binary
                # legitimately recreated a bidirectional Git checkout there, OR if a reused
                # job name stopped early after creating an empty verified early-stub dir;
                # reject any non-directory or unrelated non-Git replacement.
                candidate = sentinel_root_path / sentinel_name
                if stat.S_ISDIR(info.st_mode):
                    cand_children = safe_children(candidate)
                    if ".git" in cand_children:
                        continue
                    if (
                        not cand_children
                        and not phase_done
                        and repo.name in safe_children(self.root)
                        and sentinel_root_path in unsealed_app_by_name.get(sentinel_name, ())
                    ):
                        matched_early = False
                        for adm in safe_children(repo / ".git/worktrees"):
                            adm_meta = repo / ".git/worktrees" / adm
                            sm = self._match_early_initializing_stub(adm_meta, unsealed_app_by_name)
                            if sm == (sentinel_root_path, sentinel_name) and self._is_early_checkout_dir(
                                candidate, adm_meta
                            ):
                                matched_early = True
                                break
                        if matched_early:
                            continue
            raise ContentError("Working copy identity changed; inspect before purging.")
        admitted_empty_work: set[tuple[str, str]] = set()
        if not phase_done and repo.name in safe_children(self.root):
            self._canonical_repo(slug)
            for name in safe_children(repo / ".git/worktrees"):
                metadata = repo / ".git/worktrees" / name
                if self._has_committed_admin_intent(name, identities, slug):
                    pruning_match = self._match_pruning_stub(
                        name, metadata, identities, slug, propagate_io_errors=True
                    )
                    if pruning_match is None:
                        raise ContentError("Working copy identity changed; inspect before purging.")
                    kind, stub_root, work_name, _admin_id = pruning_match
                    if kind != "PURGING_ADMIN" and stub_root is not None:
                        candidate = stub_root / work_name
                        if candidate.exists() or candidate.is_symlink():
                            if (
                                kind == "PRUNING_STUB"
                                and self._match_empty_work_intent(
                                    candidate,
                                    slug,
                                    identities,
                                    admin_name=name,
                                    allow_early_git=metadata,
                                    propagate_io_errors=True,
                                )
                                is not None
                            ):
                                admitted_empty_work.add((str(stub_root), work_name))
                                observed_live.add((str(stub_root), work_name))
                                self._remember_worktree(slug, candidate, workspace=stub_root)
                            else:
                                raise ContentError("Working copy identity changed; inspect before purging.")
                    continue
                stub_match = self._match_early_initializing_stub(metadata, unsealed_app_by_name)
                if stub_match is not None:
                    stub_root, work_name = stub_match
                    candidate = stub_root / work_name
                    bound_stub = identities.get((str(stub_root), work_name))
                    if candidate.exists() or candidate.is_symlink():
                        observed_live.add((str(stub_root), work_name))
                        if (
                            (bound_stub is not None and _is_pruning_stub(bound_stub[3]))
                            or not self._is_early_checkout_dir(candidate, metadata)
                        ):
                            raise ContentError("Ambiguous early worktree directory; inspect before purging.")
                    self._remember_worktree(slug, candidate, workspace=stub_root)
                    continue
                common = self._metadata_path(metadata, self._local_metadata(metadata / "commondir"))
                link = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
                if common != repo / ".git" or link.name != ".git":
                    raise ContentError("Legacy worktree ownership or original workspace root is ambiguous.")
                work = link.parent
                bound = identities.get((str(work.parent), work.name))
                # A (-1, -1) purge sentinel marks a path already purged/observed absent during an
                # in-progress purge: refuse any reappearance (even with a copied .git pointer)
                # and skip if still absent (including across older workspace roots).
                if bound is not None and bound[:2] == (-1, -1) and bound[3] != "CLEANED":
                    if work.exists() or work.is_symlink():
                        raise ContentError("Working copy identity changed; inspect before purging.")
                    continue
                if work.parent not in roots:
                    # Allow a healthy identity-bound `git worktree move` from an active tracked
                    # checkout into another validated workspace root recorded in `worktrees`
                    # (e.g. another wiki's root), while still refusing legacy/unbound roots.
                    if work.parent not in active_other_roots or not work.exists() or work.is_symlink():
                        raise ContentError("Legacy worktree ownership or original workspace root is ambiguous.")
                    self._workspace_identity(work.parent)
                    reg_meta_token = self._git_metadata_token(metadata)
                    matching_bound = [
                        b for (b_root, b_name), b in identities.items()
                        if (b_root, b_name) in owned_keys
                        and (b_root, b_name) != (str(work.parent), work.name)
                        and b[0] >= 0
                        and not _is_empty_only(b[3])
                        and reg_meta_token
                        and b[3] == reg_meta_token
                    ]
                    if not matching_bound:
                        raise ContentError("Legacy worktree ownership or original workspace root is ambiguous.")
                    if bound is None:
                        bound = matching_bound[0]
                work_id = None
                meta_token = ""
                if work.exists() or work.is_symlink():
                    observed_live.add((str(work.parent), work.name))
                    # Allow retrying a purge interrupted right before final rmdir after
                    # emptying the checkout (either before or after deferred marker unlink).
                    is_empty_only = bound is not None and _is_empty_only(bound[3])
                    empty_id = dir_id_if_empty_dir(
                        work, allowed_markers=_deferred_markers_for_meta(bound[3]) if is_empty_only else ()
                    )
                    empty_bound = empty_id is not None and bound is not None and _identity_matches(empty_id, bound[:3])
                    if is_empty_only:
                        if not empty_bound:
                            raise ContentError("Working copy identity changed; inspect before purging.")
                    elif not empty_bound:
                        repaired_fd = None
                        orig_mode = None
                        if bound is not None and bound[:2] >= (0, 0):
                            parent_fd = _directory(work.parent)
                            try:
                                try:
                                    st = os.stat(work.name, dir_fd=parent_fd, follow_symlinks=False)
                                except FileNotFoundError:
                                    st = None
                                if (
                                    st is not None
                                    and stat.S_ISDIR(st.st_mode)
                                    and (st.st_mode & 0o500) != 0o500
                                    and (st.st_dev, st.st_ino) == bound[:2]
                                ):
                                    orig_mode = stat.S_IMODE(st.st_mode)
                                    repaired_fd = _open_writable_dir(parent_fd, work.name, require_id=bound[:3])
                            finally:
                                os.close(parent_fd)
                        try:
                            owner, verified_meta, work_id = self._legacy_worktree_owner(work, return_details=True)
                            if owner != slug:
                                raise ContentError("Legacy worktree belongs to another wiki.")
                            meta_token = self._git_metadata_token(verified_meta)
                            self._check_git_worktree_identity(
                                slug, work, work_id, meta_token, identities=identities, metadata=verified_meta
                            )
                        except BaseException:
                            if repaired_fd is not None and orig_mode is not None:
                                os.fchmod(repaired_fd, orig_mode)
                            raise
                        finally:
                            if repaired_fd is not None:
                                os.close(repaired_fd)
                if work.exists() or work.is_symlink():
                    self._remember_worktree(slug, work, workspace=work.parent)
                    if work_id is not None:
                        self._bind_worktree_identity(
                            slug, work, workspace=work.parent, identity=work_id, meta_token=meta_token
                        )
        # Find copies not listed by `git worktree list`, without name-based deletion.
        # Track checkouts owned by other wikis in memory so catalog job IDs can never
        # claim them, without backfilling other wikis' operator checkouts into the ledger.
        other_owned: set[tuple[Path, str]] = set()
        managed_idents = [
            r for r in live_idents if _is_managed_token(r["meta_token"]) or _is_empty_only(r["meta_token"])
        ]
        for workspace in sorted(roots):
            for name in safe_children(workspace):
                observed_live.add((str(workspace), name))
                if (str(workspace), name) in admitted_empty_work:
                    continue
                bound = identities.get((str(workspace), name))
                if bound is not None and (
                    (bound[:2] == (-1, -1) and bound[3] != "CLEANED") or _is_pruning_stub(bound[3])
                ):
                    raise ContentError("Working copy identity changed; inspect before purging.")
                work = workspace / name
                if bound is not None and _is_empty_only(bound[3]):
                    empty_id = dir_id_if_empty_dir(work, allowed_markers=_deferred_markers_for_meta(bound[3]))
                    if empty_id is None or not _identity_matches(empty_id, bound[:3]):
                        raise ContentError("Working copy identity changed; inspect before purging.")
                    self._remember_worktree(slug, work, workspace=workspace)
                    continue
                if bound is not None and bound[3] == "CREATING_MANAGED":
                    if dir_id_if_empty_dir(work) is None:
                        raise ContentError("Working copy identity changed; inspect before purging.")
                    self._remember_worktree(slug, work, workspace=workspace)
                    continue
                linked = work.is_symlink()
                is_dir = not linked and work.is_dir()
                work_children = None
                if is_dir:
                    try:
                        work_st = work.lstat()
                    except OSError:
                        work_st = None
                    if work_st is not None and (stat.S_IMODE(work_st.st_mode) & 0o500) != 0o500:
                        if live_idents:
                            parent_fd = _directory(workspace)
                            try:
                                matched = match_live_identity(parent_fd, name, str(workspace), live_idents)
                            finally:
                                os.close(parent_fd)
                            if matched is not None:
                                matched_owner, cand_id, matched_token = matched
                                if matched_owner == slug:
                                    work_children = safe_children(work)
                                    if ".git" not in work_children or _is_managed_token(matched_token):
                                        self._remember_worktree(slug, work, workspace=workspace)
                                        self._bind_worktree_identity(
                                            slug,
                                            work,
                                            workspace=workspace,
                                            identity=cand_id,
                                            meta_token=matched_token if _is_managed_token(matched_token) else "",
                                        )
                                        continue
                                else:
                                    other_owned.add((workspace, name))
                                    continue
                        if matches_other_app_seal(workspace, name, work_st):
                            other_owned.add((workspace, name))
                            continue
                    if work_children is None:
                        work_children = safe_children(work)
                if is_dir and ".git" in work_children and managed_idents and (
                    bound is None or not _is_managed_token(bound[3])
                ):
                    # A relocated managed_workspace() preview/merge carrying an untracked
                    # `.git` file in the primary workspace root still proves its identity
                    # via its 256-bit secret marker; check managed_idents before Git parsing.
                    parent_fd = _directory(workspace)
                    try:
                        matched = match_live_identity(parent_fd, name, str(workspace), managed_idents)
                    finally:
                        os.close(parent_fd)
                    if matched is not None:
                        matched_owner, cand_id, matched_token = matched
                        if matched_owner == slug:
                            self._remember_worktree(slug, work, workspace=workspace)
                            self._bind_worktree_identity(
                                slug,
                                work,
                                workspace=workspace,
                                identity=cand_id,
                                meta_token=matched_token,
                            )
                        else:
                            other_owned.add((workspace, name))
                        continue
                if is_dir and ".git" in work_children and not (bound is not None and _is_managed_token(bound[3])):
                    stranded = self._stranded_worktree_owner(work)
                    if stranded is not None:
                        stranded_slug, stranded_id, stranded_has_gen = stranded
                        if stranded_slug == slug:
                            if not stranded_has_gen:
                                raise ContentError(
                                    "Working copy identity cannot be verified without inode generation; "
                                    "inspect before purging."
                                )
                            self._remember_worktree(slug, work, workspace=workspace)
                            self._bind_worktree_identity(slug, work, workspace=workspace, identity=stranded_id)
                        else:
                            other_owned.add((workspace, name))
                        continue
                    try:
                        owner, verified_meta, work_id = self._legacy_worktree_owner(work, return_details=True)
                    except FileNotFoundError:
                        owner = self._early_worktree_owner(work)
                        if owner is None:
                            if matches_other_app_seal(workspace, name, work_st):
                                other_owned.add((workspace, name))
                                continue
                            raise
                        if owner == slug:
                            self._remember_worktree(owner, work, workspace=workspace)
                        else:
                            other_owned.add((workspace, name))
                        continue
                    if owner == slug:
                        meta_token = self._git_metadata_token(verified_meta)
                        self._check_git_worktree_identity(
                            owner, work, work_id, meta_token, identities=identities, metadata=verified_meta
                        )
                        self._remember_worktree(owner, work, workspace=workspace)
                        self._bind_worktree_identity(
                            owner, work, workspace=workspace, identity=work_id, meta_token=meta_token
                        )
                    else:
                        other_owned.add((workspace, name))
                elif is_dir:
                    matched = None
                    if live_idents:
                        parent_fd = _directory(workspace)
                        try:
                            matched = match_live_identity(parent_fd, name, str(workspace), live_idents)
                        finally:
                            os.close(parent_fd)
                    if matched is not None:
                        matched_owner, cand_id, matched_token = matched
                        if matched_owner == slug:
                            self._remember_worktree(slug, work, workspace=workspace)
                            self._bind_worktree_identity(
                                slug,
                                work,
                                workspace=workspace,
                                identity=cand_id,
                                meta_token=matched_token if _is_managed_token(matched_token) else "",
                            )
                        else:
                            other_owned.add((workspace, name))
                    elif matches_other_app_seal(workspace, name, work_st):
                        other_owned.add((workspace, name))
                    elif name.startswith(("rollback-", "undo-")):
                        with closing(self._worktree_db()) as db:
                            known = db.execute("SELECT 1 FROM worktrees WHERE root=? AND name=?",
                                               (str(workspace), name)).fetchone()
                        if not known:
                            raise ContentError("Ambiguous legacy worktree ownership; inspect before purging.")
                elif (str(workspace), name) in other_app_paths:
                    other_owned.add((workspace, name))
                elif name.startswith(("rollback-", "undo-")):
                    # A name can require recovery, but never authorize deletion.
                    # This includes unowned links, which we must not traverse.
                    with closing(self._worktree_db()) as db:
                        known = db.execute("SELECT 1 FROM worktrees WHERE root=? AND name=?",
                                           (str(workspace), name)).fetchone()
                    if not known:
                        raise ContentError("Ambiguous legacy worktree ownership; inspect before purging.")
        # Also scan other recorded workspace roots (e.g. roots recorded only for another
        # wiki) for any directory matching a live bound identity of `slug` (including
        # unreadable mode-000 directories) so a moved stranded checkout is never missed.
        slug_live_idents = [r for r in live_idents if r["wiki"] == slug]
        slug_managed_idents = [
            r for r in slug_live_idents if _is_managed_token(r["meta_token"]) or _is_empty_only(r["meta_token"])
        ]
        has_extra_empty_or_creating = any(
            _is_empty_only(b[3]) or b[3] == "CREATING_MANAGED" for b in identities.values()
        )
        if (slug_live_idents or has_extra_empty_or_creating) and extra_roots:
            for extra_ws in extra_roots:
                if not extra_ws.exists() or extra_ws.is_symlink() or not extra_ws.is_dir():
                    continue
                try:
                    extra_parent_fd = _directory(extra_ws)
                except (ContentError, FileNotFoundError):
                    continue
                try:
                    for name in safe_children(extra_ws):
                        work = extra_ws / name
                        extra_bound = identities.get((str(extra_ws), name))
                        if extra_bound is not None and _is_empty_only(extra_bound[3]):
                            empty_id = dir_id_if_empty_dir(
                                work, allowed_markers=_deferred_markers_for_meta(extra_bound[3])
                            )
                            if empty_id is None or not _identity_matches(empty_id, extra_bound[:3]):
                                raise ContentError("Working copy identity changed; inspect before purging.")
                            observed_live.add((str(extra_ws), name))
                            self._remember_worktree(slug, work, workspace=extra_ws)
                            continue
                        if extra_bound is not None and extra_bound[3] == "CREATING_MANAGED":
                            if dir_id_if_empty_dir(work) is None:
                                raise ContentError("Working copy identity changed; inspect before purging.")
                            observed_live.add((str(extra_ws), name))
                            self._remember_worktree(slug, work, workspace=extra_ws)
                            continue
                        if not work.is_symlink() and work.is_dir():
                            try:
                                work_st = work.lstat()
                            except OSError:
                                continue
                            orig_mode = stat.S_IMODE(work_st.st_mode)
                            searchable = (orig_mode & 0o500) == 0o500
                            if searchable and ".git" in safe_children(work):
                                stranded = self._stranded_worktree_owner(work)
                                if stranded is not None:
                                    if stranded[0] == slug:
                                        if not stranded[2]:
                                            raise ContentError(
                                                "Working copy identity cannot be verified without inode generation; "
                                                "inspect before purging."
                                            )
                                        observed_live.add((str(extra_ws), name))
                                        self._remember_worktree(slug, work, workspace=extra_ws)
                                        self._bind_worktree_identity(
                                            slug, work, workspace=extra_ws, identity=stranded[1]
                                        )
                                    continue
                                # Skip live bidirectional Git worktrees (e.g. another store's
                                # checkout or a healthy cross-root move already inventoried),
                                # but still match slug_live_idents when `.git` is corrupted/empty
                                # so a moved bound Git checkout cannot be missed before WORKTREES_PURGED.
                                if (str(extra_ws), name) in observed_live or self._is_bidirectional_git_worktree(work):
                                    extra_candidates = slug_managed_idents
                                else:
                                    extra_candidates = slug_live_idents
                            else:
                                extra_candidates = slug_live_idents
                            matched = (
                                match_live_identity(extra_parent_fd, name, str(extra_ws), extra_candidates)
                                if extra_candidates
                                else None
                            )
                            if matched is not None:
                                _, cand_id, matched_token = matched
                                if not _is_managed_token(matched_token) and ".git" in safe_children(work):
                                    stranded = self._stranded_worktree_owner(work)
                                    if stranded is None or stranded[0] != slug or not stranded[2]:
                                        if not searchable:
                                            work.chmod(orig_mode)
                                        if stranded is not None and stranded[0] == slug and not stranded[2]:
                                            raise ContentError(
                                                "Working copy identity cannot be verified without inode generation; "
                                                "inspect before purging."
                                            )
                                        if not self._is_bidirectional_git_worktree(work):
                                            raise ContentError(
                                                "Working copy has invalid Git metadata; inspect before purging."
                                            )
                                        continue
                                observed_live.add((str(extra_ws), name))
                                self._remember_worktree(slug, work, workspace=extra_ws)
                                self._bind_worktree_identity(
                                    slug,
                                    work,
                                    workspace=extra_ws,
                                    identity=cand_id,
                                    meta_token=matched_token if _is_managed_token(matched_token) else "",
                                )
                finally:
                    os.close(extra_parent_fd)
        if job_ids:
            # Validate ALL catalog job_ids and check cross-wiki ownership BEFORE mutating
            # SQLite or disk, then commit every new catalog worktrees row together with its
            # PENDING_MANAGED identity in one atomic transaction so an interruption or later
            # invalid ID can never strand a valid catalog directory or leave partial commits.
            validate_slug(slug)
            root_str, root_dev, root_ino = self._workspace_identity(root)
            catalog_names = []
            for identifier in job_ids:
                if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
                    raise ContentError("Invalid retained job identifier; inspect before purging.")
                for name in (identifier, "drive-" + identifier):
                    if (root, name) in other_owned:
                        raise ContentError("Original worktree ownership belongs to another wiki.")
                    if name not in catalog_names:
                        catalog_names.append(name)
            known_before_catalog = {r["name"] for r in self._owned_worktrees(slug)} | {
                n for _, n in self._worktree_identities(slug) if not n.startswith(".")
            }
            relocated_admin_targets = {}
            if not phase_done and repo.name in safe_children(self.root):
                for admin_name in safe_children(repo / ".git/worktrees"):
                    metadata = repo / ".git/worktrees" / admin_name
                    try:
                        link = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
                    except (ContentError, FileNotFoundError, OSError):
                        continue
                    relocated_admin_targets[admin_name] = link.parent
            pending_binds = []
            absent_catalog = []
            for name in catalog_names:
                work = root / name
                sibling = name[6:] if name.startswith("drive-") else "drive-" + name
                if name not in known_before_catalog and not work.exists() and not work.is_symlink():
                    absent_catalog.append(name)
                    continue
                if (
                    name not in known_before_catalog
                    and (not sibling or sibling not in known_before_catalog)
                    and not work.is_symlink()
                    and work.is_dir()
                ):
                    try:
                        children = safe_children(work)
                    except OSError:
                        children = None
                    pattern = re.compile(re.escape(name) + r"[0-9]*")
                    relocated = any(
                        pattern.fullmatch(admin) and target != work
                        for admin, target in relocated_admin_targets.items()
                    )
                    if children is not None and ".git" not in children and not relocated:
                        if _MANAGED_MARKER in children:
                            raise ContentError("Working copy identity changed; inspect before purging.")
                        parent_fd = _directory(root)
                        try:
                            wfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                            try:
                                work_id = _dir_identity(wfd)
                            finally:
                                os.close(wfd)
                        finally:
                            os.close(parent_fd)
                        nonce = secrets.token_hex(32)
                        pending_binds.append((name, work, work_id, nonce))
            if pending_binds:
                pending_paths = [work for _, work, _, _ in pending_binds]
                self._assert_no_nested_foreign_storage(
                    slug, pending_paths, other_owned=other_owned, unproven_targets=pending_paths
                )
            with closing(self._worktree_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                foreign_detached_paths = self._detached_intent_paths(db, exclude_wiki=slug)
                for name in catalog_names:
                    existing_ident = identities.get((root_str, name))
                    if (
                        existing_ident is not None
                        and existing_ident[:2] == (-1, -1)
                        and existing_ident[3] == "CLEANED"
                        and (root_str, name) not in owned_keys
                        and not (root / name).exists()
                        and not (root / name).is_symlink()
                    ):
                        continue
                    old = db.execute("SELECT wiki,device,inode FROM worktrees WHERE root=? AND name=?",
                                     (root_str, name)).fetchone()
                    if old and tuple(old) != (slug, root_dev, root_ino):
                        raise ContentError(
                            "Original worktree ownership or workspace root changed; inspect before cleanup."
                        )
                    old_app = db.execute("SELECT wiki,device,inode FROM app_worktrees WHERE root=? AND name=?",
                                         (root_str, name)).fetchone()
                    if old_app and tuple(old_app) != (slug, root_dev, root_ino):
                        raise ContentError(
                            "Original worktree ownership or workspace root changed; inspect before cleanup."
                        )
                    if (
                        self._has_active_foreign_obligation(db, root_str, name, slug)
                        or (root_str, name) in foreign_detached_paths
                    ):
                        raise ContentError(
                            "Original worktree ownership or workspace root changed; inspect before cleanup."
                        )
                    db.execute("INSERT OR IGNORE INTO worktrees VALUES(?,?,?,?,?)",
                               (root_str, name, slug, root_dev, root_ino))
                for name in absent_catalog:
                    db.execute(
                        "INSERT OR IGNORE INTO worktree_identities"
                        "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (root_str, name, slug, -1, -1, None, "ABSENT_CATALOG", root_dev, root_ino),
                    )
                for name, _work, work_id, nonce in pending_binds:
                    db.execute(
                        "INSERT OR IGNORE INTO worktree_identities"
                        "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            root_str, name, slug,
                            work_id[0], work_id[1], work_id[2],
                            "PENDING_MANAGED:" + nonce,
                            root_dev, root_ino,
                        ),
                    )
            if pending_binds:
                promoted_inv = []
                for name, work, work_id, nonce in pending_binds:
                    managed_token = "MANAGED:" + nonce
                    self._stamp_managed_marker(work, expected_id=work_id, token=managed_token)
                    promoted_inv.append((name, managed_token))
                with closing(self._worktree_db()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    for name, managed_token in promoted_inv:
                        db.execute(
                            "UPDATE worktree_identities SET meta_token=? WHERE root=? AND name=? AND wiki=?",
                            (managed_token, root_str, name, slug),
                        )
        rows = self._owned_worktrees(slug)
        for row in rows:
            if (Path(row["root"]), row["name"]) in other_owned:
                raise ContentError("Original worktree ownership belongs to another wiki.")
        self._assert_no_nested_foreign_storage(
            slug, [Path(row["root"]) / row["name"] for row in rows], other_owned=other_owned
        )
        return rows, other_owned, observed_live

    def _assert_no_nested_foreign_storage(
        self, slug, target_paths, *, other_owned=(), unproven_targets=(), allow_unreadable_top=False
    ):
        """Refuse removing any path that equals or encloses another wiki's checkout or a workspace/state root.

        Checks both recorded paths (workspace roots, foreign ledger entries, foreign Git
        worktree backlinks, state_dir/repos) AND live descendant directory identities,
        legacy seals, managed workspace markers, and foreign `.git` pointers beneath every
        existing target so relocated foreign checkouts are never recursively deleted.
        """
        from . import lifecycle

        targets = [Path(os.path.abspath(str(p))) for p in target_paths]
        if not targets:
            return
        unproven_set = {Path(os.path.abspath(str(p))) for p in unproven_targets}
        protected: set[Path] = {
            Path(os.path.abspath(str(self.settings.state_dir))),
            Path(os.path.abspath(str(self.root))),
            Path(os.path.abspath(str(self.settings.workspace_dir))),
        }
        foreign_id_by_devino: dict[tuple[int, int], list[tuple[int, int, int | None, str]]] = {}
        foreign_seal_by_devino: dict[tuple[int, int], int] = {}
        has_missing_foreign = False
        has_unproven_missing_foreign = False
        foreign_managed_tokens: list[str] = []
        foreign_worktree_dirs: set[Path] = set()
        with closing(self._worktree_db()) as db:
            for r in db.execute(
                "SELECT DISTINCT wiki FROM worktrees WHERE wiki != ? "
                "UNION SELECT DISTINCT wiki FROM app_worktrees WHERE wiki != ? "
                "UNION SELECT DISTINCT wiki FROM worktree_identities WHERE wiki != ?",
                (slug, slug, slug),
            ).fetchall():
                if self._wiki_has_in_progress_purge(db, r["wiki"]):
                    foreign_worktree_dirs.add(
                        Path(os.path.abspath(str(self.root.absolute() / r["wiki"] / ".git/worktrees")))
                    )
            for r in db.execute(
                "SELECT DISTINCT root FROM worktrees "
                "UNION SELECT DISTINCT root FROM app_worktrees "
                "UNION SELECT DISTINCT root FROM worktree_identities WHERE root != ''"
            ).fetchall():
                protected.add(Path(os.path.abspath(r["root"])))
            for r in db.execute(
                "SELECT root, name FROM worktrees WHERE wiki != ? "
                "UNION SELECT root, name FROM app_worktrees WHERE wiki != ? "
                "UNION SELECT root, name FROM worktree_identities "
                f"WHERE wiki != ? AND root != '' AND {_ACTIVE_FOREIGN_IDENT_SQL} "
                "AND name NOT LIKE '.%'",
                (slug, slug, slug),
            ).fetchall():
                protected.add(Path(os.path.abspath(os.path.join(r["root"], r["name"]))))
            for r in db.execute(
                "SELECT wiki, root, name, meta_token FROM worktree_identities "
                "WHERE wiki != ? AND root != '' AND work_device = -1 AND meta_token != 'CLEANED' "
                "AND name NOT LIKE '.%'",
                (slug,),
            ).fetchall():
                if self._wiki_has_in_progress_purge(db, r["wiki"]):
                    protected.add(Path(os.path.abspath(os.path.join(r["root"], r["name"]))))
                    if r["meta_token"].startswith("PURGED_MANAGED:"):
                        foreign_managed_tokens.append("MANAGED:" + r["meta_token"][len("PURGED_MANAGED:"):])
            foreign_ident_rows = db.execute(
                "SELECT wiki, root, name, work_device, work_inode, work_gen, meta_token "
                "FROM worktree_identities WHERE wiki != ? AND root != '' AND work_device >= 0",
                (slug,),
            ).fetchall()
            foreign_stub_rows = db.execute(
                "SELECT wiki, root, name, work_device, meta_token, app_seal "
                "FROM worktree_identities WHERE wiki != ? AND work_device IN (-5, -8)",
                (slug,),
            ).fetchall()
            foreign_seal_rows = db.execute(
                "SELECT wiki, root, name, work_dev, work_ino, gitfile_ctime_ns "
                "FROM app_worktrees WHERE wiki != ? AND work_dev IS NOT NULL",
                (slug,),
            ).fetchall()
            foreign_path_rows = db.execute(
                "SELECT wiki, root, name FROM worktrees WHERE wiki != ? "
                "UNION SELECT wiki, root, name FROM app_worktrees WHERE wiki != ? "
                "UNION SELECT wiki, root, name FROM worktree_identities "
                "WHERE wiki != ? AND root != '' AND work_device IN (-3, -7) AND name NOT LIKE '.%'",
                (slug, slug, slug),
            ).fetchall()
        proven_foreign_keys: set[tuple[str, str, str]] = set()
        detached_unproven_keys: set[tuple[str, str, str]] = set()
        detached_unproven_admins: set[tuple[str, str]] = set()
        for r in foreign_ident_rows:
            proven_foreign_keys.add((r["wiki"], r["root"], r["name"]))
            dev_ino = (r["work_device"], r["work_inode"])
            foreign_id_by_devino.setdefault(dev_ino, []).append(
                (r["work_device"], r["work_inode"], r["work_gen"], r["meta_token"])
            )
            tok = r["meta_token"]
            if _is_managed_token(tok):
                foreign_managed_tokens.append(tok)
            elif tok.startswith("EMPTY_ONLY:MANAGED:"):
                foreign_managed_tokens.append(tok[len("EMPTY_ONLY:"):])
            if r["name"].startswith("."):
                has_missing_foreign = True
            else:
                try:
                    fst = (Path(r["root"]) / r["name"]).lstat()
                except OSError:
                    has_missing_foreign = True
                else:
                    if not stat.S_ISDIR(fst.st_mode) or (fst.st_dev, fst.st_ino) != dev_ino:
                        has_missing_foreign = True
        for r in foreign_stub_rows:
            snap = r["app_seal"] or ""
            snap_obj = None
            if snap.startswith("{"):
                try:
                    parsed_snap = json.loads(snap)
                except (TypeError, ValueError):
                    parsed_snap = None
                if isinstance(parsed_snap, dict):
                    snap_obj = parsed_snap
            if r["work_device"] == -8:
                stub_root = str(snap_obj.get("root") or "") if snap_obj is not None else ""
                stub_name = str(snap_obj.get("work_name") or "") if snap_obj is not None else ""
            else:
                stub_root = r["root"]
                stub_name = r["name"]
            if stub_root:
                protected.add(Path(os.path.abspath(stub_root)))
            if stub_root and stub_name and not stub_name.startswith("."):
                protected.add(Path(os.path.abspath(os.path.join(stub_root, stub_name))))
            ew = self._parse_empty_work_identity(snap)
            if ew is not None:
                dev_ino = (ew[0], ew[1])
                foreign_id_by_devino.setdefault(dev_ino, []).append(ew)
                if r["work_device"] == -5 and stub_root and stub_name:
                    proven_foreign_keys.add((r["wiki"], stub_root, stub_name))
                if not stub_root or not stub_name or stub_name.startswith("."):
                    has_missing_foreign = True
                else:
                    try:
                        fst = (Path(stub_root) / stub_name).lstat()
                    except OSError:
                        has_missing_foreign = True
                    else:
                        if not stat.S_ISDIR(fst.st_mode) or (fst.st_dev, fst.st_ino) != dev_ino:
                            has_missing_foreign = True
            elif r["work_device"] == -8:
                has_missing_foreign = True
                has_unproven_missing_foreign = True
                if stub_root and stub_name:
                    detached_unproven_keys.add((r["wiki"], stub_root, stub_name))
                parsed_admin = _parse_pruning_admin(r["meta_token"] or "")
                if parsed_admin is not None:
                    detached_unproven_admins.add((r["wiki"], parsed_admin[1]))
        for r in foreign_seal_rows:
            proven_foreign_keys.add((r["wiki"], r["root"], r["name"]))
            dev_ino = (r["work_dev"], r["work_ino"])
            prev = foreign_seal_by_devino.get(dev_ino)
            if prev is None or r["gitfile_ctime_ns"] > prev:
                foreign_seal_by_devino[dev_ino] = r["gitfile_ctime_ns"]
            try:
                fst = (Path(r["root"]) / r["name"]).lstat()
            except OSError:
                has_missing_foreign = True
            else:
                if not stat.S_ISDIR(fst.st_mode) or (fst.st_dev, fst.st_ino) != dev_ino:
                    has_missing_foreign = True
        for r in foreign_path_rows:
            if (r["wiki"], r["root"], r["name"]) in proven_foreign_keys:
                continue
            cand = Path(r["root"]) / r["name"]
            try:
                if self._legacy_worktree_owner(cand) != r["wiki"]:
                    has_missing_foreign = True
                    has_unproven_missing_foreign = True
            except (ContentError, FileNotFoundError, OSError):
                has_missing_foreign = True
                has_unproven_missing_foreign = True
        for ws, name in other_owned:
            protected.add(Path(os.path.abspath(os.path.join(str(ws), name))))
        for other_repo_name in lifecycle.safe_children(self.root):
            if other_repo_name == slug:
                continue
            wt_dir = self.root.absolute() / other_repo_name / ".git/worktrees"
            foreign_worktree_dirs.add(Path(os.path.abspath(str(wt_dir))))
            if wt_dir.is_symlink():
                has_missing_foreign = True
                has_unproven_missing_foreign = True
                continue
            if not wt_dir.exists():
                continue
            if not wt_dir.is_dir():
                has_missing_foreign = True
                has_unproven_missing_foreign = True
                continue
            try:
                admin_names = lifecycle.safe_children(wt_dir)
            except (ContentError, OSError):
                has_missing_foreign = True
                has_unproven_missing_foreign = True
                continue
            for admin_name in admin_names:
                metadata = wt_dir / admin_name
                try:
                    link = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
                except (ContentError, FileNotFoundError, OSError):
                    has_missing_foreign = True
                    has_unproven_missing_foreign = True
                    continue
                protected.add(Path(os.path.abspath(str(link.parent))))
                try:
                    raw_back = self._local_metadata(link.parent / ".git")
                    back_ok = (
                        raw_back.startswith("gitdir: ")
                        and self._metadata_path(link.parent, raw_back.removeprefix("gitdir: ").strip()) == metadata
                    )
                except (ContentError, FileNotFoundError, OSError):
                    back_ok = False
                if not back_ok:
                    has_missing_foreign = True
                    fkey = (other_repo_name, str(link.parent.parent), link.parent.name)
                    if (
                        fkey not in proven_foreign_keys
                        or fkey in detached_unproven_keys
                        or (other_repo_name, admin_name) in detached_unproven_admins
                    ):
                        has_unproven_missing_foreign = True
        for target in targets:
            for prot in protected:
                if target == prot or target in prot.parents:
                    raise ContentError(
                        "Working copy encloses another wiki's workspace or application storage; "
                        "inspect before cleanup."
                    )
        # Descendant scan: catch relocated foreign checkouts (whose ledger/Git backlinks still
        # name their old path) placed inside any existing target directory.
        if (
            not foreign_id_by_devino
            and not foreign_seal_by_devino
            and not foreign_worktree_dirs
            and not foreign_managed_tokens
            and not has_missing_foreign
        ):
            return
        foreign_wt_devinos: set[tuple[int, int]] = set()
        for fwt in foreign_worktree_dirs:
            try:
                fst = os.stat(fwt, follow_symlinks=True)
                foreign_wt_devinos.add((fst.st_dev, fst.st_ino))
            except OSError:
                pass
        for target in targets:
            try:
                tst = target.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ContentError(
                    "Could not inspect working copy for nested foreign storage; inspect before cleanup."
                ) from exc
            if not stat.S_ISDIR(tst.st_mode):
                continue
            if has_unproven_missing_foreign and target in unproven_set:
                raise ContentError(
                    "Cannot adopt unproven workspace directory while another wiki has an unresolved "
                    "missing checkout; inspect before cleanup."
                )
            target_dev_ino = (tst.st_dev, tst.st_ino)
            if target_dev_ino in foreign_seal_by_devino:
                pfd = lifecycle._directory(target.parent)
                try:
                    btime = lifecycle._entry_birthtime_ns(pfd, target.name)
                finally:
                    os.close(pfd)
                if btime is None or btime <= foreign_seal_by_devino[target_dev_ino]:
                    raise ContentError(
                        "Working copy encloses another wiki's workspace or application storage; "
                        "inspect before cleanup."
                    )
            if (stat.S_IMODE(tst.st_mode) & 0o500) != 0o500:
                if (
                    target_dev_ino in foreign_id_by_devino
                    or has_missing_foreign
                    or (not allow_unreadable_top and (foreign_managed_tokens or foreign_worktree_dirs))
                ):
                    raise ContentError(
                        "Working copy is unreadable while another wiki's storage is present; "
                        "inspect before cleanup."
                    )
                continue
            try:
                root_fd = lifecycle._directory(target)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ContentError(
                    "Could not inspect working copy for nested foreign storage; inspect before cleanup."
                ) from exc
            try:
                if target_dev_ino in foreign_id_by_devino:
                    target_id = lifecycle._dir_identity(root_fd)
                    for _wdev, _wino, wgen, _wmeta in foreign_id_by_devino[target_dev_ino]:
                        if wgen is None or target_id[2] is None or target_id[2] == wgen:
                            raise ContentError(
                                "Working copy encloses another wiki's workspace or application storage; "
                                "inspect before cleanup."
                            )
                stack: list[tuple[tuple[str, tuple[int, int]], ...]] = [()]
                while stack:
                    rel = stack.pop()
                    cur_fd = root_fd
                    owned_cur = False
                    try:
                        if rel:
                            for comp, comp_id in rel:
                                nxt = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                                opened = os.fstat(nxt)
                                if (opened.st_dev, opened.st_ino) != comp_id:
                                    os.close(nxt)
                                    raise ContentError(
                                        "Working copy changed while checking foreign storage; inspect before cleanup."
                                    )
                                if owned_cur:
                                    os.close(cur_fd)
                                cur_fd = nxt
                                owned_cur = True
                        try:
                            entries = os.listdir(cur_fd)
                        except OSError as exc:
                            raise ContentError(
                                "Could not inspect working copy for nested foreign storage; inspect before cleanup."
                            ) from exc
                        if not rel and foreign_managed_tokens:
                            self._assert_no_matching_managed_markers(
                                cur_fd,
                                entries,
                                foreign_managed_tokens,
                                symlink_msg=(
                                    "Working copy contains a symlinked workspace marker while another "
                                    "wiki's managed workspace is active; inspect before cleanup."
                                ),
                                unreadable_msg=(
                                    "Could not inspect working copy for nested foreign storage; inspect before cleanup."
                                ),
                                match_msg=(
                                    "Working copy encloses another wiki's workspace or application "
                                    "storage; inspect before cleanup."
                                ),
                            )
                        if not rel and ".git" in entries and foreign_worktree_dirs:
                            try:
                                top_gst = os.stat(".git", dir_fd=cur_fd, follow_symlinks=False)
                            except FileNotFoundError:
                                top_gst = None
                            except OSError as exc:
                                raise ContentError(
                                    "Could not inspect working copy for nested foreign storage; inspect before cleanup."
                                ) from exc
                            if top_gst is not None and stat.S_ISLNK(top_gst.st_mode):
                                raise ContentError(
                                    "Working copy contains a symlinked Git metadata entry while another "
                                    "wiki's storage is present; inspect before cleanup."
                                )
                            if top_gst is not None and stat.S_ISREG(top_gst.st_mode):
                                try:
                                    top_raw = self._local_metadata_at(cur_fd, ".git")
                                except (ContentError, OSError) as exc:
                                    raise ContentError(
                                        "Working copy contains unreadable Git metadata while another "
                                        "wiki's storage is present; inspect before cleanup."
                                    ) from exc
                                if top_raw.startswith("gitdir: "):
                                    top_ptr = top_raw.removeprefix("gitdir: ").strip()
                                    top_meta = self._metadata_path(target, top_ptr)
                                    top_parent = Path(os.path.abspath(str(top_meta.parent)))
                                    own_wt = Path(os.path.abspath(str(self.repo(slug).absolute() / ".git/worktrees")))
                                    is_foreign_wt = top_parent in foreign_worktree_dirs
                                    if not is_foreign_wt and foreign_wt_devinos:
                                        try:
                                            tp_st = os.stat(top_meta.parent, follow_symlinks=True)
                                            is_foreign_wt = (tp_st.st_dev, tp_st.st_ino) in foreign_wt_devinos
                                        except OSError:
                                            pass
                                    if is_foreign_wt:
                                        raise ContentError(
                                            "Working copy encloses another wiki's workspace or application "
                                            "storage; inspect before cleanup."
                                        )
                                    if top_parent != own_wt:
                                        try:
                                            proven_own_top = self._legacy_worktree_owner(target) == slug
                                        except (ContentError, FileNotFoundError, OSError):
                                            proven_own_top = False
                                        if not proven_own_top:
                                            raise ContentError(
                                                "Working copy contains an unresolved Git pointer "
                                                "while another wiki's storage is present; inspect before cleanup."
                                            )
                        for entry in entries:
                            try:
                                st = os.stat(entry, dir_fd=cur_fd, follow_symlinks=False)
                            except FileNotFoundError:
                                continue
                            except OSError as exc:
                                raise ContentError(
                                    "Could not inspect working copy for nested foreign storage; inspect before cleanup."
                                ) from exc
                            if not stat.S_ISDIR(st.st_mode):
                                continue
                            if has_unproven_missing_foreign:
                                raise ContentError(
                                    "Working copy contains subdirectories while another wiki has an unresolved "
                                    "missing checkout; inspect before cleanup."
                                )
                            dev_ino = (st.st_dev, st.st_ino)
                            if dev_ino in foreign_id_by_devino:
                                try:
                                    cfd = os.open(
                                        entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                                    )
                                except PermissionError:
                                    raise ContentError(
                                        "Working copy encloses another wiki's workspace or application storage; "
                                        "inspect before cleanup."
                                    ) from None
                                except FileNotFoundError:
                                    continue
                                except OSError as exc:
                                    raise ContentError(
                                        "Could not inspect working copy for nested foreign storage; "
                                        "inspect before cleanup."
                                    ) from exc
                                try:
                                    cand_id = lifecycle._dir_identity(cfd)
                                    for _wdev, _wino, wgen, _wmeta in foreign_id_by_devino[dev_ino]:
                                        if wgen is None or cand_id[2] is None or cand_id[2] == wgen:
                                            raise ContentError(
                                                "Working copy encloses another wiki's workspace or application "
                                                "storage; inspect before cleanup."
                                            )
                                finally:
                                    os.close(cfd)
                            if dev_ino in foreign_seal_by_devino:
                                btime = lifecycle._entry_birthtime_ns(cur_fd, entry)
                                if btime is None or btime <= foreign_seal_by_devino[dev_ino]:
                                    raise ContentError(
                                        "Working copy encloses another wiki's workspace or application storage; "
                                        "inspect before cleanup."
                                    )
                            if (stat.S_IMODE(st.st_mode) & 0o500) != 0o500:
                                if has_missing_foreign or foreign_managed_tokens or foreign_worktree_dirs:
                                    raise ContentError(
                                        "Working copy contains an unreadable subdirectory while another wiki's "
                                        "storage is present; inspect before cleanup."
                                    )
                                continue
                            try:
                                cfd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                            except FileNotFoundError:
                                continue
                            except OSError as exc:
                                raise ContentError(
                                    "Could not inspect working copy for nested foreign storage; inspect before cleanup."
                                ) from exc
                            try:
                                sub_entries = os.listdir(cfd)
                                if foreign_managed_tokens:
                                    self._assert_no_matching_managed_markers(
                                        cfd,
                                        sub_entries,
                                        foreign_managed_tokens,
                                        symlink_msg=(
                                            "Working copy contains a symlinked workspace marker while another "
                                            "wiki's managed workspace is active; inspect before cleanup."
                                        ),
                                        unreadable_msg=(
                                            "Could not inspect working copy for nested foreign storage; "
                                            "inspect before cleanup."
                                        ),
                                        match_msg=(
                                            "Working copy encloses another wiki's workspace or application "
                                            "storage; inspect before cleanup."
                                        ),
                                    )
                                if ".git" in sub_entries and foreign_worktree_dirs:
                                    try:
                                        gst = os.stat(".git", dir_fd=cfd, follow_symlinks=False)
                                    except FileNotFoundError:
                                        gst = None
                                    except OSError as exc:
                                        raise ContentError(
                                            "Could not inspect working copy for nested foreign storage; "
                                            "inspect before cleanup."
                                        ) from exc
                                    if gst is not None and stat.S_ISLNK(gst.st_mode):
                                        raise ContentError(
                                            "Working copy contains a symlinked Git metadata entry while another "
                                            "wiki's storage is present; inspect before cleanup."
                                        )
                                    if gst is not None and stat.S_ISREG(gst.st_mode):
                                        try:
                                            raw = self._local_metadata_at(cfd, ".git")
                                        except (ContentError, OSError) as exc:
                                            raise ContentError(
                                                "Working copy contains unreadable Git metadata while another "
                                                "wiki's storage is present; inspect before cleanup."
                                            ) from exc
                                        if raw.startswith("gitdir: "):
                                            ptr = raw.removeprefix("gitdir: ").strip()
                                            entry_dir = target.joinpath(*(c for c, _ in rel), entry)
                                            meta_path = self._metadata_path(entry_dir, ptr)
                                            if Path(os.path.abspath(str(meta_path.parent))) in foreign_worktree_dirs:
                                                raise ContentError(
                                                    "Working copy encloses another wiki's workspace or application "
                                                    "storage; inspect before cleanup."
                                                )
                                            try:
                                                proven_own = self._legacy_worktree_owner(entry_dir) == slug
                                            except (ContentError, FileNotFoundError, OSError):
                                                proven_own = False
                                            if not proven_own:
                                                raise ContentError(
                                                    "Working copy contains an unresolved Git pointer "
                                                    "while another wiki's storage is present; inspect before "
                                                    "cleanup."
                                                )
                            finally:
                                os.close(cfd)
                            stack.append((*rel, (entry, dev_ino)))
                    finally:
                        if owned_cur:
                            os.close(cur_fd)
            finally:
                os.close(root_fd)

    def _scan_nested_relocations(
        self,
        slug,
        all_scan_roots,
        target_identities,
        target_seals,
        *,
        accounted_paths,
        scan_own_git=False,
        scan_live_own_git=False,
        exempt_live_git=None,
        extra_managed_tokens=(),
    ):
        """Reconcile missing positive identities or legacy seals across nested subtrees under recorded roots.

        Walks iteratively with O(1) open fds and O_NOFOLLOW (never following symlinks or mutating
        permissions). Fails closed on any unreadable subdirectory or I/O error so an incomplete
        scan can never certify ``WORKTREES_PURGED``. Called when an obligation or displaced
        identity of ``slug`` is absent from its recorded path, or when live managed-workspace
        tokens or Git registrations must be checked for copies outside their verified originals.
        """
        from . import lifecycle

        has_missing_worktree = bool(target_identities or target_seals or scan_own_git)
        if not has_missing_worktree and not extra_managed_tokens and not scan_live_own_git:
            return
        id_by_devino: dict[tuple[int, int], list[tuple[int, int, int | None, str]]] = {}
        target_managed_tokens: list[str] = []
        for item in target_identities:
            id_by_devino.setdefault((item[0], item[1]), []).append(item)
            tok = item[3]
            if _is_managed_token(tok):
                target_managed_tokens.append(tok)
            elif tok.startswith("EMPTY_ONLY:MANAGED:"):
                target_managed_tokens.append(tok[len("EMPTY_ONLY:"):])
        extra_managed_list = list(extra_managed_tokens)
        all_managed_tokens = list(target_managed_tokens)
        for _orig_key, tok in extra_managed_list:
            if tok not in all_managed_tokens:
                all_managed_tokens.append(tok)
        seal_by_devino: dict[tuple[int, int], int] = {}
        for wdev, wino, ctime_ns in target_seals:
            prev = seal_by_devino.get((wdev, wino))
            if prev is None or ctime_ns > prev:
                seal_by_devino[(wdev, wino)] = ctime_ns
        own_wt_dir = Path(os.path.abspath(str(self.repo(slug).absolute() / ".git/worktrees")))
        try:
            own_wt_st = os.stat(own_wt_dir, follow_symlinks=True)
            own_wt_devino: tuple[int, int] | None = (own_wt_st.st_dev, own_wt_st.st_ino)
        except OSError:
            own_wt_devino = None

        def check_git_entry(dir_fd: int, dir_entries: list[str], entry_dir: Path) -> None:
            if ".git" not in dir_entries:
                return
            try:
                gst = os.stat(".git", dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                gst = None
            except OSError as exc:
                raise ContentError(
                    "Could not scan workspace while reconciling missing worktree; inspect before purging."
                ) from exc
            if gst is not None and stat.S_ISLNK(gst.st_mode):
                raise ContentError(
                    "Workspace contains a symlinked Git metadata entry while reconciling "
                    "missing worktree; inspect before purging."
                )
            if gst is not None and stat.S_ISREG(gst.st_mode):
                try:
                    raw = self._local_metadata_at(dir_fd, ".git")
                except (ContentError, OSError) as exc:
                    raise ContentError(
                        "Workspace contains unreadable Git metadata while reconciling "
                        "missing worktree; inspect before purging."
                    ) from exc
                if raw.startswith("gitdir: "):
                    ptr = raw.removeprefix("gitdir: ").strip()
                    meta_path = self._metadata_path(entry_dir, ptr)
                    entry_norm = Path(os.path.abspath(str(entry_dir)))
                    meta_norm = Path(os.path.abspath(str(meta_path)))
                    is_exempt_live = bool(exempt_live_git and exempt_live_git.get(entry_norm) == meta_norm)
                    same_own_wt = Path(os.path.abspath(str(meta_path.parent))) == own_wt_dir
                    if not same_own_wt and own_wt_devino is not None:
                        try:
                            mp_st = os.stat(meta_path.parent, follow_symlinks=True)
                            same_own_wt = (mp_st.st_dev, mp_st.st_ino) == own_wt_devino
                        except OSError:
                            pass
                    if same_own_wt and not is_exempt_live:
                        raise ContentError("Working copy was relocated to a nested path; inspect before purging.")
                    if not os.path.isabs(ptr) and not is_exempt_live:
                        # A relocated checkout created with worktree.useRelativePaths
                        # resolves against its new depth and misses own_wt_dir; fail
                        # closed unless bidirectional Git links prove another owner.
                        try:
                            proven_foreign = self._legacy_worktree_owner(entry_dir) != slug
                        except (ContentError, FileNotFoundError, OSError):
                            proven_foreign = False
                        if not proven_foreign:
                            raise ContentError(
                                "Workspace contains an unresolved relative Git pointer "
                                "while reconciling missing worktree; inspect before purging."
                            )

        visited: set[tuple[int, int]] = set()
        for scan_root in all_scan_roots:
            if not scan_root.exists() and not scan_root.is_symlink():
                continue
            try:
                root_fd = lifecycle._directory(scan_root)
            except OSError as exc:
                raise ContentError(
                    "Could not scan workspace while reconciling missing worktree; inspect before purging."
                ) from exc
            scan_root_str = str(scan_root)
            try:
                stack: list[tuple[tuple[str, tuple[int, int]], ...]] = [()]
                while stack:
                    rel = stack.pop()
                    cur_fd = root_fd
                    owned_cur = False
                    try:
                        if rel:
                            for comp, comp_id in rel:
                                try:
                                    nxt = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                                except OSError as exc:
                                    raise ContentError(
                                        "Could not scan workspace while reconciling missing worktree; "
                                        "inspect before purging."
                                    ) from exc
                                opened = os.fstat(nxt)
                                if (opened.st_dev, opened.st_ino) != comp_id:
                                    os.close(nxt)
                                    raise ContentError(
                                        "Workspace changed while reconciling missing worktree; inspect before purging."
                                    )
                                if owned_cur:
                                    os.close(cur_fd)
                                cur_fd = nxt
                                owned_cur = True
                        try:
                            entries = os.listdir(cur_fd)
                        except OSError as exc:
                            raise ContentError(
                                "Could not scan workspace while reconciling missing worktree; inspect before purging."
                            ) from exc
                        if not rel and all_managed_tokens:
                            self._assert_no_matching_managed_markers(
                                cur_fd,
                                entries,
                                all_managed_tokens,
                                symlink_msg=(
                                    "Workspace contains a symlinked workspace marker while reconciling "
                                    "missing worktree; inspect before purging."
                                ),
                                unreadable_msg=(
                                    "Workspace contains an unreadable workspace marker while reconciling "
                                    "missing worktree; inspect before purging."
                                ),
                                match_msg="Working copy was relocated to a nested path; inspect before purging.",
                            )
                        if not rel and (has_missing_worktree or scan_live_own_git):
                            check_git_entry(cur_fd, entries, scan_root)
                        for entry in entries:
                            is_accounted_top = not rel and (scan_root_str, entry) in accounted_paths
                            try:
                                st = os.stat(entry, dir_fd=cur_fd, follow_symlinks=False)
                            except FileNotFoundError:
                                continue
                            except OSError as exc:
                                raise ContentError(
                                    "Could not scan workspace while reconciling missing worktree; "
                                    "inspect before purging."
                                ) from exc
                            if not stat.S_ISDIR(st.st_mode):
                                continue
                            dev_ino = (st.st_dev, st.st_ino)
                            if dev_ino in visited:
                                continue
                            visited.add(dev_ino)
                            if is_accounted_top:
                                if (stat.S_IMODE(st.st_mode) & 0o500) != 0o500:
                                    raise ContentError(
                                        "Workspace contains unreadable directory while reconciling missing worktree; "
                                        "inspect before purging."
                                    )
                                acc_tokens = [
                                    *target_managed_tokens,
                                    *(
                                        tok
                                        for orig_key, tok in extra_managed_list
                                        if orig_key != (scan_root_str, entry) and tok not in target_managed_tokens
                                    ),
                                ]
                                if acc_tokens:
                                    try:
                                        afd = os.open(
                                            entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                                        )
                                    except OSError as exc:
                                        raise ContentError(
                                            "Could not scan workspace while reconciling missing worktree; "
                                            "inspect before purging."
                                        ) from exc
                                    try:
                                        try:
                                            acc_entries = os.listdir(afd)
                                        except OSError as exc:
                                            raise ContentError(
                                                "Could not scan workspace while reconciling missing worktree; "
                                                "inspect before purging."
                                            ) from exc
                                        self._assert_no_matching_managed_markers(
                                            afd,
                                            acc_entries,
                                            acc_tokens,
                                            symlink_msg=(
                                                "Workspace contains a symlinked workspace marker while reconciling "
                                                "missing worktree; inspect before purging."
                                            ),
                                            unreadable_msg=(
                                                "Workspace contains an unreadable workspace marker while reconciling "
                                                "missing worktree; inspect before purging."
                                            ),
                                            match_msg=(
                                                "Working copy was relocated to a nested path; inspect before purging."
                                            ),
                                        )
                                    finally:
                                        os.close(afd)
                                if has_missing_worktree:
                                    stack.append((*rel, (entry, dev_ino)))
                                continue
                            if dev_ino in id_by_devino:
                                try:
                                    cfd = os.open(
                                        entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                                    )
                                except PermissionError:
                                    raise ContentError(
                                        "Working copy was relocated to a nested path; inspect before purging."
                                    ) from None
                                except OSError as exc:
                                    raise ContentError(
                                        "Could not scan workspace while reconciling missing worktree; "
                                        "inspect before purging."
                                    ) from exc
                                try:
                                    cand_id = lifecycle._dir_identity(cfd)
                                    for _wdev, _wino, wgen, _wmeta in id_by_devino[dev_ino]:
                                        if wgen is None or cand_id[2] is None or cand_id[2] == wgen:
                                            raise ContentError(
                                                "Working copy was relocated to a nested path; "
                                                "inspect before purging."
                                            )
                                finally:
                                    os.close(cfd)
                            if dev_ino in seal_by_devino:
                                btime = lifecycle._entry_birthtime_ns(cur_fd, entry)
                                if btime is None or btime <= seal_by_devino[dev_ino]:
                                    raise ContentError(
                                        "Relocated legacy worktree lacks identity proof; inspect before purging."
                                    )
                            if (stat.S_IMODE(st.st_mode) & 0o500) != 0o500:
                                raise ContentError(
                                    "Workspace contains unreadable directory while reconciling missing worktree; "
                                    "inspect before purging."
                                )
                            if rel or scan_own_git or scan_live_own_git or all_managed_tokens:
                                try:
                                    cfd = os.open(
                                        entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                                    )
                                except OSError as exc:
                                    raise ContentError(
                                        "Could not scan workspace while reconciling missing worktree; "
                                        "inspect before purging."
                                    ) from exc
                                try:
                                    try:
                                        sub_entries = os.listdir(cfd)
                                    except OSError as exc:
                                        raise ContentError(
                                            "Could not scan workspace while reconciling missing worktree; "
                                            "inspect before purging."
                                        ) from exc
                                    if all_managed_tokens:
                                        self._assert_no_matching_managed_markers(
                                            cfd,
                                            sub_entries,
                                            all_managed_tokens,
                                            symlink_msg=(
                                                "Workspace contains a symlinked workspace marker while reconciling "
                                                "missing worktree; inspect before purging."
                                            ),
                                            unreadable_msg=(
                                                "Workspace contains an unreadable workspace marker while reconciling "
                                                "missing worktree; inspect before purging."
                                            ),
                                            match_msg=(
                                                "Working copy was relocated to a nested path; inspect before purging."
                                            ),
                                        )
                                    if rel or scan_own_git or scan_live_own_git:
                                        entry_dir = scan_root.joinpath(*(c for c, _ in rel), entry)
                                        check_git_entry(cfd, sub_entries, entry_dir)
                                finally:
                                    os.close(cfd)
                            stack.append((*rel, (entry, dev_ino)))
                    finally:
                        if owned_cur:
                            os.close(cur_fd)
            finally:
                os.close(root_fd)

    def _retire_removed_worktree(
        self, row, *, sentinel_mode, purge_meta="", purge_seal="", detached_intent_names=()
    ):
        from .lifecycle import safe_children

        if (row["root"], row["device"], row["inode"]) != self._workspace_identity(Path(row["root"])):
            raise ContentError("Original worktree workspace root changed during cleanup.")
        if row["name"] in safe_children(Path(row["root"])):
            raise GitError("Working copy removal has not been confirmed.")
        key = tuple(row[k] for k in ("root", "name", "wiki", "device", "inode"))
        with closing(self._worktree_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM worktrees WHERE root=? AND name=? AND wiki=? AND device=? AND inode=?", key)
            db.execute("DELETE FROM app_worktrees WHERE root=? AND name=? AND wiki=? AND device=? AND inode=?", key)
            if sentinel_mode == "purge":
                # Atomically record a (-1, -1) purge sentinel so a crash during wiki purge
                # cannot leave a gap where a replacement directory is adopted on retry.
                # Preserve any PRUNING_STUB/PRUNING_MID/PURGING_ADMIN association and its
                # admin snapshot while its admin dir still exists.
                db.execute(
                    "INSERT INTO worktree_identities"
                    "(root,name,wiki,work_device,work_inode,work_gen,meta_token,app_seal) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(root,name,wiki) DO UPDATE SET "
                    "work_device=-1, work_inode=-1, work_gen=NULL, "
                    "meta_token=CASE "
                    "WHEN excluded.meta_token != '' THEN excluded.meta_token "
                    "WHEN worktree_identities.meta_token LIKE 'PRUNING_STUB:%' "
                    "OR worktree_identities.meta_token LIKE 'PRUNING_MID:%' "
                    "OR worktree_identities.meta_token LIKE 'PURGING_ADMIN:%' "
                    "OR worktree_identities.meta_token LIKE 'PURGED_MANAGED:%' "
                    "THEN worktree_identities.meta_token "
                    "WHEN worktree_identities.meta_token LIKE 'MANAGED:%' "
                    "THEN 'PURGED_' || worktree_identities.meta_token "
                    "WHEN worktree_identities.meta_token LIKE 'PENDING_MANAGED:%' "
                    "THEN 'PURGED_MANAGED:' || substr(worktree_identities.meta_token, 17) "
                    "WHEN worktree_identities.meta_token LIKE 'EMPTY_ONLY:MANAGED:%' "
                    "THEN 'PURGED_MANAGED:' || substr(worktree_identities.meta_token, 20) "
                    "ELSE '' END, "
                    "app_seal=CASE "
                    "WHEN worktree_identities.app_seal LIKE '{%' "
                    "AND (excluded.meta_token LIKE 'PRUNING_STUB:%' "
                    "OR excluded.meta_token LIKE 'PRUNING_MID:%' "
                    "OR excluded.meta_token LIKE 'PURGING_ADMIN:%' "
                    "OR worktree_identities.meta_token LIKE 'PRUNING_STUB:%' "
                    "OR worktree_identities.meta_token LIKE 'PRUNING_MID:%' "
                    "OR worktree_identities.meta_token LIKE 'PURGING_ADMIN:%') "
                    "THEN worktree_identities.app_seal "
                    "WHEN excluded.app_seal != '' THEN excluded.app_seal "
                    "ELSE '' END",
                    (row["root"], row["name"], row["wiki"], -1, -1, None, purge_meta, purge_seal),
                )
            elif sentinel_mode == "cleaned":
                # Normal Git worktree cleanup atomically records a CLEANED marker for both
                # the cleaned checkout name and its unused catalog sibling prefix (<id> vs
                # drive-<id>) so a subsequent purge refuses unrelated non-Git replacements at
                # either catalog path while still permitting a rolled-back older binary to
                # recreate a verified bidirectional Git checkout there.
                db.execute(
                    "INSERT INTO worktree_identities(root,name,wiki,work_device,work_inode,work_gen,meta_token) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(root,name,wiki) DO UPDATE SET "
                    "work_device=-1, work_inode=-1, work_gen=NULL, meta_token='CLEANED', app_seal=''",
                    (row["root"], row["name"], row["wiki"], -1, -1, None, "CLEANED"),
                )
                sibling = row["name"][6:] if row["name"].startswith("drive-") else "drive-" + row["name"]
                if sibling and not db.execute(
                    "SELECT 1 FROM worktrees WHERE root=? AND name=? AND wiki=?",
                    (row["root"], sibling, row["wiki"]),
                ).fetchone():
                    db.execute(
                        "INSERT OR IGNORE INTO worktree_identities"
                        "(root,name,wiki,work_device,work_inode,work_gen,meta_token) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (row["root"], sibling, row["wiki"], -1, -1, None, "CLEANED"),
                    )
            else:
                db.execute(
                    "DELETE FROM worktree_identities WHERE root=? AND name=? AND wiki=?",
                    (row["root"], row["name"], row["wiki"]),
                )
            for detached_name in detached_intent_names:
                db.execute(
                    "DELETE FROM worktree_identities WHERE root='' AND name=? AND wiki=? AND work_device=-8",
                    (detached_name, row["wiki"]),
                )

    def _forget_removed_worktree(self, row):
        self._retire_removed_worktree(row, sentinel_mode="purge")

    def _forget_cleaned_worktree(self, row, *, detached_intent_names=()):
        self._retire_removed_worktree(row, sentinel_mode="cleaned", detached_intent_names=detached_intent_names)

    def clear_purge_identities(self, slug):
        """Clear retained purge identity sentinels after wiki purge finishes."""
        with closing(self._worktree_db()) as db, db:
            db.execute("DELETE FROM worktree_identities WHERE wiki=?", (slug,))

    def purged_identity_wikis(self) -> list[str]:
        """Return distinct wiki slugs currently holding rows in worktree_identities."""
        if not self.worktree_ledger.exists():
            return []
        with closing(self._worktree_db()) as db:
            rows = db.execute("SELECT DISTINCT wiki FROM worktree_identities").fetchall()
        return sorted(r["wiki"] for r in rows)

    def purge_worktrees(self, slug, job_ids=(), *, clear_identities=True):
        from . import lifecycle

        # Materialize one-shot iterables (e.g. generators) so validation and planning
        # both see the complete catalog job_ids list.
        job_ids = tuple(job_ids)
        # Snapshot rows that already existed in the worktree ledger before catalog
        # job_ids backfill, and validate all catalog job_ids before writing them into
        # worktrees so a failed validation never strands a valid catalog-only directory.
        for identifier in job_ids:
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
                raise ContentError("Invalid retained job identifier; inspect before purging.")
        pre_existing_rows = {(row["root"], row["name"]) for row in self._owned_worktrees(slug)}
        # Finish the complete inventory and validate every live target's directory
        # identity before deleting the first byte or Git link. A failed validation
        # or removal leaves durable rows and the catalog intact.
        rows, other_owned, observed_live = self._collect_inventory(slug)
        rows = list(rows)
        identities = self._worktree_identities(slug)
        current_root, current_dev, current_ino = self._workspace_identity()
        existing_keys = {(row["root"], row["name"]) for row in rows}
        catalog_names = {name for identifier in job_ids for name in (identifier, "drive-" + identifier)}
        pending_catalog = []
        with closing(self._worktree_db()) as db:
            for name in sorted(catalog_names):
                if (Path(current_root), name) in other_owned:
                    raise ContentError("Original worktree ownership belongs to another wiki.")
                key = (current_root, name)
                if key in existing_keys:
                    continue
                other = db.execute("SELECT wiki,device,inode FROM worktrees WHERE root=? AND name=?",
                                   (current_root, name)).fetchone()
                if other and tuple(other) != (slug, current_dev, current_ino):
                    raise ContentError("Original worktree ownership or workspace root changed; inspect before cleanup.")
                other_app = db.execute("SELECT wiki,device,inode FROM app_worktrees WHERE root=? AND name=?",
                                       (current_root, name)).fetchone()
                if other_app and tuple(other_app) != (slug, current_dev, current_ino):
                    raise ContentError("Original worktree ownership or workspace root changed; inspect before cleanup.")
                pending_catalog.append({
                    "root": current_root,
                    "name": name,
                    "wiki": slug,
                    "device": current_dev,
                    "inode": current_ino,
                })
        relocated_admins = {}
        relocated_admin_tokens = {}
        early_stubs: dict[tuple[str, str], Path] = {}
        purging_admins: dict[str, tuple[int, int, int | None]] = {}
        phase_done = self._purge_phase_done(slug)
        repo = self.repo(slug).absolute()
        unsealed_app_by_name: dict[str, list[Path]] = {}
        for app_row in self._app_owned_worktrees(slug):
            if app_row["work_dev"] is None:
                unsealed_app_by_name.setdefault(app_row["name"], []).append(Path(app_row["root"]))
        if not phase_done and repo.name in lifecycle.safe_children(self.root):
            self._canonical_repo(slug)
            for admin_name in lifecycle.safe_children(repo / ".git/worktrees"):
                metadata = repo / ".git/worktrees" / admin_name
                if self._has_committed_admin_intent(admin_name, identities, slug):
                    pruning_match = self._match_pruning_stub(
                        admin_name, metadata, identities, slug, propagate_io_errors=True
                    )
                    if pruning_match is None:
                        raise ContentError("Working copy identity changed; inspect before purging.")
                    kind, stub_root, work_name, admin_id = pruning_match
                    if kind == "PURGING_ADMIN":
                        purging_admins[admin_name] = admin_id
                    elif stub_root is not None:
                        early_stubs[(str(stub_root), work_name)] = metadata
                        purging_admins[admin_name] = admin_id
                    continue
                stub_match = self._match_early_initializing_stub(metadata, unsealed_app_by_name)
                if stub_match is not None:
                    stub_root, work_name = stub_match
                    early_stubs[(str(stub_root), work_name)] = metadata
                    continue
                link = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
                relocated_admins[admin_name] = link.parent
                relocated_admin_tokens[admin_name] = self._git_metadata_token(metadata)
        with closing(self._worktree_db()) as db:
            sealed_legacy_rows = {
                (r["root"], r["name"]): r
                for r in db.execute(
                    "SELECT root,name,work_dev,work_ino,gitfile_ino,gitfile_ctime_ns FROM app_worktrees "
                    "WHERE wiki=? AND work_dev IS NOT NULL",
                    (slug,),
                ).fetchall()
            }
            all_scan_roots = sorted(
                {
                    Path(current_root),
                    *(Path(r["root"]) for r in rows),
                    *(
                        Path(r["root"])
                        for r in db.execute(
                            "SELECT DISTINCT root FROM worktrees "
                            "UNION SELECT DISTINCT root FROM app_worktrees "
                            "UNION SELECT DISTINCT root FROM worktree_identities WHERE root != ''"
                        ).fetchall()
                    ),
                }
            )
        plan = []
        absent_bound_targets: list[tuple[int, int, int | None, str]] = []
        absent_seal_targets: list[tuple[int, int, int]] = []
        unresolved_dangling_admins: list[str] = []
        scan_own_git = False
        for admin_name, target in relocated_admins.items():
            if target.exists() or target.is_symlink():
                continue
            scan_own_git = True
            tkey = (str(target.parent), target.name)
            tbound = identities.get(tkey)
            tseal = sealed_legacy_rows.get(tkey)
            cur_meta_token = relocated_admin_tokens[admin_name]
            if tseal is not None and tkey not in pre_existing_rows:
                tsame = (
                    tbound is not None
                    and tbound[:2] == (tseal["work_dev"], tseal["work_ino"])
                    and tbound[2] is not None
                    and bool(tbound[4])
                    and tbound[4] == f"{tseal['gitfile_ino']}:{tseal['gitfile_ctime_ns']}"
                )
                if not tsame:
                    absent_seal_targets.append((tseal["work_dev"], tseal["work_ino"], tseal["gitfile_ctime_ns"]))
            tseal_fresh = tseal is not None and not (
                tbound is not None
                and bool(tbound[4])
                and tbound[4] == f"{tseal['gitfile_ino']}:{tseal['gitfile_ctime_ns']}"
                and bool(tbound[3])
                and tbound[3] != cur_meta_token
            )
            bound_matches_admin = tbound is not None and (
                (tbound[:2] == (-1, -1) and tbound[3] == "")
                or (
                    tbound[0] >= 0
                    and (
                        _is_empty_only(tbound[3])
                        or (
                            bool(tbound[3])
                            and not cur_meta_token.endswith(":None")
                            and tbound[3] == cur_meta_token
                        )
                    )
                )
            )
            has_identity_or_purge_proof = tseal_fresh or bound_matches_admin
            if not has_identity_or_purge_proof:
                unresolved_dangling_admins.append(admin_name)
        for row in (*rows, *pending_catalog):
            root_path = Path(row["root"])
            if (row["root"], row["device"], row["inode"]) != self._workspace_identity(root_path):
                raise ContentError("Original worktree workspace root changed during cleanup.")
            key = (row["root"], row["name"])
            bound = identities.get(key)
            bound_id = bound[:3] if bound is not None else None
            bound_meta = bound[3] if bound is not None else ""
            parent_fd = lifecycle._directory(root_path)
            try:
                try:
                    info = os.stat(row["name"], dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    if key in observed_live:
                        raise ContentError(
                            "Working copy moved or missing before cleanup; inspect before purging."
                        ) from None
                    if key in pre_existing_rows:
                        if bound_id is None and re.fullmatch(r"(?:preview|merge)-[0-9a-f]{32}", row["name"]):
                            raise ContentError(
                                "Legacy preview/merge workspace is missing; inspect before purging."
                            ) from None
                        if bound_id is not None and bound_id[0] >= 0:
                            absent_bound_targets.append((bound_id[0], bound_id[1], bound_id[2], bound_meta))
                        seal = sealed_legacy_rows.get(key)
                        same_bound_seal = (
                            bound is not None
                            and seal is not None
                            and bound[:2] == (seal["work_dev"], seal["work_ino"])
                            and bound[2] is not None
                            and bool(bound[4])
                            and bound[4] == f"{seal['gitfile_ino']}:{seal['gitfile_ctime_ns']}"
                        )
                        if seal is not None and not same_bound_seal:
                            absent_seal_targets.append((seal["work_dev"], seal["work_ino"], seal["gitfile_ctime_ns"]))
                        elif _is_pruning_stub(bound_meta) or (
                            bound_id is not None and bound_id[:2] == (-7, -7) and _is_adding_worktree(bound_meta)
                        ):
                            scan_own_git = True
                        elif (bound_id is None or bound_meta == "CLEANED") and seal is None:
                            # Pre-upgrade inventory-only or unsealed worktree row (or reused job
                            # name still carrying a prior checkout's CLEANED sentinel) with neither
                            # worktree_identities nor app_worktrees seal: allow retirement only
                            # when an active early-initializing stub exists (triggering full
                            # nested `.git` reconciliation); never retire absent unproven rows
                            # from a dangling admin backlink alone.
                            if key in early_stubs:
                                scan_own_git = True
                            else:
                                raise ContentError(
                                    "Legacy worktree is missing without identity proof; inspect before purging."
                                ) from None
                    plan.append((row, None, "", False))
                    continue
                if bound_meta == "FAILED_ADD":
                    raise ContentError("Legacy worktree lacks identity proof; inspect before purging.")
                resumed_stub_meta = early_stubs.get(key)
                resumed_empty_id = None
                if stat.S_ISDIR(info.st_mode):
                    resumed_empty_id = self._match_empty_work_intent(
                        root_path / row["name"],
                        slug,
                        identities,
                        admin_name=resumed_stub_meta.name if resumed_stub_meta is not None else None,
                        allow_early_git=resumed_stub_meta,
                        propagate_io_errors=True,
                    )
                if resumed_empty_id is not None:
                    scan_own_git = True
                    resumed_plan_meta = (
                        f"EARLY_STUB:{resumed_stub_meta.name}"
                        if (root_path / row["name"] / ".git").exists() and resumed_stub_meta is not None
                        else "EMPTY_ONLY:NONE"
                    )
                    plan.append((row, resumed_empty_id, resumed_plan_meta, False))
                    continue
                if _is_pruning_stub(bound_meta):
                    raise ContentError("Working copy identity changed; inspect before purging.")
                if bound_id is not None and bound_id[:2] == (-1, -1) and bound_meta != "CLEANED":
                    raise ContentError("Working copy identity changed; inspect before purging.")
                if not stat.S_ISDIR(info.st_mode):
                    raise ContentError("Working copy path is not a directory; inspect before purging.")
                try:
                    work_fd = os.open(row["name"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                except PermissionError:
                    if bound_id is not None and bound_id[:2] == (info.st_dev, info.st_ino):
                        orig_mode = stat.S_IMODE(info.st_mode)
                        work_fd = lifecycle._open_writable_dir(parent_fd, row["name"], require_id=bound_id)
                        try:
                            actual_id = lifecycle._dir_identity(work_fd)
                            if _is_managed_token(bound_meta) and not self._matches_managed_marker_fd(
                                work_fd, bound_meta
                            ):
                                w_entries = os.listdir(work_fd)
                                tmp_name = _managed_tmp_name(_managed_nonce(bound_meta))
                                pending_empty = bound_meta.startswith("PENDING_MANAGED:") and (
                                    not w_entries
                                    or (
                                        w_entries == [tmp_name]
                                        and stat.S_ISREG(
                                            os.stat(tmp_name, dir_fd=work_fd, follow_symlinks=False).st_mode
                                        )
                                    )
                                )
                                pending_gen_ok = (
                                    bound_meta.startswith("PENDING_MANAGED:")
                                    and _MANAGED_MARKER not in w_entries
                                    and bound_id[2] is not None
                                    and actual_id[2] is not None
                                )
                                if not pending_empty and not pending_gen_ok:
                                    if bound_id[2] is None or actual_id[2] is None:
                                        raise ContentError(
                                            "Working copy identity cannot be verified without inode generation; "
                                            "inspect before purging."
                                        )
                                    raise ContentError("Working copy identity changed; inspect before purging.")
                        except BaseException:
                            try:
                                os.fchmod(work_fd, orig_mode)
                            except OSError:
                                pass
                            raise
                        finally:
                            os.close(work_fd)
                    else:
                        actual_id = (info.st_dev, info.st_ino, None)
                else:
                    try:
                        actual_id = lifecycle._dir_identity(work_fd)
                        if (
                            (stat.S_IMODE(info.st_mode) & 0o500) != 0o500
                            and bound_id is not None
                            and lifecycle._identity_matches(actual_id, bound_id)
                        ):
                            orig_mode = stat.S_IMODE(info.st_mode)
                            os.fchmod(work_fd, orig_mode | 0o700)
                            try:
                                if _is_managed_token(bound_meta) and not self._matches_managed_marker_fd(
                                    work_fd, bound_meta
                                ):
                                    w_entries = os.listdir(work_fd)
                                    tmp_name = _managed_tmp_name(_managed_nonce(bound_meta))
                                    pending_empty = bound_meta.startswith("PENDING_MANAGED:") and (
                                        not w_entries
                                        or (
                                            w_entries == [tmp_name]
                                            and stat.S_ISREG(
                                                os.stat(tmp_name, dir_fd=work_fd, follow_symlinks=False).st_mode
                                            )
                                        )
                                    )
                                    pending_gen_ok = (
                                        bound_meta.startswith("PENDING_MANAGED:")
                                        and _MANAGED_MARKER not in w_entries
                                        and bound_id[2] is not None
                                        and actual_id[2] is not None
                                    )
                                    if not pending_empty and not pending_gen_ok:
                                        raise ContentError("Working copy identity changed; inspect before purging.")
                            except BaseException:
                                try:
                                    os.fchmod(work_fd, orig_mode)
                                except OSError:
                                    pass
                                raise
                    finally:
                        os.close(work_fd)
            finally:
                os.close(parent_fd)
            work = root_path / row["name"]
            children = lifecycle.safe_children(work)
            if bound_id is not None and (
                (bound_id[:2] == (-1, -1) and bound_meta == "CLEANED")
                or (bound_id[:2] == (-7, -7) and _is_adding_worktree(bound_meta))
            ):
                stub_for_cleaned = early_stubs.get(key)
                if ".git" in children or (
                    stub_for_cleaned is not None and self._is_early_checkout_dir(work, stub_for_cleaned)
                ):
                    bound_id = None
                    bound_meta = ""
                else:
                    raise ContentError("Working copy identity changed; inspect before purging.")
            if bound_meta == "CREATING_MANAGED":
                # Current-version managed_workspace() interrupted between os.mkdir() and
                # PENDING_MANAGED commit: safe to remove via rmdir-only iff strictly empty
                # (including in a validated former workspace root after workspace_dir changes).
                if children:
                    raise ContentError("Working copy identity changed; inspect before purging.")
                plan.append((row, actual_id, "EMPTY_ONLY:NONE", False))
                continue
            if _is_empty_only(bound_meta):
                allowed_markers = _deferred_markers_for_meta(bound_meta)
                if (
                    any(entry not in allowed_markers for entry in children)
                    or not lifecycle._identity_matches(actual_id, bound_id)
                ):
                    raise ContentError("Working copy identity changed; inspect before purging.")
                for entry in children:
                    try:
                        if not stat.S_ISREG((work / entry).lstat().st_mode):
                            raise ContentError("Working copy identity changed; inspect before purging.")
                    except OSError as exc:
                        raise ContentError("Working copy identity changed; inspect before purging.") from exc
                plan.append((row, actual_id, bound_meta, False))
                continue
            plan_meta = bound_meta
            needs_marker = False
            if ".git" in children and not _is_managed_token(bound_meta):
                # Bidirectional Git worktree links (or a bound PATH_MAX-stranded own checkout,
                # or an unsealed early-initializing stub created by worktree add) prove this
                # exact checkout belongs to slug. If a prior inode binding exists (by path or
                # by Git admin metadata token), allow a different inode ONLY when the Git admin
                # directory itself was genuinely recreated (e.g., rollback), never when work was
                # relocated/renamed and replaced with a copied .git pointer.
                stranded = self._stranded_worktree_owner(work)
                if stranded is not None and stranded[0] == slug:
                    if not stranded[2]:
                        raise ContentError(
                            "Working copy identity cannot be verified without inode generation; "
                            "inspect before purging."
                        )
                    actual_id = stranded[1]
                    plan_meta = ""
                else:
                    try:
                        owner, verified_meta, verified_id = self._legacy_worktree_owner(work, return_details=True)
                    except FileNotFoundError:
                        if self._early_worktree_owner(work) != slug:
                            raise
                        if bound_id is not None and not lifecycle._identity_matches(actual_id, bound_id):
                            raise ContentError("Working copy identity changed; inspect before purging.") from None
                        stub_meta = early_stubs.get(key)
                        if stub_meta is None:
                            ptr_raw = self._local_metadata(work / ".git")
                            stub_meta = self._metadata_path(work, ptr_raw.removeprefix("gitdir: ").strip())
                        plan_meta = "EARLY_STUB:" + stub_meta.name
                    else:
                        if owner != slug:
                            raise ContentError("Legacy worktree belongs to another wiki.")
                        meta_token = self._git_metadata_token(verified_meta)
                        self._check_git_worktree_identity(
                            slug, work, verified_id, meta_token, identities=identities, metadata=verified_meta
                        )
                        actual_id = verified_id
                        plan_meta = meta_token
            else:
                if bound_id is not None and not lifecycle._identity_matches(actual_id, bound_id):
                    raise ContentError("Working copy identity changed; inspect before purging.")
                if _is_managed_token(bound_meta):
                    parent_fd = lifecycle._directory(root_path)
                    try:
                        wfd = os.open(row["name"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                        try:
                            marker_ok = self._matches_managed_marker_fd(wfd, bound_meta)
                            if (
                                not marker_ok
                                and bound_meta.startswith("PENDING_MANAGED:")
                                and children == [_managed_tmp_name(_managed_nonce(bound_meta))]
                            ):
                                tmp_name = children[0]
                                try:
                                    if stat.S_ISREG(os.stat(tmp_name, dir_fd=wfd, follow_symlinks=False).st_mode):
                                        os.unlink(tmp_name, dir_fd=wfd)
                                        children = []
                                except OSError:
                                    pass
                        finally:
                            os.close(wfd)
                    finally:
                        os.close(parent_fd)
                    if marker_ok:
                        plan_meta = "MANAGED:" + _managed_nonce(bound_meta)
                    elif bound_meta.startswith("PENDING_MANAGED:"):
                        if not children:
                            # Interrupted between PENDING_MANAGED commit and marker publication
                            # while directory is still empty: finish with rmdir-only removal
                            # while preserving the pending nonce through retirement.
                            plan_meta = "EMPTY_ONLY:MANAGED:" + _managed_nonce(bound_meta)
                        elif _MANAGED_MARKER in children:
                            raise ContentError("Working copy identity changed; inspect before purging.")
                        elif bound_id is not None and bound_id[2] is not None and actual_id[2] is not None:
                            plan_meta = "MANAGED:" + _managed_nonce(bound_meta)
                            needs_marker = True
                        else:
                            raise ContentError(
                                "Working copy identity cannot be verified without inode generation; "
                                "inspect before purging."
                            )
                    else:
                        raise ContentError("Working copy identity changed; inspect before purging.")
                elif bound_id is not None and (bound_id[2] is None or actual_id[2] is None):
                    # Without filesystem inode generation (e.g. tmpfs) and without a verified
                    # managed-workspace marker or bidirectional Git links, inode equality alone
                    # cannot distinguish this directory from a recycled inode.
                    raise ContentError(
                        "Working copy identity cannot be verified without inode generation; inspect before purging."
                    )
                elif bound_id is not None:
                    # .git-less checkout authorized via filesystem inode generation (e.g. ext4
                    # after PATH_MAX removed both admin dir and .git); clear stale Git meta_token
                    # so verify_fd does not require the already-deleted admin directory.
                    plan_meta = ""
                if bound_id is None:
                    # Legacy row without a bound inode and without .git: only empty
                    # early-initializing checkout stubs or pre-ledger catalog job
                    # directories (not previously recorded worktrees) in the current workspace
                    # root may proceed, and never if a matching Git admin entry was relocated.
                    # Pre-upgrade unbound preview-/merge- directories fail closed without
                    # identity proof so a reused path can never delete an unrelated directory.
                    stub_metadata = early_stubs.get((row["root"], row["name"]))
                    is_early_stub_dir = (
                        stub_metadata is not None
                        and self._is_early_checkout_dir(work, stub_metadata)
                    )
                    pattern = re.compile(re.escape(row["name"]) + r"[0-9]*")
                    if not is_early_stub_dir and any(
                        pattern.fullmatch(admin) and target != work
                        for admin, target in relocated_admins.items()
                    ):
                        raise ContentError("Working copy was relocated; inspect before purging.")
                    known_names_any_root = {n for _, n in pre_existing_rows} | {
                        n for _, n in identities if not n.startswith(".")
                    }
                    sibling = row["name"][6:] if row["name"].startswith("drive-") else "drive-" + row["name"]
                    job_known_in_ledger = row["name"] in known_names_any_root or (
                        bool(sibling) and sibling in known_names_any_root
                    )
                    if (
                        not is_early_stub_dir
                        and (
                            key in pre_existing_rows
                            or job_known_in_ledger
                            or row["root"] != current_root
                            or row["name"] not in catalog_names
                        )
                    ):
                        raise ContentError("Legacy worktree lacks identity proof; inspect before purging.")
                    if is_early_stub_dir:
                        # An empty early-initializing checkout dir needs no marker file;
                        # remove via rmdir-only so a retry after interruption never trips
                        # over a newly stamped `.wiki-hub-workspace` file.
                        plan_meta = "EMPTY_ONLY:NONE"
                        needs_marker = False
                    else:
                        if _MANAGED_MARKER in children:
                            raise ContentError("Working copy identity changed; inspect before purging.")
                        plan_meta = "MANAGED:" + secrets.token_hex(32)
                        needs_marker = True
            plan.append((row, actual_id, plan_meta, needs_marker))
        self._assert_no_nested_foreign_storage(
            slug,
            [Path(row["root"]) / row["name"] for row, _, _, _ in plan],
            other_owned=other_owned,
            unproven_targets=[
                Path(row["root"]) / row["name"]
                for row, expected_id, _, needs_marker in plan
                if needs_marker and expected_id is not None
            ],
        )
        present_plan_ids = [expected_id for _, expected_id, _, _ in plan if expected_id is not None]
        accounted_paths = {(row["root"], row["name"]) for row, expected_id, _, _ in plan if expected_id is not None}
        unaccounted_identities: list[tuple[int, int, int | None, str]] = []
        seen_unaccounted: set[tuple[int, int, int | None, str]] = set()
        retained_missing_idents: list[tuple[int, int, int | None, str]] = []
        for (b_root, b_name), b in identities.items():
            if _is_pruning_stub(b[3]):
                ew_ident = self._parse_empty_work_identity(b[4])
                if ew_ident is not None:
                    retained_missing_idents.append(ew_ident)
            if b[0] < 0:
                continue
            if b_name.startswith(".displaced-"):
                retained_missing_idents.append((b[0], b[1], b[2], b[3]))
                continue
            try:
                bst = (Path(b_root) / b_name).lstat()
            except OSError:
                retained_missing_idents.append((b[0], b[1], b[2], b[3]))
            else:
                if not stat.S_ISDIR(bst.st_mode) or (bst.st_dev, bst.st_ino) != b[:2]:
                    retained_missing_idents.append((b[0], b[1], b[2], b[3]))
        for _row_name, _stub_root, _wname, token, snap in self._detached_prune_intents(slug):
            if _is_pruning_stub(token):
                ew_ident = self._parse_empty_work_identity(snap)
                if ew_ident is not None:
                    retained_missing_idents.append(ew_ident)
        for cand in (*absent_bound_targets, *retained_missing_idents):
            if any(lifecycle._identity_matches(pid, cand[:3]) for pid in present_plan_ids):
                continue
            if cand not in seen_unaccounted:
                seen_unaccounted.add(cand)
                unaccounted_identities.append(cand)
        live_managed_tokens: list[tuple[tuple[str, str], str]] = []
        seen_live_managed: set[tuple[tuple[str, str], str]] = set()
        for row, expected_id, plan_meta, needs_marker in plan:
            if expected_id is None or needs_marker:
                continue
            if _is_managed_token(plan_meta):
                mtok = plan_meta
            elif plan_meta.startswith("EMPTY_ONLY:MANAGED:"):
                mtok = plan_meta[len("EMPTY_ONLY:"):]
            else:
                continue
            pair = ((row["root"], row["name"]), mtok)
            if pair not in seen_live_managed:
                seen_live_managed.add(pair)
                live_managed_tokens.append(pair)
        for (b_root, b_name), b in identities.items():
            if b[:2] == (-1, -1) and b[3].startswith("PURGED_MANAGED:"):
                mtok = "MANAGED:" + b[3][len("PURGED_MANAGED:"):]
                pair = (None, mtok)
                if pair not in seen_live_managed:
                    seen_live_managed.add(pair)
                    live_managed_tokens.append(pair)
                continue
            if b[0] < 0 or b_name.startswith(".") or (b_root, b_name) not in accounted_paths:
                continue
            if _is_managed_token(b[3]):
                mtok = b[3]
            elif b[3].startswith("EMPTY_ONLY:MANAGED:"):
                mtok = b[3][len("EMPTY_ONLY:"):]
            else:
                continue
            pair = ((b_root, b_name), mtok)
            if pair not in seen_live_managed:
                seen_live_managed.add(pair)
                live_managed_tokens.append(pair)
        self._scan_nested_relocations(
            slug,
            all_scan_roots,
            unaccounted_identities,
            absent_seal_targets,
            accounted_paths=accounted_paths,
            scan_own_git=scan_own_git,
            scan_live_own_git=True,
            extra_managed_tokens=live_managed_tokens,
        )
        if unresolved_dangling_admins:
            raise ContentError(
                "Dangling Git worktree registration is missing without identity proof; inspect before purging."
            )
        # Commit catalog rows and the ALREADY-VALIDATED expected_id atomically in one
        # SQLite transaction FIRST (recording PENDING_MANAGED:<nonce> for newly stamped
        # targets), then write the markers on disk, then promote PENDING_MANAGED -> MANAGED.
        # A crash or error at ANY step leaves recoverable DB intent and never orphans O_EXCL markers.
        with closing(self._worktree_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            foreign_detached_paths = self._detached_intent_paths(db, exclude_wiki=slug)
            for row in pending_catalog:
                other = db.execute("SELECT wiki,device,inode FROM worktrees WHERE root=? AND name=?",
                                   (row["root"], row["name"])).fetchone()
                if other and tuple(other) != (slug, row["device"], row["inode"]):
                    raise ContentError(
                        "Original worktree ownership or workspace root changed; inspect before cleanup."
                    )
                other_app = db.execute("SELECT wiki,device,inode FROM app_worktrees WHERE root=? AND name=?",
                                       (row["root"], row["name"])).fetchone()
                if other_app and tuple(other_app) != (slug, row["device"], row["inode"]):
                    raise ContentError(
                        "Original worktree ownership or workspace root changed; inspect before cleanup."
                    )
                if (
                    self._has_active_foreign_obligation(db, row["root"], row["name"], slug)
                    or (row["root"], row["name"]) in foreign_detached_paths
                ):
                    raise ContentError(
                        "Original worktree ownership or workspace root changed; inspect before cleanup."
                    )
                db.execute("INSERT OR IGNORE INTO worktrees VALUES(?,?,?,?,?)",
                           (row["root"], row["name"], slug, row["device"], row["inode"]))
            for row, expected_id, plan_meta, needs_marker in plan:
                bound_dev, bound_ino = expected_id[:2] if expected_id is not None else (-1, -1)
                bound_gen = expected_id[2] if (expected_id is not None and len(expected_id) >= 3) else None
                stub_meta = early_stubs.get((row["root"], row["name"]))
                prior_bound = identities.get((row["root"], row["name"]))
                if expected_id is not None and prior_bound is not None and _is_pruning_stub(prior_bound[3]):
                    # Preserve the original inline PRUNING_STUB admin identity and snapshot in a
                    # detached `-8` row atomically before overwriting `(root, name)` with the
                    # surviving checkout's plan token so an interruption before removal cannot
                    # drop the admin-identity veto.
                    prior_admin = _pruning_stub_admin(prior_bound[3])
                    if prior_admin:
                        snap_obj = json.loads(prior_bound[4]) if prior_bound[4].startswith("{") else {}
                        snap_obj["root"] = row["root"]
                        snap_obj["work_name"] = row["name"]
                        db.execute(
                            "INSERT OR IGNORE INTO worktree_identities"
                            "(root,name,wiki,work_device,work_inode,work_gen,meta_token,"
                            "root_device,root_inode,app_seal) "
                            "VALUES('', ?, ?, -8, -8, NULL, ?, ?, ?, ?)",
                            (
                                f".pruning-stub-{prior_admin}",
                                slug,
                                prior_bound[3],
                                row["device"],
                                row["inode"],
                                json.dumps(snap_obj),
                            ),
                        )
                db_seal = ""
                if needs_marker and expected_id is not None:
                    db_meta = "PENDING_MANAGED:" + _managed_nonce(plan_meta)
                elif expected_id is not None:
                    db_meta = plan_meta
                elif stub_meta is not None:
                    stub_prefix = (
                        "PRUNING_MID"
                        if prior_bound is not None and prior_bound[3].startswith("PRUNING_MID:")
                        else "PRUNING_STUB"
                    )
                    stub_admin_id, stub_btime = self._admin_dir_identity(
                        stub_meta, return_btime=True, propagate_io_errors=True
                    )
                    if stub_admin_id is not None:
                        db_meta = _format_pruning_admin(stub_prefix, stub_meta.name, stub_admin_id)
                        db_seal = self._admin_snapshot_json(stub_meta, stub_btime)
                    elif stub_meta.exists() or stub_meta.is_symlink():
                        raise ContentError("Working copy identity changed; inspect before purging.")
                    else:
                        db_meta = ""
                elif prior_bound is not None and prior_bound[3].startswith("PURGED_MANAGED:"):
                    db_meta = prior_bound[3]
                elif prior_bound is not None and _is_managed_token(prior_bound[3]):
                    db_meta = "PURGED_MANAGED:" + _managed_nonce(prior_bound[3])
                elif prior_bound is not None and prior_bound[3].startswith("EMPTY_ONLY:MANAGED:"):
                    db_meta = "PURGED_MANAGED:" + prior_bound[3][len("EMPTY_ONLY:MANAGED:"):]
                else:
                    db_meta = ""
                db.execute(
                    "INSERT INTO worktree_identities"
                    "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode,app_seal) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(root,name,wiki) DO UPDATE SET "
                    "work_device=excluded.work_device, work_inode=excluded.work_inode, "
                    "work_gen=excluded.work_gen, "
                    "meta_token=CASE "
                    "WHEN excluded.meta_token != '' THEN excluded.meta_token "
                    "WHEN excluded.work_device = -1 AND worktree_identities.meta_token LIKE 'PURGED_MANAGED:%' "
                    "THEN worktree_identities.meta_token "
                    "WHEN excluded.work_device = -1 AND worktree_identities.meta_token LIKE 'MANAGED:%' "
                    "THEN 'PURGED_' || worktree_identities.meta_token "
                    "WHEN excluded.work_device = -1 AND worktree_identities.meta_token LIKE 'PENDING_MANAGED:%' "
                    "THEN 'PURGED_MANAGED:' || substr(worktree_identities.meta_token, 17) "
                    "WHEN excluded.work_device = -1 AND worktree_identities.meta_token LIKE 'EMPTY_ONLY:MANAGED:%' "
                    "THEN 'PURGED_MANAGED:' || substr(worktree_identities.meta_token, 20) "
                    "ELSE excluded.meta_token END, "
                    "root_device=excluded.root_device, root_inode=excluded.root_inode, "
                    "app_seal=CASE "
                    "WHEN worktree_identities.app_seal LIKE '{%' "
                    "AND (excluded.meta_token LIKE 'PRUNING_STUB:%' "
                    "OR excluded.meta_token LIKE 'PRUNING_MID:%' "
                    "OR excluded.meta_token LIKE 'PURGING_ADMIN:%') "
                    "THEN worktree_identities.app_seal "
                    "WHEN excluded.app_seal != '' THEN excluded.app_seal "
                    "WHEN worktree_identities.work_device=excluded.work_device "
                    "AND worktree_identities.work_inode=excluded.work_inode "
                    "AND worktree_identities.work_gen IS excluded.work_gen "
                    "THEN worktree_identities.app_seal ELSE '' END",
                    (
                        row["root"],
                        row["name"],
                        slug,
                        bound_dev,
                        bound_ino,
                        bound_gen,
                        db_meta,
                        row["device"],
                        row["inode"],
                        db_seal,
                    ),
                )
        promoted = []
        for row, expected_id, plan_meta, needs_marker in plan:
            if needs_marker and expected_id is not None:
                work = Path(row["root"]) / row["name"]
                self._stamp_managed_marker(work, expected_id=expected_id, token=plan_meta)
                promoted.append((row["root"], row["name"], plan_meta))
        if promoted:
            with closing(self._worktree_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                for root_str, name_str, final_meta in promoted:
                    db.execute(
                        "UPDATE worktree_identities SET meta_token=? WHERE root=? AND name=? AND wiki=?",
                        (final_meta, root_str, name_str, slug),
                    )
        # _forget_removed_worktree atomically deletes the worktrees row and writes (-1, -1)
        # into worktree_identities; retain those sentinels until clear_identities (or
        # clear_purge_identities after finish_purge) runs.
        for row, expected_id, plan_meta, _ in plan:
            root_path = Path(row["root"])
            if (row["root"], row["device"], row["inode"]) != self._workspace_identity(root_path):
                raise ContentError("Original worktree workspace root changed during cleanup.")
            if expected_id is not None:
                if lifecycle.safe_remove is lifecycle._DEFAULT_SAFE_REMOVE:
                    lifecycle.safe_remove_verified(
                        root_path,
                        row["name"],
                        expected_id,
                        require_empty=_is_empty_only(plan_meta),
                        require_present=True,
                        on_empty=lambda _r=row, _id=expected_id, _m=plan_meta: self._mark_worktree_empty(
                            slug, _r["root"], _r["name"], _id, prev_meta=_m
                        ),
                        verify_fd=lambda fd, _rp=root_path, _n=row["name"], _id=expected_id, _m=plan_meta: (
                            self._verify_open_worktree_fd(fd, slug, _rp, _n, _id, _m)
                        ),
                        deferred_markers=_deferred_markers_for_meta(plan_meta),
                    )
                else:
                    lifecycle.safe_remove(root_path, row["name"])
            stub_meta = early_stubs.get((row["root"], row["name"]))
            if stub_meta is not None:
                prior_bound = identities.get((row["root"], row["name"]))
                stub_prefix = (
                    "PRUNING_MID"
                    if prior_bound is not None and prior_bound[3].startswith("PRUNING_MID:")
                    else "PRUNING_STUB"
                )
                stub_admin_id, stub_btime = self._admin_dir_identity(
                    stub_meta, return_btime=True, propagate_io_errors=True
                )
                if stub_admin_id is not None:
                    self._retire_removed_worktree(
                        row,
                        sentinel_mode="purge",
                        purge_meta=_format_pruning_admin(stub_prefix, stub_meta.name, stub_admin_id),
                        purge_seal=self._admin_snapshot_json(stub_meta, stub_btime),
                    )
                elif stub_meta.exists() or stub_meta.is_symlink():
                    raise ContentError("Working copy identity changed; inspect before purging.")
                else:
                    self._forget_removed_worktree(row)
            else:
                self._forget_removed_worktree(row)
        if clear_identities:
            if not phase_done and repo.name in lifecycle.safe_children(self.root):
                worktrees_dir = repo / ".git/worktrees"
                if not worktrees_dir.is_symlink() and worktrees_dir.is_dir():
                    live_admins = set(lifecycle.safe_children(worktrees_dir))
                    admins_to_remove: dict[str, tuple[int, int, int | None]] = {}
                    admin_btimes: dict[str, int | None] = {}
                    for admin_name, target in relocated_admins.items():
                        if admin_name in live_admins and not target.exists() and not target.is_symlink():
                            admin_path = worktrees_dir / admin_name
                            admin_id, btime = self._admin_dir_identity(
                                admin_path, return_btime=True, propagate_io_errors=True
                            )
                            if admin_id is not None:
                                admins_to_remove[admin_name] = admin_id
                                admin_btimes[admin_name] = btime
                            elif admin_path.exists() or admin_path.is_symlink():
                                raise ContentError("Working copy identity changed; inspect before purging.")
                    for admin_name, admin_id in purging_admins.items():
                        if admin_name in live_admins:
                            admin_path = worktrees_dir / admin_name
                            live_id, btime = self._admin_dir_identity(
                                admin_path, return_btime=True, propagate_io_errors=True
                            )
                            if live_id is not None:
                                admins_to_remove[admin_name] = admin_id
                                admin_btimes[admin_name] = btime
                            elif admin_path.exists() or admin_path.is_symlink():
                                raise ContentError("Working copy identity changed; inspect before purging.")
                    for stub_meta in early_stubs.values():
                        if (
                            stub_meta.parent == worktrees_dir
                            and stub_meta.name in live_admins
                            and stub_meta.name not in admins_to_remove
                        ):
                            admin_id, btime = self._admin_dir_identity(
                                stub_meta, return_btime=True, propagate_io_errors=True
                            )
                            if admin_id is not None:
                                admins_to_remove[stub_meta.name] = admin_id
                                admin_btimes[stub_meta.name] = btime
                            elif stub_meta.exists() or stub_meta.is_symlink():
                                raise ContentError("Working copy identity changed; inspect before purging.")
                    if admins_to_remove:
                        # Persist identity-bound removal intent (plus birth time and child-name
                        # snapshot for non-generation filesystems) before clearing admin contents.
                        admin_snapshots = {
                            admin_name: self._admin_snapshot_json(
                                worktrees_dir / admin_name, admin_btimes.get(admin_name)
                            )
                            for admin_name in admins_to_remove
                        }
                        with closing(self._worktree_db()) as db, db:
                            db.execute("BEGIN IMMEDIATE")
                            for admin_name, admin_id in admins_to_remove.items():
                                db.execute(
                                    "INSERT OR IGNORE INTO worktree_identities"
                                    "(root,name,wiki,work_device,work_inode,work_gen,meta_token,app_seal) "
                                    "VALUES('', ?, ?, -6, -6, NULL, ?, ?)",
                                    (
                                        f".purging-admin-{admin_name}",
                                        slug,
                                        _format_pruning_admin("PURGING_ADMIN", admin_name, admin_id),
                                        admin_snapshots[admin_name],
                                    ),
                                )
                        for admin_name, admin_id in admins_to_remove.items():
                            if lifecycle.safe_remove is lifecycle._DEFAULT_SAFE_REMOVE:
                                lifecycle.safe_remove_verified(
                                    worktrees_dir, admin_name, admin_id, require_present=False
                                )
                            else:
                                lifecycle.safe_remove(worktrees_dir, admin_name)
                    if not lifecycle.safe_children(worktrees_dir):
                        try:
                            worktrees_dir.rmdir()
                        except OSError:
                            pass
            self.clear_purge_identities(slug)
        else:
            # Record that all worktrees for slug have been purged before canonical repo
            # deletion begins so retries after partial repos/<slug> deletion do not fail
            # reading half-deleted .git/worktrees metadata.
            with closing(self._worktree_db()) as db, db:
                db.execute(
                    "INSERT INTO worktree_identities(root,name,wiki,work_device,work_inode,work_gen,meta_token) "
                    "VALUES('', ?, ?, -2, -2, NULL, 'WORKTREES_PURGED') ON CONFLICT(root,name,wiki) DO UPDATE SET "
                    "work_device=-2, work_inode=-2, work_gen=NULL, meta_token='WORKTREES_PURGED'",
                    (slug, slug),
                )

    def _validate_files(self, work, candidates):
        for raw in candidates:
            if not raw:
                continue
            path = content_path(raw.decode())
            full = work / path
            for parent in (full, *full.parents):
                if parent == work:
                    break
                if parent.is_symlink():
                    raise ContentError(f"{path}: symlinks are not supported in wiki content.")
            if full.is_file() and full.stat().st_size > self.settings.upload_limit:
                raise ContentError(
                    f"{path}: {full.stat().st_size} bytes exceeds the {self.settings.upload_limit}-byte limit."
                )
            if full.is_file() and not path.startswith("raw/") and path.endswith((".md", ".txt")):
                try:
                    full.read_text(encoding="utf-8")
                except UnicodeError as exc:
                    raise ContentError("Markdown and text files must contain UTF-8 text.") from exc

    def validate(self, work):
        # HEAD comparison includes staged edits, which `ls-files -m` would miss.
        changed = self.run(work, "diff", "--name-only", "-z", "HEAD").split(b"\0")
        untracked = self.run(work, "ls-files", "-o", "--exclude-standard", "-z").split(b"\0")
        self._validate_files(work, changed + untracked)

    def validate_modes(self, work, *, staged=False):
        if staged:
            entries = self.run(work, "ls-files", "--stage", "-z").split(b"\0")
        else:
            entries = self.run(work, "ls-tree", "-r", "-z", "HEAD").split(b"\0")
        for entry in entries:
            if not entry:
                continue
            metadata, path = entry.split(b"\t", 1)
            if path.split(b"/", 1)[0].decode(errors="surrogateescape") not in CONTENT_DIRS:
                continue
            path = path.decode(errors="surrogateescape")
            content_path(path.removesuffix("/.gitignore") if path.endswith("/.gitignore") else path)
            if "/" not in path or metadata.split()[0] not in (b"100644", b"100755"):
                raise ContentError(f"{path}: wiki content must contain regular files inside content folders, "
                                   "without symlinks or nested repositories.")

    def validate_payloads(self, work, edited):
        """Admit this job's files before merging already accepted owner changes."""
        self.run(work, "diff", "--cached", "--quiet", "HEAD", "--")
        for path in edited:
            content_path(path)
            entry = self.run(work, "ls-tree", "-l", "-z", "HEAD", "--", ":(literal)" + path)
            if not entry:
                continue  # Deletions carry no new payload.
            size = int(entry.split(b"\t", 1)[0].split()[3])
            spec = "HEAD:" + path
            attr = self.run(work, "check-attr", "--cached", "-z", "filter", "--", path).split(b"\0")[2]
            if attr == b"lfs":
                pointer = self.run(work, "cat-file", "blob", spec) if size <= 1024 else b""
                match = LFS_POINTER.fullmatch(pointer)
                if not match:
                    raise ContentError(f"{path}: an incoming LFS file must contain a valid pointer.")
                size = int(match[2])
            if size > self.settings.upload_limit:
                raise ContentError(f"{path}: {size} bytes exceeds the {self.settings.upload_limit}-byte limit.")
            if not path.startswith("raw/") and path.endswith((".md", ".txt")):
                # Derived text must be UTF-8; raw/ preserves original bytes even
                # with a misleading text suffix. Hydrate derived LFS text for checks.
                data = ((work / path).read_bytes() if attr == b"lfs"
                        else self.run(work, "cat-file", "blob", spec))
                try:
                    data.decode("utf-8")
                except UnicodeError:
                    raise ContentError(f"{path}: Markdown and text files must contain UTF-8 text.") from None

    def _push_commit(self, wiki, repo, work, base, validate_content=True, prepared=None, job_id=None,
                     merge_concurrent=True, require_evidence=False, preserved_paths=()):
        edited = [p.decode() for p in self.run(work, "diff", "--no-renames", "--diff-filter=AMT", "--name-only", "-z",
                                             base, "HEAD").split(b"\0") if p]
        if validate_content:
            self.validate_modes(work)
            self.validate_payloads(work, [path for path in edited if path not in preserved_paths])
            if job_id:
                self.validate_citations(work, base, job_id, edited, require_evidence=require_evidence)
        # A concurrent laptop push uses a normal merge; conflicts retain the worktree.
        self.run(work, "fetch", "origin", "main")
        latest = self.run(work, "rev-parse", "origin/main").decode().strip()
        if latest != base:
            if not merge_concurrent:
                raise ContentError("The wiki changed during publication. Inspect the new head before retrying.")
            self.run(work, "merge", "--no-edit", latest)
        if validate_content:
            # Owner pushes are already accepted. Recheck structure and citations,
            # without applying admission limits to their content.
            self.validate_modes(work)
            if job_id:
                self.validate_citations(work, base, job_id, edited, require_evidence=require_evidence)
        revision = self.revision(work)
        self.lfs(work, wiki, "push", "origin", revision, timeout=600)
        if prepared is not None:
            prepared(revision)
        self.run(work, "push", "--porcelain", "origin", revision + ":refs/heads/main")
        # Canonical readers see a commit only after the remote accepted it.
        try:
            self.run(repo, "fetch", "origin", "main")
            self.run(repo, "merge", "--ff-only", "origin/main")
        except GitError:
            # The remote accepted this revision. A stale reader can retry normal sync.
            log.warning("Published revision %s; canonical refresh needs retry", revision)
        return revision

    def validate_citations(self, work, base, job_id, paths, *, require_evidence=False):
        from .citations import validate_edits

        available = set(self.list_files(work))
        changed, previous = {}, {}
        old_paths = set(self.list_files(work, base))
        for path in paths:
            if path in available and path.startswith(("wiki/", "output/")) and path.endswith(".md"):
                changed[path] = self.run(work, "show", "HEAD:" + path).decode("utf-8")
                if path in old_paths:
                    previous[path] = self.run(work, "show", base + ":" + path).decode("utf-8")
        reference = f"reference/{job_id}.txt"
        validate_edits(changed, previous, available, reference if reference in available else None,
                       require_evidence=require_evidence)

    def rewrite_ingest_citations(self, work, paths, moves):
        from .refile import rewrite_references

        changed = self.run(work, "diff", "--name-only", "-z", "HEAD").split(b"\0")
        changed += self.run(work, "ls-files", "-o", "--exclude-standard", "-z").split(b"\0")
        targets = sorted({os.fsdecode(path) for path in changed if path.startswith((b"wiki/", b"output/"))})
        rewrite_references(work, paths, moves, targets=targets)

    def changed(self, work):
        """Whether a working copy differs from its commit in any way, including untracked files."""
        return bool(self.run(work, "status", "--porcelain", "-z", "--untracked-files=all"))

    def publish(self, wiki, repo, work, base, subject, job_id, prepared=None, *, client_id=None,
                require_evidence=False, new_references_only=False):
        self.validate(work)
        self.run(work, "add", "--all", "--", *sorted(CONTENT_DIRS))
        self.validate_modes(work, staged=True)
        if new_references_only:
            changes = self.run(work, "diff", "--cached", "--no-renames", "--name-status", "-z").split(b"\0")[:-1]
            for status, path in zip(changes[::2], changes[1::2], strict=True):
                if status != b"A" or not path.startswith(b"reference/") or not path.endswith((b".txt", b".json")):
                    raise ContentError("Reference backfill may only add new reference text and source accounting.")
        client = f"\nClient: {client_id}" if client_id else ""
        title = "Maintain wiki" if require_evidence else "Ingest source"
        self.run(work, "commit", "-m", f"{title}\n\nPrincipal: {subject}\nJob: {job_id}{client}")
        return self._push_commit(wiki, repo, work, base, prepared=prepared, job_id=job_id,
                                 require_evidence=require_evidence)

    def _make_tree_writable(self, root, name, *, expected_id):
        """Ensure subdirectories under ``root / name`` are owner-writable and safe for Git removal.

        Verifies ``(st_dev, st_ino) == expected_id`` before modifying permissions so a
        concurrently replaced directory is never touched. Walks iteratively with O(1)
        open descriptors so deep trees never hit RecursionError or EMFILE, repairs
        unreadable mode-000 directories via ``O_PATH`` + ``/proc/self/fd``, and removes
        nested entries approaching Linux ``PATH_MAX`` (4,096 bytes) via ``dir_fd`` before
        ``git worktree remove --force`` runs so Git cannot fail with ``ENAMETOOLONG``
        after dropping the registration and strand files on disk.
        """
        from .lifecycle import _directory, _open_writable_dir, _remove_subtree_at

        base_bytes = len(os.fsencode(Path(root) / name))

        def scan_dir(dir_fd, prefix, prefix_bytes):
            subdirs = []
            for sub in os.listdir(dir_fd):
                entry_bytes = prefix_bytes + 1 + len(os.fsencode(sub))
                try:
                    info = os.stat(sub, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                entry_id = (info.st_dev, info.st_ino)
                if (
                    (entry_bytes >= SAFE_GIT_PATH_BYTES or len(prefix) >= SAFE_GIT_DEPTH)
                    and not (not prefix and sub == ".git")
                ):
                    _remove_subtree_at(dir_fd, sub, expected_id=entry_id)
                    continue
                if stat.S_ISDIR(info.st_mode):
                    subdirs.append(((*prefix, (sub, entry_id)), entry_bytes))
            return subdirs

        try:
            root_fd = _directory(root)
        except FileNotFoundError:
            return
        try:
            try:
                work_fd = _open_writable_dir(root_fd, name, require_id=expected_id)
            except FileNotFoundError:
                return
            try:
                stack = scan_dir(work_fd, (), base_bytes)
                while stack:
                    rel, rel_bytes = stack.pop()
                    parent_fd = work_fd
                    owned_parent = False
                    try:
                        for comp, comp_id in rel[:-1]:
                            nxt = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                            opened = os.fstat(nxt)
                            if (opened.st_dev, opened.st_ino) != comp_id:
                                os.close(nxt)
                                raise ContentError("Working copy identity changed; inspect before cleanup.")
                            if owned_parent:
                                os.close(parent_fd)
                            parent_fd = nxt
                            owned_parent = True
                        leaf, leaf_id = rel[-1]
                        child_fd = _open_writable_dir(parent_fd, leaf, require_id=leaf_id)
                        try:
                            stack.extend(scan_dir(child_fd, rel, rel_bytes))
                        finally:
                            os.close(child_fd)
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    finally:
                        if owned_parent:
                            os.close(parent_fd)
            finally:
                os.close(work_fd)
        finally:
            os.close(root_fd)

    def _clear_worktree_contents(self, root, name, *, expected_id, verify_fd=None):
        """Remove all entries inside ``root / name`` except regular ``.git`` using O(1) fds.

        Re-verifies ``expected_id`` (and ``verify_fd`` when supplied) on the opened directory
        descriptor before unlinking anything so ``git worktree remove --force`` only has to
        unlink ``.git`` and rmdir an empty directory (immune to both PATH_MAX and RLIMIT_NOFILE).
        """
        from .lifecycle import _directory, _open_writable_dir, _remove_subtree_at

        try:
            root_fd = _directory(root)
        except FileNotFoundError:
            return
        try:
            try:
                work_fd = _open_writable_dir(root_fd, name, require_id=expected_id)
            except FileNotFoundError:
                return
            try:
                if verify_fd is not None:
                    verify_fd(work_fd)
                for sub in os.listdir(work_fd):
                    try:
                        info = os.stat(sub, dir_fd=work_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if sub == ".git" and stat.S_ISREG(info.st_mode):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        _remove_subtree_at(work_fd, sub, expected_id=(info.st_dev, info.st_ino))
                    else:
                        try:
                            os.unlink(sub, dir_fd=work_fd)
                        except FileNotFoundError:
                            pass
            finally:
                os.close(work_fd)
        finally:
            os.close(root_fd)

    def _is_initializing_lock(self, metadata, *, propagate_io_errors=False) -> bool:
        """Return True iff metadata/locked is a regular file containing Git's initializing sentinel."""
        from .lifecycle import safe_children

        locked = metadata / "locked"
        if locked.is_symlink() or "locked" not in safe_children(metadata):
            return False
        try:
            return self._local_metadata(locked) == "initializing"
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            return False
        except ContentError:
            return False

    def _is_early_initializing_stub(
        self, metadata, root, name, owned_names, *, propagate_io_errors=False, require_gitdir=False
    ) -> bool:
        """Return True iff `metadata` is an application-owned early checkout crash stub.

        Git creates `.git/worktrees/<name>/locked` (`initializing`), then `gitdir`,
        then `checkout/.git`, then `HEAD`, then `commondir` (builtin/worktree.c).
        A crash before `commondir` is written leaves `children <= {"locked", "gitdir", "HEAD"}`
        with `"locked"` set to `initializing`.
        """
        from .lifecycle import safe_children

        if name not in owned_names or metadata.is_symlink() or not metadata.is_dir():
            return False
        try:
            children = set(safe_children(metadata))
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            return False
        except ContentError:
            return False
        if not children or not children <= {"locked", "gitdir", "HEAD"} or "locked" not in children:
            return False
        if require_gitdir and "gitdir" not in children:
            return False
        for child in children:
            try:
                cst = (metadata / child).lstat()
            except OSError as exc:
                if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise
                return False
            if not stat.S_ISREG(cst.st_mode):
                return False
        if not self._is_initializing_lock(metadata, propagate_io_errors=propagate_io_errors):
            return False
        if "gitdir" in children:
            gitdir = metadata / "gitdir"
            try:
                link = self._metadata_path(metadata, self._local_metadata(gitdir))
            except OSError as exc:
                if propagate_io_errors and exc.errno not in (
                    errno.ENOENT,
                    errno.ENOTDIR,
                    errno.ELOOP,
                    errno.EISDIR,
                    errno.ENXIO,
                ):
                    raise
                return False
            except ContentError:
                return False
            if link != root / name / ".git":
                return False
        return True

    def _match_early_initializing_stub(self, metadata, unsealed_app_by_name):
        """Return ``(stub_root, work_name)`` if ``metadata`` is an unambiguous early Git add stub.

        Handles numbered Git admin directories (e.g. ``common1`` for a second checkout named
        ``common`` in another recorded workspace root) by matching every candidate base name
        formed by stripping trailing digits and requiring ``gitdir`` when present to point to
        ``stub_root / work_name / '.git'``.
        """
        admin_name = metadata.name
        cand_names = [admin_name]
        trimmed = admin_name
        while len(trimmed) > 1 and trimmed[-1].isdigit():
            trimmed = trimmed[:-1]
            cand_names.append(trimmed)
        matches: list[tuple[Path, str]] = []
        for work_name in cand_names:
            for cand_root in unsealed_app_by_name.get(work_name, ()):
                if self._is_early_initializing_stub(metadata, cand_root, work_name, {work_name}):
                    matches.append((cand_root, work_name))
        return matches[0] if len(matches) == 1 else None

    def _early_worktree_owner(self, work, *, propagate_io_errors=False):
        """Identify owner of a checkout dir crashed after `.git` pointer creation, before `commondir`."""
        gitfile = work / ".git"
        if gitfile.is_symlink():
            return None
        pointer = self._local_metadata(gitfile)
        if not pointer.startswith("gitdir: "):
            return None
        metadata = self._metadata_path(work, pointer[8:])
        try:
            owner_slug, dotgit, worktrees, identifier = metadata.relative_to(self.root.absolute()).parts
        except ValueError:
            return None
        if (
            dotgit != ".git"
            or worktrees != "worktrees"
            or not identifier
            or not re.fullmatch(re.escape(work.name) + r"[0-9]*", identifier)
        ):
            return None
        self._canonical_repo(owner_slug)
        app_names = {
            row["name"]
            for row in self._app_owned_worktrees(owner_slug)
            if row["root"] == str(work.parent.absolute()) and row["work_dev"] is None
        }
        if self._is_early_initializing_stub(
            metadata,
            work.parent.absolute(),
            work.name,
            app_names,
            propagate_io_errors=propagate_io_errors,
            require_gitdir=True,
        ):
            return owner_slug
        return None

    def _is_partial_pruning_stub_dir(self, metadata, root, work_name, *, propagate_io_errors=False) -> bool:
        """Return True iff `metadata` is a partially-removed early-stub admin directory."""
        from .lifecycle import safe_children

        if metadata.is_symlink() or not metadata.is_dir():
            return False
        try:
            children = set(safe_children(metadata))
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            return False
        except ContentError:
            return False
        if not children <= {"locked", "gitdir", "HEAD"}:
            return False
        for child in children:
            try:
                cst = (metadata / child).lstat()
            except OSError as exc:
                if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise
                return False
            if not stat.S_ISREG(cst.st_mode):
                return False
        if "gitdir" in children:
            try:
                link = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
            except OSError as exc:
                if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise
                return False
            except ContentError:
                return False
            if link != root / work_name / ".git":
                return False
        if "locked" in children and not self._is_initializing_lock(
            metadata, propagate_io_errors=propagate_io_errors
        ):
            return False
        return True

    @staticmethod
    def _admin_dir_identity(metadata, *, return_btime=False, propagate_io_errors=False):
        """Return ``(st_dev, st_ino, fs_gen)`` (and optional birth time) of a non-symlink Git admin dir."""
        from .lifecycle import _dir_identity, _directory, _fd_birthtime_ns

        try:
            parent_fd = _directory(metadata.parent)
        except FileNotFoundError:
            return (None, None) if return_btime else None
        except (ContentError, OSError):
            if propagate_io_errors:
                raise
            return (None, None) if return_btime else None
        try:
            try:
                afd = os.open(metadata.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            except FileNotFoundError:
                return (None, None) if return_btime else None
            except OSError as exc:
                if propagate_io_errors and exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                    raise
                return (None, None) if return_btime else None
            try:
                try:
                    ident = _dir_identity(afd)
                    if return_btime:
                        return ident, _fd_birthtime_ns(afd)
                    return ident
                except OSError:
                    if propagate_io_errors:
                        raise
                    return (None, None) if return_btime else None
            finally:
                os.close(afd)
        finally:
            os.close(parent_fd)

    @staticmethod
    def _admin_snapshot_json(metadata, btime: int | None) -> str:
        """Encode admin directory birth time and top-level child names as JSON for recovery."""
        from .lifecycle import safe_children

        return json.dumps({"children": sorted(safe_children(metadata)), "btime": btime})

    def _is_partial_pruning_mid_dir(
        self,
        metadata,
        root,
        work_name,
        slug,
        *,
        allow_index=False,
        has_gen=False,
        allowed_children=None,
        propagate_io_errors=False,
    ) -> bool:
        """Return True iff `metadata` is a partially-removed Git worktree admin directory."""
        from .lifecycle import safe_children

        if metadata.is_symlink() or not metadata.is_dir():
            return False
        try:
            children = set(safe_children(metadata))
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            return False
        except ContentError:
            return False
        if not has_gen:
            permitted = allowed_children if allowed_children is not None else _GIT_ADMIN_FILES
            if not children <= permitted:
                return False
        if not allow_index and "index" in children:
            return False
        for child in children:
            if (metadata / child).is_symlink():
                return False
        if "gitdir" in children and root is not None:
            try:
                link = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
            except OSError as exc:
                if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise
                return False
            except ContentError:
                return False
            if link != root / work_name / ".git":
                return False
        if "commondir" in children:
            try:
                common = self._metadata_path(metadata, self._local_metadata(metadata / "commondir"))
            except OSError as exc:
                if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise
                return False
            except ContentError:
                return False
            if common != self.repo(slug).absolute() / ".git":
                return False
        if not allow_index and "locked" in children and not self._is_initializing_lock(
            metadata, propagate_io_errors=propagate_io_errors
        ):
            return False
        return True

    def _purging_admin_tokens(self, slug) -> list[tuple[str, str]]:
        """Return persisted ``(meta_token, app_seal)`` pairs for PURGING_ADMIN rows (root='')."""
        if not self.worktree_ledger.exists():
            return []
        with closing(self._worktree_db()) as db:
            rows = db.execute(
                "SELECT meta_token, app_seal FROM worktree_identities WHERE wiki=? AND root='' AND work_device=-6",
                (slug,),
            ).fetchall()
        return [(r["meta_token"], r["app_seal"]) for r in rows]

    def _detached_prune_intents(self, slug) -> list[tuple[str, str, str, str, str]]:
        """Return ``(row_name, stub_root, work_name, meta_token, app_seal)`` for detached PRUNING_STUB rows."""
        if not self.worktree_ledger.exists():
            return []
        with closing(self._worktree_db()) as db:
            rows = db.execute(
                "SELECT name, meta_token, app_seal FROM worktree_identities "
                "WHERE wiki=? AND root='' AND work_device=-8",
                (slug,),
            ).fetchall()
        out: list[tuple[str, str, str, str, str]] = []
        for r in rows:
            stub_root = ""
            work_name = ""
            raw = r["app_seal"]
            if raw and raw.startswith("{"):
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("root"), str):
                        stub_root = parsed["root"]
                    if isinstance(parsed.get("work_name"), str):
                        work_name = parsed["work_name"]
            out.append((r["name"], stub_root, work_name, r["meta_token"], raw))
        return out

    def _has_committed_admin_intent(self, admin_name, identities, slug) -> bool:
        """Return True iff any committed admin-removal intent is recorded for ``admin_name``."""
        for bound in identities.values():
            parsed = _parse_pruning_admin(bound[3])
            if parsed is not None and parsed[1] == admin_name:
                return True
        for token, _snap in self._purging_admin_tokens(slug):
            parsed = _parse_pruning_admin(token)
            if parsed is not None and parsed[1] == admin_name:
                return True
        for _row_name, _stub_root, _work_name, token, _snap in self._detached_prune_intents(slug):
            parsed = _parse_pruning_admin(token)
            if parsed is not None and parsed[1] == admin_name:
                return True
        return False

    @staticmethod
    def _parse_admin_snapshot(raw: str) -> tuple[set[str] | None, int | None]:
        if not raw or raw[0] not in "{[":
            return None, None
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None, None
        if isinstance(parsed, dict):
            children = parsed.get("children")
            btime = parsed.get("btime")
            child_set = (
                set(children)
                if isinstance(children, list) and all(isinstance(x, str) for x in children)
                else None
            )
            btime_int = btime if isinstance(btime, int) and not isinstance(btime, bool) else None
            return child_set, btime_int
        if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
            return set(parsed), None
        return None, None

    def _match_pruning_stub(self, admin_name, metadata, identities, slug, *, propagate_io_errors=False):
        """Return ``(kind, stub_root, work_name, admin_id)`` if ``metadata`` matches a committed prune intent."""
        actual_admin_id, actual_btime = self._admin_dir_identity(
            metadata, return_btime=True, propagate_io_errors=propagate_io_errors
        )
        if actual_admin_id is None:
            return None
        matches = []
        candidates: list[tuple[str, str, str, str]] = [
            (stub_root, work_name, bound[3], bound[4]) for (stub_root, work_name), bound in identities.items()
        ]
        for token, snap in self._purging_admin_tokens(slug):
            candidates.append(("", admin_name, token, snap))
        for _row_name, stub_root, work_name, token, snap in self._detached_prune_intents(slug):
            candidates.append((stub_root, work_name, token, snap))
        for stub_root, work_name, token, snap in candidates:
            parsed = _parse_pruning_admin(token)
            if parsed is None:
                continue
            kind, recorded_admin, recorded_admin_id = parsed
            if recorded_admin != admin_name or recorded_admin_id is None:
                continue
            if actual_admin_id[:2] != recorded_admin_id[:2]:
                continue
            if (
                actual_admin_id[2] is not None
                and recorded_admin_id[2] is not None
                and actual_admin_id[2] != recorded_admin_id[2]
            ):
                continue
            allowed_children, recorded_btime = self._parse_admin_snapshot(snap)
            gen_verified = (
                actual_admin_id[2] is not None
                and recorded_admin_id[2] is not None
                and actual_admin_id[2] == recorded_admin_id[2]
            )
            btime_verified = (
                recorded_btime is not None and actual_btime is not None and actual_btime == recorded_btime
            )
            if recorded_btime is not None and actual_btime != recorded_btime:
                continue
            if not gen_verified and not btime_verified:
                continue
            if kind == "PURGING_ADMIN":
                if self._is_partial_pruning_mid_dir(
                    metadata,
                    None,
                    work_name,
                    slug,
                    allow_index=True,
                    has_gen=gen_verified,
                    allowed_children=allowed_children,
                    propagate_io_errors=propagate_io_errors,
                ):
                    matches.append((kind, None, work_name, actual_admin_id))
            elif kind == "PRUNING_MID":
                if stub_root and self._is_partial_pruning_mid_dir(
                    metadata,
                    Path(stub_root),
                    work_name,
                    slug,
                    allow_index=False,
                    has_gen=gen_verified,
                    allowed_children=allowed_children,
                    propagate_io_errors=propagate_io_errors,
                ):
                    matches.append((kind, Path(stub_root), work_name, actual_admin_id))
            elif stub_root and self._is_partial_pruning_stub_dir(
                metadata, Path(stub_root), work_name, propagate_io_errors=propagate_io_errors
            ):
                matches.append((kind, Path(stub_root), work_name, actual_admin_id))
        unique_matches = list(dict.fromkeys(matches))
        non_admin = [m for m in unique_matches if m[0] != "PURGING_ADMIN"]
        if len(non_admin) == 1:
            return non_admin[0]
        if not non_admin and len(unique_matches) == 1:
            return unique_matches[0]
        return None

    def pending_pruning_stub_names(self, slug) -> list[str]:
        """Return worktree names in the current workspace root with an unfinished prune or add intent."""
        if not self.worktree_ledger.exists():
            return []
        root_str = str(self.settings.workspace_dir.absolute())
        names = {
            name
            for (ident_root, name), bound in self._worktree_identities(slug).items()
            if ident_root == root_str
            and bound[:2] != (-1, -1)
            and (_is_pruning_stub(bound[3]) or (bound[:2] == (-7, -7) and _is_adding_worktree(bound[3])))
        }
        for _row_name, stub_root, work_name, token, _snap in self._detached_prune_intents(slug):
            if stub_root == root_str and work_name and _is_pruning_stub(token):
                names.add(work_name)
        return sorted(names)

    @staticmethod
    def _parse_empty_work_identity(snap: str) -> tuple[int, int, int | None, str] | None:
        """Extract ``(dev, ino, gen, '')`` from an intent's JSON ``empty_work`` field, if recorded."""
        if not snap or not snap.startswith("{"):
            return None
        try:
            parsed = json.loads(snap)
        except ValueError:
            return None
        ew = parsed.get("empty_work") if isinstance(parsed, dict) else None
        if not (isinstance(ew, list) and len(ew) == 4):
            return None
        rec_dev, rec_ino, rec_gen, _rec_btime = ew
        if not (
            isinstance(rec_dev, int)
            and not isinstance(rec_dev, bool)
            and isinstance(rec_ino, int)
            and not isinstance(rec_ino, bool)
        ):
            return None
        gen_val = rec_gen if isinstance(rec_gen, int) and not isinstance(rec_gen, bool) else None
        return (rec_dev, rec_ino, gen_val, "")

    def _match_empty_work_intent(
        self, work_path, slug, identities, *, admin_name=None, allow_early_git=None, propagate_io_errors=False
    ) -> tuple[int, int, int | None] | None:
        """Return live ``(dev, ino, gen)`` iff ``work_path`` matches a committed early-stub empty-work intent."""
        from .lifecycle import safe_children

        if work_path.is_symlink() or not work_path.is_dir():
            return None
        try:
            children = set(safe_children(work_path))
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            return None
        except ContentError:
            return None
        if children:
            if allow_early_git is None or not self._is_early_checkout_dir(
                work_path, allow_early_git, propagate_io_errors=propagate_io_errors
            ):
                return None
        root_str = str(work_path.parent)
        work_name = work_path.name
        candidate_snaps: list[tuple[str, str]] = []
        bound = identities.get((root_str, work_name))
        if bound is not None and _is_pruning_stub(bound[3]):
            candidate_snaps.append((bound[3], bound[4]))
        for _row_name, stub_root, wname, token, snap in self._detached_prune_intents(slug):
            if stub_root == root_str and wname == work_name and _is_pruning_stub(token):
                candidate_snaps.append((token, snap))
        if not candidate_snaps:
            return None
        actual_id, actual_btime = self._admin_dir_identity(
            work_path, return_btime=True, propagate_io_errors=propagate_io_errors
        )
        if actual_id is None:
            return None
        for token, snap in candidate_snaps:
            if admin_name is not None and _pruning_stub_admin(token) != admin_name:
                continue
            if not snap or not snap.startswith("{"):
                continue
            try:
                parsed = json.loads(snap)
            except ValueError:
                continue
            ew = parsed.get("empty_work") if isinstance(parsed, dict) else None
            if not (isinstance(ew, list) and len(ew) == 4):
                continue
            rec_dev, rec_ino, rec_gen, rec_btime = ew
            if not (isinstance(rec_dev, int) and isinstance(rec_ino, int)):
                continue
            if actual_id[:2] != (rec_dev, rec_ino):
                continue
            if actual_id[2] is not None and rec_gen is not None and actual_id[2] != rec_gen:
                continue
            gen_verified = actual_id[2] is not None and rec_gen is not None and actual_id[2] == rec_gen
            btime_verified = rec_btime is not None and actual_btime is not None and actual_btime == rec_btime
            if rec_btime is not None and actual_btime != rec_btime:
                continue
            if gen_verified or btime_verified:
                return actual_id
        return None

    def _is_early_checkout_dir(self, candidate_work, metadata, *, propagate_io_errors=False) -> bool:
        """Return True iff `candidate_work` is empty or has a bidirectional early `.git` link to `metadata`."""
        from .lifecycle import safe_children

        if candidate_work.is_symlink() or not candidate_work.is_dir():
            return False
        try:
            children = set(safe_children(candidate_work))
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            return False
        except ContentError:
            return False
        if not children:
            return True
        if children != {".git"}:
            return False
        gitfile = candidate_work / ".git"
        try:
            gf_st = gitfile.lstat()
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            return False
        if not stat.S_ISREG(gf_st.st_mode):
            return False
        try:
            pointer = self._local_metadata(gitfile)
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (
                errno.ENOENT,
                errno.ENOTDIR,
                errno.ELOOP,
                errno.EISDIR,
                errno.ENXIO,
            ):
                raise
            return False
        except ContentError:
            return False
        if not (pointer.startswith("gitdir: ") and self._metadata_path(candidate_work, pointer[8:]) == metadata):
            return False
        # Require a bidirectional backlink from `metadata/gitdir` (written before `checkout/.git`
        # in Git's `builtin/worktree.c`) so a one-way `.git` pointer alone is never trusted.
        gitdir = metadata / "gitdir"
        try:
            gd_st = gitdir.lstat()
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            return False
        if not stat.S_ISREG(gd_st.st_mode):
            return False
        try:
            back = self._metadata_path(metadata, self._local_metadata(gitdir))
        except OSError as exc:
            if propagate_io_errors and exc.errno not in (
                errno.ENOENT,
                errno.ENOTDIR,
                errno.ELOOP,
                errno.EISDIR,
                errno.ENXIO,
            ):
                raise
            return False
        except ContentError:
            return False
        return back == gitfile

    def orphaned_legacy_worktree_row_names(self, slug) -> list[str]:
        """List pre-hardening `worktrees`-only rows whose checkout and Git admin dir are both absent."""
        root = self.settings.workspace_dir.absolute()
        if root.is_symlink() or not root.is_dir():
            return []
        repo = self.root.absolute() / slug
        worktrees_dir = repo / ".git/worktrees"
        if worktrees_dir.is_symlink():
            return []
        with closing(self._worktree_db()) as db:
            rows = db.execute(
                "SELECT w.name FROM worktrees w "
                "WHERE w.wiki=? AND w.root=? "
                "AND NOT EXISTS (SELECT 1 FROM app_worktrees a WHERE a.root=w.root AND a.name=w.name) "
                "AND NOT EXISTS ("
                "SELECT 1 FROM worktree_identities i WHERE i.root=w.root AND i.name=w.name AND i.wiki=w.wiki"
                ") "
                "ORDER BY w.name",
                (slug, str(root)),
            ).fetchall()
        candidates: list[str] = []
        for row in rows:
            name = row["name"]
            work = root / name
            admin = worktrees_dir / name
            if work.exists() or work.is_symlink() or admin.exists() or admin.is_symlink():
                continue
            candidates.append(name)
        return candidates

    def prune_orphaned_legacy_worktree_rows(self, slug, allowed_work_names) -> list[str]:
        """Remove verified terminal-job legacy `worktrees`-only rows whose checkout and Git admin dir are absent.

        Caller must hold copy_lock, write_lock(slug), access_lock(slug), and lock(slug).
        Validates every recorded workspace root identity across `worktree-ownership.db`
        before deleting any row so an unmounted or replaced workspace volume fails closed.
        """
        allowed = set(allowed_work_names)
        if not allowed:
            return []
        repo = self._canonical_repo(slug)
        dotgit = repo / ".git"
        if dotgit.is_symlink() or not dotgit.is_dir():
            return []
        worktrees_dir = dotgit / "worktrees"
        if worktrees_dir.is_symlink():
            return []
        root = self.settings.workspace_dir.absolute()
        root_str, root_dev, root_ino = self._workspace_identity(root)
        self._validate_all_workspace_roots()
        pruned: list[str] = []
        with closing(self._worktree_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT w.name FROM worktrees w "
                "WHERE w.wiki=? AND w.root=? AND w.device=? AND w.inode=? "
                "AND NOT EXISTS (SELECT 1 FROM app_worktrees a WHERE a.root=w.root AND a.name=w.name) "
                "AND NOT EXISTS ("
                "SELECT 1 FROM worktree_identities i WHERE i.root=w.root AND i.name=w.name AND i.wiki=w.wiki"
                ") "
                "ORDER BY w.name",
                (slug, root_str, root_dev, root_ino),
            ).fetchall()
            for row in rows:
                name = row["name"]
                if name not in allowed:
                    continue
                work = root / name
                admin = worktrees_dir / name
                if work.exists() or work.is_symlink() or admin.exists() or admin.is_symlink():
                    continue
                cursor = db.execute(
                    "DELETE FROM worktrees WHERE root=? AND name=? AND wiki=? AND device=? AND inode=?",
                    (root_str, name, slug, root_dev, root_ino),
                )
                if cursor.rowcount:
                    pruned.append(name)
        return pruned

    def prune_stale_worktree_metadata(self, slug, allowed_work_names):
        """Remove individually verified terminal-job dangling worktree stubs.

        Caller must hold copy_lock, write_lock(slug), access_lock(slug), and
        lock(slug) so no checkout or backup is in flight. Validates EVERY recorded
        workspace root identity across `worktree-ownership.db` before deleting any
        metadata so an unmounted or replaced workspace volume always fails closed.
        Requires BOTH an ownership record in `worktree-ownership.db` for `slug`
        AND membership in `allowed_work_names` (verified terminal catalog jobs for
        `slug`) so operator-created worktrees (including `--no-checkout --lock
        --reason initializing`, even if backfilled by another wiki's purge or with
        a stale `index.lock`) can never be deleted:
        - Early-crash stub: directory containing only `locked` (`initializing`) or
          `{"locked", "gitdir"}` before `commondir` is written, whose checkout dir
          is absent, empty, or contains only its `.git` pointer back to the stub.
        - Mid-checkout / dangling stub: entry whose `commondir` and `gitdir` point
          to this canonical repo and an absent `workspace_dir / <work_name>`, and
          either unlocked OR `locked` is `initializing` with an unfinished
          `index.lock` and no completed `index`.
        """
        from .lifecycle import safe_children, safe_remove

        repo = self._canonical_repo(slug)
        dotgit = repo / ".git"
        if dotgit.is_symlink() or not dotgit.is_dir():
            return []
        root = self.settings.workspace_dir.absolute()
        self._workspace_identity(root)
        # Validate every recorded workspace root across all wikis before touching any Git metadata.
        self._validate_all_workspace_roots()
        app_owned = self._app_owned_worktrees(slug)
        allowed = set(allowed_work_names)
        unsealed_eligible = {
            row["name"] for row in app_owned if row["root"] == str(root) and row["work_dev"] is None
        } & allowed
        if not unsealed_eligible:
            return []
        worktrees_dir = dotgit / "worktrees"
        if worktrees_dir.is_symlink():
            return []
        has_worktrees_dir = worktrees_dir.is_dir()

        identities = self._worktree_identities(slug)
        with closing(self._worktree_db()) as db:
            all_scan_roots = sorted(
                {
                    root,
                    *(
                        Path(r["root"])
                        for r in db.execute(
                            "SELECT DISTINCT root FROM worktrees "
                            "UNION SELECT DISTINCT root FROM app_worktrees "
                            "UNION SELECT DISTINCT root FROM worktree_identities WHERE root != ''"
                        ).fetchall()
                    ),
                }
            )
        live_own_git: dict[Path, Path] = {}
        if has_worktrees_dir:
            for existing_admin in safe_children(worktrees_dir):
                existing_meta = worktrees_dir / existing_admin
                if existing_meta.is_symlink() or not existing_meta.is_dir():
                    continue
                try:
                    existing_link = self._metadata_path(existing_meta, self._local_metadata(existing_meta / "gitdir"))
                except (ContentError, FileNotFoundError, OSError):
                    continue
                if (
                    existing_link.name != ".git"
                    or not existing_link.parent.exists()
                    or existing_link.parent.is_symlink()
                ):
                    continue
                try:
                    back = self._local_metadata(existing_link)
                except (ContentError, FileNotFoundError, OSError):
                    continue
                if back.startswith("gitdir: ") and self._metadata_path(existing_link.parent, back[8:]) == existing_meta:
                    live_own_git[Path(os.path.abspath(str(existing_link.parent)))] = Path(
                        os.path.abspath(str(existing_meta))
                    )

        def absent_stub_safe_to_prune(work_name: str, stub_meta: Path | None = None, *, accounted_paths=()) -> bool:
            target_idents: list[tuple[int, int, int | None, str]] = []
            bound = identities.get((str(root), work_name))
            if bound is not None and bound[0] >= 0:
                target_idents.append((bound[0], bound[1], bound[2], bound[3]))
            if bound is not None and _is_pruning_stub(bound[3]):
                ew_ident = self._parse_empty_work_identity(bound[4])
                if ew_ident is not None:
                    target_idents.append(ew_ident)
            for _row_name, stub_root, wname, token, snap in self._detached_prune_intents(slug):
                if stub_root == str(root) and wname == work_name and _is_pruning_stub(token):
                    ew_ident = self._parse_empty_work_identity(snap)
                    if ew_ident is not None:
                        target_idents.append(ew_ident)
            stub_norm = Path(os.path.abspath(str(stub_meta))) if stub_meta is not None else None
            exempt = {p: m for p, m in live_own_git.items() if stub_norm is None or m != stub_norm}
            try:
                self._scan_nested_relocations(
                    slug,
                    all_scan_roots,
                    target_idents,
                    (),
                    accounted_paths=accounted_paths,
                    scan_own_git=True,
                    exempt_live_git=exempt,
                )
            except (ContentError, OSError):
                return False
            return True

        def remove_admin_verified(admin_name: str, expected_admin_id: tuple[int, int, int | None]) -> None:
            from . import lifecycle

            if lifecycle.safe_remove is lifecycle._DEFAULT_SAFE_REMOVE:
                lifecycle.safe_remove_verified(worktrees_dir, admin_name, expected_admin_id, require_present=False)
            else:
                lifecycle.safe_remove(worktrees_dir, admin_name)

        def record_prune_intent(
            work_name: str,
            admin_name: str,
            admin_id: tuple[int, int, int | None],
            snap: str,
            *,
            empty_work: tuple[tuple[int, int, int | None], int | None] | None = None,
        ) -> None:
            token = _format_pruning_admin("PRUNING_STUB", admin_name, admin_id)
            root_str, root_dev, root_ino = self._workspace_identity(root)
            snap_obj = json.loads(snap) if snap.startswith("{") else {}
            if empty_work is not None:
                ew_id, ew_btime = empty_work
                snap_obj["empty_work"] = [ew_id[0], ew_id[1], ew_id[2], ew_btime]
            existing = identities.get((str(root), work_name))
            if existing is not None and not (
                (existing[:2] == (-1, -1) and existing[3] == "CLEANED")
                or (existing[:2] == (-7, -7) and _is_adding_worktree(existing[3]))
            ):
                # Preserve the prior checkout identity (e.g. a positive rollback binding) intact
                # while recording a separate detached admin-removal intent before any unlink.
                snap_obj["root"] = root_str
                snap_obj["work_name"] = work_name
                detached_snap = json.dumps(snap_obj)
                with closing(self._worktree_db()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "INSERT OR IGNORE INTO worktree_identities"
                        "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode,app_seal) "
                        "VALUES('', ?, ?, -8, -8, NULL, ?, ?, ?, ?)",
                        (f".pruning-stub-{admin_name}", slug, token, root_dev, root_ino, detached_snap),
                    )
                return
            stored_snap = json.dumps(snap_obj) if snap_obj else snap
            with closing(self._worktree_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "INSERT INTO worktree_identities"
                    "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode,app_seal) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(root,name,wiki) DO UPDATE SET "
                    "work_device=-5, work_inode=-5, work_gen=NULL, meta_token=excluded.meta_token, "
                    "root_device=excluded.root_device, root_inode=excluded.root_inode, app_seal=excluded.app_seal",
                    (root_str, work_name, slug, -5, -5, None, token, root_dev, root_ino, stored_snap),
                )
            identities[(root_str, work_name)] = (-5, -5, None, token, stored_snap)

        def record_mid_prune_intent(
            work_name: str, admin_name: str, admin_id: tuple[int, int, int | None], existing_bound, children_snap: str
        ) -> None:
            token = _format_pruning_admin("PRUNING_MID", admin_name, admin_id)
            root_str, root_dev, root_ino = self._workspace_identity(root)
            with closing(self._worktree_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE worktree_identities SET meta_token=?, root_device=?, root_inode=?, app_seal=? "
                    "WHERE root=? AND name=? AND wiki=?",
                    (token, root_dev, root_ino, children_snap, root_str, work_name, slug),
                )
            identities[(root_str, work_name)] = (
                existing_bound[0],
                existing_bound[1],
                existing_bound[2],
                token,
                children_snap,
            )

        unsealed_app_by_name: dict[str, list[Path]] = {}
        for app_row in app_owned:
            if app_row["work_dev"] is None:
                unsealed_app_by_name.setdefault(app_row["name"], []).append(Path(app_row["root"]))

        pruned_names: list[str] = []
        pruned_work_names: set[str] = set()
        if has_worktrees_dir:
            for name in safe_children(worktrees_dir):
                metadata = worktrees_dir / name
                if metadata.is_symlink() or not metadata.is_dir():
                    continue

                # Committed admin-removal intents ALWAYS take precedence over fresh Case 1 /
                # Case 2 discovery so a replacement admin dir at the same name can never be
                # re-classified and deleted.
                if self._has_committed_admin_intent(name, identities, slug):
                    resumed_match = self._match_pruning_stub(name, metadata, identities, slug)
                    if resumed_match is not None:
                        resumed_kind, resumed_root, resumed_work_name, resumed_admin_id = resumed_match
                        if (
                            resumed_kind != "PURGING_ADMIN"
                            and resumed_root is not None
                            and str(resumed_root) == str(root)
                            and resumed_work_name in unsealed_eligible
                        ):
                            candidate_work = root / resumed_work_name
                            if (
                                not candidate_work.exists()
                                and not candidate_work.is_symlink()
                                and absent_stub_safe_to_prune(resumed_work_name, stub_meta=metadata)
                            ):
                                remove_admin_verified(name, resumed_admin_id)
                                pruned_names.append(name)
                                pruned_work_names.add(resumed_work_name)
                            elif resumed_kind == "PRUNING_STUB":
                                empty_work_id = self._match_empty_work_intent(
                                    candidate_work, slug, identities, admin_name=name, allow_early_git=metadata
                                )
                                if empty_work_id is not None and absent_stub_safe_to_prune(
                                    resumed_work_name,
                                    stub_meta=metadata,
                                    accounted_paths={(str(root), resumed_work_name)},
                                ):
                                    try:
                                        self._assert_no_nested_foreign_storage(slug, [candidate_work])
                                    except (ContentError, OSError):
                                        continue
                                    from . import lifecycle as _lc

                                    if _lc.safe_remove is _lc._DEFAULT_SAFE_REMOVE:
                                        _lc.safe_remove_verified(
                                            root,
                                            resumed_work_name,
                                            empty_work_id,
                                            require_empty=not (candidate_work / ".git").exists(),
                                            require_present=False,
                                        )
                                    else:
                                        safe_remove(root, resumed_work_name)
                                    remove_admin_verified(name, resumed_admin_id)
                                    pruned_names.append(name)
                                    pruned_work_names.add(resumed_work_name)
                    continue

                # Case 1: early checkout crash after Git wrote locked='initializing' (and
                # optionally gitdir, checkout/.git, and HEAD), before commondir was written,
                # including numbered admin directories (e.g. `job1`) when the base name is occupied.
                early_match = self._match_early_initializing_stub(metadata, unsealed_app_by_name)
                if early_match is not None and early_match[0] == root and early_match[1] in unsealed_eligible:
                    work_name = early_match[1]
                    candidate_work = root / work_name
                    admin_id, admin_btime = self._admin_dir_identity(metadata, return_btime=True)
                    if admin_id is None:
                        continue
                    try:
                        admin_snap = self._admin_snapshot_json(metadata, admin_btime)
                    except (ContentError, OSError):
                        continue
                    if not candidate_work.exists() and not candidate_work.is_symlink():
                        if not absent_stub_safe_to_prune(work_name, stub_meta=metadata):
                            continue
                        record_prune_intent(work_name, name, admin_id, admin_snap)
                        remove_admin_verified(name, admin_id)
                        pruned_names.append(name)
                        pruned_work_names.add(work_name)
                    elif self._is_early_checkout_dir(candidate_work, metadata):
                        prior_bound = identities.get((str(root), work_name))
                        if (
                            prior_bound is not None
                            and prior_bound[0] >= 0
                            and not (candidate_work / ".git").exists()
                        ):
                            # An empty `.git`-less directory replacing a positively bound checkout
                            # path has no bidirectional link proving ownership; refuse to delete it
                            # or overwrite the prior positive binding.
                            continue
                        if not absent_stub_safe_to_prune(
                            work_name, stub_meta=metadata, accounted_paths={(str(root), work_name)}
                        ):
                            continue
                        try:
                            self._assert_no_nested_foreign_storage(slug, [candidate_work])
                        except (ContentError, OSError):
                            continue
                        cand_id, cand_btime = self._admin_dir_identity(candidate_work, return_btime=True)
                        if cand_id is None:
                            continue
                        record_prune_intent(
                            work_name, name, admin_id, admin_snap, empty_work=(cand_id, cand_btime)
                        )
                        from . import lifecycle as _lc

                        if _lc.safe_remove is _lc._DEFAULT_SAFE_REMOVE:
                            _lc.safe_remove_verified(
                                root,
                                work_name,
                                cand_id,
                                require_empty=not (candidate_work / ".git").exists(),
                                require_present=False,
                            )
                        else:
                            safe_remove(root, work_name)
                        remove_admin_verified(name, admin_id)
                        pruned_names.append(name)
                        pruned_work_names.add(work_name)
                    continue

                # Case 2: terminal-job mid-checkout interrupted initializing stub whose
                # gitdir targets an absent canonical workspace directory under workspace_dir.
                # Require a positive directory identity tied to this exact admin incarnation
                # (so a relocated `.git`-stripped partial checkout cannot be missed, even if
                # the job name was reused after a prior CLEANED or rollback checkout), never
                # prune unlocked or completed worktrees, and persist PRUNING_MID intent with
                # the admin directory's exact identity before removing it.
                try:
                    children = set(safe_children(metadata))
                except (ContentError, OSError):
                    continue
                if "commondir" not in children or "gitdir" not in children:
                    continue
                if (metadata / "commondir").is_symlink() or (metadata / "gitdir").is_symlink():
                    continue
                try:
                    common = self._metadata_path(metadata, self._local_metadata(metadata / "commondir"))
                    link = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
                except (ContentError, OSError):
                    continue
                if common != dotgit or link.name != ".git" or link.parent.parent != root:
                    continue
                work = link.parent
                if work.name not in unsealed_eligible or work.exists() or work.is_symlink():
                    continue
                if "locked" not in children or (metadata / "locked").is_symlink():
                    continue
                if "index" in children or (metadata / "index").is_symlink():
                    continue
                if "index.lock" not in children or (metadata / "index.lock").is_symlink():
                    continue
                if not self._is_initializing_lock(metadata):
                    continue
                bound = identities.get((str(root), work.name))
                if bound is None or bound[0] < 0 or _is_empty_only(bound[3]):
                    continue
                cur_meta_token = self._git_metadata_token(metadata)
                if not bound[3] or cur_meta_token.endswith(":None") or bound[3] != cur_meta_token:
                    continue
                admin_id, admin_btime = self._admin_dir_identity(metadata, return_btime=True)
                if admin_id is None:
                    continue
                if not absent_stub_safe_to_prune(work.name, stub_meta=metadata):
                    continue
                try:
                    mid_snap = self._admin_snapshot_json(metadata, admin_btime)
                except (ContentError, OSError):
                    continue
                record_mid_prune_intent(work.name, name, admin_id, bound, mid_snap)
                remove_admin_verified(name, admin_id)
                pruned_names.append(name)
                pruned_work_names.add(work.name)

        # Retain ownership ledger rows if any remaining worktree entry still references the same path
        # OR if a committed admin-removal intent's recorded admin directory name still exists on disk.
        remaining_work_names: set[str] = set()
        remaining_admin_names: set[str] = set()
        if has_worktrees_dir:
            for name in safe_children(worktrees_dir):
                remaining_admin_names.add(name)
                metadata = worktrees_dir / name
                if metadata.is_symlink() or not metadata.is_dir():
                    continue
                try:
                    link = self._metadata_path(metadata, self._local_metadata(metadata / "gitdir"))
                except (ContentError, OSError):
                    remaining_work_names.add(name)
                    trimmed = name
                    while len(trimmed) > 1 and trimmed[-1].isdigit():
                        trimmed = trimmed[:-1]
                        remaining_work_names.add(trimmed)
                    continue
                if link.name == ".git" and link.parent.parent == root:
                    remaining_work_names.add(link.parent.name)
            detached_intents = self._detached_prune_intents(slug)
            for (ident_root, ident_name), bound in identities.items():
                if ident_root == str(root):
                    intent_admin = _pruning_stub_admin(bound[3])
                    if intent_admin and intent_admin in remaining_admin_names:
                        remaining_work_names.add(ident_name)
            for _row_name, stub_root, work_name, token, _snap in detached_intents:
                if stub_root == str(root) and work_name:
                    intent_admin = _pruning_stub_admin(token)
                    if intent_admin and intent_admin in remaining_admin_names:
                        remaining_work_names.add(work_name)
        else:
            detached_intents = self._detached_prune_intents(slug)

        # Complete any previously interrupted stub prune whose verified PRUNING_STUB/PRUNING_MID
        # intent was committed before admin-dir removal (ONLY once its recorded admin dir is gone),
        # as well as pre-Git ADDING_WORKTREE reservations that left neither a checkout nor an admin dir.
        recovered_pruning: set[str] = set()
        for (ident_root, ident_name), bound in list(identities.items()):
            intent_admin = _pruning_stub_admin(bound[3])
            is_recoverable_add = (
                bound[:2] == (-7, -7)
                and _is_adding_worktree(bound[3])
                and not self._has_worktree_admin_entry(repo, root / ident_name)
            )
            if (
                ident_root == str(root)
                and (_is_pruning_stub(bound[3]) or is_recoverable_add)
                and ident_name in unsealed_eligible
                and ident_name not in remaining_work_names
                and (not intent_admin or intent_admin not in remaining_admin_names)
                and ident_name not in pruned_work_names
                and not (root / ident_name).exists()
                and not (root / ident_name).is_symlink()
                and absent_stub_safe_to_prune(ident_name)
            ):
                recovered_pruning.add(ident_name)
        for _row_name, stub_root, work_name, token, _snap in detached_intents:
            intent_admin = _pruning_stub_admin(token)
            if (
                stub_root == str(root)
                and work_name
                and _is_pruning_stub(token)
                and work_name in unsealed_eligible
                and work_name not in remaining_work_names
                and (not intent_admin or intent_admin not in remaining_admin_names)
                and work_name not in pruned_work_names
                and not (root / work_name).exists()
                and not (root / work_name).is_symlink()
                and absent_stub_safe_to_prune(work_name)
            ):
                recovered_pruning.add(work_name)

        forgettable = (pruned_work_names | recovered_pruning) - remaining_work_names
        if not pruned_names and not forgettable:
            return []

        if forgettable:
            detached_by_work: dict[str, list[str]] = {}
            for row_name, stub_root, work_name, token, _snap in detached_intents:
                if (
                    stub_root == str(root)
                    and work_name in forgettable
                    and (not _pruning_stub_admin(token) or _pruning_stub_admin(token) not in remaining_admin_names)
                ):
                    detached_by_work.setdefault(work_name, []).append(row_name)
            for row in self._owned_worktrees(slug):
                if row["root"] == str(root) and row["name"] in forgettable:
                    row_detached = detached_by_work.get(row["name"], ())
                    if row_detached:
                        self._forget_cleaned_worktree(row, detached_intent_names=row_detached)
                    else:
                        self._forget_cleaned_worktree(row)

        if has_worktrees_dir and not safe_children(worktrees_dir):
            try:
                worktrees_dir.rmdir()
            except OSError:
                pass
        return sorted(set(pruned_names) | recovered_pruning)

    def cleanup(self, repo, work, *, require_app_created=False):
        from .lifecycle import _directory, _open_writable_dir, safe_children

        # Only application-owned worktrees can be removed.
        work, repo = Path(work).absolute(), Path(repo).absolute()
        if work.is_symlink() or work.parent != self.settings.workspace_dir.absolute():
            raise ContentError("Only application worktrees can be removed.")
        self._canonical_repo(repo.name, repo)
        self._owned_worktrees(repo.name)
        self._assert_no_nested_foreign_storage(repo.name, [work], allow_unreadable_top=True)
        # Snapshot app_worktrees seals (and finish cross-wiki root validation) BEFORE
        # touching mode-000 permissions or invoking Git removal so an unrelated
        # unavailable root never mutates permissions or deletes the checkout.
        app_seals = {
            (r["root"], r["name"]): r
            for r in self._app_owned_worktrees(repo.name)
            if r["work_dev"] is not None
        }
        info = work.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ContentError("Only application worktrees can be removed.")
        repaired_fd = None
        orig_mode = None
        if (info.st_mode & 0o500) != 0o500:
            bound = self._worktree_identities(repo.name).get((str(work.parent), work.name))
            if bound is not None and bound[:2] == (info.st_dev, info.st_ino) and not _is_empty_only(bound[3]):
                # Refuse Git-locked worktrees before touching directory permissions.
                for admin_name in safe_children(repo / ".git/worktrees"):
                    admin_meta = repo / ".git/worktrees" / admin_name
                    try:
                        link = self._metadata_path(admin_meta, self._local_metadata(admin_meta / "gitdir"))
                    except (ContentError, FileNotFoundError, OSError):
                        continue
                    if link == work / ".git" and (
                        (admin_meta / "locked").exists() or (admin_meta / "locked").is_symlink()
                    ):
                        raise GitError("Working copy is locked.")
                parent_fd = _directory(work.parent)
                try:
                    orig_mode = stat.S_IMODE(info.st_mode)
                    repaired_fd = _open_writable_dir(parent_fd, work.name, require_id=bound[:3])
                finally:
                    os.close(parent_fd)
        try:
            if repaired_fd is not None:
                self._assert_no_nested_foreign_storage(repo.name, [work])
            if require_app_created and not self._matches_sealed_app_worktree(repo.name, work, info):
                raise ContentError("Working copy is not a verified application-created checkout.")
            owner, metadata, work_id = self._legacy_worktree_owner(work, return_details=True)
            if owner != repo.name:
                raise ContentError("Working copy belongs to another wiki.")
            if work_id[:2] != (info.st_dev, info.st_ino):
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            meta_token = self._git_metadata_token(metadata)
            self._check_git_worktree_identity(repo.name, work, work_id, meta_token, metadata=metadata)
            # Refuse Git-locked worktrees before touching directory permissions.
            if (metadata / "locked").exists() or (metadata / "locked").is_symlink():
                raise GitError("Working copy is locked.")
        except BaseException:
            if repaired_fd is not None and orig_mode is not None:
                os.fchmod(repaired_fd, orig_mode)
            raise
        finally:
            if repaired_fd is not None:
                os.close(repaired_fd)
        self._remember_worktree(repo.name, work)
        # Persist the verified checkout identity and metadata token before invoking Git so
        # legacy unbound or rollback-recreated checkouts remain protected if Git fails.
        self._bind_worktree_identity(
            repo.name, work, workspace=work.parent, replace_existing=True, identity=work_id, meta_token=meta_token
        )
        try:
            self._make_tree_writable(work.parent, work.name, expected_id=work_id)
        except OSError as exc:
            raise GitError("Could not prepare working copy permissions for cleanup.") from exc
        self._assert_no_nested_foreign_storage(repo.name, [work])
        if require_app_created and not self._matches_sealed_app_worktree(repo.name, work, work.lstat()):
            raise ContentError("Working copy changed before cleanup.")
        try:
            self._clear_worktree_contents(
                work.parent,
                work.name,
                expected_id=work_id,
                verify_fd=lambda fd: self._verify_open_worktree_fd(
                    fd, repo.name, work.parent, work.name, work_id, meta_token
                ),
            )
        except OSError as exc:
            raise GitError("Could not clear working copy contents for cleanup.") from exc
        if require_app_created and not self._matches_sealed_app_worktree(repo.name, work, work.lstat()):
            raise ContentError("Working copy changed before cleanup.")
        try:
            gitfile_info = (work / ".git").lstat()
        except OSError:
            gitfile_info = None
        self.run(repo, "worktree", "remove", "--force", str(work))
        from .lifecycle import _identity_matches

        identities = self._worktree_identities(repo.name)
        for row in self._owned_worktrees(repo.name):
            if row["root"] == str(work.parent) and row["name"] == work.name:
                self._forget_cleaned_worktree(row)
                continue
            # If this checkout was moved with `git worktree move` before cleanup, reconcile
            # its original absent ledger alias proven to carry the same checkout identity
            # (either in worktree_identities or in a pre-upgrade sealed app_worktrees row)
            # so reusing the original name is not permanently blocked.
            alias_bound = identities.get((row["root"], row["name"]))
            alias_matches = (
                alias_bound is not None
                and alias_bound[:2] != (-1, -1)
                and _identity_matches(work_id, alias_bound[:3])
                and (not alias_bound[3] or alias_bound[3] == meta_token)
            )
            if not alias_matches and alias_bound is None and gitfile_info is not None:
                seal = app_seals.get((row["root"], row["name"]))
                if (
                    seal is not None
                    and (seal["work_dev"], seal["work_ino"]) == work_id[:2]
                    and seal["gitfile_ino"] == gitfile_info.st_ino
                ):
                    alias_matches = True
            if alias_matches and row["name"] not in safe_children(Path(row["root"])):
                self._forget_cleaned_worktree(row)

    def history(self, wiki):
        repo = self.sync(wiki)
        raw = self.run(repo, "log", "-30", "--encoding=UTF-8", "--format=%H%x00%aI%x00%s")
        return [
            dict(zip(("revision", "date", "message"), line.split("\x00", 2), strict=True))
            # Git terminates records with LF. Other Unicode line separators
            # belong to the title; invalid legacy bytes affect display only.
            for line in raw.decode("utf-8", errors="replace").split("\n") if line
        ]

    def prepare_refile(self, repo, work, base, source, destination, subject, job_id, client_id):
        from .drive_ignore import ignored_paths
        from .refile import legacy_manifests, moved_paths, rewrite_references

        self.validate_modes(work)
        paths = set(self.list_files(work, base))
        moves = moved_paths(paths, source, destination)
        targets = set(moves.values())
        if ignored_paths(self, repo, base, targets):
            raise ContentError("The refile destination is excluded by the file intake rules.")
        manifests = legacy_manifests(work, paths, moves)
        rewrite_references(work, paths - set(manifests), moves)
        (work / destination).parent.mkdir(parents=True, exist_ok=True)
        self.run(work, "mv", "--", source, destination)
        if manifests:
            self.run(work, "add", "--force", "--", *manifests)
        # Older Git refuses an --update pathspec that matches no tracked file, such as an empty output/.
        tracked = [name for name in ("wiki", "output", "reference") if self.run(work, "ls-files", "-z", "--", name)]
        if tracked:
            self.run(work, "add", "--update", "--", *tracked)
        self.validate_modes(work, staged=True)
        client = f"\nClient: {client_id}" if client_id else ""
        message = f"Refile {source} → {destination}\n\nPrincipal: {subject}\nJob: {job_id}{client}"
        self.run(work, "commit", "-m", message)
        for old, new in moves.items():
            before = self.run(work, "rev-parse", f"{base}:{old}")
            after = self.run(work, "rev-parse", f"HEAD:{new}")
            attrs = self.run(work, "check-attr", "--cached", "-z", "filter", "--", new).split(b"\0")
            with (work / new).open("rb") as stream:
                pointer = LFS_POINTER.fullmatch(stream.read(1024))
            if before != after or bool(pointer) != (attrs[2] == b"lfs"):
                raise ContentError("Refile must preserve original bytes and valid LFS storage.")
        edited = {os.fsdecode(path) for path in self.run(
            work, "diff", "--no-renames", "--diff-filter=AMT", "--name-only", "-z", base, "HEAD",
        ).split(b"\0") if path}
        self.validate_payloads(work, sorted(edited - targets))
        self.validate_citations(work, base, job_id, sorted(edited - targets))

    def publish_refile(self, wiki, repo, work, base, prepared):
        return self._push_commit(wiki, repo, work, base, validate_content=False, prepared=prepared,
                                 merge_concurrent=False)

    def rollback(self, wiki, revision, subject, prepared=None, job_id=None):
        if not isinstance(revision, str) or not REVISION.fullmatch(revision):
            raise ContentError("Use a Git commit hash from this wiki's history.")
        repo = self.sync(wiki)
        self.run(repo, "merge-base", "--is-ancestor", revision, "HEAD")
        repo, work, base = self.worktree(wiki, "rollback-" + (job_id or uuid4().hex))
        # An owner-requested rollback restores the complete historical wiki, including its instructions.
        self.run(work, "restore", "--source=" + revision, "--staged", "--worktree", ".")
        message = f"Restore {revision}\n\nPrincipal: {subject}"
        if job_id:
            message += f"\nJob: {job_id}"
        self.run(work, "commit", "--allow-empty", "-m", message)
        published = self._push_commit(wiki, repo, work, base, validate_content=False, prepared=prepared,
                                      merge_concurrent=False)
        try:
            self.cleanup(repo, work)
        except GitError:
            log.warning("Accepted rollback %s retained its working copy for cleanup", published)
        return {"revision": published, "restored": revision}

    def undo_ingest(self, wiki, revision, subject, prepared, job_id):
        """Revert only an unchanged single-parent content job at the current head."""
        repo, work, base = self.worktree(wiki, "undo-" + (job_id or uuid4().hex))
        try:
            if base != revision:
                raise ContentError("The wiki changed; undo needs owner review of newer work.")
            parents = self.run(work, "rev-list", "--parents", "-n", "1", "HEAD").decode().split()
            if len(parents) != 2:
                raise ContentError("This ingest contains merged work; undo needs owner review.")
            changed = self.run(work, "diff", "--name-only", "-z", parents[1], base).split(b"\0")
            if any(path and path.decode(errors="surrogateescape").split("/", 1)[0] not in CONTENT_DIRS
                   for path in changed):
                raise ContentError("Undo cannot change root instructions or configuration.")
        except ContentError:
            # A refusal does no work, so there is nothing to retain for inspection.
            self.cleanup(repo, work)
            raise
        self.run(work, "revert", "--no-commit", revision)
        self.run(work, "commit", "-m", f"Undo ingest {revision}\n\nPrincipal: {subject}\nJob: {job_id}")
        published = self._push_commit(wiki, repo, work, base, validate_content=False,
                                      prepared=prepared, merge_concurrent=False)
        try:
            self.cleanup(repo, work)
        except GitError:
            log.warning("Accepted undo %s retained its working copy for cleanup", published)
        return {"revision": published, "undone": revision}

    def original(self, wiki, path, revision=None, destination=None):
        path = content_path(path)
        if not path.startswith("raw/"):
            raise ContentError("Only preserved source documents can be downloaded.")
        repo = self.sync(wiki)
        target_rev = self.accepted_revision(repo, revision) if revision is not None else "HEAD"
        encoded = path.encode("utf-8")
        oid = None
        blob_size = None
        for entry in self.run(repo, "ls-tree", "-l", "-z", target_rev, "--", path).split(b"\0"):
            if not entry:
                continue
            metadata, raw_path = entry.split(b"\t", 1)
            if raw_path != encoded:
                continue
            parts = metadata.split()
            if (len(parts) != 4 or parts[1] != b"blob"
                    or parts[0] not in (b"100644", b"100755") or not parts[3].isdigit()):
                raise ContentError("Only regular source documents can be downloaded.")
            oid = parts[2].decode("ascii")
            blob_size = int(parts[3])
            break
        if oid is None or blob_size is None:
            raise ContentError("The requested source document does not exist.")
        match = None
        pointer = None
        if blob_size <= 1024:
            pointer = self.run(repo, "cat-file", "blob", oid)
            match = LFS_POINTER.fullmatch(pointer)
            if not match and pointer.startswith(b"version https://git-lfs.github.com/spec/v1"):
                raise ContentError("The source is not a valid Git LFS document.")
        originals_dir = self.settings.state_dir / "originals" / wiki["slug"]
        directory = Path(destination).parent if destination is not None else originals_dir
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(dir=directory)
        try:
            # Spool directly to a private file: legacy/bulk originals can exceed
            # the submission limit and must not be buffered in application RAM.
            # Explicit smudging leaves the canonical checkout untouched.
            if match is not None:
                digest, size = match[1].decode(), int(match[2])
                target = Path(destination) if destination is not None else originals_dir / digest
                with os.fdopen(fd, "w+b") as stream:
                    self.lfs(repo, wiki, "smudge", "--", path, input_data=pointer, smudge=True,
                             timeout=600, output_file=stream)
                    stream.flush()
                    stream.seek(0)
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
                    if os.fstat(stream.fileno()).st_size != size or actual != digest:
                        raise ContentError("The source download did not match its stored hash and size.")
            else:
                with os.fdopen(fd, "w+b") as stream:
                    self.run(repo, "cat-file", "blob", oid, timeout=600, output_file=stream)
                    stream.flush()
                    stream.seek(0)
                    if os.fstat(stream.fileno()).st_size != blob_size:
                        raise ContentError("The source download did not match its stored hash and size.")
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                target = Path(destination) if destination is not None else originals_dir / digest
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return target
