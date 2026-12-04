"""Локальна read-only MCP-картотека дозволеного профілю."""

import argparse
import asyncio
import re

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import ValidationError

from hardware_agent.tools.contracts import MetadataArgs, MetadataResult, SourceCard
from hardware_rag.artifacts import read_json
from hardware_rag.config import ROOT

TOOL = "get_source_metadata"


def create_server(profile_id: str) -> Server:
    """Відкриває фіксований каталог, а не шлях, переданий інструменту."""
    if not re.fullmatch(r"[0-9a-f]{64}", profile_id):
        raise ValueError("Некоректний профіль MCP")
    envelope = read_json(ROOT / ".rag/hw3" / profile_id / "catalog.json")
    if envelope["profile_id"] != profile_id:
        raise ValueError("Каталог належить іншому профілю")
    cards = {key: SourceCard.model_validate(data) for key, data in envelope["cards"].items()}
    if any(key != card.source_id for key, card in cards.items()):
        raise ValueError("Ключ каталогу не збігається з карткою")
    descriptions = read_json(ROOT / "prompts/hw3/v1/tools.json")
    schemas = read_json(ROOT / "prompts/hw3/v1/schemas.json")
    server = Server("hardware-research-catalog")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        """Оголошує одну вузьку read-only операцію та її вихідну схему."""
        return [types.Tool(name=TOOL, description=descriptions[TOOL], inputSchema=schemas[TOOL],
                           outputSchema=MetadataResult.model_json_schema(),
                           annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False))]

    @server.call_tool(validate_input=False)
    async def get_tool(name: str, arguments: dict) -> types.CallToolResult:
        """Самостійно перевіряє аргументи й повертає лише дозволену картку."""
        try:
            if name != TOOL:
                raise ValueError("unknown_tool")
            args = MetadataArgs.model_validate(arguments)
            card = cards.get(args.source_id)
            result = MetadataResult(status="ok" if card else "access_denied", card=card)
        except (ValidationError, ValueError):
            result = MetadataResult(status="invalid_arguments")
        return types.CallToolResult(content=[], structuredContent=result.model_dump())

    return server


async def run(profile_id: str) -> None:
    """Запускає протокольний цикл без стороннього виводу в stdout."""
    server = create_server(profile_id)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    """Приймає ID підготовленого профілю від оператора або локального клієнта."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile_id")
    asyncio.run(run(parser.parse_args().profile_id))


if __name__ == "__main__":
    main()
