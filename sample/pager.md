# pager.sh — reference and examples

`sample/pager.sh` is a self-contained wrapper around the PagerMCP HTTP API: run
a command, watch a PID, or send an immediate page, and report `status`,
`message`, `exit_code` and the last lines of output. It requires only `curl`
and a POSIX shell; `--gpg` and the key commands additionally need `gpg`.

Download it from any PagerMCP server (it is public, no repository needed):

```bash
curl -fsS -O https://pager.ofloo.io/sample/pager.sh
chmod +x pager.sh
```

`pager.sh --help` prints the same option list as the header of the script.

## Sessions and recipients

Every page goes to a **mailbox UUID**. The wrapper resolves the destination
UUID from:

1. `--session <uuid>` — a literal 36-character UUID (`8-4-4-4-12` hex), or
2. `--session <file>` — a file containing one UUID (newlines/CR are stripped),
3. `./.pager_session` — the project session file (default).

Keep `.pager_session` out of Git: it is the mailbox address (and credential)
of the project. A malformed UUID is rejected with its actual length. The
server defaults to `https://pager.ofloo.io`; override it with `PAGER_URL`.

## Quick start

```bash
# immediate one-line page (message from --message or stdin)
./pager.sh --notify --session <uuid> --message "hello"

# run a command, capture the last 10 lines of output, exit with its exit code
./pager.sh --run "make" --log /tmp/build.log --tail 10 \
  --message "Build finished" --job-id build-1 --project myproject

# long-running job: detach and return at once; the page arrives when it ends
./pager.sh --fork --run "./build.sh latest" --log /tmp/build.log --tail 20 \
  --job-id build-latest --project PagerMCP --message "image build done"

# wake yourself later (alarm clock)
./pager.sh --fork --notify --timer 300 --message "check the deploy"

# pipe a command on stdin
echo 'tar czf /backup/now.tgz /srv' | ./pager.sh --message "backup done" --job-id backup

# watch an existing PID (polled every --interval seconds, default 10)
./pager.sh --pid 1234 --message "job 1234 stopped"
```

The wrapper never keeps running after the work is done. On failure (non-zero
exit, SIGTERM/SIGINT, a broken invocation, or an unexpected exit before a page
was sent) it sends one failure page with `status=failed` and the reason; a
command killed by a signal is reported with its signal-derived exit code (137
for SIGKILL, 143 for SIGTERM, 130 for SIGINT). Once a page has been sent, no
second failure page is emitted. SIGKILL of the wrapper itself cannot be
caught.

Useful options for page content:

| Option | Meaning |
|---|---|
| `--job-id <id>` | `JOB_ID` field (default: `run`, the PID, or `notify`) |
| `--project <name>` | `PROJECT` field (omitted when not set) |
| `--message <msg>` | message text (default: `process done`) |
| `--log <file>` | redirect the command's output here (default: `/dev/null`) |
| `--tail <n>` | include the last `n` lines of output as `logs` (default 10, 0 = none) |
| `--success-cmd <cmd>` | command whose stdout becomes `logs` on success |
| `--success-status <s>` / `--fail-status <s>` | status strings (default `success` / `failed`) |
| `--dry-run[=<code>]` | print the notification JSON instead of sending it; exit with `<code>` (default 0) |
| `--verbose` | echo the JSON payloads to stdout |

Payloads are opaque JSON to the server; total page size defaults to 64 KiB
(`MAX_MESSAGE_BYTES`). A mailbox queues up to 128 messages (default) and
retention defaults to 7 days for messages.

## Environment for the command: `--env` and `--env-file`

`--env` and `--env-file` add or override environment variables **for the
command** (local or remote). The command still inherits the rest of the
wrapper's environment; only the given keys are set/overridden. Both options
are repeatable and freely combinable, and are processed in the order given —
later entries win.

```bash
# extra variables on the command line
./pager.sh --run "make deploy" --env DEPLOY_ENV=prod --env DRY_RUN=0 \
  --message "deploy finished"

# copy a value from pager.sh's own environment (keeps secrets off the argv)
export API_TOKEN=...
./pager.sh --run "curl -H 'Authorization: Bearer $API_TOKEN' https://api.example/deploy" \
  --env API_TOKEN --message "api deploy finished"

# from a file: KEY=VALUE per line (# comments and blank lines are skipped)
./pager.sh --run "make deploy" --env-file ./deploy.env --message "deploy finished"

# combine: file first, then override one value; remote host included
./pager.sh --ssh-host server --ssh-user root --run "systemctl restart app" \
  --env-file ./deploy.env --env RESTART_REASON=release --message "app restarted"
```

