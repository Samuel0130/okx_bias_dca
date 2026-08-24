# Production deployment

The GitHub Actions workflow in `.github/workflows/ci-cd.yml` runs backend tests
and the frontend production build for pull requests and pushes to `main`. A
successful `main` run asks the production server to deploy that exact commit.

The SSH key used by Actions is restricted on the server to one command:

```text
deploy <40-character commit SHA>
```

The runner streams a `git archive` of the tested commit through that restricted
SSH command. The server extracts it into an immutable SHA-named release, builds
SHA-tagged images, preserves server-only secrets and Docker volumes, performs a
health check, and rolls back on failure. No GitHub credential is stored on the
production server.

## Trading safety gate

Deployment fails closed when OKX Demo Trading reports any pending order or
non-zero SWAP position. It never cancels an order or closes a position. This
keeps a container restart from changing execution behavior while exchange state
is active. An administrator must first review and safely clear the exchange
state before retrying the workflow.

Server-only files are stored under `/home/ubuntu/.config/okx-dca` and symlinked
into each release:

- `.env.public`
- `Caddyfile`

The persistent SQLite volume remains `public_github_sqlite_8ce77d4`.
