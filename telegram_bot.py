import argparse
import asyncio
import os
import secrets
import sys

import httpx
from dotenv import load_dotenv

from agent import AgentError, ResearchAgent, describe_error, open_agent
from linkedin_scan import ScanError, parse_request, scan_linkedin


class TelegramError(RuntimeError):
    def __init__(self, method: str, status: int, retry_after: int | None = None):
        message = f"Telegram {method} returned HTTP {status}."
        if status == 409:
            message += " Long polling requires an inactive webhook and a single bot process."
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class TelegramBot:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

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
            )
        return data["result"]

    async def messages(self):
        offset = 0
        delay = 1
        while True:
            try:
                updates = await self.request("getUpdates", offset=offset, timeout=25, allowed_updates=["message"])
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

    async def send(self, chat_id: int, text: str) -> None:
        for chunk in split_reply(text):
            try:
                await self.request("sendMessage", chat_id=chat_id, text=chunk)
            except TelegramError as error:
                if error.status != 429 or not error.retry_after:
                    raise
                await asyncio.sleep(error.retry_after)
                await self.request("sendMessage", chat_id=chat_id, text=chunk)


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


async def discover_chat(bot: TelegramBot) -> None:
    challenge = "connect-" + secrets.token_urlsafe(12)
    print(f"Send this exact message in your private bot chat within 2 minutes: {challenge}", flush=True)
    async with asyncio.timeout(120):
        async for chat_id, message in bot.messages():
            if message == challenge:
                print(f"TELEGRAM_CHAT_ID={chat_id}")
                return


async def serve(bot: TelegramBot, agent: ResearchAgent, allowed_chat_id: int) -> None:
    async for chat_id, message in bot.messages():
        if chat_id == allowed_chat_id:
            await handle_message(bot, agent, chat_id, message)


HELP = """\
Send a technical question to research it with Gemini and Microsoft Learn.

/linkedin <topic> - see what people are posting on LinkedIn about a topic (past month)
/linkedin week: <topic> - limit to the past day, week, month or year

Example: /linkedin week: AI agents in healthcare\
"""


async def handle_message(bot: TelegramBot, agent: ResearchAgent, chat_id: int, message: str) -> None:
    command, _, argument = message.partition(" ")
    command = command.split("@", maxsplit=1)[0]
    if command in {"/start", "/help"}:
        reply = HELP
    elif command == "/linkedin":
        topic, time_range = parse_request(argument)
        print(f"Scanning LinkedIn ({time_range}): {topic[:60]!r}", flush=True)
        typing = asyncio.create_task(bot.show_typing(chat_id))
        try:
            reply = await scan_linkedin(agent, topic, time_range)
            print("LinkedIn scan sent.", flush=True)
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
    try:
        await bot.send(chat_id, reply)
    except TelegramError as error:
        print(error, file=sys.stderr, flush=True)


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
