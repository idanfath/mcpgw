<h1 align="center">mcpgw</h1>

<p align="center">
  Search, call and manage every tool on a self-hosted <a href="https://github.com/BerriAI/litellm">LiteLLM</a> MCP gateway, from one command.
</p>

<p align="center">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="No runtime dependencies" src="https://img.shields.io/badge/runtime%20dependencies-none-2ea44f">
  <img alt="Model Context Protocol" src="https://img.shields.io/badge/protocol-MCP-555">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue">
</p>

```console
$ mcpgw search "create a diagram" -k 2
drawio-create_semantic_diagram(type:string, title?:string, layout?:string, nodes:array, ...)
figma-generate_diagram(sessionId?:string, name:string, mermaidSyntax:string, ...)

$ mcpgw call drawio-create_diagram '{"mermaid": "graph LR; A-->B"}'

$ mcpgw add notion https://mcp.notion.com/mcp -d "Notion"
```

Agents and scripts get one CLI for all the MCP servers behind the gateway, without loading hundreds of tool schemas up front. Adding a server takes one command: no YAML edit, no gateway restart.

## How it works

```mermaid
flowchart LR
    cli[mcpgw on the laptop] -->|search, call, check| cf[Cloudflare Access]
    cf --> caddy[Caddy] --> llm[LiteLLM]
    cli -.->|add, login, rm over SSH| llm
    llm --> remote[Hosted MCP servers]
    llm --> local[Servers on the host and LAN]
```

Everyday commands use a service token that can list and call tools but not manage servers. Admin commands go over SSH, and LiteLLM's master key never leaves the gateway host.

## Install

```bash
git clone https://github.com/idanfath/mcpgw.git && cd mcpgw
uv tool install --editable .
```

Put the Cloudflare Access service token in `~/.config/mcp-gateway/tokens/svc-t3.env`:

```ini
CF_ACCESS_CLIENT_ID=...
CF_ACCESS_CLIENT_SECRET=...
```

The admin commands also need SSH access to the gateway host under the alias `ubuntu-home`.

## Use tools

| Command | What it does |
|---|---|
| `mcpgw search "<what you need>" [-k N]` | Find tools, best matches first |
| `mcpgw servers` | List the servers you can reach |
| `mcpgw tools <server>` | List all tools of one server |
| `mcpgw call <server>-<tool> '<json>'` | Run a tool; use `-` to read the JSON from stdin |
| `mcpgw check` | Test every server; exits 1 if any fails |
| `mcpgw reset` | Forget the cached session |

Add `--schema` to `search` or `tools` for full parameters. `call` exits 1 when the tool returns an error.

The first search after a gateway restart can take more than two minutes, because the gateway embeds every tool description again. If it times out, run it again.

## Manage servers

| Command | What it does |
|---|---|
| `mcpgw add <name> <url> [-d "<description>"]` | Add a server and confirm its tools load |
| `mcpgw login <name>` | Log in again |
| `mcpgw rm <name> [--yes]` | Remove a server and its saved login |

`add` checks the URL first. If the server wants a login, it opens the browser and saves nothing until the login succeeds. Dashes in names become underscores, because tools are called `<server>-<tool>`.

| Option | When to use it |
|---|---|
| `--bearer` | The server takes an API key. It is read from a hidden prompt or stdin |
| `--no-browser` | Print the login link, for example to open it in a private window |
| `--client-id ID`, `--client-secret` | The provider has no automatic registration. Create an OAuth app with redirect `http://127.0.0.1:33418/callback` |

A `127.0.0.1` URL means the gateway host, not your laptop.

<details>
<summary><b>Servers defined in the gateway's config.yaml</b></summary>

Older servers live in `~/mcp-gateway/config.yaml` on the gateway host, and LiteLLM's API cannot change them. `login` and `rm` detect them and say what to do:

- **Cartesia, Vercel, canva_ajeng:** `mcpgw-login <name>`. These providers reject the gateway's own redirect URL, so the login is caught on the laptop.
- **Other logins:** Authorize in the [LiteLLM UI](https://litellm.notpa.id/ui/).
- **Removing one:** edit `config.yaml` and restart LiteLLM.

</details>

## Security

- OAuth uses PKCE and checks `state` and the issuer.
- API keys go only to the host you typed, and over plain HTTP only inside the local network.
- The gateway client refuses redirects, so the service token is never forwarded.
- Tokens, keys and client secrets never appear in command arguments.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `MCPGW_URL` | `https://mcp.notpa.id/mcp/` | Gateway endpoint |
| `MCPGW_TOKEN_FILE` | `~/.config/mcp-gateway/tokens/svc-t3.env` | Service token file |
| `MCPGW_PROFILE` | `t3` | `t3` hides the `t3_code` server; `edge` shows everything |
| `MCPGW_TIMEOUT` | `120` | Seconds per request |

## Development

```bash
uv run pytest
uv run ruff check && uv run ruff format --check
```

| File | Contents |
|---|---|
| [`cli.py`](src/mcpgw/cli.py) | Commands and output |
| [`gateway.py`](src/mcpgw/gateway.py) | Auth, cached session, requests |
| [`admin.py`](src/mcpgw/admin.py) | Server management and `check` |
| [`oauth.py`](src/mcpgw/oauth.py) | URL probe and OAuth login |
| [`login.py`](src/mcpgw/login.py) | `mcpgw-login` |

The gateway itself (LiteLLM, Caddy, Postgres) is not in this repo.
