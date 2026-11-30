"""Find the week's most interesting AI and technology research and draft a LinkedIn post.

Step 1 asks Gemini, with Google Search, for recent research and keeps the web sources
that Google returned. Step 2 picks one finding and writes the post. The link in the post
is always one of the Google sources, never a URL the model typed.
"""
import argparse
import asyncio
import datetime
import json
import re
import sys
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv

from agent import AgentError, ResearchAgent, describe_error, open_agent


SOURCE_PREFIX = "Source: "
MAX_POST_CHARS = 2800  # LinkedIn allows 3,000 characters, including the source line.

FIND_PROMPT = """\
Today is {today}. Search the web for the most interesting AI and technology research \
published between {since} and {today}.{focus}

Prefer primary sources: arXiv and other papers, peer-reviewed journals, and official \
announcements from research labs and universities. Skip product marketing, funding \
news, and opinion pieces.

List up to 5 findings. For each give the title, who published it, the publication \
date, a two-sentence summary of what is new, and one sentence on why it matters to \
working professionals. Only include findings published in that date range.\
"""

PICK_INSTRUCTION = """\
You are a ghostwriter for a technology professional who shares notable AI and \
technology research on LinkedIn. You write clearly for a professional audience, \
explain research in plain language, and never overstate results. Use only facts \
from the material provided: never invent numbers, quotes, names, or claims.\
"""

POST_RULES = """\
Post rules:
- First line is a hook of at most 15 words that makes a professional want to read on.
- Then 2 to 3 short paragraphs: what the researchers did and found, in plain language, \
and why it matters in practice.
- Say who published the research. The author is sharing it, not claiming it.
- End with one question that invites discussion, then 3 relevant hashtags.
- Plain text only: no Markdown, no bold, at most 2 emoji, no links (the link is added separately).
- Between 600 and 1,300 characters.\
"""

PICK_PROMPT = """\
Research findings from a web search (citation numbers refer to the sources list):
{findings}

Sources:
{sources}

Choose the single most interesting finding for a LinkedIn audience, preferring one \
whose source is the research itself (a paper or the lab's own page) over news coverage. \
Then write the LinkedIn post about it.

{rules}

Return JSON with:
- "source": the number of the source that best represents the chosen research
- "title": the research title
- "post": the post text\
"""

REVISE_PROMPT = """\
Here is a LinkedIn post draft:

{draft}

Rewrite it to follow this feedback: {feedback}

Keep the facts from the draft and do not add new ones. Where the feedback asks for a \
different length, tone, or structure, the feedback overrides the post rules below.

{rules}

Return JSON with "post": the revised post text.\
"""


PICK_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "source": {"type": "INTEGER"},
        "title": {"type": "STRING"},
        "post": {"type": "STRING"},
    },
    "required": ["source", "title", "post"],
}
REVISE_SCHEMA = {"type": "OBJECT", "properties": {"post": {"type": "STRING"}}, "required": ["post"]}


@dataclass(frozen=True)
class WebSource:
    title: str
    url: str


@dataclass(frozen=True)
class Draft:
    title: str
    url: str
    post: str

    @property
    def text(self) -> str:
        return f"{self.post}\n\n{SOURCE_PREFIX}{self.url}"


def cite(text: str, supports) -> str:
    """Insert [n] citation markers into the text where Google says each source supports it."""
    data = text.encode("utf-8")  # Segment offsets are byte positions.
    inserts = {}
    for support in supports or []:
        end = support.segment.end_index if support.segment else None
        if end is None or not support.grounding_chunk_indices:
            continue
        inserts[end] = "".join(f"[{i + 1}]" for i in sorted(set(support.grounding_chunk_indices)))
    for end in sorted(inserts, reverse=True):
        data = data[:end] + inserts[end].encode() + data[end:]
    return data.decode("utf-8", errors="ignore")


async def resolve(client: httpx.AsyncClient, url: str) -> str:
    """Google returns redirect links. Follow one hop to get the real page address."""
    try:
        response = await client.head(url)
        location = response.headers.get("location", "")
        return location if location.startswith("https://") else url
    except httpx.HTTPError:
        return url


