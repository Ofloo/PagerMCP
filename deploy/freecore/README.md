# PagerMCP on FreeCORE (FreeBSD-native OCI image)

Builds a **FreeBSD-native** OCI image (os `freebsd`, arch `amd64`) with
[buildah](https://buildah.io/) from the official
`ghcr.io/freebsd/freebsd-runtime:15.1` base image, so it can be imported into
FreeCORE (or run with podman + ocijail) without a Linux VM.

## Prerequisites (on a FreeBSD host)

```sh
pkg install -y buildah podman skopeo ocijail
```

## Build

```sh
./deploy/freecore/build.sh            # version from pager_mcp/__init__.py, build 0
./deploy/freecore/build.sh 0.18.4 0   # explicit version + build number
```

The Containerfile installs the runtime dependencies with `pkg` and fetches the
application source from the GitHub tag `v<version>`.

`pkg` inside the build needs a working resolver: the build uses `--network host`
so `RUN` steps share the host's network/DNS (the default private network cannot
reach the resolver).

## Test

```sh
podman run --rm -p 18099:8080 localhost/pagermcp:0.18.4
curl -s http://127.0.0.1:18099/version
```

## Push and import in FreeCORE

```sh
./deploy/freecore/build.sh 0.18.4 0 --push
```

The push uses `/root/.docker/config.json` (Docker Hub auth; override with
`PAGER_PUSH_AUTHFILE`). Use a config containing **only** the PAT entry
(`auths: {"https://index.docker.io/v1/": {"auth": "..."}}`, e.g.
/root/.docker/pager-auth.json): a Docker config copied from a desktop with
extra `access-token`/`refresh-token` entries can make the second push
(`:latest`) fail with `401 incorrect username or password` even though the
first one succeeded. `buildah login docker.io -u ofloo` writes a
/root/.config/containers/auth.json instead — pass that path if you use it.

Then in FreeCORE → **Import image**:

- **Image reference**: `docker.io/ofloo/pagermcp-freebsd:0.18.4`
- **Operating system**: `FreeBSD native`
- **Container port**: `8080` (host port e.g. `8080`)
- **Restart policy**: `Always`

Mount a volume on `/data` (the SQLite database, GPG keyring and access log live
there). The server runs as root, fixes `/data` ownership and drops to
`PAGER_UID`/`PAGER_GID` (default `nobody`).
