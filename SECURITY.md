# Security Policy

## Security Architecture & Boundaries

`hermes-weixin-gateway` bridges WeChat desktop chats to `NousResearch/hermes-agent` through OS accessibility APIs (Linux AT-SPI2 / Windows UIA) without process injection or database decryption. Its core security controls include:

- **Per-turn tool pruning**: Non-admin group members and auto-reply turns are restricted to read-only tools (`web`, `vision`, `wechat_group_search`) and cannot invoke shell/file tools, cross-session search (`session_search`), or background memory writes.
- **Dual-factor group admin verification**: Group admin privileges require both nickname and 8-char avatar hash (`admin_avatar_hashes`); impersonators who copy an admin's nickname are downgraded to `member`.
- **Prompt-injection isolation**: Group messages from non-admin members and historical search hits are HTML-escaped and wrapped in `<untrusted_group_message>` tags; previous bot messages are wrapped in `<bot_group_message>`.
- **Credential egress protection**: Outbound file transfers (`wechat_send_message` and Cron delivery) resolve symlinks and block `.env`, private keys, `*vertex*.json`, `~/.ssh`, and `~/.hermes` config/database files.
- **Authenticated OneBot WebSocket**: When `onebot_access_token` is set, clients without a valid `Authorization: Bearer <token>` header are rejected with close code `4001` without displacing an active bridge.
- **Loopback-only Web Dashboard by default**: `dashboard_server.py` binds to `127.0.0.1:6185`, uses HttpOnly + `SameSite=Lax` session cookies, per-response CSP nonce, Fetch Metadata checks, CSRF tokens on all mutating routes, login rate limiting (429), and refuses non-loopback binds unless a strong password (>= 12 chars or `sha256:` hash) is explicitly configured.

## Deployment Hardening Checklist

1. Generate a high-entropy `onebot_access_token` (e.g. `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`).
2. Set `admin_avatar_hashes` using `/doctor` in a private chat before relying on group admin commands.
3. Keep `dashboard.host` on `127.0.0.1` and access remote VPS dashboards through an SSH tunnel (`ssh -L 6185:127.0.0.1:6185 <user>@<host>`).
4. **Never store secrets in `MEMORY.md` or `USER.md`**: both files are shared with group sessions. Keep API keys exclusively in `~/.hermes/.env`.
5. Never commit `config.json`, `dashboard_password`, logs, databases, or QR screenshots.

## Reporting a Vulnerability

If you discover a security issue (such as privilege escalation, prompt-injection bypass, auth bypass, or secret leakage):

- Please avoid posting exploit details in public issues.
- Report it privately via GitHub Security Advisories (**Security -> Advisories -> Report a vulnerability**) on this repository.
- Include reproduction steps, affected component/version, and impact. We will investigate and coordinate a fix promptly.
