# Personal Intelligence Agent

The agent answers technical research questions with Gemini and uses Microsoft Learn MCP for Microsoft documentation.

## Python 3.12 setup

```sh
python3.12 -m venv .venv312
source .venv312/bin/activate
python -m pip install -r requirements.txt
```

Use [.env.example](.env.example) as a template for your local `.env`. Keep the existing `GEMINI_API_KEY` if you already have one.

```sh
python agent.py --list-models
python agent.py --verify-mcp
python agent.py
```

With `GEMINI_MODEL` empty, the agent tries the verified Gemini 3.6 Flash model first if available, then other general-purpose Flash models. It tries up to three candidates when Gemini returns a model availability, quota, or temporary server error. Set `GEMINI_MODEL` to use a specific model. The verification command checks that Gemini completed a Microsoft Learn search and returned a Learn link. [Gemini models API](https://aistudio.google.com/api-reference/models), [Microsoft Learn MCP reference](https://learn.microsoft.com/en-us/training/support/mcp-developer-reference)

## Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) and add its token to `.env` as `TELEGRAM_BOT_TOKEN`.
2. Run `python telegram_bot.py --discover-chat`. Open your private chat with the bot and send the one-time message shown in the terminal. Copy the printed `TELEGRAM_CHAT_ID` into `.env`.
3. Run `python telegram_bot.py` and send the bot a technical question from that chat.

The bot uses long polling and handles questions from the configured private chat. Run one polling process per bot token and keep its webhook inactive. [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)

## LinkedIn

1. Create or select an app in the [LinkedIn Developer Portal](https://www.linkedin.com/developers/apps). Enable **Sign In with LinkedIn using OpenID Connect** and **Share on LinkedIn**.
2. In the app’s **Auth** tab, register `http://localhost:8765/callback` as an authorized redirect URL. Add `LINKEDIN_CLIENT_ID` and `LINKEDIN_CLIENT_SECRET` to `.env`.
3. Run `python linkedin.py login`, open the authorization URL it prints, and grant access. Verify the connection with `python linkedin.py status`.

Preview or publish a personal text post from a file or with `--text`.

```sh
python linkedin.py publish --file post.txt --dry-run
python linkedin.py publish --file post.txt
```

Regular publishing previews the text and asks you to type `publish` to confirm. Visibility defaults to first-degree connections. Use `--visibility public` for a public post. The access token is stored in a local file with owner-only permissions. Run `login` again when the token expires. [LinkedIn authorization](https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow), [Share on LinkedIn](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin)
