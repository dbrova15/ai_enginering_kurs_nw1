"""Збирає нативні tool calls із потоку Chat Completions Ollama."""

from dataclasses import dataclass, field
from time import monotonic

from openai.types.chat import ChatCompletion, ChatCompletionChunk


@dataclass
class ToolFragments:
    """Частини одного нативного виклику з одного індексу потоку."""

    identity: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)


class StreamingReply:
    """Відновлює повну відповідь без вимоги SDK про strict tool schemas."""

    def __init__(self, model: str, started: float):
        """Починає вимірювання TTFT від моменту створення HTTP-запиту."""
        self.model, self.started = model, started
        self.ttft_ms = None
        self.finish_reason = None
        self.usage = None
        self.content: list[str] = []
        self.refusal: list[str] = []
        self.tools: dict[int, ToolFragments] = {}

    def add(self, chunk: ChatCompletionChunk) -> None:
        """Зберігає текст, usage і частини інструментів, ігноруючи службові чанки."""
        if chunk.model:
            self.model = chunk.model
        if chunk.usage is not None:
            self.usage = chunk.usage
        for choice in chunk.choices:
            if choice.index != 0:
                continue
            delta = choice.delta
            if choice.finish_reason is not None:
                self.finish_reason = choice.finish_reason
            if delta.content:
                self.content.append(delta.content)
                self._first_token()
            if delta.refusal:
                self.refusal.append(delta.refusal)
                self._first_token()
            for call in delta.tool_calls or []:
                tool = self.tools.setdefault(call.index, ToolFragments())
                if call.id:
                    tool.identity = call.id
                if call.function is None:
                    continue
                if call.function.name:
                    tool.name = call.function.name
                if call.function.arguments:
                    tool.arguments.append(call.function.arguments)
                    self._first_token()

    def _first_token(self) -> None:
        """Фіксує перший видимий фрагмент змісту або аргументів інструмента."""
        if self.ttft_ms is None:
            self.ttft_ms = (monotonic() - self.started) * 1000

    def finish(self) -> ChatCompletion:
        """Перетворює зібрані дані на той самий тип, що й звичайний Chat Completions."""
        tools = [{"id": tool.identity, "type": "function",
                  "function": {"name": tool.name, "arguments": "".join(tool.arguments)}}
                 for _, tool in sorted(self.tools.items())]
        message = {"role": "assistant", "content": "".join(self.content) or None,
                   "refusal": "".join(self.refusal) or None, "tool_calls": tools or None}
        choices = [] if self.finish_reason is None else [
            {"index": 0, "finish_reason": self.finish_reason, "message": message},
        ]
        return ChatCompletion.model_validate({"id": "local-stream", "created": 0, "object": "chat.completion",
                                               "model": self.model, "choices": choices, "usage": self.usage})
