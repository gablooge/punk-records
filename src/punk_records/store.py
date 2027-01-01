"""The Punk Records store: a git repository holding every satellite's memories.

Layout of the store (everything except `.git/` is versioned and synced):

    records/<satellite-id>/<path>   the memory files themselves
    satellites/<satellite-id>.json  what each satellite is (name, git remote, kind)
    punk.json                       shared config (extra include/exclude globs)
    .git/punk-state.json            machine-local: where satellites live on THIS
                                    machine, plus the hashes seen at last sync

Sync is three-way per file: we remember the local hash and the store hash at the
last sync, so we can tell "I edited it" from "another machine edited it" from
"both did" (a conflict, which is never resolved silently).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from . import secrets
from .discover import (
    AUTO_MEMORY,
    DANGLING_LINK,
    HELD,
    INCLUDE_REFUSED,
    LINK_DEPTH,
    PRUNE,
    UNREADABLE,
    UNREADABLE_FILE,
    UNWRITABLE,
    auto_memory_dir,
    classify_link,
    duplicate_of,
    followed_target,
    guarded,
    hidden_in_home,
    home_link_roots,
    home_walked,
    include_refused,
    is_memory_path,
    local_path,
    never_memory,
    readable_file,
    scan,
    shut_away,
    spelled_target,
    under,
    unreadable_folder,
)

GLOBAL_ID = "global"

GITATTRIBUTES = """\
# Store every file byte for byte (no CRLF conversion), so hashes match on every OS.
* -text
# Memories are mostly append-style notes. When two machines edit the same file,
# keep both sides' lines instead of stopping on a merge conflict.
records/** merge=union
"""

# An agent id recorded in commits as a "Punk-Agent:" trailer: one line, no spaces, so it can never
# add another trailer or line to a commit message.
AGENT_TRAILER = "Punk-Agent"
_AGENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@:+-]{0,127}")


def validate_agent(agent: str) -> str:
    if not _AGENT_RE.fullmatch(agent):
        raise PunkError(f"invalid agent id {agent!r}: use letters, digits and . _ / @ : + - "
                        f"(starting with a letter or digit), up to 128 characters")
    return agent


# Seconds a command waits for another punk process to finish with the store (PUNK_LOCK_TIMEOUT).
LOCK_TIMEOUT = 60.0
LOCK_FILE = "punk.lock"  # in .git/, so it is never committed


def _try_lock(fd: int) -> bool:
    """Take an exclusive lock on the open file without waiting. False if another process holds it."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


def locked(method):
    """Run a Store method that writes while holding the store lock (re-entrant within a process)."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.lock():
            return method(self, *args, **kwargs)
    return wrapper


def locked_store(method):
    """Like `locked`, for helpers (Team, Crypt) that hold the store as `self.store`."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.store.lock():
            return method(self, *args, **kwargs)
    return wrapper


# Git for Windows defaults to core.autocrlf=true; the store must never convert line endings.
GIT_STORE_CONFIG = ("core.autocrlf", "false")

# After a fetch or commit, git starts `git maintenance run --auto` detached. Its repack deletes loose
# objects and their folders, and is thought to have overlapped punk's next command (a rebase onto the
# remote writing merged objects), failing with "unable to create temporary file" (#74). So punk's own
# commands never start it; `sync` and the session-end hook run it once, in the foreground, after the
# push (`_maintain`), holding the store lock.
# gc.autoDetach covers gits older than `git maintenance`, which run `gc --auto` after a command.
GIT_NO_AUTO_MAINTENANCE = ("-c", "maintenance.auto=false", "-c", "gc.autoDetach=false")

STORE_README = """\
# Punk Records

This repository is a memory store managed by `punk` (Punk Records).
It holds AI agent memories (CLAUDE.md, AGENTS.md, napkins, rules, ...) for many projects and machines.

- `records/<satellite>/...` - memory files, mirrored from each tracked project
- `satellites/<satellite>.json` - metadata for each tracked project

Keep this repository private: memories describe your code and how you work.
"""


class PunkError(Exception):
    pass


def _first_line_of(text: str) -> str:
    return next((ln.strip() for ln in text.splitlines() if ln.strip()), "git failed")


class NeedsAttention(PunkError):
    """A problem that stays until a person acts (a store that cannot merge its remote, a missing tool),
    unlike a remote that cannot be reached, which the next run may get past."""


@dataclass
class Action:
    kind: str  # add | update | delete | conflict | blocked | stale | missing | skipped
    sat: str
    rel: str = ""
    note: str = ""

    def __str__(self) -> str:
        mark = {"add": "+", "update": "~", "delete": "-", "conflict": "!", "blocked": "x",
                "stale": "?", "missing": "?", "skipped": "?"}.get(self.kind, " ")
        where = f"{self.sat}/{self.rel}" if self.rel else self.sat
        return f"  {mark} {self.kind:<8} {where}" + (f"  ({self.note})" if self.note else "")


@dataclass
class Diff:
    sat: str
    rel: str
    text: str  # unified diff (store -> local), or a note for symlinks


def _diff_lines(data: bytes | None) -> list[str]:
    if data is None:
        return []
    lines = data.decode("utf-8", "replace").splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n\\ No newline at end of file\n"
    return lines


def _eol(data: bytes) -> str:
    crlf = data.count(b"\r\n")
    return "LF" if not crlf else "CRLF" if crlf == data.count(b"\n") else "mixed"


def _force_rmtree(path: Path) -> None:
    """Remove a tree that may hold read-only files: git makes its objects read-only, and Windows will
    not delete a read-only file (shutil.rmtree with ignore_errors would silently leave it behind)."""
    def clear_and_retry(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)

    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=clear_and_retry)
    else:
        shutil.rmtree(path, onerror=clear_and_retry)


def _write_text(path: Path, text: str) -> None:
    """UTF-8, LF line endings on every OS (Path.write_text has no `newline` before 3.10)."""
    path.write_bytes(text.encode("utf-8"))


def _read_json(path: Path):
    return json.loads(path.read_bytes().decode("utf-8"))


def _git_run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, encoding="utf-8", errors="replace")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def default_home() -> Path:
    return Path(os.environ.get("PUNK_HOME") or Path.home() / ".punk-records").expanduser().absolute()


def _slug(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-").lower()
    return "_" if s in ("", ".", "..") else s


def normalize_remote(url: str) -> str | None:
    """git@github.com:Me/Repo.git and https://github.com/me/repo -> github.com/me/repo"""
    u = url.strip()
    if u.endswith(".git"):
        u = u[:-4]
    m = re.match(r"^[\w.-]+@([^:/]+):(.+)$", u)
    if m:
        host, path = m.groups()
    else:
        parsed = urlparse(u)
        host, path = parsed.hostname, parsed.path
        if not host:
            return None
    segs = [_slug(x) for x in path.split("/") if x]
    return "/".join([_slug(host), *segs]) if segs else None


def derive_id(path: Path) -> str:
    """Stable id for a project, the same on every machine when it has a git remote."""
    r = _git_run(["-C", str(path), "config", "--get", "remote.origin.url"])
    remote = normalize_remote(r.stdout) if r.returncode == 0 and r.stdout.strip() else None
    return remote or f"local/{_slug(Path(path).resolve().name)}"


def validate_id(sid: str) -> str:
    p = PurePosixPath(sid)
    if (not sid or p.is_absolute() or any(s in ("", ".", "..") for s in sid.split("/"))
            or not re.fullmatch(r"[A-Za-z0-9._/-]+", sid) or sid.startswith(".")):
        raise PunkError(f"invalid satellite id: {sid!r}")
    return sid


def _files_under(root: Path) -> list[str]:
    if not root.is_dir():
        return []
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                  if p.is_file() and not p.is_symlink())


def _spellings(pairs: dict[str, str], known: set[str]) -> tuple[set[str], set[str]]:
    """Of the memories reached through a folder linked inside the satellite that are memories at their
    own path too ({path through the link: own path}), which spelling is synced (#95). The one the store
    already has, so a folder turned into a link keeps syncing under its old path and no second record
    starts; the own path when the store has both or neither. Returns (link spellings synced, spellings
    left alone: neither saved, deleted nor restored on this machine)."""
    keep, held = set(), set()
    by_own: dict[str, list[str]] = {}
    for through, own in pairs.items():
        by_own.setdefault(own, []).append(through)
    for own, throughs in by_own.items():
        kept = None if own in known else next((t for t in sorted(throughs) if t in known), None)
        if kept:
            keep.add(kept)
            held.add(own)
        held.update(t for t in throughs if t != kept)
    return keep, held


def _synced_spellings(root: Path, kind: str, cfg: dict, scanned, known: set[str], known_links: set[str]
                      ) -> tuple[list[str], dict[str, str], frozenset]:
    """The memories and symlinked memories save reads here, and what it leaves alone (scan's
    duplicate folders in HOME, #63, and the spelling of a memory not synced, #95). A symlinked memory
    reached two ways follows the same rule; when the store has neither spelling, it goes with the
    spelling its file is synced under, so it never points at a path another machine does not have."""
    links = {t: o for t, o in scanned.same.items() if local_path(root, t).is_symlink()}
    files = {t: o for t, o in scanned.same.items() if t not in links}
    keep, held = _spellings(files, known)
    found = (set(scanned.files) - held) | keep
    through = {}  # a symlinked memory's target as spelled through the link
    for t in links:
        mode, target, _ = classify_link(root, local_path(root, t), kind, cfg)
        if mode == "link":
            through[t] = target
    kept_links, held_links = _spellings({t: o for t, o in links.items() if t in through}, known_links)
    for t, o in links.items():  # neither spelling stored: with its file, kept under the link's spelling
        if t in through and t not in known_links and o not in known_links and through[t] in keep:
            kept_links.add(t)
            held_links = (held_links - {t}) | {o}
    local_links = {r: t for r, t in scanned.links.items() if r not in held_links}
    local_links.update((t, through[t]) for t in kept_links)
    dup = frozenset(scanned.duplicate_links | held | held_links | (set(links) - set(through)))
    return sorted(found), dict(sorted(local_links.items())), dup


def _prune_empty_dirs(start: Path, stop: Path) -> None:
    d = start
    while d != stop and d.is_dir() and not any(d.iterdir()):
        d.rmdir()
        d = d.parent


def _safe_target(root: Path, rel: str) -> Path:
    target = (root / rel)
    resolved_root = root.resolve()
    if resolved_root not in target.resolve().parents:
        raise PunkError(f"refusing to write outside {root}: {rel}")
    return target


def _local_target(root: Path, rel: str) -> Path:
    """`_safe_target` for a satellite path on this machine: auto memory stays inside its own folder."""
    head, _, rest = rel.partition("/")
    if head == AUTO_MEMORY and rest:
        return _safe_target(auto_memory_dir(root), rest)
    return _safe_target(root, rel)


def _inside(root: Path, rel: str) -> bool:
    """True if `rel`'s parent directory resolves inside `root` (the entry itself is not followed)."""
    resolved_root = root.resolve()
    parent = (root / rel).parent.resolve()
    return parent == resolved_root or resolved_root in parent.parents


def _linked_folder(root: Path, rel: str, missing_only: bool = False, walked: bool = True,
                   config: dict | None = None) -> tuple[str, str, str] | None:
    """The folder on `rel`'s path that restore must not write through, as (folder, action kind, note):
    "skipped" for a link to a folder not on this machine (a drive not mounted, a folder not made yet,
    a loop) or a folder that cannot be read (#81), "blocked" for one that leaves `root`, since then
    this machine never gets the store's copies. Writing through either used to stop the whole
    restore. None if `rel` can be written. With `missing_only`, only a folder not here or not
    readable counts, wherever it is on the path."""
    head, _, rest = rel.partition("/")
    auto = head == AUTO_MEMORY and bool(rest)
    base, sub = (auto_memory_dir(root), rest) if auto else (root, rel)
    parts = PurePosixPath(sub).parts[:-1]
    # first, since nothing below a folder that cannot be read can even be looked at (#81)
    # scan lists every folder below a project's root (`walked`) and in auto memory; in HOME it
    # walks only some folders, so there save also holds back what scan reported (`_away`)
    shut = unreadable_folder(base.joinpath(*parts), base if auto else root,
                             listed=base if auto or walked else None)
    if shut is not None:
        if auto:
            shown = "/".join((head, *shut.relative_to(base).parts))
        else:
            shown = shut.relative_to(root).as_posix()
        return shown, "skipped", UNREADABLE
    # (folder, shown as, may leave base): for auto memory, also every folder above its own, outside
    # `root`: ~/.claude (or CLAUDE_CONFIG_DIR, or a folder holding it) may link to dotfiles not here
    chain = [(f, head, False) for f in (*reversed(base.parents), base)] if auto else []
    chain += [(base.joinpath(*parts[:i]), "/".join(((head,) if auto else ()) + parts[:i]), True)
              for i in range(1, len(parts) + 1)]
    # what scan walks, it walks through: the real folders on the way, and how many links deep (#95)
    on_the_way = [] if auto else [os.path.realpath(root)]
    links_deep = 0
    for folder, link, below in chain:
        try:  # a file where a folder belongs, or a link to one (#80): writing below it would crash
            if folder.exists() and not folder.is_dir():  # a link to nothing is #78's case, below
                what = (f"a link to {os.path.realpath(folder)}, which is a file" if folder.is_symlink()
                        else "a file")
                return link, "skipped", f"{what}, not a folder; left as it is"
        except OSError:  # defensive: unreadable_folder above has already listed a folder that
            pass         # cannot be entered, where 3.9 would raise PermissionError here
        # below a followed link scan skips version control, sensitive and build folders by name, a
        # link so named too, so it never reads what lies behind one; restore does not write there (#102)
        if links_deep and not missing_only and (guarded(folder.name) or folder.name in PRUNE):
            return link, "blocked", (f"{folder.name} below a linked folder, a folder punk never "
                                     "reads; refusing to write through it")
        if not folder.is_symlink():
            on_the_way.append(os.path.realpath(folder))
            continue
        try:
            there = folder.exists()  # False for a loop (ELOOP)
        except OSError:  # PermissionError on 3.9 for a folder that cannot be read
            there = False
        if not there:
            target = os.path.join(os.path.realpath(folder.parent), os.readlink(folder))
            return link, "skipped", f"a link to {os.path.normpath(target)}, which is not on this machine; left as it is"
        resolved, inside = Path(os.path.realpath(folder)), Path(os.path.realpath(base))
        if below and not missing_only and resolved != inside and inside not in resolved.parents:
            return link, "blocked", f"a link to {resolved}, outside {base}; refusing to write through it"
        # a link that leads into version control data, a package folder or a sensitive folder, under
        # any name (#95 review 2): scan does not read there, and restore does not write there
        real = os.path.realpath(base.joinpath(*parts))
        # a link back to a folder on its own path (a loop, `.cursor/rules/x -> ../..`, or two links
        # `x -> ../shared` and `shared/y -> ../.claude`): scan does not walk it, and writing through it
        # would put the store's files anywhere in the project, `.claude/settings.json` included
        # (reviews 4 and 5, also on main)
        if below and not missing_only and any(
                str(resolved) == c or c.startswith(str(resolved).rstrip(os.sep) + os.sep) for c in on_the_way):
            return link, "blocked", (f"a link back to {resolved}, a folder on its own path (a loop); "
                                     "refusing to write through it")
        # in HOME, a link below a folder scan walks (a skill folder) may not lead into a hidden folder
        # it does not walk; ~/.claude itself may still link to ~/.dotfiles/claude or ~/src/build/claude,
        # as before, though never into version control data or a sensitive folder
        in_walked = not walked and any(link.startswith(w + "/") for w in home_walked(root, config))
        if below and (walked or in_walked):  # scan follows links this deep, no deeper (LINK_DEPTH)
            links_deep += 1
            if links_deep > LINK_DEPTH and not missing_only:
                return link, "blocked", (f"a link {links_deep} links deep; punk reads no further than "
                                         f"{LINK_DEPTH}, so it does not write through it")
        # judged by where the link itself leads, as scan's follow() judges it, and by the real folder
        # the file lands in: a second link inside a refused folder may lead somewhere allowed (#102)
        for into in (str(resolved), real):
            if below and not missing_only and (Path(into) == inside or inside in Path(into).parents) \
                    and (shut_away(into, str(inside), pruned=walked or in_walked)
                         or in_walked and hidden_in_home(into, str(inside), home_link_roots(root, config))):
                return link, "blocked", (f"a link into {into}, a folder punk never reads or writes; "
                                         "refusing to write through it")
        on_the_way.append(str(resolved))
    return None


def _cannot_write(path: Path, *, backup: bool = False) -> bool:
    """True if punk may not write `path` (#88): the file itself, or to create it, the nearest folder
    above it that exists; with `backup`, also the .punk-bak copy next to it, the same way."""
    try:
        if backup and _cannot_write(path.with_name(path.name + ".punk-bak")):
            return True
        if os.path.exists(path):
            return not os.access(path, os.W_OK)
        folder = path.parent
        while not os.path.exists(folder) and folder != folder.parent:
            folder = folder.parent
        return not os.access(folder, os.W_OK | os.X_OK)
    except OSError:
        return False


def _cannot_remove(path: Path) -> bool:
    """True if punk may not delete `path`: that needs its folder writable, not the file (#88)."""
    return not os.access(path.parent, os.W_OK | os.X_OK)


def _skip_linked(root: Path, rel: str, sid: str, skipped: set[str], actions: list,
                 outside: bool = True, shut: dict | None = None, config: dict | None = None) -> bool:
    """True if a folder on `rel`'s path is one restore must not touch (`_linked_folder`, or in
    `shut`: what scan could not reach, with its note), listed the first time. With `outside` False, a folder
    leaving the satellite is left to the caller."""
    shut = shut or {}
    listed = next((d for d in sorted(shut) if under(rel, (d,))), None)
    linked = (listed, "skipped", shut[listed]) if listed else \
        _linked_folder(root, rel, walked=sid != GLOBAL_ID, config=config)
    if linked is None or (linked[1] == "blocked" and not outside):
        return False
    folder, kind, note = linked
    if folder not in skipped:
        skipped.add(folder)
        actions.append(Action(kind, sid, folder, note))
    return True


OUTSIDE = "<outside>"


def _local_link(root: Path, rel: str) -> str | None:
    """Where the symlink at root/rel points (root-relative), OUTSIDE, or None if it is no symlink.
    Spelled as the link spells it when that is the same file through a folder linked inside the
    satellite, as scan records it (#95)."""
    full = root / rel
    if not full.is_symlink():
        return None
    try:
        target = full.resolve()
        return spelled_target(root, full, target) or target.relative_to(root.resolve()).as_posix()
    except (ValueError, OSError, RuntimeError):
        return OUTSIDE


def _remove_clone(root: Path, created: bool) -> None:
    """Undo a refused clone. git clones only into a missing or empty folder, so everything in an
    existing one came from the clone; links are removed, never followed."""
    if created:
        shutil.rmtree(root, ignore_errors=True)
        return
    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir():
            child.unlink()
        else:
            shutil.rmtree(child, ignore_errors=True)


def _planted_message(what: str, planted: list[str]) -> str:
    shown = ", ".join(planted[:5]) + (f" and {len(planted) - 5} more" if len(planted) > 5 else "")
    return (f"{what}: it has a symlink, which punk never commits ({shown}) and which could make punk read "
            f"or write outside the store. Nothing was changed here; remove the link where it was pushed "
            f"from (`punk git rm <path>`, which removes only the link), then sync.")


def _set_link(links: dict, rel: str, target: str | None) -> None:
    if target is None:
        links.pop(rel, None)
    else:
        links[rel] = target


def _make_link(root: Path, rel: str, target: str) -> None:
    """Create root/rel as a relative symlink to root/target, replacing whatever is there."""
    dst = root / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(dst):
        dst.unlink()
    os.symlink(os.path.relpath(root / target, dst.parent), dst)


class Store:
    def __init__(self, root: Path | str | None = None, agent: str | None = None):
        # Absolute, so git -C <root> never applies a relative --home twice (#61). Neither resolved nor
        # normalised: a symlinked home keeps the path the user gave, and `link/..` still means what the
        # OS says it means.
        self.root = Path(root).expanduser().absolute() if root else default_home()
        self._lock_depth = 0
        self.notices: list[str] = []  # things a command did that the user should hear about
        # who is writing, for tools that show which agent learned what (docs/store-format.md)
        self.agent = validate_agent(agent) if agent else None

    @contextmanager
    def lock(self, timeout: float | None = None):
        """Hold `.git/punk.lock` so only one punk process writes the store at a time (agents run from
        cron, hooks and the MCP server can overlap). Re-entrant: `sync` takes it and calls `save`.
        Waits up to `timeout`, else PUNK_LOCK_TIMEOUT seconds (default 60), then raises PunkError. The OS releases
        the lock if the process dies, so a crash never leaves the store locked."""
        if self._lock_depth or not (self.root / ".git").is_dir():
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        if timeout is None:
            try:
                timeout = float(os.environ.get("PUNK_LOCK_TIMEOUT", LOCK_TIMEOUT))
            except ValueError:
                timeout = LOCK_TIMEOUT
        fd = os.open(self.root / ".git" / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + timeout
            while not _try_lock(fd):
                if time.monotonic() >= deadline:
                    raise PunkError(f"another punk process is using the store at {self.root} "
                                    f"(waited {timeout:g} s); try again when it has finished, "
                                    f"or raise PUNK_LOCK_TIMEOUT")
                time.sleep(0.1)
            self._lock_depth = 1
            try:
                yield
            finally:
                self._lock_depth = 0
                _unlock(fd)
        finally:
            os.close(fd)

    # ------------------------------------------------------------------ basics
    @property
    def records(self) -> Path:
        return self.root / "records"

    @property
    def state_path(self) -> Path:
        return self.root / ".git" / "punk-state.json"

    def exists(self) -> bool:
        return (self.root / ".git").is_dir()

    def require(self, *, allow_links: bool = False) -> None:
        if not self.exists():
            raise PunkError(f"no store at {self.root} - run `punk init` first")
        if not allow_links:
            self._refuse_planted_links()

    def _tree_links(self, rev: str) -> list[str]:
        """Every symlink in a commit's tree. punk never commits one anywhere in the store (symlinked
        memories are recorded in satellites/*.json), so each was planted. Checked over the whole tree,
        whatever the case: on macOS and Windows, Records/ is records/."""
        out = self.git("ls-tree", "-r", "-z", "--full-tree", rev).stdout  # a failure must not pass
        return sorted(entry.split("\t", 1)[1] for entry in out.split("\0")
                      if entry.startswith("120000 ") and "\t" in entry)

    def planted_links(self) -> list[str]:
        """Symlinks under records/ or satellites/, as store-relative paths. punk never writes one
        there (symlinked memories live in satellites/*.json), but git keeps links, so a remote can
        commit one that points anywhere, and reading or writing through it would leave the store."""
        found = []
        for top in (self.records, self.root / "satellites"):
            if top.is_symlink():
                found.append(top.relative_to(self.root).as_posix())
                continue
            for dirpath, dirnames, filenames in os.walk(top):  # never follows links
                for name in dirnames + filenames:
                    path = Path(dirpath) / name
                    if path.is_symlink():
                        found.append(path.relative_to(self.root).as_posix())
        return sorted(found)

    def _refuse_planted_links(self) -> None:
        links = self.planted_links()
        if links:
            shown = ", ".join(links[:5]) + (f" and {len(links) - 5} more" if len(links) > 5 else "")
            raise NeedsAttention(
                f"the store has a symlink where punk never writes one ({shown}); a remote can plant it to "
                f"make punk read or write outside the store, so nothing was read or written. Remove it "
                f"with `punk git rm <path>` (removes the link only, not what it points to), then "
                f"`punk git commit -m \"remove planted link\"` and sync again.")

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        r = _git_run([*GIT_NO_AUTO_MAINTENANCE, "-C", str(self.root), *args])
        if check and r.returncode != 0:
            raise PunkError(f"git {' '.join(args)} failed:\n{(r.stderr or r.stdout).strip()}")
        return r

    def load_state(self) -> dict:
        try:
            state = _read_json(self.state_path)
        except FileNotFoundError:
            state = {}
        state.setdefault("machine", socket.gethostname())
        state.setdefault("paths", {})
        state.setdefault("synced", {})
        state.setdefault("links", {})  # {sid: {link rel: target rel}} as of the last sync
        return state

    def save_state(self, state: dict) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        _write_text(tmp, json.dumps(state, indent=2, sort_keys=True))
        tmp.replace(self.state_path)

    def config(self) -> dict:
        try:
            return _read_json(self.root / "punk.json")
        except FileNotFoundError:
            return {}

    def remote(self) -> str | None:
        remotes = self.git("remote").stdout.split()
        return "origin" if "origin" in remotes else (remotes[0] if remotes else None)

    def branch(self) -> str:
        return self.git("symbolic-ref", "--short", "HEAD").stdout.strip()

    def commit(self, message: str) -> bool:
        self.git("add", "-A")
        if self.git("diff", "--cached", "--quiet", check=False).returncode == 0:
            return False
        if self.agent:
            message = f"{message.rstrip()}\n\n{AGENT_TRAILER}: {self.agent}"
        self.git("commit", "-q", "-m", message)
        return True

    # -------------------------------------------------------------- lifecycle
    def init(self, remote: str | None = None, machine: str | None = None,
             track_global: bool = True, encrypted: str | None = None) -> None:
        if self.exists():
            raise PunkError(f"a store already exists at {self.root}")
        if remote and encrypted:
            raise PunkError("use either a plain remote to clone or --encrypted, not both")
        created = not self.root.exists()
        if remote:
            self.root.parent.mkdir(parents=True, exist_ok=True)
            r = _git_run(["clone", "-q", "-c", "=".join(GIT_STORE_CONFIG), remote, str(self.root)])
            if r.returncode != 0:
                raise PunkError(f"git clone failed:\n{r.stderr.strip()}")
            if self.git("rev-parse", "--verify", "HEAD", check=False).returncode != 0:
                # Nothing checked out: an empty remote, or one whose HEAD names another branch (a bare
                # repo made with git's default `master`, while punk pushes `main`). Use its main if it
                # has one, so this store continues that history instead of starting its own (#51).
                if self.git("rev-parse", "-q", "--verify", "refs/remotes/origin/main", check=False).returncode == 0:
                    self.git("checkout", "-q", "-B", "main", "--track", "origin/main")
                else:
                    self.git("symbolic-ref", "HEAD", "refs/heads/main")  # empty remote
            if self.git("rev-parse", "-q", "--verify", "HEAD^{commit}", check=False).returncode == 0:
                try:  # an empty remote has no commit, so nothing that could hold a link
                    planted = self._tree_links("HEAD")
                except PunkError:
                    _remove_clone(self.root, created)
                    raise
                if planted:
                    _remove_clone(self.root, created)
                    raise NeedsAttention(_planted_message(f"the clone of {remote}", planted))
        else:
            self.root.mkdir(parents=True, exist_ok=True)
            self.git("init", "-q")
            self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("config", *GIT_STORE_CONFIG)
        state = self.load_state()
        if machine:
            state["machine"] = machine
        self.save_state(state)
        if not self.git("config", "user.email", check=False).stdout.strip():
            self.git("config", "user.name", f"punk@{state['machine']}")
            self.git("config", "user.email", f"punk@{_slug(state['machine'])}.local")
        for name, content in ((".gitattributes", GITATTRIBUTES), ("README.md", STORE_README),
                              ("punk.json", json.dumps({"include": [], "exclude": []}, indent=2) + "\n")):
            if not (self.root / name).exists():
                _write_text(self.root / name, content)
        self.commit(f"init punk records on {state['machine']}")
        if encrypted:
            from .crypt import Crypt
            try:
                Crypt(self).setup(encrypted)
                Crypt(self).exchange(push=False)  # bring in what other machines already pushed
            except BaseException:
                if created:
                    try:
                        _force_rmtree(self.root)  # so `punk init --encrypted` can simply be run again
                    except OSError:
                        pass  # never hide the original error
                raise
        if track_global:
            self.track(Path.home(), sid=GLOBAL_ID, kind="global")

    # ------------------------------------------------------------- satellites
    def satellites(self) -> dict[str, dict]:
        self._refuse_planted_links()
        return self._satellites()

    def _satellites(self) -> dict[str, dict]:  # unchecked: for callers that already checked
        base = self.root / "satellites"
        out = {}
        for f in sorted(base.rglob("*.json")) if base.is_dir() else []:
            sid = f.relative_to(base).as_posix()[: -len(".json")]
            try:
                out[sid] = _read_json(f)
            except ValueError:
                out[sid] = {}
        return out

    @locked
    def track(self, path: Path, sid: str | None = None, kind: str = "project") -> str:
        self.require()
        path = Path(path).expanduser().resolve()
        if not path.is_dir():
            raise PunkError(f"not a directory: {path}")
        sid = validate_id(sid or derive_id(path))
        meta_path = self.root / "satellites" / f"{sid}.json"
        if not meta_path.exists():
            remote = _git_run(["-C", str(path), "config", "--get", "remote.origin.url"]).stdout.strip()
            meta = {"name": path.name if kind != "global" else "global", "kind": kind}
            if remote and kind != "global":
                meta["remote"] = remote
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            _write_text(meta_path, json.dumps(meta, indent=2) + "\n")
            self.commit(f"track {sid}")
        state = self.load_state()
        state["paths"][sid] = str(path)
        self.save_state(state)
        return sid

    @locked
    def untrack(self, sid: str, purge: bool = False) -> None:
        self.require()  # purge deletes under records/ and satellites/: never through a planted link
        state = self.load_state()
        if sid not in state["paths"] and sid not in self._satellites():
            raise PunkError(f"unknown satellite: {sid}")
        state["paths"].pop(sid, None)
        state["synced"].pop(sid, None)
        state["links"].pop(sid, None)
        self.save_state(state)
        if purge:
            validate_id(sid)
            shutil.rmtree(self.records / sid, ignore_errors=True)
            (self.root / "satellites" / f"{sid}.json").unlink(missing_ok=True)
            self.commit(f"purge {sid}")

    def satellite_for(self, path: Path) -> str | None:
        """Which tracked satellite contains `path` on this machine (deepest wins)."""
        path = Path(path).resolve()
        best, best_len = None, -1
        for sid, p in self.load_state()["paths"].items():
            if sid == GLOBAL_ID:
                continue
            p = Path(p)
            if (path == p or p in path.parents) and len(p.parts) > best_len:
                best, best_len = sid, len(p.parts)
        if best:
            return best
        sid = derive_id(path)
        return sid if sid in self._satellites() else None

    def _local_ids(self, state: dict, ids: list[str] | None) -> list[str]:
        known = state["paths"]
        if not ids:
            return sorted(known)
        for i in ids:
            if i not in known:
                raise PunkError(f"{i!r} is not tracked on this machine (see `punk list`)")
        return ids

    def _moved(self, sid: str, root: Path) -> str:
        """Why `root` is no longer this satellite's folder ("" if it still is).

        A project tracked with a git remote has moved when its old path is no longer a clone of that
        remote (an empty folder left behind, or another repo). Saving from there would delete every
        memory from the store, and restoring would write them into the wrong folder.
        """
        if self._kind(sid) == "global":
            return ""
        remote = self._satellites().get(sid, {}).get("remote")
        want = normalize_remote(remote) if isinstance(remote, str) else None
        if not want:
            return ""
        r = _git_run(["-C", str(root), "config", "--get", "remote.origin.url"])
        have = normalize_remote(r.stdout) if r.returncode == 0 and r.stdout.strip() else None
        if have == want:
            return ""
        return f"{root} is no longer a clone of {remote}; moved? `punk track <new path>`"

    def _kind(self, sid: str) -> str:
        return "global" if sid == GLOBAL_ID else self._satellites().get(sid, {}).get("kind", "project")

    def _meta_path(self, sid: str) -> Path:
        return self.root / "satellites" / f"{validate_id(sid)}.json"

    def links(self, sid: str) -> dict[str, str]:
        """Symlinked memories recorded for a satellite: {link relpath: target relpath}."""
        self._refuse_planted_links()
        return self._links(sid)

    def _links(self, sid: str) -> dict[str, str]:  # unchecked: for callers that already checked
        try:
            links = _read_json(self._meta_path(sid)).get("links", {})
        except (FileNotFoundError, ValueError, AttributeError):
            return {}
        if not isinstance(links, dict):
            return {}
        return {k: v for k, v in links.items() if isinstance(k, str) and isinstance(v, str)}

    def _follow_links(self, sid: str, rel: str) -> str:
        """The memory file a recorded symlink chain ends at (`rel` itself if it is no link)."""
        links, seen = self._links(sid), set()
        while rel in links:
            if rel in seen:
                raise PunkError(f"symlink loop at {sid}/{rel}")
            seen.add(rel)
            rel = links[rel]
        return rel

    def _write_links(self, sid: str, links: dict[str, str]) -> None:
        path = self._meta_path(sid)
        try:
            meta = _read_json(path)
        except (FileNotFoundError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        if links:
            meta["links"] = dict(sorted(links.items()))
        else:
            meta.pop("links", None)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_text(path, json.dumps(meta, indent=2) + "\n")

    # ------------------------------------------------------------------- save
    @locked
    def save(self, ids: list[str] | None = None, *, message: str | None = None, redact: bool = False,
             allow_secrets: bool = False, force: bool = False, dry_run: bool = False) -> list[Action]:
        """Copy local memory files into the store and commit."""
        self.require()
        state, cfg, actions = self.load_state(), self.config(), []
        for sid in self._local_ids(state, ids):
            root = Path(state["paths"][sid])
            if not root.is_dir():
                actions.append(Action("missing", sid, note=f"{root} not found on this machine"))
                continue
            moved = self._moved(sid, root)
            if moved:
                actions.append(Action("missing", sid, note=moved))
                continue
            kind = self._kind(sid)
            dest = self.records / sid
            scanned = scan(root, kind, cfg)
            synced = state["synced"].setdefault(sid, {})
            found, local_links, dup = _synced_spellings(
                root, kind, cfg, scanned, set(synced) | set(_files_under(dest)),
                set(state["links"].get(sid, {})) | set(self._links(sid)))
            # a link to a deleted file that was synced is deleted below: one row for it is enough
            tracked = set(synced) | set(state["links"].get(sid, {}))
            actions.extend(Action("skipped", sid, rel, why) for rel, why in scanned.warnings
                           if not (why == DANGLING_LINK and rel in tracked))
            away = self._away(sid, root, set(synced) - set(found), set(state["links"].get(sid, {}))
                              - set(local_links), actions, scanned.unwalked, cfg)
            for rel in found:
                data = local_path(root, rel).read_bytes()
                loc = sha(data)
                st = synced.get(rel)
                target = dest / rel
                rec = sha(target.read_bytes()) if target.is_file() else None
                if st and loc == st["local"]:
                    continue  # untouched here since last sync
                if rec == loc:
                    synced[rel] = {"local": loc, "record": rec}
                    continue
                if rec is not None and (st is None or rec != st["record"]) and not force:
                    note = ("differs from the store copy; `punk restore --force` or `punk save --force`"
                            if st is None else "changed here and in the store")
                    actions.append(Action("conflict", sid, rel, note))
                    continue
                out, note = data, ""
                text = data.decode("utf-8", "replace")
                hits = secrets.scan(text)
                if hits and not allow_secrets:
                    lines = ", ".join(f"{h.kind}@L{h.line}" for h in hits)
                    if not redact:
                        actions.append(Action("blocked", sid, rel, f"possible secret: {lines}"))
                        continue
                    out, note = secrets.redact(text, hits).encode(), f"redacted {lines}"
                actions.append(Action("update" if rec else "add", sid, rel, note))
                if not dry_run:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(out)
                    synced[rel] = {"local": loc, "record": sha(out)}
            found_set = set(found)
            for rel in sorted(set(synced) - found_set - away):  # away: not here right now (#78)
                if include_refused(rel, kind, cfg):  # synced by an older punk's include: kept, not
                    continue                         # deleted, as on a machine not upgraded (#99)
                if under(rel, dup):  # a link here (or #95's other spelling); another machine may have it for real
                    if not dry_run:
                        del synced[rel]
                    continue
                target = dest / rel
                if not target.is_file():
                    if not dry_run:
                        del synced[rel]
                    continue
                if sha(target.read_bytes()) == synced[rel]["record"] or force:
                    actions.append(Action("delete", sid, rel))
                    if not dry_run:
                        target.unlink()
                        _prune_empty_dirs(target.parent, self.records)
                        del synced[rel]
                else:
                    actions.append(Action("conflict", sid, rel, "deleted here but changed in the store"))
            # Files another machine saved that are never memories (trash, backups, the store's
            # excludes): an older punk may have saved them, and nobody else would ever remove them.
            for target in sorted(dest.rglob("*")) if dest.is_dir() else ():
                rel = target.relative_to(dest).as_posix()
                if target.is_file() and rel not in found_set and never_memory(rel, cfg):
                    actions.append(Action("delete", sid, rel, "never a memory"))
                    if not dry_run:
                        target.unlink()
                        _prune_empty_dirs(target.parent, self.records)
                        synced.pop(rel, None)
            actions.extend(self._save_links(sid, local_links, state, force=force, dry_run=dry_run,
                                            dup=dup, away=away))
        if not dry_run:
            self.save_state(state)
            n = sum(a.kind in ("add", "update", "delete") for a in actions)
            self.commit(message or f"save {n} memories from {state['machine']}")
        return actions

    @staticmethod
    def _away(sid: str, root: Path, gone: set[str], gone_links: set[str], actions: list,
              unwalked: frozenset = frozenset(), config: dict | None = None) -> set[str]:
        """Of the files and symlinked memories saved before and not found now, those behind a folder
        that links to one not on this machine (a drive not mounted, dotfiles not checked out yet),
        behind one that cannot be read (#81), or behind one scan did not walk into that leaves the
        satellite (#94). They are not here to read, not deleted, so save keeps them; the folder is
        listed once, by scan if it could not list it, and as restore lists it."""
        away, listed = set(), set()
        # folders scan could not list (#81), in HOME only scan knows which folders it lists, and
        # links whose file cannot be reached (#84)
        shut = {a.rel for a in actions if a.kind == "skipped" and a.sat == sid and a.note in HELD}
        for rel in sorted(gone | gone_links):
            if under(rel, shut):
                away.add(rel)
                continue
            # a folder that leaves the satellite is read by save as before, but one not here below it
            # (a drive not mounted inside a ~/.claude linked out of HOME) still holds back
            linked = _linked_folder(root, rel, missing_only=True, walked=sid != GLOBAL_ID, config=config)
            if not linked and under(rel, unwalked):
                # scan never read behind it, so its files were not seen, not deleted (#94); one that
                # stays in the satellite is not held here
                linked = _linked_folder(root, rel, walked=sid != GLOBAL_ID, config=config)
                linked = linked if linked and linked[1] == "blocked" else None
            if linked:
                away.add(rel)
                if linked[0] not in listed:
                    listed.add(linked[0])
                    actions.append(Action(linked[1], sid, linked[0], linked[2]))
        return away

    def _save_links(self, sid: str, local: dict[str, str], state: dict, *, force: bool,
                    dry_run: bool, dup: frozenset = frozenset(), away: frozenset | set = frozenset()) -> list[Action]:
        """Three-way merge of this machine's symlinked memories into satellites/<sid>.json."""
        actions = []
        base = state["links"].setdefault(sid, {})
        stored = self._links(sid)
        new = dict(stored)
        for rel in sorted(set(local) | set(stored) | set(base)):
            if rel in away:  # behind a folder not here right now: not deleted (#78)
                continue
            if under(rel, dup):  # a duplicate link here; another machine may have it for real (#63)
                if not dry_run:
                    base.pop(rel, None)
                continue
            loc, rec, old = local.get(rel), stored.get(rel), base.get(rel)
            if loc == rec:
                if not dry_run:
                    _set_link(base, rel, loc)
                continue
            if loc == old:
                continue  # unchanged here; `punk restore` applies the store's version
            if rec != old and not force:
                actions.append(Action("conflict", sid, rel, "symlink changed here and in the store"))
                continue
            if loc is None:
                actions.append(Action("delete", sid, rel, "symlink"))
                new.pop(rel, None)
            else:
                actions.append(Action("update" if rec else "add", sid, rel, f"symlink -> {loc}"))
                new[rel] = loc
            if not dry_run:
                _set_link(base, rel, loc)
        if new != stored and not dry_run:
            self._write_links(sid, new)
        return actions

    def _restore_links(self, sid: str, root: Path, kind: str, cfg: dict, state: dict,
                       recfiles: list[str], *, force: bool, prune: bool, dry_run: bool,
                       skipped: set[str], dup: frozenset = frozenset(), shut: dict | None = None
                       ) -> list[Action]:
        """Recreate the store's symlinked memories locally, never clobbering local changes."""
        actions = []
        base = state["links"].setdefault(sid, {})
        synced = state["synced"].setdefault(sid, {})
        stored = self._links(sid)
        for rel in sorted(set(stored) | set(base)):
            if under(rel, dup):  # never create a link through a duplicate linked folder (#63)
                if not dry_run:
                    base.pop(rel, None)
                continue
            rec, old = stored.get(rel), base.get(rel)
            if rec is not None and not (is_memory_path(rel, kind, cfg) and is_memory_path(rec, kind, cfg)):
                actions.append(Action("blocked", sid, rel, "symlink outside memory paths; refusing to create it"))
                continue
            # behind a folder linked to one not here; one that leaves the satellite is blocked below
            if any(_skip_linked(root, r, sid, skipped, actions, outside=False, shut=shut, config=cfg)
                   for r in (rel, rec) if r is not None):
                continue
            if not _inside(root, rel) or (rec is not None and not _inside(root, rec)):
                actions.append(Action("blocked", sid, rel, "symlink would leave the satellite; refusing"))
                continue
            if rec is not None and (rec == rel or (root / rec).is_dir()):
                actions.append(Action("blocked", sid, rel, f"symlink to {rec} must point to a file"))
                continue
            dst = root / rel
            loc = _local_link(root, rel)
            if loc == rec:
                if not dry_run:
                    _set_link(base, rel, rec)
                continue
            if rec == old:
                continue  # store unchanged; local changes wait for `punk save`
            exists = os.path.lexists(dst)
            if rec is None:  # removed from the store
                if loc != old:
                    if not dry_run:
                        base.pop(rel, None)
                    continue
                if rel in recfiles or prune:  # replaced by a regular file upstream, or pruning
                    if _cannot_remove(dst):
                        actions.append(Action("skipped", sid, rel, UNWRITABLE))
                        continue
                    actions.append(Action("delete", sid, rel, "symlink"))
                    if not dry_run:
                        try:
                            dst.unlink()
                        except PermissionError:
                            actions[-1] = Action("skipped", sid, rel, UNWRITABLE)
                            continue
                        base.pop(rel, None)
                else:
                    actions.append(Action("stale", sid, rel, "symlink removed from the store; --prune deletes it here"))
                continue
            plain = exists and loc is None and dst.is_file()
            replaceable = plain and rel in synced and rel not in recfiles and \
                sha(dst.read_bytes()) == synced[rel]["local"]
            safe = loc == old and (not exists or loc is not None or replaceable)
            if not safe and not force:
                note = ("regular file here, symlink in the store" if plain
                        else "symlink changed here and in the store")
                actions.append(Action("conflict", sid, rel, note))
                continue
            note = f"symlink -> {rec}"
            backup = plain and not replaceable
            if backup:
                note += f"; local copy kept as {Path(rel).name}.punk-bak"
            # making the link replaces what is there, so its folder must be writable (#88)
            if (_cannot_remove(dst) if exists else _cannot_write(dst)) or \
                    (backup and _cannot_write(dst.with_name(dst.name + ".punk-bak"))):
                actions.append(Action("skipped", sid, rel, UNWRITABLE))
                continue
            actions.append(Action("update" if exists else "add", sid, rel, note))
            if dry_run:
                continue
            try:
                if backup:
                    shutil.copy2(dst, dst.with_name(dst.name + ".punk-bak"))
                _make_link(root, rel, rec)
            except PermissionError:  # what os.access did not see (an ACL, a flag)
                actions[-1] = Action("skipped", sid, rel, UNWRITABLE)
                continue
            except OSError as e:
                actions[-1] = Action("blocked", sid, rel, f"could not create symlink: {e}")
                continue
            base[rel] = rec
            synced.pop(rel, None)
        return actions

    # ---------------------------------------------------------------- restore
    @locked
    def restore(self, ids: list[str] | None = None, *, force: bool = False, prune: bool = False,
                dry_run: bool = False) -> list[Action]:
        """Write store memories back into local projects, never clobbering local edits."""
        self.require()
        state, cfg, actions = self.load_state(), self.config(), []
        for sid in self._local_ids(state, ids):
            root = Path(state["paths"][sid])
            if not root.is_dir():
                actions.append(Action("missing", sid, note=f"{root} not found on this machine"))
                continue
            moved = self._moved(sid, root)
            if moved:
                actions.append(Action("missing", sid, note=moved))
                continue
            kind = self._kind(sid)
            synced = state["synced"].setdefault(sid, {})
            recfiles = _files_under(self.records / sid)
            dup = frozenset()
            # a symlinked memory whose file cannot be reached here (#84), or a file punk cannot
            # open (#86), is left alone: only those paths need a look, so no walk; in HOME scan
            # also names the folders it could not list
            shut = {}
            for rel in set(recfiles) | set(synced) | set(state["links"].get(sid, {})) | set(self._links(sid)):
                try:
                    full = local_path(root, rel)
                    if full.is_symlink():
                        why = classify_link(root, full, kind, cfg)[2]
                        if why in HELD:
                            shut[rel] = why
                    elif full.is_file() and not readable_file(full):
                        shut[rel] = UNREADABLE_FILE
                except OSError:  # PermissionError on 3.9 behind a folder that cannot be read
                    pass
            # a memory, or symlinked memory, reached through a folder linked inside the satellite and
            # at its own path is restored once, under the spelling save keeps (#95)
            known = set(recfiles) | set(synced)
            pairs = {r: o for r in known for o in [duplicate_of(root, r, kind, cfg)] if o}
            known_links = set(self._links(sid)) | set(state["links"].get(sid, {}))
            link_pairs = {r: o for r in known_links for o in [duplicate_of(root, r, kind, cfg)] if o}
            dup = frozenset(_spellings(pairs, known)[1] | _spellings(link_pairs, known_links)[1])
            if kind == "global":  # never write through a linked folder that duplicates another (#63)
                scanned = scan(root, kind, cfg)
                dup = dup | scanned.duplicate_links
                # in HOME only scan knows which folders it lists (#81): restore leaves those alone too
                shut.update((rel, why) for rel, why in scanned.warnings if why in HELD)
            for rel in [r for r in recfiles if under(r, dup)]:
                recfiles.remove(rel)
                if not dry_run:
                    synced.pop(rel, None)
            skipped: set[str] = set()  # folders on the path restore does not write through
            actions.extend(self._restore_links(sid, root, kind, cfg, state, recfiles, force=force,
                                               prune=prune, dry_run=dry_run, dup=dup, skipped=skipped,
                                               shut=shut))
            stored_links = self._links(sid)
            for rel in recfiles:
                if not is_memory_path(rel, kind, cfg):
                    why = (INCLUDE_REFUSED if include_refused(rel, kind, cfg)
                           else "not a memory path; refusing to write it")
                    actions.append(Action("blocked", sid, rel, why))
                    continue
                if _skip_linked(root, rel, sid, skipped, actions, shut=shut, config=cfg):
                    continue  # writing through it would crash or leave the satellite
                rdata = (self.records / sid / rel).read_bytes()
                rec = sha(rdata)
                dst = local_path(root, rel)
                # never write through a link, except a global dotfile link (see followed_target)
                if dst.is_symlink() and not (kind == "global" and followed_target(root, dst, cfg)):
                    st = synced.get(rel)
                    if st and rec == st["record"]:
                        continue  # store unchanged; the new local symlink waits for `punk save`
                    if not force:
                        actions.append(Action("conflict", sid, rel, "symlink here, regular file in the store"))
                        continue
                    if _cannot_remove(dst):
                        actions.append(Action("skipped", sid, rel, UNWRITABLE))
                        continue
                    actions.append(Action("update", sid, rel, "replaced local symlink"))
                    if not dry_run:
                        if not _inside(root, rel):
                            raise PunkError(f"refusing to write outside {root}: {rel}")
                        target = os.readlink(dst)
                        try:
                            dst.unlink()
                            dst.write_bytes(rdata)
                        except PermissionError:  # what os.access did not see (an ACL, a flag)
                            # removed, then not written (past os.access only): put it back.
                            # Defensive: a chmod cannot make unlink work and the write fail
                            if not os.path.lexists(dst):
                                os.symlink(target, dst)
                            actions[-1] = Action("skipped", sid, rel, UNWRITABLE)
                            continue
                        synced[rel] = {"local": rec, "record": rec}
                        state["links"][sid].pop(rel, None)
                    continue
                dst = _local_target(root, rel)
                loc = sha(dst.read_bytes()) if dst.is_file() else None
                st = synced.get(rel)
                if loc == rec:
                    if not dry_run:
                        synced[rel] = {"local": rec, "record": rec}
                    continue
                if st and rec == st["record"]:
                    continue  # store unchanged; local edits are waiting for `punk save`
                safe = (loc is None and st is None) or (st is not None and loc == st["local"])
                if not safe and not force:
                    note = ("deleted here, changed in the store" if loc is None
                            else "differs from the store copy; `punk restore --force` or `punk save --force`"
                            if st is None else "edited here and in the store")
                    actions.append(Action("conflict", sid, rel, note))
                    continue
                note = ""
                if not safe and loc is not None:
                    note = f"local copy kept as {Path(rel).name}.punk-bak"
                if _cannot_write(dst, backup=bool(note)):  # listed, and the rest restored (#88)
                    actions.append(Action("skipped", sid, rel, UNWRITABLE))
                    continue
                actions.append(Action("update" if loc else "add", sid, rel, note))
                if not dry_run:
                    try:
                        if note:
                            shutil.copy2(dst, dst.with_name(dst.name + ".punk-bak"))
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(rdata)
                    except PermissionError:  # what os.access did not see (an ACL, a flag)
                        actions[-1] = Action("skipped", sid, rel, UNWRITABLE)
                        continue
                    synced[rel] = {"local": rec, "record": rec}
            for rel in sorted(set(synced) - set(recfiles) - set(stored_links)):
                if never_memory(rel, cfg):  # stopped being a memory (excluded, a tool dotfile, ...):
                    if not dry_run:         # stop tracking it, never delete the local copy
                        del synced[rel]
                    continue
                if _skip_linked(root, rel, sid, skipped, actions, shut=shut, config=cfg):
                    continue  # never delete, or stop tracking, a file behind such a folder
                dst = local_path(root, rel)
                if dst.is_symlink() and not (kind == "global" and followed_target(root, dst, cfg)):
                    continue  # became a symlink here; `punk save` records it
                if not dst.is_file():
                    if not dry_run:
                        del synced[rel]
                elif sha(dst.read_bytes()) == synced[rel]["local"]:
                    if prune and _cannot_remove(dst):
                        actions.append(Action("skipped", sid, rel, UNWRITABLE))
                    elif prune:
                        actions.append(Action("delete", sid, rel))
                        if not dry_run:
                            try:
                                dst.unlink()
                            except PermissionError:
                                actions[-1] = Action("skipped", sid, rel, UNWRITABLE)
                                continue
                            del synced[rel]
                    else:
                        actions.append(Action("stale", sid, rel, "removed from the store; --prune deletes it here"))
        if not dry_run:
            self.save_state(state)
        return actions

    # ------------------------------------------------------------------- sync
    def pull(self, source: str, ref: str, label: str | None = None, url: str | None = None) -> None:
        """Bring `ref` from `source` into the store: rebase onto it, or join it when this store was
        started on its own (no shared history). On failure the store is left as it was, and the error
        names the cause."""
        what = label or f"{source} {ref}"
        r = self.git("fetch", "-q", source, ref, check=False)
        if r.returncode != 0:
            raise PunkError(f"could not fetch {what}: {_first_line_of(r.stderr or r.stdout)}\n"
                            f"{(r.stderr or r.stdout).strip()}")
        theirs = self.git("rev-parse", "FETCH_HEAD").stdout.strip()
        planted = self._tree_links(theirs)
        if planted:
            raise NeedsAttention(_planted_message(f"could not merge {what}", planted))
        if self.git("merge-base", "HEAD", theirs, check=False).returncode == 1:
            self._join(theirs, what, url)
            return
        r = self.git("rebase", "-q", "--no-autostash", theirs, check=False)
        if r.returncode == 0:
            return
        both = self.git("diff", "--name-only", "--diff-filter=U", check=False).stdout.split()
        self.git("rebase", "--abort", check=False)
        if both:
            shown = ", ".join(both[:5]) + (f" and {len(both) - 5} more" if len(both) > 5 else "")
            raise NeedsAttention(
                f"could not merge {what}: both changed {shown}\nThe store was left as it was. To merge "
                f"by hand, run git in it (`punk git pull --rebase ...`), fix those files, continue the "
                f"rebase, then `punk sync`.")
        raise PunkError(f"could not merge {what}: {_first_line_of(r.stderr or r.stdout)}\n"
                        f"{(r.stderr or r.stdout).strip()}")

    def _join(self, theirs: str, what: str, url: str | None) -> None:
        """Join a punk store that shares no history with this one (each began with its own `punk init`,
        #51). The result is one commit on top of the remote's history: every file the remote has comes
        from the remote, files only this store has are added. History stays linear, so later pulls rebase
        as usual. Sync state is dropped wherever the store copy changed, so a
        memory that differs between this machine and the remote is a conflict, never overwritten. The
        old head stays reachable under refs/punk/before-join/."""
        top = set(self.git("ls-tree", "--name-only", theirs).stdout.splitlines())
        if not top & {"punk.json", "satellites"}:
            raise NeedsAttention(
                f"could not merge {what}: it is not a punk store (no punk.json or satellites/) and shares "
                f"no history with this one. The store was left as it was; check the remote with "
                f"`punk git remote -v`.")
        ours = self.git("rev-parse", "HEAD").stdout.strip()
        backup = f"refs/punk/before-join/{time.strftime('%Y%m%d-%H%M%S')}-{ours[:7]}"
        self.git("update-ref", backup, ours)
        remote_paths = set(self.git("ls-tree", "-r", "-z", "--name-only", theirs).stdout.split("\0"))
        only_here = [ln for ln in self.git("ls-tree", "-r", "-z", ours).stdout.split("\0")
                     if ln and ln.split("\t", 1)[1] not in remote_paths]
        self.git("read-tree", theirs)
        if only_here:
            r = subprocess.run(["git", "-C", str(self.root), "update-index", "-z", "--index-info"],
                               input=("\0".join(only_here) + "\0").encode(), capture_output=True)
            if r.returncode != 0:
                self.git("read-tree", ours)
                raise PunkError(f"could not join {what}: {r.stderr.decode(errors='replace').strip()}")
        tree = self.git("write-tree").stdout.strip()
        message = (f"join {what}\n\nThis store was started on its own (its history stays on that machine "
                   f"under refs/punk/before-join/). Files only it had are added; for the rest the remote's "
                   f"copy is used.")
        if self.agent:
            message += f"\n\n{AGENT_TRAILER}: {self.agent}"
        merged = self.git("commit-tree", tree, "-p", theirs, "-m", message).stdout.strip()
        self.git("reset", "-q", "--hard", merged)
        state = self.load_state()
        for sid, files in state["synced"].items():
            for rel in [rel for rel, st in files.items()
                        if not (self.records / sid / rel).is_file()
                        or sha((self.records / sid / rel).read_bytes()) != st.get("record")]:
                del files[rel]
        for sid, base in state["links"].items():
            stored = self._links(sid)
            for rel in [rel for rel, target in base.items() if stored.get(rel) != target]:
                del base[rel]
        self.save_state(state)
        self.notices.append(
            f"punk: joined {what}: this store was started on its own, so it now continues the remote's "
            f"history (files only it had are added). A memory that differs from the remote's is shown as "
            f"a conflict. The old store is kept at {backup}.")

    @locked
    def exchange(self, push: bool = True) -> bool:
        """Pull from the git remote (if it has our branch) and push to it. False if there is no remote."""
        from .crypt import Crypt
        crypt = Crypt(self)
        if crypt.enabled:
            return crypt.exchange(push)
        remote = self.remote()
        if not remote:
            return False
        branch = self.branch()
        if self.git("ls-remote", "--heads", remote, branch).stdout.strip():
            url = self.git("remote", "get-url", remote, check=False).stdout.strip() or None
            self.pull(remote, branch, url=url)
        if push:
            self.git("push", "-q", "-u", remote, branch)
        return True

    @locked
    def sync(self, ids: list[str] | None = None, **save_kw) -> list[Action]:
        """save -> pull -> push -> restore. Works offline: it just saves and restores."""
        from .crypt import PushWithheld
        actions = self.save(ids, **save_kw)
        held = None
        try:
            self.exchange()
        except PushWithheld as e:  # pulled and merged; only the push waits, so restore all the same
            held = e
        except PunkError:  # saved and committed here all the same, so keep the store in shape (#74)
            self._maintain()
            raise
        from .team import Team
        for name, error in Team(self).update():  # read-only subscriptions; never block your own sync
            actions.append(Action("skipped", f"@{name}", note=f"could not update: {error}"))
        # a folder save already listed is listed once (#78, #94)
        actions += [a for a in self.restore(ids) if not (a.kind in ("skipped", "blocked") and a in actions)]
        self._maintain()
        if held:
            held.actions = actions
            raise held
        return actions

    def _maintain(self, wait: bool = True) -> None:
        """git's housekeeping (repack, ...) when it is due, after the push, so it delays nothing that
        matters and overlaps no other git command (#74). Git's failures are ignored, as its own are.
        With wait=False, a store busy with another punk process raises PunkError at once."""
        from .crypt import Crypt
        with self.lock(timeout=None if wait else 0):
            self.git("maintenance", "run", "--auto", "--quiet", check=False)
            crypt = Crypt(self)
            if crypt.enabled:
                crypt.git("maintenance", "run", "--auto", "--quiet", check=False)

    def export_bundle(self, path: Path) -> Path:
        """Write the whole store into one file for sneakernet / air-gapped transfer."""
        self.require()
        path = Path(path).expanduser().resolve()
        self.git("bundle", "create", "-q", str(path), self.branch())
        return path

    @locked
    def import_bundle(self, path: Path, **save_kw) -> list[Action]:
        self.require()
        path = Path(path).expanduser().resolve()
        self.git("bundle", "verify", "-q", str(path))
        heads = [ln.split()[1] for ln in self.git("bundle", "list-heads", str(path)).stdout.splitlines()
                 if len(ln.split()) == 2 and ln.split()[1].startswith("refs/heads/")]
        if not heads:
            raise PunkError(f"{path} contains no branches")
        mine = f"refs/heads/{self.branch()}"
        actions = self.save(**save_kw)
        self.pull(str(path), mine if mine in heads else heads[0])
        return actions + self.restore()

    # ------------------------------------------------------------------- diff
    def diff(self, ids: list[str] | None = None, rel: str | None = None) -> list[Diff]:
        """What differs between this machine's memories and the store, as unified diffs.

        `-` lines are the store copy, `+` lines the local file. Only memory paths are compared,
        and local files are read only if discovery would save them.
        """
        self.require()
        state, cfg, out = self.load_state(), self.config(), []
        for sid in self._local_ids(state, ids):
            root, kind = Path(state["paths"][sid]), self._kind(sid)
            if rel is not None and not is_memory_path(rel, kind, cfg):
                raise PunkError(f"{rel} is not a memory path (e.g. CLAUDE.md, AGENTS.md, napkin.md)")
            if not root.is_dir():
                out.append(Diff(sid, "", f"{root} not found on this machine\n"))
                continue
            scanned = scan(root, kind, cfg)
            stored = {r for r in _files_under(self.records / sid) if is_memory_path(r, kind, cfg)}
            found, local_links, dup = _synced_spellings(
                root, kind, cfg, scanned, stored | set(state["synced"].get(sid, {})),
                set(state["links"].get(sid, {})) | set(self._links(sid)))
            local = set(found)
            links = self._links(sid)
            for r in sorted(local | stored | set(local_links) | set(links)):
                if rel is not None and r != rel or under(r, dup):  # left alone here, as save does
                    continue
                here, there = local_links.get(r), links.get(r)
                if here != there:
                    out.append(Diff(sid, r, f"symlink {sid}/{r}\n"
                                            f"  store: {'-> ' + there if there else '(none)'}\n"
                                            f"  local: {'-> ' + here if here else '(none)'}\n"))
                a = (self.records / sid / r).read_bytes() if r in stored else None
                b = local_path(root, r).read_bytes() if r in local else None
                if a == b:
                    continue
                if a is not None and b is not None and \
                        a.replace(b"\r\n", b"\n") == b.replace(b"\r\n", b"\n"):
                    out.append(Diff(sid, r, f"{sid}/{r}: only line endings differ "
                                            f"(store {_eol(a)}, local {_eol(b)})\n"))
                    continue
                text = "".join(difflib.unified_diff(
                    _diff_lines(a), _diff_lines(b),
                    f"store/{sid}/{r}" if a is not None else "/dev/null",
                    f"local/{sid}/{r}" if b is not None else "/dev/null"))
                out.append(Diff(sid, r, text or f"{sid}/{r}: bytes differ (encoding or line endings)\n"))
        return out

    # ------------------------------------------------------------ consumption
    def memories(self, sid: str | None = None) -> list[tuple[str, str]]:
        self._refuse_planted_links()
        sats = [sid] if sid else sorted(self._satellites())
        return [(s, rel) for s in sats for rel in _files_under(self.records / validate_id(s))]

    def read(self, sid: str, rel: str) -> str:
        self._refuse_planted_links()
        return self._read(sid, rel)

    def _read(self, sid: str, rel: str) -> str:  # unchecked: for callers that already checked
        validate_id(sid)
        base = self.records / sid
        target = _safe_target(base, self._follow_links(sid, rel))
        if not target.is_file():
            raise PunkError(f"no memory {sid}/{rel}")
        return target.read_bytes().decode("utf-8", "replace")  # keeps "\r\n" as stored

    def search(self, query: str, regex: bool = False, sid: str | None = None):
        """Matching lines in your memories, then in subscribed team stores (labelled `@name/<sid>`)."""
        self._refuse_planted_links()
        rx = re.compile(query if regex else re.escape(query), re.IGNORECASE)
        for s, rel in self.memories(sid):
            for n, line in enumerate(self._read(s, rel).splitlines(), 1):
                if rx.search(line):
                    yield s, rel, n, line
        from .team import Team
        team = Team(self)
        for label, tsid, rel in team.search_files():
            if sid and tsid != sid:
                continue
            try:
                text = team.read(label.split("/", 1)[0][1:], tsid, rel)
            except PunkError:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    yield label, rel, n, line

    def context(self, path: Path) -> str:
        """Everything an agent should know when working in `path`, as one document.

        Order: subscribed team rules, your global memories, team notes for this project, your project
        memories. Your own notes come after the team's, so they read as the final word.
        """
        self._refuse_planted_links()
        from .team import Team, project_id
        team, parts = Team(self), []

        def mine(sid: str) -> None:
            if sid in self._satellites():
                for _, rel in self.memories(sid):
                    parts.append(f"<!-- punk-records: {sid}/{rel} -->\n{self._read(sid, rel).rstrip()}\n")

        def theirs(sid: str) -> None:
            for label, where, text in team.sections([sid]):
                parts.append(f"<!-- punk-records: {label}/{where} (read-only, from {label[1:]}) -->\n{text.rstrip()}\n")

        theirs(GLOBAL_ID)
        mine(GLOBAL_ID)
        project = project_id(self, path) if team.names() else self.satellite_for(path)
        if project:
            theirs(project)
            mine(project)
        return "\n".join(parts)

    def _write_target(self, sid: str, rel: str) -> tuple[str, Path, str | None]:
        """Resolve where a write to sid/rel lands: (rel, store path, local root or None).

        Follows symlinked memories (AGENTS.md -> CLAUDE.md): first a local link on this machine, if
        it stays inside the project, then links recorded in the store. Only memory paths qualify.
        """
        self.require()
        validate_id(sid)
        if sid not in self._satellites():
            raise PunkError(f"unknown satellite: {sid}")
        kind, cfg = self._kind(sid), self.config()
        if not is_memory_path(rel, kind, cfg):
            raise PunkError(f"{rel} is not a memory path (e.g. CLAUDE.md, AGENTS.md, napkin.md)")
        local_root = self.load_state()["paths"].get(sid)
        local = _local_link(Path(local_root), rel) if local_root else None
        if local and local != OUTSIDE and is_memory_path(local, kind, cfg):
            rel = local  # linked here but not saved yet
        rel = self._follow_links(sid, rel)
        if not is_memory_path(rel, kind, cfg):
            raise PunkError(f"{rel} is not a memory path (e.g. CLAUDE.md, AGENTS.md, napkin.md)")
        return rel, _safe_target(self.records / sid, rel), local_root

    @locked
    def write(self, sid: str, rel: str, content: str, base_sha256: str | None = None) -> tuple[str, str]:
        """Replace a memory file, refusing if it changed since the caller read it.

        `base_sha256` is the hash of the store copy the caller based its edit on (read_memory reports
        it); required when the file exists. Refuses if this machine's copy has unsaved edits, so they
        are never overwritten. Keeps a CRLF file CRLF. Returns (path written, new sha256).
        """
        self._refuse_planted_links()
        rel, target, local_root = self._write_target(sid, rel)
        if secrets.scan(content):
            raise PunkError("refusing to store text that looks like a secret")
        current = target.read_bytes() if target.is_file() else None
        if current is not None and not base_sha256:
            raise PunkError(f"{sid}/{rel} exists: read it with read_memory first and pass its sha256 "
                            f"as base_sha256")
        if current is None and base_sha256:
            raise PunkError(f"{sid}/{rel} was removed since you read it; read it again")
        if current is not None and sha(current) != base_sha256:
            raise PunkError(f"{sid}/{rel} changed since you read it; read it again and redo the edit")
        row = next((a for a in self.save([sid], dry_run=True) if a.rel == rel), None) if local_root else None
        if row is not None and row.kind == "skipped":  # held here (#86): `punk save` would not help
            raise PunkError(f"{sid}/{rel}: {row.note}; nothing written")
        if row is not None:
            raise PunkError(f"{sid}/{rel} has unsaved edits on this machine; run `punk save` (or append "
                            f"instead) so they are not overwritten")
        data = content.replace("\r\n", "\n")
        if current is not None and b"\r\n" in current:
            data = data.replace("\n", "\r\n")  # keep the file's own line endings
        out = data.encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(out)
        self.commit(f"write {sid}/{rel}")
        if local_root:
            self.restore([sid])
        return rel, sha(out)

    @locked
    def append(self, sid: str, rel: str, text: str) -> str:
        """Add a note to a memory file in the store and propagate it locally.

        Symlinked memories are followed (AGENTS.md -> CLAUDE.md appends to CLAUDE.md): first a
        local link on this machine, if it stays inside the project, then links recorded in the
        store. Returns the path that was written.
        """
        self._refuse_planted_links()
        rel, target, local_root = self._write_target(sid, rel)
        if secrets.scan(text):
            raise PunkError("refusing to store text that looks like a secret")
        existing = target.read_bytes() if target.is_file() else b""
        existing.decode("utf-8")  # refuse to append to a file that is not UTF-8 text
        eol = b"\r\n" if b"\r\n" in existing else b"\n"  # keep the file's own line endings
        if existing and not existing.endswith(b"\n"):
            existing += eol
        lines = text.rstrip().replace("\r\n", "\n").split("\n")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(existing + eol.join(x.encode("utf-8") for x in lines) + eol)
        self.commit(f"remember in {sid}/{rel}")
        if local_root:
            self.restore([sid])
        return rel
