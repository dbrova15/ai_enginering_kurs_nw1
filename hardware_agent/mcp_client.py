"""Клієнт локального MCP через stdio з перевіркою результату."""

import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from pydantic import ValidationError

from hardware_agent.corpus import Profile
from hardware_agent.limits import ContractFailure
from hardware_agent.tools.contracts import MetadataArgs, MetadataResult
from hardware_rag.config import ROOT


class MetadataClient:
    """Передає точний запит до окремого процесу MCP."""

    def __init__(self, profile: Profile):
        """Прив'язує клієнт до дозволеного профілю без передавання ключів."""
        self.profile = profile

    async def raw(self, arguments: dict) -> dict:
        """Відкриває SDK-сесію, викликає інструмент і закриває дочірній процес."""
        parameters = StdioServerParameters(command=sys.executable,
                                           args=["-m", "hardware_agent.mcp_server", self.profile.id],
                                           cwd=ROOT, env={"PYTHONIOENCODING": "utf-8"})
        async with stdio_client(parameters) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                response = await session.call_tool("get_source_metadata", arguments)
        if response.isError or response.structuredContent is None:
            raise ContractFailure("mcp_protocol_error")
        return response.structuredContent

    async def get(self, args: MetadataArgs) -> MetadataResult:
        """Валідує тип, статус і точну відповідність картки каталогу."""
        raw = await self.raw(args.model_dump())
        try:
            result = MetadataResult.model_validate(raw)
        except ValidationError:
            raise ContractFailure("invalid_tool_result") from None
        if result.card is not None and result.card != self.profile.cards.get(args.source_id):
            raise ContractFailure("invalid_tool_result")
        return result
