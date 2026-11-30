"""Telegram webhook server for hosts that run web services, such as Render's free plan.

Telegram posts each update to /telegram. The server replies at once and researches
questions one at a time in the background, in the order they arrived.
"""
import asyncio
import hashlib
import os
import secrets
import sys
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
import uvicorn
from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response
from starlette.routing import Route

import share_page
from agent import describe_error, open_agent
from telegram_bot import ALLOWED_UPDATES, TelegramBot, TelegramError, handle_update


load_dotenv()
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
# Render sets RENDER_EXTERNAL_URL for web services. WEBHOOK_URL overrides it elsewhere.
PUBLIC_URL = (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
# Telegram sends this value in a header, so only Telegram can submit updates.
SECRET = hashlib.sha256(f"webhook:{TOKEN}".encode()).hexdigest()


def check_config() -> None:
    if not TOKEN:
        sys.exit("Set TELEGRAM_BOT_TOKEN.")
    if not CHAT_ID.isdecimal() or int(CHAT_ID) <= 0:
        sys.exit("Set TELEGRAM_CHAT_ID to your private chat ID.")
    if not PUBLIC_URL.startswith("https://"):
        sys.exit("Set WEBHOOK_URL to the service's public https URL (Render sets RENDER_EXTERNAL_URL).")


async def research_worker(app: Starlette) -> None:
    while True:
        update = await app.state.queue.get()
        try:
            await handle_update(app.state.bot, app.state.agent, update, int(CHAT_ID))
        except Exception as error:
            print(f"Message handling failed: {describe_error(error)}", file=sys.stderr, flush=True)


@asynccontextmanager
async def lifespan(app: Starlette):
    check_config()
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(httpx.AsyncClient(
            base_url=f"https://api.telegram.org/bot{TOKEN}/",
            timeout=httpx.Timeout(35, connect=10),
        ))
        app.state.bot = TelegramBot(client)
        app.state.agent = await stack.enter_async_context(open_agent())
        app.state.queue = asyncio.Queue()
        app.state.seen = deque(maxlen=200)

        profile = await app.state.bot.request("getMe")
        # The webhook stays set on shutdown so Telegram keeps waking a sleeping service.
        await app.state.bot.request(
            "setWebhook", url=f"{PUBLIC_URL}/telegram", secret_token=SECRET, allowed_updates=ALLOWED_UPDATES
        )
        try:
            await app.state.bot.request("setMyCommands", commands=[
                {"command": "weekly", "description": "Draft a LinkedIn post about this week's AI research"},
                {"command": "linkedin", "description": "See what people post on LinkedIn about a topic"},
                {"command": "help", "description": "Show what the agent can do"},
            ])
        except TelegramError as error:
            print(f"Command menu not updated: {error}", file=sys.stderr, flush=True)
        print(f"Connected to @{profile['username']}. Webhook set to {PUBLIC_URL}/telegram.", flush=True)

        worker = asyncio.create_task(research_worker(app))
        try:
            yield
        finally:
            worker.cancel()


async def telegram_update(request: Request) -> Response:
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secrets.compare_digest(received.encode(), SECRET.encode()):
        return Response(status_code=403)
    try:
        update = await request.json()
    except ValueError:
        return Response(status_code=400)

    # Telegram resends an update when a reply is slow, for example while the service wakes up.
    update_id = update.get("update_id") if isinstance(update, dict) else None
    if update_id is None or update_id in request.app.state.seen:
        return Response()
    request.app.state.seen.append(update_id)

    # handle_update ignores anything that is not from your private chat.
    await request.app.state.queue.put(update)
    return Response()


async def share(request: Request) -> Response:
    return HTMLResponse(share_page.PAGE, headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


async def health(request: Request) -> Response:
    return PlainTextResponse("ok")


# Google Search Console ownership check: set GOOGLE_SITE_VERIFICATION to the file name
# Google gives you, such as google1234abcd.html, and the server answers at that path.
VERIFICATION_FILE = os.getenv("GOOGLE_SITE_VERIFICATION", "").strip()


async def site_verification(request: Request) -> Response:
    return PlainTextResponse(f"google-site-verification: {VERIFICATION_FILE}")


app = Starlette(
    routes=[*([Route(f"/{VERIFICATION_FILE}", site_verification, methods=["GET"])] if VERIFICATION_FILE else []),
        Route("/", health, methods=["GET", "HEAD"]),
        Route("/telegram", telegram_update, methods=["POST"]),
        Route(share_page.SHARE_PATH, share, methods=["GET"]),
    ],
    lifespan=lifespan,
)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), proxy_headers=True)
