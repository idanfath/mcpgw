# mcpgw

Command line client for my self-hosted MCP gateway (LiteLLM at `https://mcp.notpa.id`). The gateway puts many MCP servers behind one endpoint; `mcpgw` searches their tools and calls them from a shell. No runtime dependencies.

## Usage

```bash
mcpgw servers                                  # servers you can reach
mcpgw search "send a message" -k 5             # find tools, best matches first
mcpgw tools figma --schema                     # all tools of one server
mcpgw call skills-list_skills '{}'             # run a tool
echo '{"limit": 1}' | mcpgw call whatsapp-list_chats -
mcpgw reset                                    # drop the cached session
```

Tool names are `<server>-<tool>`. `mcpgw call` exits with 1 when the tool returns an error.

An error result with the exact text `MCPError: Session not found` clears the cached session and retries the call once. Other tool errors are returned immediately.

## Manage servers

```bash
mcpgw add docs https://example.org/mcp -d "Project documentation"
mcpgw add private https://example.org/private/mcp --bearer
mcpgw login docs --no-browser
mcpgw check
mcpgw rm docs               # asks for confirmation; use --yes for scripts
```

`add`, `login` and `rm` use SSH to `ubuntu-home`. The master key stays on the gateway host. New servers live in LiteLLM's database in access group `base`. Dashes in names become underscores. Existing names are refused.

`add` probes a streamable HTTP endpoint, saves the final URL after 307/308 redirects and starts OAuth on HTTP 401. Loopback URLs refer to the gateway host and skip the laptop probe. For an API key, use `--bearer`. Secrets come from a hidden prompt or one line of stdin. Keep them out of URLs and command arguments.

OAuth completes before the server is created. Both `add` and `login` register a fresh client by default. If registration is unavailable, create an OAuth app with redirect URI `http://127.0.0.1:33418/callback` and pass `--client-id ID` and, if needed, `--client-secret`. Use `--no-browser` to open the printed link yourself. Renewing a client can invalidate other users' saved logins for that server.

After saving, the CLI lists tools through the current profile. If verification fails, the server stays saved. Use `mcpgw check` to list tools for every visible server in parallel without SSH. It exits with 1 if any listing fails or returns no tools.

Servers in `~/mcp-gateway/config.yaml` on `ubuntu-home` must be removed by editing that file. For those servers, `mcpgw-login cartesia|vercel|canva_ajeng` renews the three loopback logins (`--no-browser` only prints the link, for a private window). These providers reject the gateway's own redirect URL, so the login is caught on `127.0.0.1:33418` and the server stores the token over SSH (`ubuntu-home`). Other config servers log in from the [LiteLLM UI](https://litellm.notpa.id/ui/).

## Setup

```bash
uv tool install --editable .
```

The Cloudflare Access service token goes in `~/.config/mcp-gateway/tokens/svc-t3.env`:

```
CF_ACCESS_CLIENT_ID=...
CF_ACCESS_CLIENT_SECRET=...
```

| Variable | Default | What it does |
|---|---|---|
| `MCPGW_URL` | `https://mcp.notpa.id/mcp/` | Gateway endpoint |
| `MCPGW_TOKEN_FILE` | the path above | Service token file |
| `MCPGW_PROFILE` | `t3` | `t3` hides `t3_code`; `edge` shows everything |
| `MCPGW_TIMEOUT` | `120` | Seconds per request |

## Code

- `src/mcpgw/cli.py`: commands and output
- `src/mcpgw/gateway.py`: auth, cached session, requests
- `src/mcpgw/admin.py`: server management over SSH and read-only health checks
- `src/mcpgw/oauth.py`: probing, discovery, registration and PKCE login
- `src/mcpgw/login.py`: `mcpgw-login`

```bash
uv run pytest
uv run ruff check && uv run ruff format --check
```

The gateway itself (LiteLLM, Caddy, Postgres) runs from `~/mcp-gateway` on `ubuntu-home` and is not in this repo.
