# HomeAnt — instructions for an AI agent

You are installing and operating HomeAnt: a local Home Assistant instance plus
an MCP endpoint, on the machine you are running on. This file is the contract.
It is written to be executed, not read for background.

When you are done: Report back with the output of

```
homeant status --json
```

## Hard rules

1. **Install online only. Never clone this repository.** The installer fetches a
   signed-by-hash zip and lays it down for you. A clone cannot install itself:
   the installer detects a source tree and returns with "HomeAnt source found"
   instead of installing anything.
2. **Never copy, move, or rename `homeant.exe`.** It embeds an absolute
   interpreter path, is rebuilt per machine, and is locked while running.
3. **Ports 8123 (Home Assistant) and 1883 (MQTT) must be free.** If another
   process holds one, stop and report it — do not kill a process you did not
   start, and do not change the port.
4. **Do not guess health.** Ask `homeant status --json`. Do not infer from
   `start` output, and do not retry a command that a `warn` line made look bad.
5. **If you started a service only to test, stop it when done** (`homeant stop`).
6. **Never run the installer as root on Linux or with an elevated shell on
   Windows unless step 4 tells you to.** Elevation is needed for exactly one
   thing: registering the service. `status --json` says when.

## Install

Install into a **known directory**. The installer treats its working directory
as the target, and `homeant` is not put on PATH, so change directory first — the
two commands below always land in `~/homeant`:

Windows (PowerShell 5.1 or later):

```
cd $HOME; irm https://dl.homeant.cn/core/install.ps1 | iex
```

Linux / macOS:

```
cd ~ && curl -fsSL https://dl.homeant.cn/core/install.sh | sh
```

After it finishes, call the launcher by path — a bare `homeant` will not resolve:

Both are non-interactive: they never ask a question, and they print
`[install] ...` lines. Success is `rc=0` plus a `SUCCESS` line. If the installer
stops with `[install] FAIL: ...`, read the sentence — it names the one condition
that is blocking, and usually the command that fixes it.

Re-running the installer is the upgrade path; it is idempotent (a second run
changes nothing). Do not run it from inside an unzipped copy.

## Verify

```
& "$HOME\homeant\homeant.exe" status --json      # Windows
~/homeant/homeant status --json                  # Linux / macOS
```

The document carries `tree`: the directory this install actually lives in.
If those paths do not exist (the person installed somewhere else), read `tree`
from any earlier run and use `<tree>\homeant.exe` / `<tree>/homeant` — do not
search the disk for it. Everywhere else in this file, `homeant` means that
launcher.

Read two fields, in this order:

- `ok` — one boolean. `true` means nothing is broken; branch on this.
- `needs_human` — a list. Empty means you can finish alone. Non-empty means a
  person has to act; see below.

Exit code is `0` when `ok` is true and `1` when it is false.

`warn` entries in `checks` are **not** failures. A stopped home reports
`hass: warn, not running` and `ok: true`; that is a state, not breakage.
Restarting a service because a `warn` looked alarming is the one behaviour that
makes this install worse.

## Diagnose

`checks[]` carries `{name, level, detail}`:

| level | meaning | what to do |
| --- | --- | --- |
| `fail` | serving is broken, or the deployment is blocked | fix the named condition, then re-run `status --json` |
| `warn` | a state worth reporting | report it; do not retry commands because of it |
| `ok` | the check passed | nothing |

Useful details: `hass.port_owner` names the PID holding 8123 when it is not
ours; `mcp.ready` says whether the MCP endpoint answers with the cached token;
`mcp.token_path` is where that token lives (`~/.homeant/.mcp-token`).

For Home Assistant's own log: `homeant logs` (streams) — do not read files under
`~/.homeant` directly unless that command fails.

`dlna` is optional. HomeAnt serves fully without a speaker: `dlna.default_speaker`
being `null` never makes `ok` false.

## When a human is needed

`needs_human[]` entries are `{id, why, run, expect}` (some also carry `open` or
`optional`). Do not paraphrase them into advice. Report in exactly this shape:

```
Needs you: <why>
Run:       <run>
Expect:    <expect>
```

Then stop and wait. Known ids:

| id | what the person does |
| --- | --- |
| `elevation` | runs the given command in an elevated prompt, so the service can be registered or repointed |
| `xiaomi_oauth` | opens the given URL, logs in with their Xiaomi account, authorizes the integration |
| `dlna` (optional) | enables DLNA for the speaker in the Mi Home app |

The Xiaomi login is the one step that cannot be automated: it needs the person's
account and a browser. An install whose `oauth.xiaomi_home` is `authorizing`,
`advancing`, `unfinished` or `not_configured` is **not** broken and must not be
reinstalled.

## Use it over MCP

Once `mcp.ready` is true, the endpoint is `mcp.url` with the bearer token at
`mcp.token_path`. Example:

```
curl -s -H "Authorization: Bearer $(cat ~/.homeant/.mcp-token)" \
  http://127.0.0.1:8123/api/mcp
```

The MCP config block printed by `homeant start` is ready to paste into a client.

## Stop / uninstall

```
homeant stop        # stops hass and the broker, keeps all data
homeant uninstall   # removes the service registration and ~/.homeant
```

`uninstall` deletes the deployment and is not reversible — only run it when the
person asked for it in words.

## Reference

- Human documentation: `README.md` (English), `README.zh-CN.md` (Chinese)
- Installer source: `install.ps1` / `install.sh` in `/core/`
- `status --json` reports `"schema": 1`; a new field is a schema bump, so an
  agent may branch on `schema` before trusting a key it did not expect.
