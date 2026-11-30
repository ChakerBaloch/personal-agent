import argparse
import asyncio
import os
import re
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types

from mcp_client import MCPClient


FLASH_MODEL = re.compile(r"gemini-(\d+(?:\.\d+)*)-flash(-lite)?(-preview(?:-[\d-]+)?)?")
PREFERRED_FLASH_MODEL = "gemini-3.6-flash"
# Each Flash model has its own quota, so more candidates survive a quota or overload error.
MAX_CANDIDATES = 6
RETRYABLE_STATUS = (500, 502, 503, 504)
FALLBACK_STATUS = (404, 429, *RETRYABLE_STATUS)
SYSTEM_INSTRUCTION = (
    "You are a personal technical research agent. "
    "Use Microsoft Learn tools for questions about Microsoft technologies and APIs. "
    "Provide accurate answers and original source links. Never invent information."
)
VERIFY_PROMPT = (
    "Call microsoft_docs_search with the query 'Azure Blob Storage introduction'. "
    "Using the search result, give a one-sentence definition and include the Microsoft Learn URL."
)


class AgentError(RuntimeError):
    pass


@dataclass(frozen=True)
class ResearchAnswer:
    text: str
    model: str
    tools_used: frozenset[str]
    response: types.GenerateContentResponse | None = None


def flash_model_candidates(names: list[str]) -> list[str]:
    ranked = []
    for name in names:
        match = FLASH_MODEL.fullmatch(name)
        if match:
            version, lite, preview = match.groups()
            rank = (
                name == PREFERRED_FLASH_MODEL,
                preview is None,
                tuple(map(int, version.split("."))),
                lite is None,
            )
            ranked.append((rank, name))
    return [name for _, name in sorted(ranked, reverse=True)]


def successful_tools(response: types.GenerateContentResponse) -> frozenset[str]:
    return frozenset(
        part.function_response.name
        for content in response.automatic_function_calling_history or []
        for part in content.parts or []
        if part.function_response
        and part.function_response.name
        and "result" in (part.function_response.response or {})
    )


def describe_error(error: Exception) -> str:
    if isinstance(error, AgentError):
        return str(error)
    if isinstance(error, errors.APIError):
        return f"Gemini returned HTTP {error.code} {error.status or ''}".strip()
    if isinstance(error, httpx.HTTPStatusError):
        return f"{error.request.url.host} returned HTTP {error.response.status_code}"
    if isinstance(error, ExceptionGroup):
        return " | ".join(describe_error(child) for child in error.exceptions)
    return f"{type(error).__name__} while contacting Gemini or Microsoft Learn"


class ResearchAgent:
    def __init__(self, gemini, model: str | None = None):
        self.gemini = gemini
        self.mcp = MCPClient("microsoft-learn")
        self.model = model
        self.candidates: list[str] | None = None

    async def list_models(self) -> list[str]:
        models = await self.gemini.models.list()
        return [
            model.name.removeprefix("models/")
            async for model in models
            if model.name and "generateContent" in (model.supported_actions or [])
        ]

    async def answer(self, question: str) -> ResearchAnswer:
        async with self.mcp.session() as session:
            # A dict keeps the Gemini SDK from trying to deepcopy the live MCP session.
            config: types.GenerateContentConfigDict = {
                "tools": [session],
                "system_instruction": SYSTEM_INSTRUCTION,
                "automatic_function_calling": {"maximum_remote_calls": 6},
            }
            return await self.generate(question, config)

    async def generate(self, contents, config: types.GenerateContentConfigDict) -> ResearchAnswer:
        """Generate with the first candidate model that is available and within quota."""
        if self.candidates is None:
            self.candidates = (
                [self.model]
                if self.model
                else flash_model_candidates(await self.list_models())[:MAX_CANDIDATES]
            )
        if not self.candidates:
            raise AgentError("No general-purpose Gemini Flash model found. Use --list-models and set GEMINI_MODEL.")

        attempts = []
        for model in self.candidates:
            try:
                response = await self.gemini.models.generate_content(
                    model=model, contents=contents, config=config
                )
            except errors.APIError as error:
                attempts.append(f"{model} returned HTTP {error.code} {error.status or ''}".strip())
                if error.code not in FALLBACK_STATUS:
                    break
                continue

            answer = (response.text or "").strip()
            if not answer:
                raise AgentError(f"{model} returned no text answer.")
            self.candidates = [model, *(name for name in self.candidates if name != model)]
            return ResearchAnswer(answer, model, successful_tools(response), response)

        raise AgentError("Gemini generation failed. " + ", ".join(attempts))


@asynccontextmanager
async def open_agent():
    load_dotenv()
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise AgentError("Set GEMINI_API_KEY in .env.")

    options = types.HttpOptions(
        timeout=30_000,
        retry_options=types.HttpRetryOptions(attempts=2, http_status_codes=list(RETRYABLE_STATUS)),
    )
    async with genai.Client(api_key=api_key, vertexai=False, http_options=options).aio as gemini:
        yield ResearchAgent(gemini, os.getenv("GEMINI_MODEL", "").strip() or None)


async def ask_agent(question: str) -> str:
    async with open_agent() as agent:
        return (await agent.answer(question)).text


async def main(args: argparse.Namespace) -> None:
    async with open_agent() as agent:
        if args.list_models:
            for name in await agent.list_models():
                print(name)
            return
        if args.verify_mcp:
            result = await agent.answer(VERIFY_PROMPT)
            if "microsoft_docs_search" not in result.tools_used:
                raise AgentError(f"{result.model} did not complete a Microsoft Learn search.")
            if "https://learn.microsoft.com/" not in result.text:
                raise AgentError(f"{result.model} completed the search but omitted the Microsoft Learn URL.")
            print(f"Verified {result.model} with microsoft_docs_search.\n\n{result.text}")
            return

        print("Personal Intelligence Agent")
        print("Type 'exit' to quit.\n")
        while True:
            try:
                question = input("You: ").strip()
            except EOFError:
                return
            if question.lower() == "exit":
                return
            if question:
                try:
                    result = await agent.answer(question)
                    print(f"\nAgent: {result.text}\n")
                except Exception as error:
                    print(f"\nError: {describe_error(error)}\n", file=sys.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Research with Gemini and Microsoft Learn.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list-models", action="store_true", help="List available Gemini generation models.")
    mode.add_argument("--verify-mcp", action="store_true", help="Verify a live Gemini tool call to Microsoft Learn.")
    try:
        asyncio.run(main(parser.parse_args()))
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        sys.exit(describe_error(error))