`--env` forms:

- `--env KEY=VALUE` — sets `KEY` to the literal `VALUE` (the value may contain
  spaces, quotes, `=` and `$`; it is passed verbatim, never expanded).
- `--env KEY` — copies the current value of `KEY` from `pager.sh`'s own
  environment; it is an error if `KEY` is not set.

`--env-file <file>` format:

- one `KEY=VALUE` per line; blank lines and lines starting with `#` are
  ignored;
- an optional leading `export ` is accepted (`export KEY=VALUE`);
- leading/trailing whitespace around a line is stripped; values are
  **literal** (no shell expansion and no quote stripping: `KEY="x y"` sets the
  value `"x y"` including the quotes);
- CRLF line endings are accepted;
- invalid variable names (`[A-Za-z_][A-Za-z0-9_]*` only), lines without `=`,
  and values containing newlines are errors that report `file:line`.

Both options require a command to run: `--run` or a command on stdin. They are
rejected with `--pid`, `--notify`, `--gpg-publish` and `--gpg-fetch`.

**Security notes.** `--env KEY=VALUE` puts the value on the wrapper's command
line (visible in `ps` and shell history); prefer `--env KEY` (copy from the
environment) or `--env-file` with mode `600` for secrets. For `--ssh-host`,
the variables are passed on the remote command line
(`env 'K=V' … sh -c '<RUN>'`), so they are briefly visible in the remote
`ps` while the command starts.

## Remote execution over SSH

`--ssh-host <host>` runs the `--run` command on another host over ssh; the
command is passed as a single argument, so no nested quoting is needed.

| Option | Meaning |
|---|---|
| `--ssh-host <host>` | target host: name, IP, or an ssh config alias |
| `--ssh-user <user>` | login user (`-l`) |
| `--ssh-key <file>` | identity file (`-i`) |
| `--ssh-port <n>` | ssh port (`-p`) |
| `--ssh-opt <opt>` | extra `ssh -o` option (repeatable; `BatchMode=yes` is the default) |

```bash
./pager.sh --fork \
  --ssh-host server.example --ssh-user root --ssh-key ~/.ssh/deploy \
  --run 'df -h /' --message "disk usage" --job-id disk

./pager.sh --ssh-host 10.13.40.200 --ssh-user root --ssh-key ~/.ssh/deploy \
  --run 'systemctl restart app' --env-file ./remote.env \
  --gpg ./recipient.asc --message "restart result" --job-id restart

./pager.sh --ssh-host server --run 'uname -a' --gpg <recipient-uuid> \
  --message "kernel" --job-id kernel
```

stdout and stderr are captured into `--log` and the ssh exit code becomes
`exit_code` (255 on an ssh failure). `--ssh-host` requires `--run` (or a
command on stdin) and cannot be combined with `--pid` or `--notify`.

## Encrypted pages (`--gpg`)

`--gpg <key>` encrypts the **page body** — the `message` plus the captured
output — into an `enc` field, the same convention PagerAPP uses for chat
messages. The outer JSON metadata (`PROJECT`, `JOB_ID`, `status`,
`exit_code`) stays readable; the mailbox UUID stays in the `Authorization`
header. No key material is needed on a remote host; only `gpg` and the
recipient's public key are required on the machine running `pager.sh`.

`<key>` may be:

- an inline armored public key (`-----BEGIN PGP PUBLIC KEY BLOCK-----…`),
- a path to a key file (`recipient.asc`),
- a key-id in the local keyring (`0x…`, an e-mail or key id), or
- a **mailbox UUID** — the public key cached for that mailbox is fetched
  fresh (see the next section) and the page is encrypted to it.

```bash
./pager.sh --notify --session <uuid> --gpg ./recipient.asc --message "secret"
./pager.sh --run "cat /etc/shadow" --gpg <peer-uuid> --message "shadow" \
  --job-id shadow-1 --project ops
```

