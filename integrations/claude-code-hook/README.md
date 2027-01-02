# Record what Claude Code does

A hook that writes every tool call Claude Code makes (`Bash`, `Edit`,
`mcp__server__tool`, ...) to a GrantLayer log on your machine. The entries are
hash-chained, so a later change to one of them shows up.

- **It only records.** It runs in the background and cannot block or slow down a
  tool call, even if the server is down or this folder is gone.
- **It records tool names, not content.** Commands, paths and file contents are
  neither sent nor logged.

## Set up

You need Python 3.11+ and a current Claude Code. Tested on Linux.

```bash
git clone https://github.com/discodone/grantlayer.git && cd grantlayer
python3 -m venv .venv
.venv/bin/pip install --no-deps -r requirements.lock
.venv/bin/python integrations/claude-code-hook/hookctl.py serve
```

Leave the server running. In a second terminal, in the same folder:

```bash
.venv/bin/python integrations/claude-code-hook/hookctl.py install
```

This adds the hook to `~/.claude/settings.json`, for all your projects, and keeps
a copy of the file as it was. For one project only, add
`--settings /path/to/project/.claude/settings.local.json`.

## Look at the log

Use Claude Code as usual, then:

```bash
.venv/bin/python integrations/claude-code-hook/hookctl.py log
```

```text
2027-01-02T09:14:46Z  approved  'Bash'
2027-01-02T09:14:47Z  approved  'Read'
Hash chain intact, 30 events checked.
```

`~/.grantlayer/claude-code/decisions.jsonl` has one line per call as well. It also
shows the calls the server missed, as `unavailable` with a reason.

## Remove it

```bash
.venv/bin/python integrations/claude-code-hook/hookctl.py remove
```

This takes out the hook and revokes its key. Your other settings stay. The logs
stay too, until you delete this folder and `~/.grantlayer/claude-code`.

## Options for `install`

Run `install` again to change them.

| Option | Effect |
|---|---|
| `--log-input` | Also writes commands, paths and file contents to `decisions.jsonl`, up to 4,000 characters per call. They may contain secrets. They are never sent to the server. |
| `--allow "Read,Grep"` | Grants only these tools, by exact name. Calls to others are recorded as `DENIED`, but still run. |
| `--enforce` | Blocks every call GrantLayer does not approve. Off by default. |

**Enforce mode:** a tool without a grant does not run, and because the hook is
fail-closed, neither does any other tool while the server is down, slow or over its
rate limit. Claude Code runs with your user rights and could change its own
settings, so this is a guard rail, not a sandbox.

An approval never skips Claude Code's own permission prompt. Enforce mode needs
Claude Code 2.1.295 or later.

## Good to know

- The log shows what Claude *tried* to run, including calls you then reject.
- Not seen: files you add with `@`, commands a skill runs while loading, and cloud
  sessions, which do not read your local settings.
- The server takes 100 requests a minute, which is 50 tool calls. Calls beyond that
  are only in `decisions.jsonl`, as `rate_limited`.
- The grant lasts one year. Run `install` again to renew it.
- For a server you already run, set `GRANTLAYER_HOOK_API` and
  `GRANTLAYER_ADMIN_TOKEN` before `install`.
