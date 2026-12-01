"""Find the week's most interesting AI and technology research and draft a LinkedIn post.

1. Find: Gemini searches Google for recent research, favoring work developers can act on.
2. Pick: Gemini chooses one finding from the sources Google returned.
3. Read: Gemini reads the chosen page and writes a fact sheet of specifics.
4. Write: Gemini writes the post from the fact sheet, following the editorial playbook
   (LINKEDIN_EDITORIAL_PLAYBOOK.md), which is its standing instruction for every draft.
5. Fact-check: every claim is checked against the fact sheet and fixed or removed.
6. Style check: the post is scanned for AI cliches and format problems, and rewritten once if needed.

The link in the post is always one of the Google sources, never a URL the model typed.
"""
import argparse
import asyncio
import datetime
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
from dotenv import load_dotenv

from agent import AgentError, ResearchAgent, describe_error, open_agent


SOURCE_PREFIX = "Read the paper → "
OLD_SOURCE_PREFIXES = ("Source: ",)
MAX_POST_CHARS = 2800  # LinkedIn allows 3,000 characters, including the source line.
PLAYBOOK_PATH = Path(__file__).with_name("LINKEDIN_EDITORIAL_PLAYBOOK.md")

FIND_PROMPT = """\
Today is {today}. Search the web for the most interesting AI and technology research \
published between {since} and {today}.{focus}

Favor research a software developer or ML engineer can act on or learn from: new models \
or techniques with released code or weights, benchmarks and evaluations, developer tools, \
AI agents and coding, systems and efficiency results, and security findings.

Prefer primary sources: arXiv and other papers, and official research pages from labs \
and universities. Skip product marketing, funding news, and opinion pieces.

List up to 6 findings. For each give the title, who published it, the publication date, \
what is new in two sentences, the most concrete result (a number if there is one), and \
whether code, weights, or a demo is available. Only include findings published in that \
date range.\
"""

PICK_PROMPT = """\
Research findings from a web search (citation numbers refer to the sources list):
{findings}

Sources:
{sources}

Choose the single best finding for a LinkedIn post aimed at developers and technical \
professionals. Rank by, in order:
1. Concrete, measurable results (numbers, benchmarks, before and after).
2. Practical relevance to developers: something they can use, try, or should know.
3. Surprise: it changes what people assume is possible or how things are done.
4. A primary source (the paper or the lab's own page) rather than news coverage.

Return JSON with "source" (the number of the source that best represents the research), \
"title" (the research title), and "reason" (one sentence on why it was chosen).\
"""

READ_PROMPT = """\
Read {url} and write a fact sheet about the research "{title}" for a writer who will \
explain it to developers. Use only facts stated on the page. Write "not stated" for \
anything the page does not say.

PUBLISHER: who did the research (lab, university, or authors).
SOURCE TYPE: preprint, peer-reviewed paper, official lab page, or other; and the date.
PROBLEM: what was hard or unsolved before, and why it matters, in plain words.
EXISTING APPROACH: how it was done before and its weakness.
METHOD: what is new and the mechanism that makes it work, in plain words, 2 to 4 sentences.
RESULTS: the 3 to 5 most concrete results. For each give the metric and units, the \
benchmark or task, the model or version, the baseline it is compared to, and the \
conditions. Say whether results are reported by the authors or independently replicated, \
and whether they come from simulation or real deployment.
AVAILABILITY: whether code, weights, a dataset, a demo, or an API is released, with names.
LIMITATIONS: caveats, assumptions, open questions, or conditions the results depend on.
FOR DEVELOPERS: who could use this and how, based on the page.\
"""

PIPELINE_NOTE = """\


## How this pipeline applies the playbook

The pipeline does the research, keeps the verified source link, sends the draft to the \
author on Telegram for approval, and publishes only what the author approves. It cannot \
render images, so do not describe or promise a visual. The source link is added after the \
post, so do not include URLs. Return only the JSON each request asks for; the playbook's \
structured output contract is handled by the pipeline. The fact sheet is the only \
evidence: do not add facts from memory.\
"""


def load_playbook() -> str:
    try:
        return PLAYBOOK_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        raise SystemExit(f"Missing {PLAYBOOK_PATH.name}. The post writer needs the editorial playbook.") from None


WRITER_INSTRUCTION = load_playbook() + PIPELINE_NOTE