A failed encryption aborts the run instead of falling back to plaintext.
Without `--gpg` the page is plaintext as before.

Decrypting on the recipient side:

```bash
# on a shell: enc is the armored PGP message from the page payload
echo "$ENC" | gpg --decrypt
```

PagerAPP decrypts `enc` pages with the recipient's key automatically.

## Public keys: publish, fetch and use

PagerMCP keeps a **short-lived public-key cache per mailbox** so a sender can
encrypt to a UUID without a prior key exchange. The cache is a one-shot
handoff: once fetched, the key is removed from the server; a key that is never
fetched expires after `KEY_TTL_DAYS` (default **3 days**, never longer than
the message TTL, currently 7 days). The owner republishes to renew it.

### Publish your public key: `--gpg-publish`

```bash
# from a key file, inline armor, or a keyring key-id
./pager.sh --session <my-uuid> --gpg-publish ~/my-key.asc
./pager.sh --session <my-uuid> --gpg-publish "0xDEADBEEF…"
./pager.sh --session <my-uuid> --gpg-publish "$(gpg --armor --export me@example.com)"
```

`--gpg-publish <key>` accepts the same key forms as `--gpg` (inline armored
key, key file, keyring selector) and publishes the key **for your mailbox
UUID** (`--session` or `.pager_session`). Only the public part is exported and
sent: if the input is a private key file it is imported locally and only its
public key is uploaded — private key material never leaves the machine. The
server validates the key (one primary key with an encryption-capable key or
subkey) and returns the fingerprint and expiry.

`--gpg-ttl <days>` requests a shorter/longer lifetime; the server clamps it to
`KEY_TTL_DAYS` and the message TTL. Publish again to renew; the wrapper does
not renew automatically.

### Fetch someone's public key: `--gpg-fetch`

```bash
./pager.sh --gpg-fetch <uuid>                 # armored key on stdout
./pager.sh --gpg-fetch <uuid> --gpg-out k.asc # write the key to a file
```

`--gpg-fetch <uuid>` fetches the public key cached for that mailbox
(`GET /mailboxes/<uuid>/key`, following mesh redirects). The server returns
the key **once** and consumes the entry. The wrapper:

- validates the key with gpg and prints the fingerprint, UID and remaining
  lifetime on stderr (stdout carries only the armored key, or the file given
  with `--gpg-out <file>`);
- caches it locally per mailbox in `~/.config/pager/keys/<uuid>.asc` (plus
  `<uuid>.meta` with fingerprint and expiry; override the directory with
  `PAGER_KEY_CACHE`);
- uses the cached key only while its recorded TTL is valid, and only when the
  server no longer has the key (already fetched or expired); an expired cache
  is never used silently;
- warns and refuses when the fingerprint differs from the locally cached one:
  `pager.sh: key for <uuid> changed (cached …, server …); use --force to
  accept`. Because the server fetch already consumed the new key, it is kept
  as a pending local copy so `--gpg-fetch <uuid> --force` can accept it
  without requiring another publish;
- prints `no key published for <uuid>` (with a hint to publish) when nothing
  is cached and no key is published.

`--gpg-fetch` needs no `--session`.

### Encrypt directly to a UUID: `--gpg <uuid>`

```bash
# publish your key (once, or again to renew)
./pager.sh --session <my-uuid> --gpg-publish ~/my-key.asc

# a peer fetches it once and sends an encrypted page
./pager.sh --gpg-fetch <my-uuid> --gpg-out /tmp/peer.asc

# or let --gpg do the fetch: fresh fetch, then encrypt, then send
./pager.sh --run "uname -a" --gpg <recipient-uuid> --message "kernel result" \
  --job-id kernel-1

# fetch a key to a file for use with --gpg <key-file>
./pager.sh --gpg-fetch <recipient-uuid> --gpg-out /tmp/recipient.asc
./pager.sh --notify --gpg /tmp/recipient.asc --message "secret"
```

`--gpg <uuid>` always fetches fresh before encrypting: on the server the entry
is consumed, so a second send within the TTL falls back to the local cache
(`from cache` on stderr). On another machine or cache directory the second
send needs the owner to publish again (PagerAPP publishes automatically at
key generation/rotation, on app start, and at least once per TTL window).

**Workflow: two agents exchanging keys.**

