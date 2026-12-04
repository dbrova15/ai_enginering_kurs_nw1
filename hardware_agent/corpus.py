"""Похідний локальний профіль корпусу, прив'язаний до зрізу ДЗ2."""

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import Field, StringConstraints

from hardware_agent.tools.contracts import SourceCard, SourceId
from hardware_rag.artifacts import digest, file_digest, read_json
from hardware_rag.config import ROOT, load_config
from hardware_rag.documents import Chunk, Source, StrictRecord
from hardware_rag.ingestion.pipeline import load_dataset

Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PROFILE_VERSION = "hw3-corpus-1"


class ProfileConfig(StrictRecord):
    """Вибирає перевірений зріз і точний список доступних копій."""

    dataset_id: Sha
    manifest_sha256: Sha
    allowed_sources: list[SourceId] = Field(min_length=1)


@dataclass(frozen=True)
class Profile:
    """Містить придатні для індексації уривки та картки дозволених копій."""

    identity: dict
    chunks: list[Chunk]
    cards: dict[str, SourceCard]
    protected_values: tuple[str, ...]

    @property
    def id(self) -> str:
        """Повертає хеш версії зрізу, правил та контрольних джерел."""
        return digest(self.identity)

    def mask(self, value: str) -> str:
        """Приховує відомі метадані закритих копій у вихідному тексті."""
        for protected in self.protected_values:
            value = value.replace(protected, "[обмежено]")
        return value


def project_profile(config: ProfileConfig, manifest: dict, chunks: list[Chunk],
                    effective: dict[str, str] | None = None, fixture_hash: str | None = None) -> Profile:
    """Фільтрує аліаси лише за підтвердженими парами копія + content hash."""
    registry = {s.source_id: s for item in manifest["fingerprint"]["sources"]
                if (s := Source.model_validate(item)).review_status == "approved"}
    verified = {e["source_id"]: e["content_sha256"] for e in manifest["fingerprint"]["entries"]
                if e["status"] in {"ok", "duplicate"} and e["source_id"] in registry
                and e["raw_sha256"] == registry[e["source_id"]].raw_sha256}
    allow = set(config.allowed_sources)
    if len(allow) != len(config.allowed_sources) or not allow <= verified.keys():
        raise ValueError("Некоректний список доступу до зрізу")
    identity = {"version": PROFILE_VERSION, "dataset_id": config.dataset_id,
                "manifest_sha256": config.manifest_sha256, "allowlist_sha256": digest(sorted(allow)),
                "fixture_sha256": fixture_hash}
    clean_chunks, sources = [], {}
    for chunk in chunks:
        clean = _project_chunk(chunk, registry, verified, allow, digest(identity))
        if clean is not None:
            clean_chunks.append(clean)
            sources.update((alias.source_id, alias) for alias in clean.aliases)
    if allow != sources.keys():
        raise ValueError("Дозволений каталог і докази не збігаються")
    cards = {key: _card(source, (effective or {}).get(key)) for key, source in sorted(sources.items())}
    return Profile(identity, clean_chunks, cards, _protected(registry, allow))


def _project_chunk(chunk: Chunk, registry: dict[str, Source], verified: dict[str, str],
                   allow: set[str], profile_id: str) -> Chunk | None:
    """Повертає лише копії, які збігаються з manifest і хешем вмісту."""
    aliases = [alias for alias in chunk.aliases if alias.source_id in allow
               and verified[alias.source_id] == chunk.content_sha256 and registry[alias.source_id] == alias]
    if not aliases:
        return None
    canonical = chunk.aliases[0]
    selected = aliases[0]
    return chunk.model_copy(update={"dataset_id": profile_id, "aliases": aliases, "title": selected.title,
                                    "language": selected.language,
                                    "page_start": chunk.page_start if selected == canonical else None,
                                    "page_end": chunk.page_end if selected == canonical else None})


def _card(source: Source, effective: str | None) -> SourceCard:
    """Витягує публічні для профілю поля з однієї дозволеної копії."""
    return SourceCard(source_id=source.source_id, title=source.title, url=source.url,
                      published_at=source.published_at, document_version=source.document_version,
                      document_family=source.document_family, effective_from=effective)


def _protected(registry: dict[str, Source], allow: set[str]) -> tuple[str, ...]:
    """Визначає унікальні значення закритих копій для фільтра виходу."""
    visible = {v for key in allow for v in (key, registry[key].url, registry[key].title)}
    hidden = {v for key, source in registry.items() if key not in allow
              for v in (key, source.url, source.title) if len(v) >= 4}
    return tuple(sorted(hidden - visible, key=lambda value: (-len(value), value)))


def load_profile(config_path: Path, *, evaluation: bool = False) -> Profile:
    """Відкриває зафіксований зріз та додає контрольний корпус тільки для eval."""
    config = ProfileConfig.model_validate(read_json(config_path))
    directory = load_config().path("processed", ROOT) / config.dataset_id
    if file_digest(directory / "manifest.json") != config.manifest_sha256:
        raise ValueError("Хеш замороженого manifest не збігається")
    manifest, chunks = load_dataset(directory)
    if manifest["dataset_id"] != config.dataset_id:
        raise ValueError("ID замороженого зрізу не збігається")
    if evaluation:
        from .eval_fixtures import extend_for_eval
        config, manifest, chunks, effective, fixture_hash = extend_for_eval(config, manifest, chunks)
        return project_profile(config, manifest, chunks, effective, fixture_hash)
    return project_profile(config, manifest, chunks)