POST_GUIDE = """\
Follow the editorial playbook. In short:

Pick one central takeaway and one useful engineering insight. Consider three distinct \
angles and use the strongest accurate one. Do not just paraphrase the abstract.

Opening: the first two lines state a concrete problem, finding, contrast, or question \
that makes sense on its own, and name the subject early. Specific, never hyped.

Choose a structure that fits the story. A reliable default: hook, context (stakes and \
the existing limitation), mechanism in plain language with a concrete example, the \
strongest result with its scope and conditions, a practical implication or trade-off or \
open question, and a useful takeaway. Vary openings and endings from post to post.

Explain in three layers: intuition in ordinary words, the mechanism, and why it matters \
and under what conditions. Define unfamiliar terms at first use and expand uncommon \
acronyms. An analogy is optional and only if it maps accurately to the mechanism.

CLARITY:
- Name every model, tool, benchmark, and organization in full at first mention, with \
its owner.
- Every number says what it measures, the baseline, and the conditions.
- Attribute results to who reported them. Keep qualifications such as preprint, \
simulation only, or author-reported. Label your own deductions as interpretation.

STYLE:
- 150 to 250 words, about 900 to 1,800 characters. Short paragraphs of 1 to 3 \
sentences with a blank line between them.
- Bullets only for 2 to 4 genuinely parallel items. No Markdown, no bold, no headings, \
no em dashes, at most 1 emoji, no links (the link is added separately).
- 0 to 3 relevant hashtags at the end, or none.
- No calls to like, comment, follow, or share. End with a question only if it invites \
real technical discussion.
- Never use: delve, game-changer, revolutionize, groundbreaking, unleash, harness, \
leverage, landscape, realm, tapestry, paradigm shift, cutting-edge, in today's, \
fast-paced, ever-evolving, it's not just, buckle up, let that sink in, here's the thing, \
mind-blowing, supercharge, seamless, elevate, embark, testament, pivotal, "the future of", \
"this changes the game", "the future is here", "nobody is talking about this".
- Do not claim the author did, tested, or used the research. No invented anecdotes.\
"""

WRITE_PROMPT = """\
Research: {title}
Chosen because: {reason}

Fact sheet:
{facts}

Write the LinkedIn post.

{guide}

Return JSON with "post": the post text.\
"""

REVISE_PROMPT = """\
Here is a LinkedIn post draft:

{draft}

Rewrite it to follow this feedback: {feedback}

Keep the facts from the draft and do not add new ones. Where the feedback asks for a \
different length, tone, or structure, the feedback overrides the guide below. Feedback \
never overrides factual accuracy or the qualifications on a result.

{guide}

Return JSON with "post": the revised post text.\
"""

CHECK_PROMPT = """\
Fact sheet:
{facts}

LinkedIn post:
{post}

Check every claim in the post against the fact sheet: each number, name, attribution, \
comparison, and statement about availability. Fix any claim that is wrong, misattributed, \
or unclear, and remove any claim the fact sheet does not support. Do not let the post \
make the evidence sound stronger than the fact sheet: keep conditions, baselines, and \
qualifications such as preprint, simulation, or author-reported. Make sure each model, \
tool, benchmark, and organization is named in full at first mention. Do not add new \
sentences, and never mention information that is missing or "not stated". Keep \
everything else, including the structure, length, and wording, as it is.

Return JSON with "post": the corrected post text.\
"""

PICK_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "source": {"type": "INTEGER"},
        "title": {"type": "STRING"},
        "reason": {"type": "STRING"},
    },
    "required": ["source", "title", "reason"],
}
POST_SCHEMA = {"type": "OBJECT", "properties": {"post": {"type": "STRING"}}, "required": ["post"]}

# Phrases that mark text as generic AI writing. The check rewrites a draft that uses them.
BANNED = [
    "delve", "game-changer", "game changer", "revolutioniz", "groundbreaking",
    "unleash", "harness", "leverag", "landscape", "realm", "tapestry", "paradigm shift",
    "cutting-edge", "cutting edge", "in today's", "fast-paced", "ever-evolving",
    "rapidly evolving", "it's not just", "isn't just", "buckle up", "let that sink in",
    "here's the thing", "mind-blowing", "supercharge", "seamless", "elevate", "embark",
    "testament", "pivotal", "the future of", "what if i told you",
    "changes the game", "the future is here", "nobody is talking about",
    "not stated", "not provided", "did not state", "fact sheet", "the findings",
]
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿]")


@dataclass(frozen=True)
class WebSource:
    title: str
    url: str


@dataclass(frozen=True)
class Draft:
    title: str
    url: str
    post: str
    reason: str = ""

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


def problems(post: str) -> list[str]:
    """Find cliches and format problems that make a post read as generic AI writing."""
    lower = post.lower()
    found = [f'remove the phrase "{phrase}"' for phrase in BANNED if phrase in lower]
    if "—" in post or "–" in post:
        found.append("replace em dashes and en dashes with periods or commas")
    if len(EMOJI.findall(post)) > 1:
        found.append("use at most 1 emoji")
    bullets = re.findall(r"^\s*[•\-*] ", post, re.MULTILINE)
    if len(bullets) > 4:
        found.append(f"use at most 4 bullets, only for parallel items (it has {len(bullets)})")
    hashtags = re.findall(r"(?<!\w)#\w+", post)
    if len(hashtags) > 3:
        found.append(f"use at most 3 hashtags (it has {len(hashtags)})")
    if len(post) > 2000:
        found.append(f"shorten to under 1,800 characters (it has {len(post)})")
    if len(post) < 700:
        found.append(f"add the mechanism and evidence to reach about 900 characters (it has {len(post)})")
    first_paragraph = post.split("\n\n", 1)[0]
    if len(first_paragraph.split()) > 35:
        found.append("cut the opening to one or two short sentences")
    return found