```bash
# agent A publishes its key for its mailbox (renew before the TTL expires)
A_UUID=$(cat .pager_session)
pager.sh --session "$A_UUID" --gpg-publish ~/agent-a.asc --gpg-ttl 3

# agent B fetches A's key, then sends an encrypted page to A
pager.sh --gpg-fetch "$A_UUID" --gpg-out /tmp/a.asc
pager.sh --notify --session "$A_UUID" --gpg /tmp/a.asc --message "report"

# or in one step (fresh fetch + encrypt + send)
pager.sh --notify --session "$A_UUID" --gpg "$A_UUID" --message "report"
```

**Workflow: key rotation.** Publish the new key under the same UUID
(`--gpg-publish new-key.asc`). A peer that already cached the old fingerprint
gets the key-change error and must accept it explicitly with `--force`.

**Keyring hints.** `gpg --list-keys` shows the fingerprints and
encryption subkeys; the server rejects keys without an encryption-capable key
or subkey and keys above `KEY_MAX_BYTES` (default 32768 bytes). `gpg` keyring
selectors (`--gpg-publish me@example.com`) export from the local keyring.

Server side (for reference, see `/doc` for the full protocol):

- `PUT /mailboxes/{uuid}/key` — publish (`Authorization: Bearer <uuid>`),
  body `{"key": "<armored public key>", "ttl_seconds": <optional>}`; returns
  `fingerprint`, `created_at`, `expires_at`, `ttl_seconds`.
- `GET /mailboxes/{uuid}/key` — one-shot fetch (public); returns the key,
  fingerprint and expiry, then removes the entry (`404` when none/expired).
- `DELETE /mailboxes/{uuid}/key` — withdraw your key.
- `GET /settings` → `keys` shows `ttl_seconds`, `max_ttl_seconds`,
  `max_bytes`.

The key record travels with the mailbox on a move and the mesh redirects key
requests to the owning instance, like any other `/mailboxes/{uuid}/…` route.

## Environment variables of pager.sh

| Variable | Meaning |
|---|---|
| `PAGER_URL` | server base URL (default `https://pager.ofloo.io`) |
| `PAGER_KEY_CACHE` | local per-mailbox key cache directory (default `${XDG_CONFIG_HOME:-~/.config}/pager/keys`) |

## Option reference

| Option | Summary |
|---|---|
| `--run <cmd>` | run a command and report on it (`--log`, `--tail`, `--success-cmd`) |
| `--pid <pid>` | watch an existing PID, report when it stops (`--interval`) |
| `--notify` | send one notification immediately (message from `--message`/stdin) |
| `--timer <sec>` | wait before sending (combine with `--notify`, and `--fork` to detach) |
| `--fork` | detach into the background and return immediately; the page is sent when the job finishes |
| `--session <uuid\|file>` | destination mailbox UUID or session file (default `./.pager_session`) |
| `--message`, `--job-id`, `--project` | page fields |
| `--success-status`, `--fail-status` | status strings |
| `--log <file>`, `--tail <n>`, `--success-cmd <cmd>` | output capture |
| `--ssh-host`, `--ssh-user`, `--ssh-key`, `--ssh-port`, `--ssh-opt` | run `--run` on a remote host over ssh |
| `--env <KEY[=VALUE]>`, `--env-file <file>` | environment for the command (local or remote) |
| `--gpg <inline\|file\|keyring-id\|uuid>` | encrypt the page body into `enc` |
| `--gpg-publish <key>`, `--gpg-ttl <days>` | publish your public key for your mailbox UUID |
| `--gpg-fetch <uuid>`, `--gpg-out <file>` | fetch a mailbox's cached public key |
| `--force` | accept a changed key fingerprint on fetch |
| `--dry-run[=<code>]`, `--verbose` | simulation and debugging |
| `--help` | print the option list |

## Exit codes

- `--run` / `--pid`: the exit code of the command (or the watched PID's stop =
  `0`; ssh failures yield `255`; signals `128+N`).
- `--notify`: `0` when sent, `1` when the page could not be sent.
- `--dry-run`: the configured code (default `0`).
- stopped: `143` on SIGTERM, `130` on SIGINT (after a failure page).
- `--gpg-publish` / `--gpg-fetch`: `0` on success, `1` on any error.
