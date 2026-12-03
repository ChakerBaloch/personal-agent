# Personal Intelligence Agent

A Telegram bot that finds the week's most interesting AI and technology research, drafts a LinkedIn post about it with a link to the research, and publishes the post after you review and confirm it.

## Weekly research post

1. Send `/weekly` to the bot, or `/weekly <focus>` such as `/weekly robotics`.
2. Gemini searches Google for research published in the past 7 days, preferring papers and research lab announcements, and picks the most interesting finding.
3. The bot sends a draft with **Post to LinkedIn**, **Revise**, and **Discard** buttons. The draft ends with a `Source:` link that comes from Google's search results, not from the model.
4. **Revise** asks what to change. Reply with your feedback, or reply to any draft directly, to get a new draft.
5. **Post to LinkedIn** asks for confirmation, then publishes exactly the text you reviewed, with a preview card for the research link.

The draft lives in the Telegram message itself, so the buttons keep working after the host restarts or sleeps. `python weekly.py [focus]` prints a draft in the terminal.

Posting from the bot uses the LinkedIn authorization from `python linkedin.py login`. On a cloud host, run `python linkedin.py copy-token` and paste the token into the host's `LINKEDIN_ACCESS_TOKEN` setting. LinkedIn tokens last about 60 days. Posts are public unless `LINKEDIN_VISIBILITY=connections`.

## Skills

Each step of the agent loads instructions from the skills in [skills/](skills/), composed by [skills.py](skills.py). Edit a skill file to change how every step that uses it behaves.

| Step | Skills |
|---|---|
| Read the research page | Engineering reasoning, evidence verification |
| Write and revise the post | Technical simplification, audience-aware communication, engineering reasoning, original intent preservation |
| Verify the post against the source | Original intent preservation, evidence verification |
| Review before you see it | Critical editorial review, plus the writing and evidence skills |
| Suggest a diagram | Technical visualization |
| Answer questions | Technical simplification, audience-aware communication, evidence verification |

The review scores each draft on the quality framework in [skills.py](skills.py): intent 20%, accuracy 20%, clarity 20%, engineering depth 15%, originality 10%, evidence 10%, presentation 5%. A draft passes at 8.0/10 with intent and accuracy at 8 or above. A draft that fails gets the reviewer's revision, which is verified against the source and reviewed again, and is kept only if it scores at least as high. The bot shows the scores, remaining weaknesses, and any suggested diagram (as Mermaid text) in a message before the draft. These notes are never posted.

## Research questions

Any other message is answered with Gemini, using Google Search for sources.

## Python 3.12 setup

```sh
python3.12 -m venv .venv312
source .venv312/bin/activate
python -m pip install -r requirements.txt
```

Use [.env.example](.env.example) as a template for your local `.env`. Keep the existing `GEMINI_API_KEY` if you already have one.

```sh
python agent.py --list-models
python agent.py
```

With `GEMINI_MODEL` empty, the agent tries the verified Gemini 3.6 Flash model first if available, then other general-purpose Flash models. It tries up to six candidates, including Flash Lite models, when Gemini returns a model availability, quota, or temporary server error. Set `GEMINI_MODEL` to use a specific model. [Gemini models API](https://aistudio.google.com/api-reference/models)

## Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) and add its token to `.env` as `TELEGRAM_BOT_TOKEN`.
2. Run `python telegram_bot.py --discover-chat`. Open your private chat with the bot and send the one-time message shown in the terminal. Copy the printed `TELEGRAM_CHAT_ID` into `.env`.
3. Run `python telegram_bot.py` and send the bot a technical question from that chat.

The bot uses long polling and handles questions from the configured private chat. Run one polling process per bot token and keep its webhook inactive. [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)

### Hosting on Render (free)

[webhook_server.py](webhook_server.py) runs the bot as a web service. Telegram delivers each message to `/telegram`, so a free Render web service can sleep while idle and wake when a message arrives. The first reply after a quiet period takes about a minute longer.

Create a **Web Service** from this repository with these settings:

| Setting | Value |
|---|---|
| Build command | `pip install -r requirements.txt` |
| Start command | `python webhook_server.py` (Render's default `uvicorn server.main:app --host 0.0.0.0 --port $PORT` also works) |
| Instance type | Free |
| Environment variables | `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `LINKEDIN_ACCESS_TOKEN`, optional `LINKEDIN_VISIBILITY` and `TAVILY_API_KEY` |

On startup the server registers its webhook using the `RENDER_EXTERNAL_URL` that Render provides. On other hosts, set `WEBHOOK_URL` to the service's public https URL. Telegram allows either a webhook or long polling, so `python telegram_bot.py` stops with HTTP 409 while the webhook is set.

## What people post on LinkedIn

`/linkedin <topic>` in Telegram, or `python linkedin_scan.py <topic>`, summarizes recent public LinkedIn posts and articles about a topic: a snapshot, notable posts, themes, debates, and angles for your own post, with a numbered source link for each.

```text
/linkedin AI agents in healthcare
/linkedin week: Microsoft Fabric
```

LinkedIn's API does not let personal apps read other members' posts, so the scan searches LinkedIn pages that are public on the web through [Tavily](https://tavily.com). Its free plan includes 1,000 searches a month. Add the key as `TAVILY_API_KEY`. The source links come from the search results, and Gemini summarizes only those sources. Edit `SCAN_PROMPT` in [linkedin_scan.py](linkedin_scan.py) to change the digest's sections.

## LinkedIn publishing

1. Create or select an app in the [LinkedIn Developer Portal](https://www.linkedin.com/developers/apps). Enable **Sign In with LinkedIn using OpenID Connect** and **Share on LinkedIn**.
2. In the app’s **Auth** tab, register `http://localhost:8765/callback` as an authorized redirect URL. Add `LINKEDIN_CLIENT_ID` and `LINKEDIN_CLIENT_SECRET` to `.env`.
3. Run `python linkedin.py login`, open the authorization URL it prints, and grant access. Verify the connection with `python linkedin.py status`.

Preview or publish a personal text post from a file or with `--text`.

```sh
python linkedin.py publish --file post.txt --dry-run
python linkedin.py publish --file post.txt
```

Regular publishing previews the text and asks you to type `publish` to confirm. Visibility defaults to first-degree connections. Use `--visibility public` for a public post. The access token is stored in a local file with owner-only permissions. Run `login` again when the token expires. [LinkedIn authorization](https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow), [Share on LinkedIn](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin)
