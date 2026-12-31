# One server for several people

`python -m telegram_mcp.multiuser` serves one HTTP endpoint to several people. Everyone
signs in with OAuth from their MCP client, enters their own `API_ID` and `API_HASH`, and
scans a Telegram QR code. No Telegram credentials are configured on the server.

## Run it

```sh
docker build -f Dockerfile.multi-user -t telegram-mcp-multi-user .
docker run -v telegram-mcp:/data -p 8765:8765 -e PUBLIC_URL=https://tg.example.com telegram-mcp-multi-user
```

Put HTTPS in front of it, then create an invite for each new person (valid for 7 days,
works once):

```sh
python -m telegram_mcp.multiuser invite
```

They add `https://tg.example.com/mcp` to their client and follow the sign-in page.

| Variable | Meaning | Default |
| --- | --- | --- |
| `PUBLIC_URL` | Public address, without a path | `RAILWAY_PUBLIC_DOMAIN` |
| `DATABASE_URL` | `sqlite:///absolute/path.db` | `sqlite:////data/telegram-mcp.db` in the image |
| `SESSION_IDLE_SECONDS` | Disconnect from Telegram after this long without calls | `300` |
| `MAX_ACTIVE_SESSIONS` | Connections open at once | `40` |
| `OAUTH_REDIRECT_HOSTS` | Hosts of extra web clients that may sign in; localhost and the ChatGPT, Gemini, Grok, Cursor and VS Code callbacks always may | `claude.ai,claude.com` |
| `TELEGRAM_TRANSCRIBE_ENGINE` | Speech engine | `tinyasr` in the image |

Run one instance: a Telegram session must not be used from two servers at once.

## What protects what

- API keys and Telegram sessions are encrypted with a random key per connection. That key
  is stored only wrapped by the bearer token, and tokens are stored as hashes, so the
  database alone opens nothing. A lost token cannot be recovered: sign in again.
- **While a connection is active its credentials are in the server's memory.** People who
  use the server have to trust whoever runs it.
- Each tool call sees only the caller's account (`telegram_mcp/identity.py`). Without a
  signed-in user there is no account at all. `tests_multi_user` checks this over HTTP.
- Files and transcripts live in a temporary directory deleted when the connection idles.
- Event waiting, webhooks and transfer URLs use process-wide state and are disabled.

## Change the database or the speech model

- Database: implement `Store` in `telegram_mcp/multiuser/store.py`, add its scheme to
  `open_store`, then `python -m telegram_mcp.multiuser copy OLD_URL NEW_URL`.
- Speech: implement `SpeechProvider` in `telegram_mcp/speech`, add it to `PROVIDERS`, and
  select it with `TELEGRAM_TRANSCRIBE_ENGINE`.
