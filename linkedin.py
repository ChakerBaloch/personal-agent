import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from dotenv import load_dotenv


REDIRECT_URI = "http://localhost:8765/callback"
TOKEN_PATH = Path(__file__).with_name(".linkedin-token.json")
OAUTH_URL = "https://www.linkedin.com/oauth/v2"
API_URL = "https://api.linkedin.com/v2"


class LinkedInError(RuntimeError):
    pass


def authorize(client_id: str) -> str:
    state = secrets.token_urlsafe(32)
    query = urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "state": state,
        "scope": "openid profile w_member_social",
    })
    result = None

    class Callback(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            nonlocal result
            url = urlsplit(self.path)
            if url.path != "/callback":
                self.send_error(404)
                return
            values = parse_qs(url.query)
            received_state = values.get("state", [""])[0]
            if not secrets.compare_digest(received_state.encode(), state.encode()):
                self.send_error(400, "Invalid OAuth state")
                return

            code = values.get("code", [""])[0]
            result = code
            message = (
                b"Authorization received. Return to the terminal."
                if code else b"Authorization was declined or failed. Return to the terminal."
            )
            self.send_response(200 if code else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(message)))
            self.end_headers()
            self.wfile.write(message)

    with HTTPServer(("127.0.0.1", 8765), Callback) as server:
        deadline = time.monotonic() + 180
        print(f"Open this URL to authorize LinkedIn within 3 minutes:\n{OAUTH_URL}/authorization?{query}", flush=True)
        while result is None and time.monotonic() < deadline:
            server.timeout = max(0, deadline - time.monotonic())
            server.handle_request()
    if result is None:
        raise LinkedInError("LinkedIn authorization timed out. Check the redirect URL and run login again.")
    if not result:
        raise LinkedInError("LinkedIn authorization was declined or failed. Check the app's enabled products and scopes.")
    return result


def require_status(response: httpx.Response, expected: int, operation: str) -> None:
    if response.status_code == expected:
        return
    message = f"LinkedIn {operation} returned HTTP {response.status_code}."
    if response.status_code == 401:
        message += " Run login to renew authorization."
    if response.status_code == 403:
        message += " Check the app's products and OAuth scopes."
    raise LinkedInError(message)


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def member_profile(client: httpx.Client, token: str) -> dict:
    response = client.get(f"{API_URL}/userinfo", headers=auth_headers(token))
    require_status(response, 200, "profile lookup")
    profile = response.json()
    if not profile.get("sub"):
        raise LinkedInError("LinkedIn user info did not include a member ID.")
    return profile


def save_token(token: str, expires_in: int) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=TOKEN_PATH.parent,
        prefix=".linkedin-token-", suffix=".tmp", delete=False,
    ) as file:
        path = Path(file.name)
        try:
            json.dump({"access_token": token, "expires_at": time.time() + expires_in}, file)
            file.close()
            path.replace(TOKEN_PATH)
        finally:
            path.unlink(missing_ok=True)


def load_token() -> str:
    # Cloud hosts have no token file, so they pass the token as an environment variable.
    env_token = os.getenv("LINKEDIN_ACCESS_TOKEN", "").strip()
    if env_token:
        return env_token
    try:
        data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
        token = data["access_token"]
        expires_at = data["expires_at"]
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        raise LinkedInError("Run python linkedin.py login to connect a LinkedIn account.") from None
    if not isinstance(token, str) or not token or not isinstance(expires_at, (int, float)):
        raise LinkedInError("LinkedIn authorization data is invalid. Run login again.")
    if time.time() >= expires_at:
        raise LinkedInError("LinkedIn authorization has expired. Run login again.")
    return token


def login(client: httpx.Client) -> dict:
    client_id = os.getenv("LINKEDIN_CLIENT_ID", "").strip()
    client_secret = os.getenv("LINKEDIN_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise LinkedInError("Set LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET in .env.")
    code = authorize(client_id)
    response = client.post(f"{OAUTH_URL}/accessToken", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": client_id,
        "client_secret": client_secret,
    })
    require_status(response, 200, "token exchange")
    data = response.json()
    profile = member_profile(client, data["access_token"])
    save_token(data["access_token"], data["expires_in"])
    return profile


def describe_member(profile: dict) -> str:
    return profile.get("name") or f"LinkedIn member {profile['sub']}"


