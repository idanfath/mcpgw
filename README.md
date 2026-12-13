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

`mcpgw-login cartesia|vercel|canva_ajeng` renews those logins (`--no-browser` only prints the link, for a private window). These providers reject the gateway's own redirect URL, so the login is caught on `127.0.0.1:33418` and the server stores the token over SSH (`ubuntu-home`). Other servers log in from the LiteLLM UI.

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
- `src/mcpgw/login.py`: `mcpgw-login`

```bash
uv run pytest
uv run ruff check && uv run ruff format --check
```

The gateway itself (LiteLLM, Caddy, Postgres) runs from `~/mcp-gateway` on `ubuntu-home` and is not in this repo.
