"""Find AI memory files (CLAUDE.md, AGENTS.md, napkins, cursor rules, ...)."""

from __future__ import annotations

import errno
import fnmatch
import functools
import os
import posixpath
import stat
import subprocess
from pathlib import Path, PurePosixPath
from typing import NamedTuple

# File names that are memories wherever they appear inside a project.
BASENAMES = {
    "CLAUDE.md",
    "CLAUDE.local.md",
    "AGENTS.md",
    "AGENT.md",
    "GEMINI.md",
    "napkin.md",
    "NAPKIN.md",
    ".napkin.md",
    "CONVENTIONS.md",  # aider
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
    ".goosehints",
}

# Paths (relative to the project root) that hold memories. `*` also matches `/`.
PROJECT_GLOBS = [
    ".github/copilot-instructions.md",
    ".github/instructions/*.md",
    ".cursor/rules/*",
    ".windsurf/rules/*",
    ".clinerules/*",
    ".roo/rules/*",
    ".kiro/steering/*",
    ".claude/*.md",  # napkins, notes, commands, agents, skills
    ".claude/skills/*",
]

# Agents run inside Xcode keep their config here, relative to $HOME, instead of ~/.claude,
# ~/.codex and ~/.gemini.
XCODE_AGENTS = "Library/Developer/Xcode/CodingAssistant"

# User-level memories, relative to $HOME. Only these locations are read.
GLOBAL_GLOBS = [
    ".claude/CLAUDE.md",
    ".claude/napkin.md",
    ".claude/commands/*",
    ".claude/agents/*",
    ".claude/skills/*",
    ".codex/AGENTS.md",
    ".gemini/GEMINI.md",
    ".config/goose/.goosehints",
    # Xcode's agents: only memories, not Xcode's mcp-servers.json or the agents' settings,
    # credentials or sessions.
    f"{XCODE_AGENTS}/ClaudeAgentConfig/CLAUDE.md",
    f"{XCODE_AGENTS}/ClaudeAgentConfig/napkin.md",
    f"{XCODE_AGENTS}/ClaudeAgentConfig/commands/*",
    f"{XCODE_AGENTS}/ClaudeAgentConfig/agents/*",
    f"{XCODE_AGENTS}/ClaudeAgentConfig/skills/*",
    f"{XCODE_AGENTS}/codex/AGENTS.md",
    f"{XCODE_AGENTS}/gemini/GEMINI.md",
    f"{XCODE_AGENTS}/gemini/.gemini/GEMINI.md",  # if Xcode points GEMINI_CLI_HOME at gemini/
]

# Directories never descended into.
PRUNE = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__",
    "dist", "build", "target", ".next", ".nuxt", ".tox", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "vendor", ".gradle", ".idea", ".terraform",
}

# Path segments that may never be written to, whatever the config says.
FORBIDDEN_SEGMENTS = {".git", ".hg", ".svn", ".."}

# Never memories, whatever the patterns say: the copy `restore --force` keeps of a file it replaced,
# and anything in a `.trash` folder (Claude Code keeps deleted skills in .claude/skills/.trash).
BACKUP_SUFFIX = ".punk-bak"
TRASH = ".trash"

# Skill, command and agent folders (in .claude/, and in Xcode's ClaudeAgentConfig/) are taken whole,
# scripts and data included, but never a dotfile or anything in a dot-folder inside them: that is where
# `.env` files and credentials end up (#62).
TOOL_DIRS = {"skills", "commands", "agents"}
TOOL_PARENTS = {".claude", "ClaudeAgentConfig"}
# Skipped like any other dotfile there, but harmless and common enough not to mention on every save.
QUIET_DOTFILES = {".DS_Store", ".gitignore", ".gitattributes", ".gitkeep", ".keep"}
SKIPPED_DOTFILE = "a dotfile in a skill, command or agent folder (.env, credentials, ...); not synced"
UNREADABLE = "a folder punk cannot read here; left as it is"
# a symlinked memory whose file cannot be reached here is not a deletion either: save keeps its record
# and restore leaves the link alone (#84)
UNREADABLE_LINK = "a link into a folder punk cannot read here; left as it is"
MISSING_LINK = "a link into a folder that is not here (or a loop); left as it is"
# a memory file punk cannot open (chmod 000, another owner), or a link to one: not deleted either (#86)
UNREADABLE_FILE = "a file punk cannot read here; left as it is"
# How many folder links deep scan follows inside a satellite (#95): enough for a linked folder holding
# another, and a bound when many folders link to each other, which would otherwise be walked once per
# order of the links.
LINK_DEPTH = 3
HELD = frozenset({UNREADABLE, UNREADABLE_LINK, MISSING_LINK, UNREADABLE_FILE})
# a memory file punk can read but not write (chmod 444, another owner), or a folder it cannot write
# into: restore leaves it, and restores the rest (#88). Save reads it as usual.
UNWRITABLE = "a file punk cannot write here; left as it is"
# a link whose file was deleted from a folder that is here: the file is gone, so the link is too, as
# for any deleted memory (#85 review 1). Save drops it from the store and lists nothing then.
DANGLING_LINK = "a link to a file that was deleted; skipped"