def parse_json(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    try:
        data = json.loads(match.group(0) if match else text)
    except ValueError:
        raise AgentError("Gemini returned a draft that could not be read. Try again.") from None
    if not isinstance(data, dict):
        raise AgentError("Gemini returned a draft that could not be read. Try again.")
    return data


def clean_post(post) -> str:
    if not isinstance(post, str) or not post.strip():
        raise AgentError("Gemini returned an empty post. Try again.")
    post = post.strip().replace("**", "")
    return post[:MAX_POST_CHARS].rstrip()


async def find_research(agent: ResearchAgent, focus: str = "") -> tuple[str, list[WebSource]]:
    today = datetime.date.today()
    prompt = FIND_PROMPT.format(
        today=today.isoformat(),
        since=(today - datetime.timedelta(days=7)).isoformat(),
        focus=f" Focus on: {focus}." if focus else "",
    )
    result = await agent.generate(prompt, {"tools": [{"google_search": {}}]})
    metadata = result.response.candidates[0].grounding_metadata if result.response else None
    chunks = [chunk.web for chunk in (metadata.grounding_chunks or []) if chunk.web] if metadata else []
    if not chunks:
        raise AgentError("The web search returned no sources. Try again in a moment.")

    async with httpx.AsyncClient(timeout=10) as client:
        urls = await asyncio.gather(*(resolve(client, chunk.uri) for chunk in chunks))
    sources = [WebSource(chunk.title or "", url) for chunk, url in zip(chunks, urls)]
    return cite(result.text, metadata.grounding_supports), sources


async def draft_weekly_post(agent: ResearchAgent, focus: str = "") -> Draft:
    findings, sources = await find_research(agent, focus)
    listed = "\n".join(f"[{n}] {source.title} - {source.url}" for n, source in enumerate(sources, 1))
    result = await agent.generate(
        PICK_PROMPT.format(findings=findings, sources=listed, rules=POST_RULES),
        {"system_instruction": PICK_INSTRUCTION, "response_mime_type": "application/json", "response_schema": PICK_SCHEMA},
    )
    data = parse_json(result.text)
    number = data.get("source")
    if isinstance(number, str) and number.strip().strip("[]").isdecimal():
        number = int(number.strip().strip("[]"))
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= len(sources):
        raise AgentError("Gemini did not choose one of the search sources. Try again.")
    return Draft(str(data.get("title") or "").strip(), sources[number - 1].url, clean_post(data.get("post")))


def split_draft(text: str) -> tuple[str, str]:
    """Split draft message text into (post, source URL)."""
    post, separator, url = text.rpartition(f"\n\n{SOURCE_PREFIX}")
    if not separator or not url.strip().startswith("https://"):
        raise AgentError("That message is not a draft from /weekly.")
    return post.strip(), url.strip()


async def revise_post(agent: ResearchAgent, draft_text: str, feedback: str) -> Draft:
    post, url = split_draft(draft_text)
    result = await agent.generate(
        REVISE_PROMPT.format(draft=post, feedback=feedback, rules=POST_RULES),
        {"system_instruction": PICK_INSTRUCTION, "response_mime_type": "application/json", "response_schema": REVISE_SCHEMA},
    )
    return Draft("", url, clean_post(parse_json(result.text).get("post")))


async def main(args: argparse.Namespace) -> None:
    load_dotenv()
    async with open_agent() as agent:
        draft = await draft_weekly_post(agent, " ".join(args.focus))
        print(f"Research: {draft.title}\n\n{draft.text}\n\n({len(draft.text)} characters)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Draft a LinkedIn post about this week's AI research.")
    parser.add_argument("focus", nargs="*", help="Optional focus, for example: robotics")
    try:
        asyncio.run(main(parser.parse_args()))
    except KeyboardInterrupt:
        sys.exit(130)
    except AgentError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(describe_error(error))
