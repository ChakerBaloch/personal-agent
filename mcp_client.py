
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


class MCPClient:

    def __init__(self, server_name: str):
        config_path = Path(__file__).parent / "mcp.json"

        with config_path.open() as file:
            config = json.load(file)

        self.url = config["servers"][server_name]["url"]

    @asynccontextmanager
    async def session(self):
        async with streamable_http_client(self.url) as (reader, writer, _):
            async with ClientSession(
                reader, writer, read_timeout_seconds=timedelta(seconds=30)
            ) as session:
                await session.initialize()
                yield session

    async def list_tools(self):
        """Discover available tools from the MCP server."""
        async with self.session() as session:
            return (await session.list_tools()).tools

    async def call_tool(self, tool_name: str, arguments: dict):
        """Execute a tool on the remote MCP server."""
        async with self.session() as session:
            result = await session.call_tool(tool_name, arguments=arguments)

        if result.isError:
            raise RuntimeError(str(result.content))
        return result


async def main():

    client = MCPClient("microsoft-learn")

    # Search official LinkedIn API documentation.
    result = await client.call_tool(
        "microsoft_docs_search",
        {
            "query": (
                "LinkedIn API OAuth 2.0 authentication "
                "Share on LinkedIn publish personal profile "
                "w_member_social"
            )
        }
    )

    print("\nSearch results:\n")

    for content in result.content:
        if content.type == "text":
            print(content.text)


if __name__ == "__main__":
    asyncio.run(main())