async def write_json_post(agent: ResearchAgent, prompt: str) -> str:
    result = await agent.generate(
        prompt,
        {"system_instruction": WRITER_INSTRUCTION, "response_mime_type": "application/json", "response_schema": POST_SCHEMA},
    )
    return clean_post(parse_json(result.text).get("post"))


async def fact_check(agent: ResearchAgent, post: str, facts: str) -> str:
    """Correct or remove claims the fact sheet does not support."""
    try:
        return await write_json_post(agent, CHECK_PROMPT.format(facts=facts, post=post))
    except AgentError:
        return post


def canonical_url(url: str) -> str:
    """Point arXiv links at the paper's main page, which gives LinkedIn a better preview."""
    match = re.match(r"https://arxiv\.org/(?:html|pdf)/(\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?/?$", url)
    return f"https://arxiv.org/abs/{match.group(1)}" if match else url


async def polish(agent: ResearchAgent, post: str) -> str:
    """Rewrite once if the post has cliches or format problems."""
    issues = problems(post)
    if not issues:
        return post
    revised = await write_json_post(agent, REVISE_PROMPT.format(
        draft=post, feedback="; ".join(issues), guide=POST_GUIDE,
    ))
    # Keep the rewrite only if it is an improvement.
    return revised if len(problems(revised)) < len(issues) else post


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


async def read_source(agent: ResearchAgent, url: str, title: str, findings: str) -> str:
    """Read the research page for specifics. Fall back to the search findings if it cannot be read."""
    try:
        result = await agent.generate(READ_PROMPT.format(url=url, title=title), {"tools": [{"url_context": {}}]})
    except AgentError:
        return findings
    metadata = result.response.candidates[0].url_context_metadata if result.response else None
    statuses = [str(item.url_retrieval_status) for item in (metadata.url_metadata or [])] if metadata else []
    if not any(status.endswith("SUCCESS") for status in statuses):
        return findings
    return result.text


async def draft_weekly_post(agent: ResearchAgent, focus: str = "") -> Draft:
    findings, sources = await find_research(agent, focus)
    listed = "\n".join(f"[{n}] {source.title} - {source.url}" for n, source in enumerate(sources, 1))
    pick = parse_json((await agent.generate(
        PICK_PROMPT.format(findings=findings, sources=listed),
        {"response_mime_type": "application/json", "response_schema": PICK_SCHEMA},
    )).text)

    number = pick.get("source")
    if isinstance(number, str) and number.strip().strip("[]").isdecimal():
        number = int(number.strip().strip("[]"))
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= len(sources):
        raise AgentError("Gemini did not choose one of the search sources. Try again.")
    url = canonical_url(sources[number - 1].url)
    title = str(pick.get("title") or "").strip()
    reason = str(pick.get("reason") or "").strip()

    facts = await read_source(agent, url, title, findings)
    post = await write_json_post(agent, WRITE_PROMPT.format(title=title, reason=reason, facts=facts, guide=POST_GUIDE))
    post = await fact_check(agent, post, facts)
    return Draft(title, url, await polish(agent, post), reason)


def split_draft(text: str) -> tuple[str, str]:
    """Split draft message text into (post, source URL)."""
    for prefix in (SOURCE_PREFIX, *OLD_SOURCE_PREFIXES):
        post, separator, url = text.rpartition(f"\n\n{prefix}")
        if separator:
            break
    if not separator or not url.strip().startswith("https://"):
        raise AgentError("That message is not a draft from /weekly.")
    return post.strip(), url.strip()


async def revise_post(agent: ResearchAgent, draft_text: str, feedback: str) -> Draft:
    post, url = split_draft(draft_text)
    revised = await write_json_post(agent, REVISE_PROMPT.format(draft=post, feedback=feedback, guide=POST_GUIDE))
    return Draft("", url, revised)


async def main(args: argparse.Namespace) -> None:
    load_dotenv()
    async with open_agent() as agent:
        draft = await draft_weekly_post(agent, " ".join(args.focus))
        print(f"Research: {draft.title}\nWhy: {draft.reason}\n\n{draft.text}\n\n({len(draft.post)} characters)")
        remaining = problems(draft.post)
        if remaining:
            print("Style check:", "; ".join(remaining))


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