def _tool_dotfile(parts: tuple[str, ...]) -> bool:
    for i in range(1, len(parts) - 1):
        if parts[i] in TOOL_DIRS and parts[i - 1] in TOOL_PARENTS:
            return any(x.startswith(".") for x in parts[i + 1:])
    return False

MAX_BYTES = 1_000_000

# Claude Code's auto memory for a project lives outside it, in
# <CLAUDE_CONFIG_DIR or ~/.claude>/projects/<repo path, non-alphanumerics as "-">/memory/, keyed by
# the repo's path on this machine. Stored as <satellite>/@claude-memory/<file>, so another machine
# (or another checkout path) restores it into its own folder.
# The same, compared without case: on macOS and Windows `.GIT` is `.git` (#95 review 3).
_FORBIDDEN_FOLDED = {s.casefold() for s in FORBIDDEN_SEGMENTS}

AUTO_MEMORY = "@claude-memory"

# Global (dotfiles-style) symlinks are never followed into these directories.
SENSITIVE_SEGMENTS = {".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".password-store",
                      "gcloud", ".netrc", ".git-credentials"}
_SENSITIVE_FOLDED = {s.casefold() for s in SENSITIVE_SEGMENTS}

# Folders punk never reads or writes through a link, whatever name the link has (#95 review 2): what
# scan never walks into, version control data, and the sensitive folders above.
# Version control data and sensitive folders are compared without case, since macOS and Windows file
# systems usually ignore it and a link to `.GIT` reaches `.git` (#95 review 3). The build folders scan
# prunes are compared by name, as scan does: `Build` is a folder like any other (review 4).
GUARDED = _FORBIDDEN_FOLDED | _SENSITIVE_FOLDED


def guarded(part: str) -> bool:
    """True for a version control or sensitive folder name, in any case."""
    return part.casefold() in GUARDED


def shut_away(real: str, within: str, pruned: bool = True) -> bool:
    """True if the real path `real`, inside `within`, goes through a guarded folder or (with `pruned`)
    a folder scan prunes."""
    return any(guarded(p) or pruned and p in PRUNE for p in Path(os.path.relpath(real, within)).parts)


# ...and only to files that look like memories: these suffixes, or the link's own file name.
FOLLOW_SUFFIXES = {".md", ".mdc", ".markdown", ".txt"}


