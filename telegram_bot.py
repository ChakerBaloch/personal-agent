import argparse
import asyncio
import os
import secrets
import sys

import httpx
from dotenv import load_dotenv

import linkedin
import weekly
from agent import AgentError, ResearchAgent, describe_error, open_agent
from linkedin_scan import ScanError, parse_request, scan_linkedin


ALLOWED_UPDATES = ["message", "callback_query"]

HELP = """\
/weekly - find this week's most interesting AI and technology research and draft a LinkedIn post about it
/weekly <focus> - the same, focused on a topic, for example: /weekly robotics

Each draft comes with buttons: Post to LinkedIn, Open in LinkedIn (copy the post into LinkedIn's editor to edit or save as a draft), Revise, or Discard. Nothing is posted until you confirm.

/linkedin <topic> - see what people are posting on LinkedIn about a topic
Any other message - research a technical question with Gemini and Microsoft Learn\
"""

DRAFT_BUTTONS = {"inline_keyboard": [
    [{"text": "✅ Post to LinkedIn", "callback_data": "post"}],
    [{"text": "📝 Open in LinkedIn (don't post)", "callback_data": "compose"}],
    [{"text": "✏️ Revise", "callback_data": "revise"}, {"text": "🗑 Discard", "callback_data": "discard"}],
]}


def confirm_buttons() -> dict:
    visibility = os.getenv("LINKEDIN_VISIBILITY", "public").strip().lower()
    return {"inline_keyboard": [[
        {"text": f"Confirm: post ({visibility})", "callback_data": "confirm"},
        {"text": "Back", "callback_data": "back"},
    ]]}


class TelegramError(RuntimeError):
    def __init__(self, method: str, status: int, retry_after: int | None = None, description: str = ""):
        message = f"Telegram {method} returned HTTP {status}."
        if status == 409:
            message += " Long polling requires an inactive webhook and a single bot process."
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.description = description


class TelegramBot:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        # Revise prompts waiting for a reply: prompt message ID -> draft message.
        # Kept in memory, so a reply directly to the draft also works after a restart.
        self.pending_revisions: dict[int, dict] = {}

    async def request(self, method: str, **payload):
        try:
            response = await self.client.post(method, json=payload)
        except httpx.RequestError:
            raise TelegramError(method, 503) from None
        try:
            data = response.json()
        except ValueError:
            raise TelegramError(method, response.status_code if response.is_error else 502) from None
        if not isinstance(data, dict):
            raise TelegramError(method, response.status_code if response.is_error else 502)
        if response.is_error or not data.get("ok"):
            raise TelegramError(
                method,
                data.get("error_code", response.status_code),
                data.get("parameters", {}).get("retry_after"),
                data.get("description", ""),
            )
        return data["result"]

    async def updates(self):
        offset = 0
        delay = 1
        while True:
            try:
                updates = await self.request("getUpdates", offset=offset, timeout=25, allowed_updates=ALLOWED_UPDATES)
            except TelegramError as error:
                if error.status != 429 and error.status < 500:
                    raise
                print(error, file=sys.stderr)
                await asyncio.sleep(error.retry_after or delay)
                delay = min(delay * 2, 30)
                continue
            delay = 1
            for update in updates:
                offset = update["update_id"] + 1
                yield update

    async def messages(self):
        async for update in self.updates():
            message = update.get("message", {})
            chat = message.get("chat", {})
            text = message.get("text", "").strip()
            if chat.get("type") == "private" and text:
                yield chat["id"], text

    async def show_typing(self, chat_id: int) -> None:
        # Telegram clears the typing status after about 5 seconds.
        while True:
            try:
                await self.request("sendChatAction", chat_id=chat_id, action="typing")
            except TelegramError:
                pass
            await asyncio.sleep(4)

    async def send(self, chat_id: int, text: str, **options) -> dict:
        """Send text in as many messages as needed. Options apply to the last message."""
        chunks = list(split_reply(text))
        sent = {}
        for n, chunk in enumerate(chunks):
            payload = {"chat_id": chat_id, "text": chunk, **(options if n == len(chunks) - 1 else {})}
            try:
                sent = await self.request("sendMessage", **payload)
            except TelegramError as error:
                if error.status != 429 or not error.retry_after:
                    raise
                await asyncio.sleep(error.retry_after)
                sent = await self.request("sendMessage", **payload)
        return sent

    async def set_buttons(self, chat_id: int, message_id: int, markup: dict | None) -> bool:
        """Change a message's buttons. Returns False if they were already changed, as on a double tap."""
        try:
            await self.request(
                "editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                reply_markup=markup or {"inline_keyboard": []},
            )
            return True
        except TelegramError as error:
            if error.status == 400:
                return False
            raise


def split_reply(text: str):
    # Budget in UTF-16 units so emoji and other supplementary characters fit.
    while text:
        chunk = text[:4096].encode("utf-16-le")[:8192].decode("utf-16-le", errors="ignore")
        if len(chunk) < len(text):
            split_at = max(chunk.rfind("\n"), chunk.rfind(" "))
            if split_at >= len(chunk) // 2:
                chunk = chunk[:split_at + 1]
        yield chunk
        text = text[len(chunk):]


