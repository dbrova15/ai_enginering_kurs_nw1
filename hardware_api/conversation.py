"""Підготовка недовірених реплік вкладки для чинної пам’яті агента."""

import re
from collections.abc import Callable
from copy import copy
from uuid import uuid4

from hardware_agent.answer_repair import AnswerRepair
from hardware_agent.answers import Answer
from hardware_agent.session import Exchange, Session
from hardware_agent.tools.contracts import Evidence, SearchArgs
from hardware_agent.tools.dispatch import Toolbox
from hardware_agent.trace import Trace
from hardware_rag.artifacts import text_digest

from .contracts import HistoryExchange
from .guardrails import BlockedInput, check_question, normalize_technical_hyphens


HISTORY_GUIDANCE = (
    "Для уточнення віднови назву пристрою чи характеристики з history_untrusted і явно назви їх у пошуковому запиті. "
    "Використовуй історію тільки для розуміння поточного питання. "
    "Для нових фактів та цитат отримай докази поточного запиту. "
    "Якщо можливі кілька предметів уточнення, поверни clarify."
)
BROWSER_ANSWER_GUIDANCE = (
    "Усі відповіді й службові повідомлення пиши природною українською. Зберігай оригінальні назви моделей і стандартів. "
    "Почни одразу з пояснення. В одному зв’язному абзаці поясни кожну можливість там, де вперше її називаєш. "
    "Уникай вступного переліку, підсумку та повтору назв і фактів. "
    "Для запитання про можливості пристрою напиши одне речення за зразком «Пристрій X підтримує A для … і B для …». "
    "Для простого запитання запиши весь абзац в одному claims[].text з потрібними chunk_ids. "
    "Окремі claims використовуй, коли різні висновки потребують окремих доказів або цього вимагає контракт. "
    "Передавай зміст джерел своїми словами. У тексті не додавай номери цитат чи список джерел. "
    "Якщо названо модифікацію пристрою, збережи повну назву в пошуку й спирайся на докази саме про неї. "
    "Якщо таких доказів немає, поверни not_found."
)
BROWSER_REPAIR_GUIDANCE = (
    "Поверни один JSON-об’єкт. Для відповіді використай status=answer і один елемент claims. "
    "У claims[].text напиши одне-два зв’язні речення літературною українською. "
    "Якщо питають про можливості пристрою, напиши рівно одне речення за зразком «Пристрій X має A для … і B для …». "
    "Підстав лише підтверджені можливості та їхнє призначення. "
    "Деталі внутрішньої реалізації додавай лише за прямим запитом. "
    "Переклади загальні слова та збережи назви стандартів. "
    "Назви кожну можливість один раз, одразу з її призначенням. Номери цитат у текст не додавай. "
    "У chunk_ids збережи ID доказів для всього абзацу. "
    "Для відмови або уточнення поверни тільки status і message українською."
)
_DEVICE = re.compile(r"(?<![\w-])[a-z]{2,}[a-z0-9]*\d[a-z0-9]*(?:-[a-z0-9]+)*(?![\w-])", re.IGNORECASE)
_FOLLOWUP = re.compile(r"^а\s|\b(?:він|вона|воно|вони|його|її|їх|цей|ця|це|it|its|they)\b|^what about\b",
                       re.IGNORECASE)
_SOURCE_CONSTRAINT = re.compile(r"\b(?:html|pdf|українською|англійською|російською|україномов\w*|"
                                r"англомов\w*|російськомов\w*|english|ukrainian|russian)\b", re.IGNORECASE)
_SEARCH_LIMIT = 500
_CONTEXT_SEARCH_HITS = 3


def _repair_format() -> dict:
    """Звужує схему виправлення до одного тексту з доказами або службового повідомлення."""
    answer = Answer.model_json_schema()
    definitions = answer["$defs"]
    definitions.pop("Fact")
    claim = definitions["Claim"]
    claim["properties"].pop("fact")
    claim["properties"]["text"] = {"type": "string", "minLength": 1, "maxLength": 2000}
    claim["required"] = ["text", "chunk_ids"]

    cited = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "status": {"const": "answer"},
            "claims": {**answer["properties"]["claims"], "minItems": 1, "maxItems": 1},
            "revisions": answer["properties"]["revisions"],
        },
        "required": ["status", "claims"],
    }
    message = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "status": {"enum": ["clarify", "not_found", "unavailable"]},
            "message": {"type": "string", "minLength": 1, "maxLength": 2400},
        },
        "required": ["status", "message"],
    }
    schema = {"$defs": definitions, "anyOf": [cited, message]}
    return {"type": "json_schema", "json_schema": {"name": "ContextAnswer", "schema": schema}}


TEXT_REPAIR_SCHEMA = _repair_format()


