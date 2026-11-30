"""See what people are posting on LinkedIn about a topic.

LinkedIn's API does not let personal apps read other members' posts, so this searches
public LinkedIn posts and articles that are indexed on the web (through Tavily), then
has Gemini write a structured digest. Every link in the reply comes from the search
results, not from the model.
"""
import argparse
import asyncio
import os
import re
import sys
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv

from agent import AgentError, ResearchAgent, describe_error, open_agent


TAVILY_URL = "https://api.tavily.com/search"
TIME_RANGES = ("day", "week", "month", "year")
DEFAULT_TIME_RANGE = "month"
MAX_RESULTS = 10
# Public post and article pages. Profiles, jobs and company pages are left out.
POST_PATH = re.compile(r"https://([a-z]{2,3}\.)?linkedin\.com/(posts|pulse|feed/update|newsletters)/")

# The structured prompt. Edit the sections here to change what the digest contains.
SCAN_INSTRUCTION = """\
You analyze public LinkedIn posts for a professional who wants to understand the \
conversation on a topic and then write their own post about it.

Work only from the numbered sources provided. Never invent authors, quotes, job \
titles, dates, or engagement numbers. If a detail is not in a source, leave it out. \
Write plain text for a chat app: no Markdown, no tables, no bold. Use the section \
headings exactly as given, and cite sources by number like [3].\
"""

SCAN_PROMPT = """\
Topic: {topic}
Time window: past {time_range}

Sources ({count} public LinkedIn posts and articles from a web search):
{sources}

Write the digest in this structure:

SNAPSHOT
2 to 3 sentences on what people are saying about the topic right now.

NOTABLE POSTS
Up to 6 of the most substantive sources. For each, one line:
[n] Author (role, only if the source states it) - the main point in one sentence.

THEMES
3 to 5 recurring themes, one line each, with the sources that show them.

DEBATES
Where posters disagree or push back. Write "None found" if they do not.

ANGLES FOR YOUR POST
3 angles that are missing or underexplored in these posts, one line each, \
so the reader can add something new.

If fewer than 3 sources are relevant to the topic, say so in SNAPSHOT and keep \
the other sections short.\
"""


class ScanError(RuntimeError):
    pass


@dataclass(frozen=True)
class Source:
    title: str
    url: str
    excerpt: str
    published: str | None


async def search_linkedin(
    client: httpx.AsyncClient, api_key: str, topic: str, time_range: str = DEFAULT_TIME_RANGE
) -> list[Source]:
    try:
        response = await client.post(
            TAVILY_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "query": f"{topic} LinkedIn posts",
                "search_depth": "advanced",
                "include_domains": ["linkedin.com"],
                "time_range": time_range,
                "max_results": MAX_RESULTS,
            },
        )
    except httpx.RequestError:
        raise ScanError("The web search timed out or lost its connection.") from None
    if response.status_code in (401, 403):
        raise ScanError("Tavily rejected the API key. Check TAVILY_API_KEY.")
    if response.status_code in (429, 432, 433):
        raise ScanError("The Tavily search limit was reached. Try again later or check your Tavily plan.")
    if response.is_error:
        raise ScanError(f"Tavily search returned HTTP {response.status_code}.")

    sources = []
    seen = set()
    for item in response.json().get("results", []):
        url = (item.get("url") or "").split("?", 1)[0]
        if not POST_PATH.match(url) or url in seen:
            continue
        seen.add(url)
        sources.append(Source(
            title=(item.get("title") or "").strip(),
            url=url,
            excerpt=" ".join((item.get("content") or "").split())[:900],
            published=item.get("published_date"),
        ))
    return sources


def build_prompt(topic: str, time_range: str, sources: list[Source]) -> str:
    listed = "\n\n".join(
        f"[{n}] {source.title}\nURL: {source.url}"
        + (f"\nPublished: {source.published}" if source.published else "")
        + f"\nExcerpt: {source.excerpt}"
        for n, source in enumerate(sources, 1)
    )
    return SCAN_PROMPT.format(topic=topic, time_range=time_range, count=len(sources), sources=listed)


def parse_request(text: str) -> tuple[str, str]:
    """Read 'week: topic' or 'topic' into (topic, time range)."""
    window, separator, rest = text.partition(":")
    if separator and window.strip().lower() in TIME_RANGES:
        return rest.strip(), window.strip().lower()
    return text.strip(), DEFAULT_TIME_RANGE


async def scan_linkedin(agent: ResearchAgent, topic: str, time_range: str = DEFAULT_TIME_RANGE) -> str:
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        raise ScanError("LinkedIn scanning needs TAVILY_API_KEY. Get a free key at https://app.tavily.com.")
    if not topic:
        raise ScanError("Add a topic, for example: /linkedin AI agents in healthcare")

    async with httpx.AsyncClient(timeout=30) as client:
        sources = await search_linkedin(client, api_key, topic, time_range)
    if not sources:
        return (
            f"No public LinkedIn posts about \"{topic}\" turned up for the past {time_range}. "
            "Try a broader topic or a longer window, for example: /linkedin year: " + topic
        )

    digest = await agent.generate(
        build_prompt(topic, time_range, sources),
        {"system_instruction": SCAN_INSTRUCTION},
    )
    links = "\n".join(f"[{n}] {source.url}" for n, source in enumerate(sources, 1))
    return f"LinkedIn: {topic} (past {time_range})\n\n{digest.text}\n\nSOURCES\n{links}"


async def main(args: argparse.Namespace) -> None:
    load_dotenv()
    async with open_agent() as agent:
        print(await scan_linkedin(agent, " ".join(args.topic), args.window))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Summarize public LinkedIn posts about a topic.")
    parser.add_argument("topic", nargs="+", help="Topic to scan, for example: AI agents in healthcare")
    parser.add_argument("--window", choices=TIME_RANGES, default=DEFAULT_TIME_RANGE)
    try:
        asyncio.run(main(parser.parse_args()))
    except KeyboardInterrupt:
        sys.exit(130)
    except (ScanError, AgentError) as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(describe_error(error))