def is_draft(message: dict | None) -> bool:
    try:
        weekly.split_draft((message or {}).get("text", ""))
        return True
    except AgentError:
        return False


async def discover_chat(bot: TelegramBot) -> None:
    challenge = "connect-" + secrets.token_urlsafe(12)
    print(f"Send this exact message in your private bot chat within 2 minutes: {challenge}", flush=True)
    async with asyncio.timeout(120):
        async for chat_id, message in bot.messages():
            if message == challenge:
                print(f"TELEGRAM_CHAT_ID={chat_id}")
                return


async def serve(bot: TelegramBot, agent: ResearchAgent, allowed_chat_id: int) -> None:
    async for update in bot.updates():
        await handle_update(bot, agent, update, allowed_chat_id)


async def handle_update(bot: TelegramBot, agent: ResearchAgent, update: dict, allowed_chat_id: int) -> None:
    """Route one Telegram update from the allowed private chat. Everything else is ignored."""
    try:
        if "callback_query" in update:
            query = update["callback_query"]
            message = query.get("message") or {}
            if query.get("from", {}).get("id") != allowed_chat_id or message.get("chat", {}).get("id") != allowed_chat_id:
                return
            await handle_button(bot, agent, query)
            return

        message = update.get("message") or {}
        chat = message.get("chat") or {}
        text = (message.get("text") or "").strip()
        if chat.get("type") != "private" or chat.get("id") != allowed_chat_id or not text:
            return
        replied = message.get("reply_to_message")
        if replied:
            draft = bot.pending_revisions.pop(replied.get("message_id"), None)
            if draft is None and is_draft(replied):
                draft = replied
            if draft is not None:
                await revise(bot, agent, chat["id"], draft, text)
                return
        await handle_message(bot, agent, chat["id"], text)
    except TelegramError as error:
        print(error, file=sys.stderr, flush=True)


async def handle_button(bot: TelegramBot, agent: ResearchAgent, query: dict) -> None:
    message = query["message"]
    chat_id, message_id = message["chat"]["id"], message["message_id"]
    action = query.get("data")
    try:
        await bot.request("answerCallbackQuery", callback_query_id=query["id"])
    except TelegramError:
        pass  # The tap still works if the spinner cannot be cleared.

    if action == "post":
        await bot.set_buttons(chat_id, message_id, confirm_buttons())
    elif action == "compose":
        await send_compose_link(bot, chat_id, message)
    elif action == "back":
        await bot.set_buttons(chat_id, message_id, DRAFT_BUTTONS)
    elif action == "discard":
        if await bot.set_buttons(chat_id, message_id, None):
            await bot.send(chat_id, "Draft discarded. Send /weekly for a new one.")
    elif action == "revise":
        prompt = await bot.send(
            chat_id, "What should change? For example: shorter, more casual, focus on the business impact.",
            reply_parameters={"message_id": message_id},
            reply_markup={"force_reply": True, "input_field_placeholder": "Your changes"},
        )
        bot.pending_revisions[prompt["message_id"]] = message
    elif action == "confirm":
        # Removing the buttons first means a second tap cannot post twice.
        if not await bot.set_buttons(chat_id, message_id, None):
            return
        await publish(bot, chat_id, message)


# LinkedIn's API cannot create drafts and its editor link no longer accepts prefilled
# text, so the bot hands over the post as a tap-to-copy block plus a link to the editor.
COMPOSE_URL = "https://www.linkedin.com/feed/?shareActive=true"
COMPOSE_STEPS = [
    ("1. Tap the post below to copy it.\n2. ", None),
    ("Open LinkedIn's post editor", COMPOSE_URL),
    (" and paste it.\n3. Edit it if you like, then post it, or close the editor and choose "
     "Save as draft. Nothing is published until you do.\n\n", None),
]