def conversation_repair(provider: str) -> AnswerRepair:
    """Вибирає чинну форму структурованого повтору для браузерного провайдера."""
    schema = TEXT_REPAIR_SCHEMA if provider == "ollama" else {"type": "json_object"}
    return AnswerRepair(schema, BROWSER_REPAIR_GUIDANCE)


def conversation_session(history: list[HistoryExchange], mask: Callable[[str], str]) -> Session:
    """Фільтрує репліки й наповнює тимчасову сесію в межах чинного бюджету."""
    session = Session()
    for pair in history:
        try:
            question = _clean(pair.question, mask)
            answer = _clean(pair.answer, mask)
        except BlockedInput:
            continue
        if not question or not answer:
            continue
        user_bound = Exchange("", question, "").token_bound
        available = session.token_bound - user_bound
        if available <= 0:
            continue
        answer = answer.encode()[:available].decode(errors="ignore").rstrip()
        if answer:
            session.remember(Exchange(uuid4().hex, question, answer))
    return session


def _clean(text: str, mask: Callable[[str], str]) -> str:
    """Маскує репліку, відхиляє керівні інструкції та виправляє невалідний Unicode."""
    clean = mask(check_question(text).text)
    return clean.encode("utf-8", errors="replace").decode("utf-8").strip()


def conversation_prompt(prompt: tuple, session: Session | None, *, browser: bool = False) -> tuple:
    """Версіонує інструкції вебвідповіді й використання історії."""
    instructions = []
    if browser:
        instructions.append(BROWSER_ANSWER_GUIDANCE)
    if session is not None and session.exchanges:
        instructions.append(HISTORY_GUIDANCE)
    if not instructions:
        return prompt
    system, tools, versions = prompt
    system = "\n".join([system, *instructions])
    return system, tools, {**versions, "system_sha256": text_digest(system)}


def _device_names(text: str) -> dict[str, str]:
    """Знаходить компактні буквено-цифрові позначення моделей."""
    normalized = normalize_technical_hyphens(text)
    return {match[0].lower(): match[0] for match in _DEVICE.finditer(normalized) if len(match[0]) <= 40}


def _previous_device(question: str, session: Session) -> str | None:
    """Відновлює одну назву лише для уточнення без явно названої моделі."""
    if not _FOLLOWUP.search(question) or _device_names(question):
        return None
    for exchange in reversed(session.exchanges):
        devices = _device_names(exchange.user)
        if devices:
            return next(iter(devices.values())) if len(devices) == 1 else None
    return None


def conversation_tools(toolbox: Toolbox, question: str, session: Session, *, browser: bool = False,
                       pdf_variants: frozenset[str] = frozenset()) -> Toolbox:
    """Прив’язує пошук до моделі й залишає місце для історії в браузерних уточненнях."""
    mentioned = list(_device_names(question).values())
    previous = _previous_device(question, session)
    device = (mentioned[0] if browser and len(mentioned) == 1 and "-" in mentioned[0] else previous)
    contextual = browser and bool(session.exchanges)
    scoped = copy(toolbox) if contextual or device else toolbox
    if contextual:
        scoped.max_search_hits = min(toolbox.max_search_hits or _CONTEXT_SEARCH_HITS, _CONTEXT_SEARCH_HITS)
    if device is None:
        return scoped
    variant = device if browser and "-" in device else None
    prefer_pdf = variant is not None and variant.lower() in pdf_variants and not _SOURCE_CONSTRAINT.search(question)

    def filter_search(args: SearchArgs, trace: Trace) -> SearchArgs:
        """Спрямовує пошук до відомої PDF-документації та зберігає назву моделі."""
        if toolbox.filter_search is not None:
            args = toolbox.filter_search(args, trace)
        if prefer_pdf and (args.document_format != "pdf" or args.language is not None):
            args = args.model_copy(update={"document_format": "pdf", "language": None})
            trace.emit("variant_pdf_search")
        named = _device_names(args.query)
        if device.lower() in named or (variant is None and named):
            return args
        query = f"{device} {args.query}"
        if variant and (family := variant.split("-", 1)[0].lower()) in named:
            query = _DEVICE.sub(lambda match: variant if match[0].lower() == family else match[0], args.query)
        if len(query) > _SEARCH_LIMIT:
            return args
        trace.emit("history_search_anchor" if previous else "variant_search_anchor")
        return args.model_copy(update={"query": query})

    def filter_evidence(evidence: Evidence, trace: Trace) -> Evidence | None:
        """Допускає докази, у яких названо запитану модифікацію."""
        kept = toolbox.filter_evidence(evidence, trace) if toolbox.filter_evidence else evidence
        if kept is not None and variant.lower() in _device_names(f"{kept.source.title} {kept.text}"):
            return kept
        return None

    scoped.filter_search = filter_search
    if variant:
        scoped.filter_evidence = filter_evidence
    return scoped
