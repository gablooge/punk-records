# Changelog

## Unreleased

- A store's `include` patterns can no longer make restore write a file that runs code. `punk.json`
  syncs from the remote, so a tampered one (`"include": ["*"]`) could have restore write
  `.claude/settings.json` (Claude Code hooks), `.envrc`, `.vscode/tasks.json`, a CI workflow,
  `~/.zshrc`, `~/.bashrc.d/x.md`, `~/.gitconfig`, a LaunchAgent or `~/.ssh/authorized_keys` on
  every machine. `include` now adds only `.md`, `.mdc`, `.markdown` and `.txt` files, and none in a
  sensitive folder, in a `hooks`, `.husky`, `.githooks`, `.vscode`, `.idea`, `.devcontainer`,
  `.circleci`, `LaunchAgents`, `LaunchDaemons`, `autostart`, `requirements` or `.github/workflows`
  folder or any folder named `*.d`, nor `*requirements*.txt`, `*constraints*.txt` or
  `CMakeLists.txt`. Restore lists a store copy of such a file as blocked. If you included other file
  types on purpose, they stop syncing: save keeps their store copies (it does not take them as
  deleted, so machines not yet upgraded keep theirs), restore lists them as blocked on each sync,
  and `punk scan` lists the local files. To drop them, take them out of `include` and
  `punk git rm` them. The built-in patterns (skill folders, rules) are unchanged (#99)

- `punk save` (and so `punk sync` and the session hooks) no longer removes files from the store when
  a folder on their path is a link to a folder outside the project (or outside HOME, for one below
  where punk looks, such as a skill folder), whether that folder is empty or not. It used to read
  them as deleted, so other machines saw them as removed and `restore --prune` deleted their copies,
  while restore listed the same folder as blocked. Now save keeps them and lists the folder as
  restore does (`blocked`, so `punk save` exits 1 as `punk restore` does), `punk sync` lists it once,
  and nothing is read from or written to the folder it points to. The copies stay in the store while
  the link is there; to drop them, replace the link with a real folder, or `punk git rm` them and
  `punk sync` (#94)
- A folder linked to another inside the project (`.claude` linked to `shared/`), or inside HOME below
  where punk looks (a skill folder linked to `~/code/skill`), is now read through, as restore already
  wrote through it. Save used to take the store's files behind it as deleted, so `restore --prune`
  deleted them on other machines, and never saved edits made there. Its files are saved under the
  link's path, and a symlinked memory in it is recorded as the link spells it, an absolute target
  included. A file that is also a memory at its own path (`.claude/CLAUDE.md` with `.claude` linked
  to `shared`) is synced once, under the spelling the store already has, or at its own path when the
  store has both or neither: the other spelling is neither saved, deleted nor restored on that
  machine, so a folder turned into a link keeps its record and another machine with a real folder
  there keeps its own. Links are followed at most 3 deep. A link inside a folder punk walks is
  never followed or read, and restore never writes a file through it, into a folder punk never
  reads, whatever the link is called: `.git` and the other version control folders and sensitive
  folders such as `.ssh` or `gcloud`, in any case (`.GIT` is `.git` on macOS), so a store change
  cannot reach a project's hooks or config; and `node_modules` and the other build folders scan
  skips, by name as before (`Build/CLAUDE.md` is still a memory). A HOME folder that is itself a
  link (`~/.claude`, or a folder named by `include`) is read wherever it leads in HOME, as before;
  restore now refuses global memories through it into version control and sensitive folders, and
  still writes auto memory under `~/.claude` wherever `~/.claude` leads. In HOME
  a link inside a skill, command or agent folder (or one added with `include`) is not followed into
  a hidden folder punk does not walk itself (`~/.config`, which holds tokens) or into `~/Library`;
  one linked to `~/code/skill` is read in full, like any skill folder, and `~/.claude` linked to
  `~/.dotfiles/claude` works as before (#95)
- Restore judges each linked folder by where the link leads, as scan does, not only by the real
  folder a file lands in. A link into `.git`, `node_modules` or a hidden HOME folder that holds a
  second link leading somewhere allowed (`.claude/skills/x -> ~/.dots/x` with `~/.dots/x/y ->
  ~/code/y`), or a link inside a build or sensitive folder (or a link named like one) below a
  link inside a folder punk walks, is now listed as blocked. Scan never read behind it, but restore wrote through it,
  so save then took the file as deleted and `restore --prune` removed it on other machines (#102)
- Restore no longer writes through a linked folder that leads back to a folder on its own path (a
  loop, `.cursor/rules/x -> ../..`, or two links that lead back), or lies more than 3 links deep.
  It is listed as blocked. Scan already skipped these, but restore wrote through them, so a store
  change could put a file anywhere in the project, `.claude/settings.json` or `.envrc` included,
  and save then took B's files as deleted (#95)

## 0.8.2 - 2026-12-27

Bug fixes: a folder or file punk cannot read, write or reach on this machine is listed once and left as
it is, instead of crashing a command or being saved as deleted (which made `restore --prune` delete it on
other machines). `punk sync` also runs git's housekeeping after the push, which should stop an occasional
"unable to create temporary file" failure (#74).

- `punk sync` runs git's housekeeping (repack and the like) once, after the push, instead of letting
  git start it in the background after each fetch or commit. A background repack is thought to have
  overlapped punk's rebase onto the remote, failing now and then with "unable to create temporary
  file" (seen with encrypted remotes on macOS). The session-end hook does the same after its push (#74)
- `punk restore` (and so `punk sync`) no longer stops when a folder on a memory's path is a link to a
  folder not on this machine (a drive not mounted, a folder not made yet, a symlink loop) or to one
  outside the satellite. It used to fail with "File exists", "Symlink loop" (Python 3.9) or "refusing
  to write outside" before restoring anything after it. Now it lists that folder once and restores the
  rest: as skipped when the folder is not here, as blocked when it leaves the satellite, since this
  machine then never gets the store's copies (the command then exits 1, where it used to stop with 2). `--prune` no longer deletes files behind such a folder.
  A project's auto memory is skipped the same way when `~/.claude` (or `CLAUDE_CONFIG_DIR`), or any
  folder above it or below it down to the memory folder, is such a link (#76, #77)
- `punk save` (and so `punk sync` and the session hooks) no longer removes files from the store when
  a folder on their path is a link to a folder not on this machine right now (a drive not mounted,
  dotfiles not checked out yet, a loop). It used to read them as deleted, so other machines saw them
  as removed and `restore --prune` deleted their copies. Now it lists the folder once as skipped and
  keeps the files and symlinked memories in the store until the folder is back (#78)
- A folder punk cannot read (`chmod 000`, or owned by another user) no longer crashes every command
  on Python 3.9, and newer Pythons no longer read it as empty: `punk save` used to take its files as
  deleted, so other machines lost them. Now save keeps them in the store, restore writes nothing
  there, and the folder is listed once as skipped. This covers `~/.claude` (or `CLAUDE_CONFIG_DIR`),
  any folder under it or in a project, a link into such a folder, and the folders above a project's
  auto memory. A folder punk only passes through needs no listing, so a `711` `/home` changes
  nothing, and a project folder punk cannot read that holds no synced memories (a database volume)
  is not reported (#81)
- A file, or a link to a file, where punk expects a folder (`~/.claude`, `CLAUDE_CONFIG_DIR`, or a
  folder above a project's auto memory) no longer crashes `punk restore` and `punk sync` with "File
  exists" or "Not a directory", and `punk save` no longer takes everything behind it as deleted, which
  made `restore --prune` delete it on other machines. Now the folder is listed once as skipped, save
  keeps the store's copies, and restore writes nothing there and restores the rest (#80)
- A memory linked to a file punk cannot reach here (in a folder it cannot read, in one not here such
  as dotfiles not checked out yet, or a symlink loop) is no longer read as deleted: save used to
  remove its record, so `restore --prune` deleted it on other machines. Now it is listed once as
  skipped, save keeps the record, and restore, `--force` and `--prune` included, leaves the link as
  it is, in HOME and in projects. A link whose file was deleted from a folder that is here is still
  deleted with it, and a link removed here is removed from the store, as before (#84)
- A memory file punk cannot read (`chmod 000`, or owned by another user), or a link to one, is no
  longer read as binary and so as deleted: save used to remove it from the store without a word, so
  `restore --prune` deleted it on other machines, and in a project `punk status` and `punk restore`
  crashed reading it. Now it is listed once as skipped, save keeps its record, and restore, `--force`
  and `--prune` included, leaves it as it is; edits from other machines arrive once it can be read
  again (#86)
- A memory file punk can read but not write (`chmod 444`, or owned by another user), or a folder it
  cannot write into, no longer crashes `punk sync` and `punk restore --force` with "Permission
  denied" when another machine edited it, which also stopped everything after it from being
  restored. Now restore lists it once as skipped and restores the rest, `--prune` leaves a file or
  link it cannot delete, `punk status` says so too, and the edit arrives once it can be written (#88)
- Known gap: on Windows a folder link that is a directory junction (rather than a symlink) is not yet
  seen as a link, so the folder-link checks above do not cover it (#82)

## 0.8.1 - 2026-12-18

Bug fixes: a linked Xcode folder is no longer synced twice, `install-hooks` keeps non-ASCII settings as
written, and a relative store path works with an encrypted remote.

- A global folder that links to another one punk syncs (Xcode's `ClaudeAgentConfig/agents` linked to
  `~/.claude/agents`, or the whole folder linked) is synced once, with a note, instead of every file
  being stored twice and drifting apart on other machines. Nothing under such a link is saved, restored
  or deleted on that machine, so another machine with a real folder there keeps syncing it. A link that
  is the only way to its files (`~/.claude` linked into a dotfiles folder) is still followed. Copies a
  store already holds under such a link stay there and are no longer updated from that machine. If no
  machine uses that Xcode folder as its own (a machine without the link that synced on 0.8.0 has a copy
  punk made, which is fine), remove them with `punk git rm -r records/global/<path>`, then `punk sync`.
  On a machine that does use it, its unchanged files would then be reported stale, and
  `restore --prune` would delete them (#63)
- `punk install-hooks` keeps non-ASCII text in `~/.claude/settings.json` as written, instead of rewriting it as
  `\uXXXX` escapes (#60)
- A relative `--home` or `PUNK_HOME` works with an encrypted remote: the store path was applied twice
  in git commands (`sE/sE/.git/...`) and `punk sync` failed (#61)

## 0.8.0 - 2026-11-29

Fewer secrets slip into a store: `.env`-style lines are blocked, and dotfiles in skill folders are never
synced. A file that synced before can now be reported as skipped or blocked.

- Dotfiles inside skill, command and agent folders (`.env`, `.credentials.json`, ...) are never synced, and
  are reported as skipped; a store that already holds one loses it on the next save (#62)
- The secrets check also blocks `.env`-style lines whose key names a secret (`DATABASE_PASSWORD=...`,
  `DB_PASS=...`, `export GITHUB_TOKEN=...`, `client_secret: ...`, JSON `"apiKey": "..."`, docker-compose
  `- POSTGRES_PASSWORD=...`), in any memory. Keys are judged by their words, so `tokenizer`, `OLDPWD`,
  `token_count`, `tokenUrl` and `secret_ref` are not secrets. INI-style lines with spaces around `=`
  (`.pypirc`, `.my.cnf`) are caught. References (`$VAR`, `${VAR}`, `op://...`), code (`os.environ[...]`,
  `token = token_v2`, `{ token: authToken }`), Markdown list prose, placeholders and test fixtures without
  a digit are not flagged. A URL (a database DSN, `redis://...`) is judged by its password alone: a
  real-looking one is flagged, `user:password@` and `${VAR}` are not. On one real store of 458 files it
  flags nothing (#62)
- `restore --prune` no longer deletes a local file that stopped being a memory (excluded, or a dotfile
  in a skill folder); it stops tracking it instead

## 0.7.0 - 2026-11-29

Xcode's agents join the global satellite, and a shared store is safer: an encrypted remote cannot lock
machines out, a remote cannot plant symlinks, and Claude Code's skill trash is never synced.

- Encrypted remotes: a machine that joined with its own key encrypted its first push to that key
  only, so every other machine lost access to the remote. Each push now also writes
  `punk-records.recipients`, the public keys the bundle is encrypted to, and a machine that would drop
  one of them holds its push back (exit 2, naming the keys) and still pulls and restores. Bundles
  pushed before the list are checked by their number of keys. punk never encrypts to a key it read
  from the remote
- Never synced as memories: anything in a `.trash` folder (Claude Code's deleted skills, about 1,850
  files on two real machines) and the `.punk-bak` copies `restore --force` leaves, which `skills/*`
  used to pick up. Such files already in a store, and files the store's `exclude` now matches, are
  removed from it by the next save on any machine tracking that satellite (local files untouched). In a
  shared or team store, an `exclude` one person adds removes everyone's store copies of what it matches
- A pull (also an encrypted one, a join, or `punk import`) or a `punk init <url>` clone that would bring a
  symlink anywhere into the store is refused before anything is merged (a refused clone is removed),
  and the store is left as it was. A symlink
  already there stops every command that reads or writes memories (all but `punk git`), naming it
  and how to remove it. punk never commits one there, but git
  keeps links, so a remote could plant one pointing anywhere: save wrote through it (and could
  overwrite a file such as `~/.bashrc` through `satellites/<id>.json`), restore and `read`/`context`
  copied files from it, and the new clean-up would have deleted through it
- Xcode: memories, commands, agents and skills of the agents run inside Xcode (Claude Agent,
  Codex, Gemini, under `~/Library/Developer/Xcode/CodingAssistant/`) are part of the global
  satellite (Gemini's also as `gemini/.gemini/GEMINI.md`); Xcode's MCP list and the agents'
  settings, credentials and sessions are not. README: "Xcode"
  (memories, the `mcp-servers.json` entry, syncing, driving Xcode from the terminal)

## 0.6.2 - 2026-11-26

A store started on its own now joins its remote by itself, with nothing to rebuild by hand.

- A store started on its own (`punk init` before the remote was known) joins the remote on the next
  sync instead of never merging: it continues the remote's history, adds the files only it had, and
  reports a memory that differs as a conflict. The old history is kept under
  `refs/punk/before-join/`. A remote that is not a punk store is never joined, where before its
  history could be silently rebased onto (#51)
- `punk init <url>` with a bare remote whose HEAD names another branch (git's default `master`)
  now continues the remote's `main` instead of starting a store with its own history
- README: eight copy-and-paste prompts for setting punk up through an agent (first time, private
  backup, new laptop, Claude Code hooks, encryption, team store, unattended agents, end of session),
  as code blocks with GitHub's copy button; a test checks they name only real commands
- README: the "Things to ask your agent" phrases also as one copyable block under the table, kept
  identical to it by a test

## 0.6.1 - 2026-11-23

Exit codes agent runners can trust: `punk session` exits 2 only when a person must act, and says why.

- `punk session` exits 2 ("a person must act") when the store cannot merge its remote, instead of 0
  with only "could not merge origin main:". The message names the cause: two stores started
  separately (no shared history, with the fix), or the files both sides changed (#51)
- An encrypted store without `age` on PATH: `session start` restores from the local store and
  `session end` saves locally, both say `age` is missing and exit 2; `punk sync` stops with that
  error instead of a traceback (#49, #50)
- `punk session` exits 1, not 2, for a usage error (a bad `--agent` id or `PUNK_AGENT`, an unknown
  step or option), so 2 always means a person must act. Other commands keep exit 2
- README: the Claude Code plugin install also in two steps, `/plugin marketplace add
  gablooge/punk-records` then `/plugin install punk-records@punk-records`, which works in every
  Claude Code version; the one-step `--marketplace` form needs 2.1.275 or newer

## 0.6.0 - 2026-11-23

For agent fleets: several punk processes can share a store, each change says which agent made it,
and `punk session` gives any runner what the Claude Code hooks do.

- README: "Agent fleets", how unattended agents use `punk session`, `--agent` and the store lock together
- `--agent ID` (or `PUNK_AGENT`) records which agent made a change: every commit it makes ends with a
  `Punk-Agent: ID` git trailer
- `punk session start|end [--project PATH]`: what the Claude Code hooks do, for any agent runner (cron,
  CI, a scheduler), with exit codes it can act on: 0 done, 2 a person must resolve a conflict, 1 failed
- `docs/store-format.md`: the store's layout (branch, `records/`, `satellites/*.json`, history, encrypted
  remotes) for tools that read a store without punk, kept true by tests
- Commands that change the store take a lock, so several punk processes on one machine (cron agents,
  hooks, the MCP server) no longer fail with git's `index.lock` error or lose a change. They wait
  up to 60 s (`PUNK_LOCK_TIMEOUT`; hooks 20 s), then stop with a clear error

## 0.5.0 - 2026-11-22

Easier to find and set up: the MCP Registry, a Claude Code plugin, and a `punk-records` command.

- Listed in the MCP Registry as `io.github.gablooge/punk-records` (`server.json`; published by the
  release workflow after PyPI, over GitHub OIDC)
- `punk-records` is also installed as a command (same as `punk`), so `uvx punk-records mcp` works
- Claude Code plugin: `/plugin install punk-records --marketplace gablooge/punk-records` adds the
  MCP server and the session hooks in one step, plus a `setup` skill
- README: the Punk Records VS Code extension (Marketplace and Open VSX)

## 0.4.0 - 2026-11-21

JSON output for editor integrations, Claude Code auto memory, and safer moves.

- A moved project no longer loses its memories: when the old folder is no longer a clone of the
  satellite's git remote (an empty folder left behind, or another repo), `save` and `restore` skip
  it as `missing` and point to `punk track <new path>`, instead of deleting every memory from the store
- `punk status --json` and `punk list --json` (satellites, local paths, memory files, team
  subscriptions) for editor integrations; the JSON carries `"version": 1`
- Claude Code auto memory (`~/.claude/projects/<project>/memory/*.md`) is saved with its project as
  `@claude-memory/...` and restored into the right folder on every machine, whatever the checkout
  path; worktrees share the main checkout's. Opt out with `"exclude": ["@claude-memory/*"]`
- `punk show @team/<satellite> <path>` prints a memory from a subscribed team store
- `punk show <satellite> <path>` writes the stored bytes when piped: no more `\r\n` for every `\n`
  on Windows, and files saved with `\r\n` keep them (also in MCP `read_memory`)
- README: using punk from VS Code (the Claude Code extension, and Copilot agent mode over MCP)

## 0.3.1 - 2026-11-17

- Secret scanning no longer blocks documentation placeholders in `password=...`-style lines
  (`YOUR_API_KEY`, `EXAMPLE_TOKEN`, `changeme`, `xxxx...`, `SECRET_FROM_VAULT` names); specific key
  formats are unchanged
- `punk git --help` (and `-h`) now reach git instead of printing punk's own help
- `punk track` warns when the folder is your home folder or holds more than 50,000 files
- Tested on Python 3.15 (Linux, macOS, Windows); README has a Sponsor badge

## 0.3.0 - 2026-11-17

Shared team conventions, and a richer MCP server for agents.

- Team brain: `punk subscribe NAME URL` reads another Punk Records store read-only; its memories
  show up in `punk context`, `punk search` and the MCP context/search tools (labelled `@NAME`), are
  refreshed by `punk sync` and the session-start hook, and are never written back
- **Changed:** the MCP `sync` tool is off by default because it reaches the network; register the
  server as `punk mcp --allow-sync` to offer it
- MCP `write_memory` replaces a memory file with conflict checks: it needs the sha256 that
  `read_memory` now reports, and refuses if the file changed since or has unsaved local edits
- Every memory file is an MCP resource (`punk-records:///<satellite>/<path>`), and a `punk-context`
  prompt starts a conversation with your memories
- The MCP server speaks the 2026-07-28 revision (`server/discover`, per-request versions) as well as
  `initialize`-based clients, and answers `initialize` with a version it supports instead of echoing
  the client's
- `get_context` and the prompt default to the project the client started in (`CLAUDE_PROJECT_DIR`)

## 0.2.0 - 2026-11-17

Sync without thinking about it, and on hosts you do not trust.

- `punk install-hooks` adds Claude Code hooks that restore memories when a session starts and save
  and sync them when it ends; `--project` for one project, `--uninstall` to remove them
- `punk dedupe [ID] [PATH]` lists duplicate lines left by union merges (the same line added in two
  places) and `--apply` keeps only the first copy; blank lines, fenced and indented code, headings
  and lines without letters are never touched
- `punk encrypt init <url>` syncs through a remote that only ever holds one age-encrypted bundle;
  stores stay plain text locally, merges happen locally, `punk init --encrypted <url>` joins from
  another machine, `punk encrypt add-recipient` adds another machine's own key
- `punk watch` saves memory files a moment after they change (polling, no dependencies), with
  `--interval`, `--debounce`, `--rescan` and an optional `--sync-every`
- `punk track` says "1 memory file" instead of "1 memory files"
- README: using Punk Records with Claude Code, Cursor, Codex and AI tools without MCP, with prompt
  examples

## 0.1.0 - 2026-11-17

First release.

### Store and sync
- Git-backed memory store for `CLAUDE.md`, `AGENTS.md`, napkins, Cursor/Windsurf/Cline/Roo/Kiro/Copilot
  rules and `~/.claude`, `~/.codex`, `~/.gemini` globals
- Three-way sync per file that reports conflicts instead of overwriting; union merge for concurrent
  appends
- Online sync over any git remote; air-gapped sync with `punk export` / `punk import` bundles
- Projects are identified by their git remote, so the same repo at different paths on different
  machines shares one set of memories
- `punk diff [ID] [PATH]` shows a unified diff between local memories and the store, and names
  line-ending-only differences; conflict reports print the exact `punk diff` command

### Symlinks
- Symlinked memories (e.g. `AGENTS.md -> CLAUDE.md`) are recorded as links and recreated on
  restore; `punk remember` and the MCP tools write through to the linked file
- Global memories symlinked into a dotfiles repo (e.g. `~/.claude/CLAUDE.md ->
  ~/dotfiles/claude/CLAUDE.md`) are followed: saved by content and restored through the link
- Links that leave the project are reported, never followed

### Agents
- MCP server (`punk mcp`) with context, search, read, list, append and sync tools
- `punk context` prints everything relevant to a directory for any LLM; `punk remember` appends a
  note from the shell

### Safety
- Secret scanning (block, or store with `--redact`) before anything enters the store
- Restore and append only write memory paths inside the project (or `$HOME` for global memories);
  a tampered store or bundle cannot plant hooks or scripts

### Platforms
- Linux, macOS and Windows, Python 3.9 to 3.13 (CI tests 3.9 and 3.13), no dependencies besides git
- Memories stay byte for byte identical across machines: the store never converts line endings,
  even with `core.autocrlf=true`, and appends keep a file's own line endings
- UTF-8 throughout, including the MCP stream and piped CLI output (`punk context | llm`) on Windows

### Known limitations
- If two machines change the same line, the merged file keeps both versions
- Creating symlinks on Windows needs Developer Mode or an elevated shell