@functools.lru_cache(maxsize=256)
def _repo_root(root: str) -> str:
    """The main checkout a folder belongs to (worktrees share it), or the folder itself."""
    try:
        r = subprocess.run(["git", "-C", root, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True)
    except OSError:
        return root
    common = r.stdout.strip()
    if r.returncode != 0 or not common:
        return root
    common_path = Path(common)
    return str(common_path.parent if common_path.name == ".git" else Path(root))


def auto_memory_dir(root: Path) -> Path:
    """Where Claude Code keeps auto memory for the project at `root` on this machine."""
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    repo = _repo_root(str(Path(root).resolve()))
    key = "".join(c if c.isascii() and c.isalnum() else "-" for c in repo)
    return base / "projects" / key / "memory"


def local_path(root: Path, rel: str) -> Path:
    """The file on this machine for a satellite-relative memory path (auto memory lives elsewhere)."""
    head, _, rest = rel.partition("/")
    if head == AUTO_MEMORY and rest:
        return auto_memory_dir(root) / rest
    return Path(root) / rel


def _globs(kind: str, config: dict) -> list[str]:
    base = GLOBAL_GLOBS if kind == "global" else PROJECT_GLOBS
    return base + list(config.get("include", []))


# What a store's `include` may add (#99). punk.json comes from the remote like any record, so its
# patterns must not make restore write a file that a shell, an agent, an editor, git or CI runs or
# loads: `.claude/settings.json` (hooks), `.envrc`, `.vscode/tasks.json`, `~/.zshrc`, `~/.gitconfig`,
# `.ssh/authorized_keys`. `include` adds text memories only, and none in a folder that holds such files.
INCLUDE_SUFFIXES = {".md", ".mdc", ".markdown", ".txt"}
# compared without case, as folder names usually are on macOS and Windows
# and any folder named `*.d` (`~/.bashrc.d`, `~/.profile.d`, `conf.d`), whose files shells and
# services source whatever their suffix
CODE_FOLDERS = {".vscode", ".idea", ".husky", ".githooks", "hooks", ".devcontainer", ".circleci",
                "launchagents", "launchdaemons", "autostart", "requirements"}
CODE_FILES = ("*requirements*.txt", "*constraints*.txt", "cmakelists.txt")  # read by pip and cmake
INCLUDE_REFUSED = ("only text memories (.md, .mdc, .markdown, .txt) outside folders that run code "
                   "may be added with include; refusing to write it")


INCLUDE_SKIPPED = ("named by the store's include, but include adds only text memories (.md, .mdc, "
                   ".markdown, .txt) outside folders that run code; not synced")


def include_allows(rel: str) -> bool:
    """True if a store's `include` may make `rel` a memory path (#99)."""
    p = PurePosixPath(rel)
    folders = [s.casefold() for s in p.parts[:-1]]
    if p.suffix.casefold() not in INCLUDE_SUFFIXES:
        return False
    if any(f in _SENSITIVE_FOLDED or f in CODE_FOLDERS or f.endswith(".d") for f in folders):
        return False
    if any(a == ".github" and b == "workflows" for a, b in zip(folders, folders[1:])):
        return False
    return not any(fnmatch.fnmatchcase(p.name.casefold(), n) for n in CODE_FILES)


def include_refused(rel: str, kind: str, config: dict | None = None) -> bool:
    """True if only the store's `include` would make `rel` a memory path, and it may not (#99)."""
    return (not include_allows(rel) and not is_memory_path(rel, kind, config)
            and is_memory_path(rel, kind, config, any_include=True))


def never_memory(rel: str, config: dict | None = None) -> bool:
    """Excluded whatever the patterns: a backup, anything in a trash folder, or the store's own
    `exclude`. Unlike "not matched by a pattern", these are safe reasons to drop a file from the store,
    since a newer punk with more patterns still agrees."""
    p = PurePosixPath(rel)
    if p.name.endswith(BACKUP_SUFFIX) or TRASH in p.parts[:-1] or _tool_dotfile(p.parts):
        return True
    return any(fnmatch.fnmatch(rel, pat) for pat in (config or {}).get("exclude", []))


def is_memory_path(rel: str, kind: str, config: dict | None = None, *, any_include: bool = False) -> bool:
    """True if a relative POSIX path is a memory file for this satellite kind. `any_include` lifts the
    limit on what `include` may add, for `include_refused` only."""
    config = config or {}
    p = PurePosixPath(rel)
    if p.is_absolute() or not p.parts or any(s.casefold() in _FORBIDDEN_FOLDED for s in p.parts):
        return False
    if never_memory(rel, config):
        return False
    if kind != "global" and p.parts[0] == AUTO_MEMORY:
        return len(p.parts) > 1 and p.suffix == ".md"
    if kind != "global":
        if any(s in PRUNE for s in p.parts[:-1]):  # by name: `Build/CLAUDE.md` is a memory (review 4)
            return False
        if p.name in BASENAMES:
            return True
    base = GLOBAL_GLOBS if kind == "global" else PROJECT_GLOBS
    if any(fnmatch.fnmatch(rel, pat) for pat in base):
        return True
    return (any_include or include_allows(rel)) and any(fnmatch.fnmatch(rel, pat)
                                                        for pat in config.get("include", []))


def _is_text(path: Path) -> bool:
    """True for a small text file. Raises PermissionError for one punk cannot open: that is not
    binary, and its caller must not take it as gone (#86)."""
    try:
        if path.stat().st_size > MAX_BYTES:
            return False
        with path.open("rb") as fh:
            return b"\0" not in fh.read(8192)
    except PermissionError:
        raise
    except OSError:
        return False


def readable_file(path: Path) -> bool:
    """False only for a file punk is not allowed to open (#86)."""
    try:
        with open(path, "rb"):
            return True
    except PermissionError:
        return False
    except OSError:
        return True


def _static_prefix(pattern: str) -> str:
    parts = []
    for part in PurePosixPath(pattern).parts:
        if any(c in part for c in "*?["):
            break
        parts.append(part)
    return "/".join(parts)


class Scan(NamedTuple):
    files: list  # regular memory files, plus followed global links (relative POSIX paths)
    links: dict  # {link relpath: target relpath}: symlinks between memory files, kept as links
    warnings: list  # [(relpath, reason)]: symlinked memories that are neither recorded nor followed
    followed: dict  # {link relpath: target relpath}: global dotfile links stored by content
    # Symlinked folders in HOME that lead where another synced path already goes (#63), and memories
    # reached through a folder linked inside the satellite that are synced at their own path (#95).
    # Nothing under them is saved, restored or deleted on this machine; a machine with a real folder
    # there syncs it as usual.
    duplicate_links: frozenset = frozenset()
    # Linked folders scan saw and did not walk into (relative POSIX paths): it never follows a link
    # below where it starts. Save must not take the store's files behind one as deleted (#94).
    unwalked: frozenset = frozenset()
    # Memories reached through a folder linked inside the satellite that are memories at their own
    # path too: {path through the link: own path}. Save and restore sync each once, under the spelling
    # the store already has, or at its own path (#95).
    same: dict = {}


def _followable(target: Path, trel: str, name: str) -> str:
    """Why a global link to a non-memory file inside $HOME may NOT be followed ("" if it may)."""
    parts = PurePosixPath(trel).parts
    if any(p.casefold() in _FORBIDDEN_FOLDED | _SENSITIVE_FOLDED for p in parts):  # `.SSH` is `.ssh` on macOS
        return f"symlink points into {trel}; not followed"
    if target.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
        return f"symlink points to {trel}, which is executable; not followed"
    if target.suffix.lower() not in FOLLOW_SUFFIXES and target.name != name:
        return f"symlink points to {trel}, which does not look like a memory file; not followed"
    if not _is_text(target):
        return f"symlink points to {trel}, which is binary or too large; skipped"
    return ""


def classify_link(root: Path, full: Path, kind: str, config: dict | None = None
                  ) -> tuple[str | None, str | None, str]:
    """Classify a symlink at a memory path: (mode, target relpath, reason).

    mode "link": the target is a memory file in the same satellite; recorded as a link.
    mode "follow": global satellite only; the target is a memory-like text file elsewhere in
        $HOME (a dotfiles repo), stored and restored by content through the link.
    mode None: not usable; `reason` says why. Links that leave the satellite are never followed.
    """
    config = config or {}
    try:
        target = full.resolve(strict=True)
    except PermissionError:  # its target is in a folder punk cannot read (#84)
        return None, None, UNREADABLE_LINK
    except RuntimeError:  # a symlink loop on 3.9
        return None, None, MISSING_LINK
    except OSError as e:
        if e.errno != errno.ENOENT:  # a loop (ELOOP), or a file where a folder belongs (ENOTDIR)
            return None, None, MISSING_LINK
        # deleted from a folder that is here, or in a folder not here (dotfiles not checked out)?
        folder = os.path.dirname(os.path.realpath(full))
        return None, None, DANGLING_LINK if os.path.isdir(folder) else MISSING_LINK
    try:
        trel = target.relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return None, None, "symlink points outside the satellite; not followed"
    if not target.is_file():
        return None, None, "symlink does not point to a file; skipped"
    try:
        # recorded as the link spells it when that leads to the same file through a folder linked
        # inside the satellite (#95), but every check is on the real path, so a folder linked to
        # ~/.ssh never makes a file there a memory or a followed dotfile (review 1)
        spelled = spelled_target(root, full, target)
        if spelled and not is_memory_path(spelled, kind, config):
            spelled = None
        if spelled and any(guarded(p) or p in PRUNE for p in PurePosixPath(trel).parts):
            spelled = None
        if spelled or is_memory_path(trel, kind, config):
            named = spelled or trel
            if not _is_text(target):
                return None, None, f"symlink points to {named}, which is binary or too large; skipped"
            return "link", named, ""
        if kind != "global":
            return None, None, f"symlink points to {trel}, which is not a memory file; skipped"
        why = _followable(target, trel, full.name)
    except PermissionError:  # a link to a file punk cannot open (#86)
        return None, None, UNREADABLE_FILE
    return (None, None, why) if why else ("follow", trel, "")


def _same(a, b) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def spelled_target(root: Path, full: Path, target: Path) -> str | None:
    """The root-relative path the symlink `full` names, when that path leads to the same file as
    `target` (its real path) but is spelled through a folder linked inside the satellite, as restore
    writes it (#95); None if it names an absolute path or leaves `root`."""
    named = os.readlink(full)
    rel = Path(full).relative_to(root).as_posix()
    if os.path.isabs(named):  # from the folder on its way that is the root, however that is spelled
        lex = next((Path(named).relative_to(up).as_posix() for up in Path(named).parents
                    if _same(up, root)), "..")
    else:
        lex = posixpath.normpath(posixpath.join(posixpath.dirname(rel), named.replace(os.sep, "/")))
    if lex == ".." or lex.startswith("../"):
        return None
    try:
        return lex if os.path.samefile(Path(root) / lex, target) else None
    except OSError:
        return None


def duplicate_of(root: Path, rel: str, kind: str, config: dict | None = None) -> str | None:
    """For a memory reached through a folder linked inside the satellite, its path without links,
    when that is a memory path too: the file is synced once, there, as #63 does for folders in HOME.
    Under the link it is neither saved, deleted nor restored on this machine (#95). None otherwise."""
    head, _, rest = rel.partition("/")
    auto = head == AUTO_MEMORY and bool(rest)
    base, sub = (auto_memory_dir(root), rest) if auto else (Path(root), rel)
    p = PurePosixPath(sub)
    try:
        real = Path(os.path.realpath(base.joinpath(*p.parts[:-1]))).relative_to(os.path.realpath(base))
    except (ValueError, OSError):
        return None
    real_rel = (PurePosixPath(real.as_posix()) / p.name).as_posix()
    real_rel = f"{AUTO_MEMORY}/{real_rel}" if auto else real_rel
    return real_rel if real_rel != rel and is_memory_path(real_rel, kind, config) else None


def followed_target(root: Path, full: Path, config: dict | None = None) -> str | None:
    """The $HOME-relative target if `full` is a global dotfile link that may be written through."""
    if not full.is_symlink():
        return None
    mode, trel, _ = classify_link(root, full, "global", config)
    return trel if mode == "follow" else None


def home_walked(home: Path, config: dict | None = None) -> list[str]:
    """The folders scan walks in HOME (.claude/skills, .claude/commands, ..., and those the store's
    `include` adds), as spelled."""
    return [prefix for pat in _globs("global", config or {}) for prefix in [_static_prefix(pat)]
            if prefix and prefix != pat]


def home_link_roots(home: Path, config: dict | None = None) -> list[str]:
    """Real paths of the folders scan walks in HOME."""
    return [os.path.realpath(Path(home) / prefix) for prefix in home_walked(home, config)]


def hidden_in_home(real: str, home: str, roots: list[str]) -> bool:
    """True if `real`, a real path inside HOME, goes through a hidden folder or ~/Library and is under
    no folder scan walks there. A folder link may lead to ~/code/skill, not into ~/.config, which
    holds tokens (gh's hosts.yml) under names no list can cover (#95 review 2)."""
    parts = Path(os.path.relpath(real, home)).parts
    if not any(p.startswith(".") for p in parts) and [p.casefold() for p in parts[:1]] != ["library"]:
        return False
    return not any(real == r or real.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def scan(root: Path, kind: str = "project", config: dict | None = None) -> Scan:
    """Find memories under `root`. See `Scan` for what each field holds."""
    config = config or {}
    root = Path(root)
    found: set[str] = set()
    links: dict[str, str] = {}
    followed: dict[str, str] = {}
    warnings: set[tuple[str, str]] = set()
    unwalked: set[str] = set()
    same: dict[str, str] = {}  # memories reached through a linked folder that are memories at their own path

    home_roots = home_link_roots(root, config) if kind == "global" else []

    def follow(link: str, within: str, chain: tuple) -> bool:
        """True if scan walks the linked folder `link`: one that stays `within` the satellite (#95),
        is no folder already on the way (a loop), and leads into no folder punk never reads (version
        control data, a build or package folder, a sensitive folder, and in HOME a hidden folder
        punk does not walk itself, such as ~/.config). One that leaves is not read;
        save keeps the store's files behind it (#94)."""
        real = os.path.realpath(link)
        if not os.path.isdir(real) or not (real == within or real.startswith(within.rstrip(os.sep) + os.sep)):
            return False
        if any(real == c or c.startswith(real.rstrip(os.sep) + os.sep) for c in chain):
            return False
        if kind == "global" and hidden_in_home(real, within, home_roots):
            return False
        return not shut_away(real, within)

    def consider(full: Path) -> None:
        rel = full.relative_to(root).as_posix()
        own = is_memory_path(rel, kind, config) and duplicate_of(root, rel, kind, config)
        if own:
            same[rel] = own
            return
        if full.is_symlink():
            if is_memory_path(rel, kind, config):
                mode, target, why = classify_link(root, full, kind, config)
                if mode == "link":
                    links[rel] = target
                elif mode == "follow":
                    found.add(rel)
                    followed[rel] = target
                else:
                    warnings.add((rel, why))
            return
        if full.is_file() and is_memory_path(rel, kind, config) and text(rel, full):
            found.add(rel)
        elif full.is_file() and include_refused(rel, kind, config) and text(rel, full):
            warnings.add((rel, INCLUDE_SKIPPED))  # the store's include names it, but it is not synced (#99)
        elif (full.is_file() and full.name not in QUIET_DOTFILES and _tool_dotfile(PurePosixPath(rel).parts)
              and TRASH not in rel.split("/")
              and any(fnmatch.fnmatch(rel, pat) for pat in _globs(kind, config))  # would sync otherwise
              and not any(fnmatch.fnmatch(rel, pat) for pat in config.get("exclude", []))):
            warnings.add((rel, SKIPPED_DOTFILE))  # what the store excludes is not worth a word

    def text(rel: str, full: Path) -> bool:
        try:
            return _is_text(full)
        except PermissionError:  # not binary, and not gone: listed, and save keeps its record (#86)
            warnings.add((rel, UNREADABLE_FILE))
            return False

    def unreadable(folder: Path) -> None:
        warnings.add((_shown(root, folder), UNREADABLE))

    def readable_walk(start: Path, shown=None):
        """os.walk that lists a folder it cannot list or enter (#81) and looks no further under it."""
        shown = shown or unreadable

        def failed(e: OSError) -> None:
            if isinstance(e, PermissionError) and e.filename:
                shown(Path(e.filename))

        for dirpath, dirnames, filenames in os.walk(start, onerror=failed):
            if not os.access(dirpath, os.R_OK | os.X_OK):  # listed, but its files cannot be looked at
                shown(Path(dirpath))
                dirnames[:] = []
                continue
            yield dirpath, dirnames, filenames

    within = os.path.realpath(root)

    def walk(start: Path, chain: tuple = (), depth: int = 0) -> None:
        # a project walks quietly: it may hold folders punk cannot read that hold no memories (a
        # database volume), and save and restore still list one that holds a synced file. HOME
        # does not: there the row is what keeps save from deleting a skill folder at 311 (#81)
        quiet = (lambda folder: None) if kind != "global" else None
        chain = chain + (os.path.realpath(start),)
        for dirpath, dirnames, filenames in readable_walk(start, quiet):
            dirnames[:] = [d for d in dirnames if d not in PRUNE
                           and not (d == AUTO_MEMORY and Path(dirpath) == root)]
            if depth:  # under a link: no folder punk never reads, whatever is above it
                unwalked.update(_shown(root, Path(dirpath) / d) for d in dirnames if guarded(d) or d in PRUNE)
                dirnames[:] = [d for d in dirnames if not (guarded(d) or d in PRUNE)]
            for d in dirnames:
                link = os.path.join(dirpath, d)
                if not os.path.islink(link):
                    continue
                on_the_way = chain + (os.path.realpath(dirpath),)
                if depth < LINK_DEPTH and follow(link, within, on_the_way):
                    walk(Path(link), on_the_way, depth + 1)  # read under the link's path, as restore writes it (#95)
                else:
                    unwalked.add(_shown(root, Path(link)))
            for name in filenames:
                consider(Path(dirpath) / name)

    if kind != "global":
        walk(root)  # basenames anywhere + project globs
        auto = auto_memory_dir(root)
        blocked = unreadable_folder(auto, auto, listed=auto)  # above it: reached or not (PermissionError)
        if blocked:
            warnings.add((AUTO_MEMORY, UNREADABLE))

        def auto_shown(folder: Path) -> None:
            warnings.add(("/".join((AUTO_MEMORY, *folder.relative_to(auto).parts)), UNREADABLE))
        def auto_walk(start: Path, chain: tuple = (), depth: int = 0) -> None:
            chain = chain + (os.path.realpath(start),)
            for dirpath, dirnames, filenames in readable_walk(start, auto_shown):
                if depth:
                    unwalked.update("/".join((AUTO_MEMORY, *(Path(dirpath) / d).relative_to(auto).parts))
                                    for d in dirnames if guarded(d) or d in PRUNE)
                    dirnames[:] = [d for d in dirnames if not (guarded(d) or d in PRUNE)]
                for d in dirnames:
                    link = os.path.join(dirpath, d)
                    if not os.path.islink(link):
                        continue
                    on_the_way = chain + (os.path.realpath(dirpath),)
                    if depth < LINK_DEPTH and follow(link, os.path.realpath(auto), on_the_way):
                        auto_walk(Path(link), on_the_way, depth + 1)
                    else:
                        unwalked.add("/".join((AUTO_MEMORY, *Path(link).relative_to(auto).parts)))
                for name in filenames:
                    full = Path(dirpath) / name
                    rel = f"{AUTO_MEMORY}/{full.relative_to(auto).as_posix()}"
                    if not is_memory_path(rel, kind, config):
                        continue
                    own = duplicate_of(root, rel, kind, config)
                    if own:
                        same[rel] = own
                    elif full.is_symlink():
                        warnings.add((rel, "symlink in Claude Code auto memory; skipped"))
                    elif full.is_file() and text(rel, full):
                        found.add(rel)
        if not blocked and auto.is_dir():
            auto_walk(auto)
    else:
        roots, literals = set(), []
        for pat in _globs(kind, config):
            prefix = _static_prefix(pat)
            target = root / prefix if prefix else root
            if prefix == pat:
                literals.append(target)
            elif target != root:
                roots.add(target)
        # Decided from the folders, before any file is read, so a first restore into an empty
        # ~/.claude already knows Xcode's folder linked to it is a duplicate (#63). Folders not
        # there yet count too: a link to one would otherwise be written through on a first restore.
        folders = roots | {t.parent for t in literals if t.parent != root}
        # a folder that cannot be read (#81) is left out: nothing under it is looked at, saved as
        # deleted or written
        # a folder walked must be listed; one holding a literal (~/.claude for CLAUDE.md) only entered
        blocked = {_shown(root, u) for u in [*(unreadable_folder(r, root, listed=r) for r in roots),
                                             *(unreadable_folder(d, root) for d in folders - roots)] if u}
        for b in blocked:
            warnings.add((b, UNREADABLE))

        def keep(t: Path) -> bool:
            return not under(t.relative_to(root).as_posix(), blocked)

        literals, roots, folders = [t for t in literals if keep(t)], {r for r in roots if keep(r)}, \
            {d for d in folders if keep(d)}
        duplicates: set[str] = set()
        seen: set[tuple] = set()
        for d in sorted(folders, key=lambda d: (_link_count(root, d), d)):  # a real path wins over a link
            key = _identity(d)
            link = _last_link(root, d)
            if key in seen and link:
                duplicates.add(link)
            seen.add(key)
        for t in literals:
            if os.path.lexists(t) and not under(t.relative_to(root).as_posix(), duplicates):
                consider(t)
        for r in sorted(roots):
            if r.is_dir() and not under(r.relative_to(root).as_posix(), duplicates):
                walk(r)
        for link in duplicates:
            warnings.add((link, _duplicate_note(root, link)))
        return Scan(sorted(found), dict(sorted(links.items())), sorted(warnings), dict(sorted(followed.items())),
                    frozenset(duplicates), frozenset(unwalked), dict(sorted(same.items())))
    return Scan(sorted(found), dict(sorted(links.items())), sorted(warnings), dict(sorted(followed.items())),
                frozenset(), frozenset(unwalked), dict(sorted(same.items())))


def unreadable_folder(path: Path, start: Path, listed: Path | None = None) -> Path | None:
    """The first folder from `start` down to `path` (both included) that is there but cannot be
    entered, or, at or below `listed`, listed (#81); None if there is none. Python 3.9 raises
    PermissionError under such a folder, and newer Pythons read it as empty, so save took its
    files as deleted. A folder punk only passes through (a 711 /home) needs no listing. Links are
    followed: one into a folder that cannot be entered is reported as itself."""
    here = start
    for part in ("",) + path.relative_to(start).parts:
        here = here / part if part else here
        try:
            st = os.stat(here)
        except PermissionError:  # reached through a folder that cannot be entered (a link into it)
            return here
        except OSError:  # not there (so nothing below it is), or a loop: not this check's business
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
        need = os.R_OK | os.X_OK if listed is not None and (here == listed or listed in here.parents) else os.X_OK
        if not os.access(here, need):
            return here
    return None


def _shown(root: Path, folder: Path) -> str:
    try:
        return folder.relative_to(root).as_posix()
    except ValueError:
        return str(folder)


def _last_link(root: Path, path: Path) -> str | None:
    """The last symlink on the way to `path` (itself included), relative to `root`; None if none.
    That is the link that makes `path` another spelling of a folder, not a link further up that
    holds other memories too."""
    last, here = None, root
    for part in path.relative_to(root).parts:
        here = here / part
        if here.is_symlink():
            last = here
    return last.relative_to(root).as_posix() if last else None


def _identity(path: Path) -> tuple:
    """The same folder however it is spelled or linked to (case-insensitive file systems too).
    A folder not there yet is known by its nearest existing folder, links followed, and the rest of
    its path (case folded: at worst a link to a folder not there yet is skipped until it exists).
    A symlink loop is never the same as anything."""
    try:
        st = path.stat()
        return ("id", st.st_dev, st.st_ino)
    except OSError as e:
        if e.errno == errno.ELOOP:
            return ("loop", str(path))
    here, rest = Path(os.path.realpath(path)), []
    while True:
        try:
            st = here.stat()
            return ("missing", st.st_dev, st.st_ino, tuple(reversed(rest)))
        except OSError:
            if here.parent == here:
                return ("path", str(path))
            rest.append(here.name.casefold())
            here = here.parent


def _link_count(root: Path, path: Path) -> int:
    count, here = 0, root
    for part in path.relative_to(root).parts:
        here = here / part
        count += here.is_symlink()
    return count


def _duplicate_note(root: Path, link: str) -> str:
    target = Path(os.path.realpath(root / link))  # Path.resolve raises on a loop before 3.10
    try:
        shown = target.relative_to(os.path.realpath(root)).as_posix()
    except ValueError:
        shown = str(target)
    return f"a link to {shown}, which is synced there; not synced twice"


def under(rel: str, folders) -> bool:
    """True if `rel` is one of `folders` or inside one of them."""
    return any(rel == d or rel.startswith(d + "/") for d in folders)


def count_files(root: Path, limit: int) -> int:
    """Files under `root` (skipping PRUNE dirs, like discovery), counting no further than `limit`."""
    n = 0
    for _, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in PRUNE]
        n += len(filenames)
        if n >= limit:
            return limit
    return n


def discover(root: Path, kind: str = "project", config: dict | None = None) -> list[str]:
    """Return sorted relative POSIX paths of memory files stored by content under `root`."""
    return scan(root, kind, config)[0]
