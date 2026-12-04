"""Ввід і відображення окремого підтвердження в інтерактивному CLI."""

import asyncio
import os
import sys

from hardware_agent.tools.contracts import FeedbackArgs
from hardware_rag.artifacts import canonical_json


async def confirm(args: FeedbackArgs, timeout: float) -> bool:
    """Показує точні параметри й чекає окреме «так» у живому терміналі."""
    print(f"Підтвердити запис відгуку {canonical_json(args.model_dump(exclude_none=True))}?", flush=True)
    if not sys.stdin.isatty():
        return False
    print("Введіть «так» для запису: ", end="", flush=True)
    value = await (_windows_line() if os.name == "nt" else _unix_line())
    return value.strip().casefold() == "так"


async def _windows_line() -> str:
    """Читає рядок з консолі Windows без фонового input після таймауту."""
    import msvcrt

    entered = []
    while True:
        if not msvcrt.kbhit():
            await asyncio.sleep(0.025)
            continue
        character = msvcrt.getwch()
        if character in {"\r", "\n"}:
            print()
            return "".join(entered)
        if character in {"\x03", "\x1a", "\x1b"}:
            print()
            return ""
        if character in {"\x00", "\xe0"}:
            msvcrt.getwch()
        elif character == "\b" and entered:
            entered.pop()
            print("\b \b", end="", flush=True)
        elif character.isprintable() and len(entered) < 12:
            entered.append(character)
            print(character, end="", flush=True)


async def _unix_line() -> str:
    """Очікує tty-рядок через event loop та прибирає reader при скасуванні."""
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    descriptor = sys.stdin.fileno()

    def receive() -> None:
        """Зчитує готовий рядок у canonical terminal mode один раз."""
        if not ready.done():
            ready.set_result(sys.stdin.readline())

    loop.add_reader(descriptor, receive)
    try:
        return await ready
    finally:
        loop.remove_reader(descriptor)