def utf16_len(text: str) -> int:
    """Telegram measures entity offsets in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


async def send_compose_link(bot: TelegramBot, chat_id: int, message: dict) -> None:
    post = message.get("text", "")
    text, entities = "", []
    for part, url in COMPOSE_STEPS:
        if url:
            entities.append({"type": "text_link", "offset": utf16_len(text), "length": utf16_len(part), "url": url})
        text += part
    # A code block shows a copy button in Telegram, and tapping it copies the whole post.
    entities.append({"type": "pre", "offset": utf16_len(text), "length": utf16_len(post), "language": "LinkedIn post"})
    text += post
    await bot.send(
        chat_id, text, entities=entities,
        link_preview_options={"is_disabled": True},
        reply_parameters={"message_id": message["message_id"]},
    )


async def publish(bot: TelegramBot, chat_id: int, message: dict) -> None:
    try:
        # Post exactly the text you reviewed, including its source line.
        _, url = weekly.split_draft(message.get("text", ""))
        post_id = await asyncio.to_thread(linkedin.publish_now, message["text"], url)
    except (AgentError, linkedin.LinkedInError) as error:
        print(f"LinkedIn publish failed: {error}", file=sys.stderr, flush=True)
        await bot.set_buttons(chat_id, message["message_id"], DRAFT_BUTTONS)
        await bot.send(chat_id, f"Not posted. {error}")
        return
    except httpx.RequestError:
        await bot.send(chat_id, "Not posted: the LinkedIn request lost its connection. Check your LinkedIn profile before trying again.")
        return
    print(f"Published LinkedIn post {post_id}.", flush=True)
    link = f"https://www.linkedin.com/feed/update/{post_id}/" if post_id else "your LinkedIn profile"
    await bot.send(chat_id, f"Posted to LinkedIn: {link}", reply_parameters={"message_id": message["message_id"]})


async def send_draft(bot: TelegramBot, chat_id: int, draft: weekly.Draft, heading: str) -> None:
    await bot.send(chat_id, heading)
    await bot.send(chat_id, draft.text, reply_markup=DRAFT_BUTTONS)


async def revise(bot: TelegramBot, agent: ResearchAgent, chat_id: int, draft_message: dict, feedback: str) -> None:
    print(f"Revising draft: {feedback[:60]!r}", flush=True)
    typing = asyncio.create_task(bot.show_typing(chat_id))
    try:
        draft = await weekly.revise_post(agent, draft_message.get("text", ""), feedback)
    except AgentError as error:
        await bot.send(chat_id, str(error))
        return
    except Exception as error:
        print(describe_error(error), file=sys.stderr, flush=True)
        await bot.send(chat_id, "The revision failed. Try again in a moment.")
        return
    finally:
        typing.cancel()
    await bot.set_buttons(chat_id, draft_message["message_id"], None)
    await send_draft(bot, chat_id, draft, "Revised draft:")


async def handle_message(bot: TelegramBot, agent: ResearchAgent, chat_id: int, message: str) -> None:
    command, _, argument = message.partition(" ")
    command = command.split("@", maxsplit=1)[0]
    if command in {"/start", "/help"}:
        reply = HELP
    elif command == "/weekly":
        focus = argument.strip()
        print(f"Finding weekly research{f' on {focus!r}' if focus else ''}.", flush=True)
        await bot.send(chat_id, "Searching this week's AI and technology research. This takes about a minute.")
        typing = asyncio.create_task(bot.show_typing(chat_id))
        try:
            draft = await weekly.draft_weekly_post(agent, focus)
        except AgentError as error:
            print(error, file=sys.stderr, flush=True)
            reply = str(error)
        except Exception as error:
            print(describe_error(error), file=sys.stderr, flush=True)
            reply = "The research search failed. Try again in a moment."
        else:
            print(f"Drafted post about {draft.title!r}.", flush=True)
            await send_draft(bot, chat_id, draft, f"Research: {draft.title}\nHere is your draft. Review it, then choose below.")
            return
        finally:
            typing.cancel()
    elif command == "/linkedin":
        topic, time_range = parse_request(argument)
        print(f"Scanning LinkedIn ({time_range}): {topic[:60]!r}", flush=True)
        typing = asyncio.create_task(bot.show_typing(chat_id))
        try:
            reply = await scan_linkedin(agent, topic, time_range)
        except (ScanError, AgentError) as error:
            print(error, file=sys.stderr, flush=True)
            reply = str(error)
        except Exception as error:
            print(describe_error(error), file=sys.stderr, flush=True)
            reply = "The LinkedIn scan failed. Try again in a moment."
        finally:
            typing.cancel()
    elif command.startswith("/"):
        return
    else:
        print(f"Researching: {message[:60]!r}", flush=True)
        typing = asyncio.create_task(bot.show_typing(chat_id))
        try:
            result = await agent.answer(message)
            reply = result.text
            print(f"Answered with {result.model}.", flush=True)
        except Exception as error:
            print(describe_error(error), file=sys.stderr, flush=True)
            reply = "The research request failed. Try again in a moment."
        finally:
            typing.cancel()
    await bot.send(chat_id, reply)


async def main(discover: bool) -> None:
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN in .env.")
    if not discover:
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if not chat_id.isdecimal() or int(chat_id) <= 0:
            raise RuntimeError("Set TELEGRAM_CHAT_ID to a private chat ID or run --discover-chat.")

    async with httpx.AsyncClient(
        base_url=f"https://api.telegram.org/bot{token}/",
        timeout=httpx.Timeout(35, connect=10),
    ) as client:
        bot = TelegramBot(client)
        profile = await bot.request("getMe")
        print(f"Connected to @{profile['username']}.", flush=True)
        if discover:
            await discover_chat(bot)
            return
        async with open_agent() as agent:
            await serve(bot, agent, int(chat_id))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Use the research agent in a private Telegram chat.")
    parser.add_argument("--discover-chat", action="store_true", help="Find your private chat ID with a one-time message.")
    try:
        asyncio.run(main(parser.parse_args().discover_chat))
    except KeyboardInterrupt:
        sys.exit(130)
    except TimeoutError:
        sys.exit("No matching Telegram message arrived within 2 minutes.")
    except RuntimeError as error:
        sys.exit(str(error))
