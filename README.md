# agent-notify

Send Stop-hook turn notifications from Codex, Claude Code, and Antigravity CLI to ServerChan (with an asynchronous retry outbox) and optionally to WeCom via `cc-connect send`.

## Usage

```sh
# From a Stop hook (reads hook JSON payload from stdin)
agent-notify notify codex --url-file ~/.config/contacts/serverchan/nemo

# Also push to WeCom via cc-connect with /switch <session-id> hint
agent-notify notify claude --agent claude --require-transcript \
  --url-file ~/.config/contacts/serverchan/nemo \
  --cc-connect-project claude-anthropic \
  --wecom-userid-file ~/.config/contacts/wecom/nemo \
  --switch-hint

# Retry queued ServerChan deliveries
agent-notify drain
```

## Nix

```sh
nix build
nix run . -- notify --help
nix flake check
```
