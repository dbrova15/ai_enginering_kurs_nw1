"""Керований процес для блокувального локального пошуку."""

import asyncio
from multiprocessing import get_context
from pathlib import Path
from time import sleep

from hardware_agent.corpus import load_profile
from hardware_agent.limits import ContractFailure
from hardware_agent.tools.contracts import SearchArgs

POLL_SECONDS = 0.01
SHUTDOWN_SECONDS = 0.2


def _serve(pipe, config_path: Path, evaluation: bool, simulated_delay: float, measured: bool) -> None:
    """Повертає вузькі докази та опційні виміри з дочірнього процесу."""
    try:
        from .retrieval import retrieval, search
        if simulated_delay:
            sleep(simulated_delay)
        profile = load_profile(config_path, evaluation=evaluation)
        with retrieval(profile) as retriever:
            while (payload := pipe.recv()) is not None:
                try:
                    result = search(profile, retriever, SearchArgs.model_validate(payload), measured=measured)
                    pipe.send(("ok", result.model_dump(exclude={"timings"} if not measured else None)))
                except ValueError:
                    pipe.send(("error", "retrieval_rejected"))
                except Exception:
                    pipe.send(("error", "tool_exception"))
    except (EOFError, BrokenPipeError):
        pass
    except Exception:
        try:
            pipe.send(("error", "retrieval_unavailable"))
        except (EOFError, BrokenPipeError, OSError):
            pass
    finally:
        pipe.close()


class SearchWorker:
    """Ліниво утримує один retrieval-процес і гарантує його збирання."""

    def __init__(self, config_path: Path, evaluation: bool = False, simulated_delay: float = 0, *, measured: bool = False):
        """Зберігає локальний профіль і стан увімкнення вимірювань."""
        self.config_path, self.evaluation = config_path, evaluation
        self.simulated_delay = simulated_delay
        self.measured = measured
        self.process = self.pipe = None
        self.reaped = 0

    def _start(self) -> None:
        """Створює spawn-процес із власними моделями та Qdrant-lock."""
        context = get_context("spawn")
        client, worker = context.Pipe()
        process = context.Process(target=_serve,
                                  args=(worker, self.config_path, self.evaluation, self.simulated_delay, self.measured),
                                  daemon=True)
        try:
            process.start()
        except BaseException:
            client.close()
            raise
        finally:
            worker.close()
        self.process, self.pipe = process, client

    async def request(self, args: SearchArgs) -> dict:
        """Очікує відповідь асинхронно і відкидає її при скасуванні."""
        try:
            if self.process is None:
                await self._start_async()
            self.pipe.send(args.model_dump())
            while not self.pipe.poll():
                if not self.process.is_alive():
                    raise ContractFailure("retrieval_unavailable")
                await asyncio.sleep(POLL_SECONDS)
            status, value = self.pipe.recv()
        except asyncio.CancelledError:
            await asyncio.to_thread(self.close, force=True)
            raise
        except (EOFError, BrokenPipeError, OSError):
            await asyncio.to_thread(self.close, force=True)
            raise ContractFailure("retrieval_unavailable") from None
        if status != "ok":
            raise ContractFailure(value)
        return value

    async def _start_async(self) -> None:
        """Запускає процес поза event loop і чекає його появи перед прибиранням."""
        starting = asyncio.create_task(asyncio.to_thread(self._start))
        try:
            await asyncio.shield(starting)
        except asyncio.CancelledError:
            await starting
            raise

    def close(self, *, force: bool = False) -> None:
        """Просить завершення або зупиняє процес за обмежений час."""
        if self.process is None:
            return
        process, pipe = self.process, self.pipe
        try:
            if not force and process.is_alive():
                try:
                    pipe.send(None)
                except OSError:
                    pass
                process.join(SHUTDOWN_SECONDS)
            if process.is_alive():
                process.terminate()
                process.join(SHUTDOWN_SECONDS)
            if process.is_alive():
                process.kill()
                process.join(SHUTDOWN_SECONDS)
            if process.is_alive():
                raise RuntimeError("Воркер пошуку не завершився")
        finally:
            pipe.close()
        process.close()
        self.process = self.pipe = None
        self.reaped += 1