def publish_post(
    client: httpx.Client, token: str, member_id: str, text: str, visibility: str,
    article_url: str | None = None,
) -> str | None:
    content = {"shareCommentary": {"text": text}, "shareMediaCategory": "NONE"}
    if article_url:
        # Attaching the link shows a preview card for the research page.
        content["shareMediaCategory"] = "ARTICLE"
        content["media"] = [{"status": "READY", "originalUrl": article_url}]
    payload = {
        "author": f"urn:li:person:{member_id}",
        "lifecycleState": "PUBLISHED",
        "specificContent": {"com.linkedin.ugc.ShareContent": content},
        "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": visibility.upper()},
    }
    headers = {**auth_headers(token), "X-Restli-Protocol-Version": "2.0.0"}
    try:
        response = client.post(f"{API_URL}/ugcPosts", headers=headers, json=payload)
    except httpx.RequestError:
        raise LinkedInError("The publish request timed out or lost its connection. Check your LinkedIn profile before retrying.") from None
    require_status(response, 201, "publish")
    return response.headers.get("X-RestLi-Id")


def publish_now(text: str, article_url: str | None = None) -> str:
    """Publish a post with the saved authorization. Used by the Telegram bot after you confirm."""
    if not text or len(text) > 3000:
        raise LinkedInError("LinkedIn post text must be between 1 and 3,000 characters.")
    visibility = os.getenv("LINKEDIN_VISIBILITY", "public").strip().lower()
    if visibility not in ("public", "connections"):
        raise LinkedInError("LINKEDIN_VISIBILITY must be public or connections.")
    with httpx.Client(timeout=20) as client:
        token = load_token()
        profile = member_profile(client, token)
        post_id = publish_post(client, token, profile["sub"], text, visibility, article_url)
    return post_id or ""


def preview_post(text: str, visibility: str, author: str | None = None) -> None:
    print(f"LinkedIn post preview ({visibility})")
    if author:
        print(f"Posting as {author}")
    print(f"\n{text}\n")


def main(args: argparse.Namespace) -> None:
    load_dotenv()
    if args.command == "publish":
        text = args.file.read_text(encoding="utf-8") if args.file else args.text
        text = text.strip()
        if not text or len(text) > 3000:
            raise LinkedInError("LinkedIn post text must be between 1 and 3,000 characters.")
        if args.dry_run:
            preview_post(text, args.visibility)
            return

    with httpx.Client(timeout=20) as client:
        if args.command == "login":
            print(f"Connected as {describe_member(login(client))}.")
            return

        token = load_token()
        profile = member_profile(client, token)
        author = describe_member(profile)
        if args.command == "status":
            print(f"Connected as {author}.")
            return
        if args.command == "copy-token":
            data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
            subprocess.run(["pbcopy"], input=token.encode(), check=True)
            expires = time.strftime("%Y-%m-%d", time.localtime(data["expires_at"]))
            print(f"Copied the access token for {author} to the clipboard. It expires on {expires}.")
            print("Paste it into your host's LINKEDIN_ACCESS_TOKEN setting, then clear the clipboard.")
            return

        preview_post(text, args.visibility, author)
        try:
            confirm = input("Type publish to submit this post: ")
        except EOFError:
            confirm = ""
        if confirm != "publish":
            print("Publish canceled.")
            return
        post_id = publish_post(client, token, profile["sub"], text, args.visibility)
        print(f"Published ({post_id})." if post_id else "Published.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Connect to LinkedIn and publish personal text posts.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="Authorize this app with LinkedIn.")
    commands.add_parser("status", help="Verify saved authorization with a profile lookup.")
    commands.add_parser("copy-token", help="Copy the saved access token to the clipboard for a cloud host (macOS).")
    publish = commands.add_parser("publish", help="Preview and confirm a personal text post.")
    source = publish.add_mutually_exclusive_group(required=True)
    source.add_argument("--text", help="Post text.")
    source.add_argument("--file", type=Path, help="Read the post from a UTF-8 text file.")
    publish.add_argument("--visibility", choices=("connections", "public"), default="connections")
    publish.add_argument("--dry-run", action="store_true", help="Preview the post offline.")
    try:
        main(parser.parse_args())
    except KeyboardInterrupt:
        sys.exit(130)
    except (LinkedInError, OSError) as error:
        sys.exit(str(error))
    except (httpx.RequestError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"LinkedIn request failed ({type(error).__name__}).")
