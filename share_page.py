"""A page that hands a draft to the LinkedIn app through the phone's share menu.

LinkedIn's API only creates published posts, and its web editor ignores prefilled text.
The LinkedIn mobile app does accept shared text: it opens the post editor with the text
filled in, where you can post it or save it as a draft. The page uses the Web Share API
to open that share menu.

The draft travels in the URL fragment (after #), so it never reaches the server or its logs.
"""
import base64
import os
import zlib

SHARE_PATH = "/share"


def encode_draft(text: str) -> str:
    """Compress and encode text for the URL fragment (raw deflate, base64url)."""
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    data = compressor.compress(text.encode("utf-8")) + compressor.flush()
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def public_base_url() -> str:
    """The bot's public https address. Render sets RENDER_EXTERNAL_URL; WEBHOOK_URL overrides it."""
    return (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")


def share_url(base_url: str, text: str) -> str:
    return f"{base_url.rstrip('/')}{SHARE_PATH}#{encode_draft(text)}"


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Open in LinkedIn</title>
<style>
  :root { color-scheme: light dark; --accent: #0a66c2; }
  body { font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         margin: 0; padding: 24px 18px 40px; max-width: 640px; margin-inline: auto; }
  h1 { font-size: 20px; margin: 0 0 6px; }
  p { margin: 0 0 16px; color: #666; }
  button { display: block; width: 100%; padding: 16px; font-size: 17px; font-weight: 600;
           color: #fff; background: var(--accent); border: 0; border-radius: 28px; cursor: pointer; }
  button:active { opacity: .85; }
  #post { white-space: pre-wrap; border: 1px solid #8884; border-radius: 12px; padding: 14px;
          margin-top: 20px; font-size: 15px; }
  #note { margin-top: 14px; color: #b45309; }
  [hidden] { display: none !important; }
</style>
</head>
<body>
<h1>Open in LinkedIn</h1>
<p>Tap the button, then choose LinkedIn. LinkedIn opens its post editor with this text filled in.
Post it from there, or close the editor and choose Save as draft. Nothing is published until you do.</p>
<button id="share" type="button">Open in LinkedIn</button>
<div id="note" hidden></div>
<div id="post"></div>
<script>
const note = document.getElementById("note");
function show(message) { note.textContent = message; note.hidden = false; }

async function decode(fragment) {
  const b64 = fragment.replace(/-/g, "+").replace(/_/g, "/");
  const bytes = Uint8Array.from(atob(b64 + "===".slice((b64.length + 3) % 4)), c => c.charCodeAt(0));
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("deflate-raw"));
  return await new Response(stream).text();
}

(async () => {
  let text = "";
  try {
    text = await decode(location.hash.slice(1));
  } catch {
    document.getElementById("share").hidden = true;
    show("This link is incomplete. Tap the Open in LinkedIn button in Telegram again.");
    return;
  }
  document.getElementById("post").textContent = text;

  const mobile = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
  if (!navigator.share || !mobile) {
    show(mobile
      ? "This in-app browser cannot open the share menu. Tap the menu (⋯) and choose Open in Safari or Open in Chrome, then tap the button again."
      : "On a computer, LinkedIn cannot receive shared text. Open this link on your phone, or use Post to LinkedIn in Telegram.");
  }
  document.getElementById("share").addEventListener("click", async () => {
    if (!navigator.share) { show(note.textContent || "Open this page in Safari or Chrome on your phone."); return; }
    try {
      await navigator.share({ text });
    } catch (error) {
      if (error.name !== "AbortError") show("The share menu did not open. Open this page in Safari or Chrome, then try again.");
    }
  });
})();
</script>
</body>
</html>
"""
