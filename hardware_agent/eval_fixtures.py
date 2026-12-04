"""Синтетичні джерела для перевірки поверх замороженого зрізу ДЗ2."""

from hardware_rag.artifacts import digest, read_json, text_digest
from hardware_rag.config import ROOT
from hardware_rag.documents import Chunk, Source


def extend_for_eval(config, manifest: dict, chunks: list):
    """Додає тільки контрольні документи та їхні копії, зберігаючи дані ДЗ2."""
    fixtures = read_json(ROOT / "evals/hw3/fixtures.json")
    fingerprint = manifest["fingerprint"]
    sources, entries = list(fingerprint["sources"]), list(fingerprint["entries"])
    groups, effective = {}, {}
    allowed = list(config.allowed_sources)
    for fixture in fixtures:
        source = _fixture_source(fixture)
        text = fixture["text"]
        content_hash = text_digest(text)
        entries.append({"source_id": source.source_id, "raw_sha256": source.raw_sha256,
                        "content_sha256": content_hash, "status": "duplicate" if content_hash in groups else "ok"})
        sources.append(source.model_dump(mode="json"))
        groups.setdefault(content_hash, (text, []))[1].append(source)
        if fixture.get("allowed", True):
            allowed.append(source.source_id)
        if effective_date := fixture.get("effective"):
            if effective_date not in text:
                raise ValueError("Дата контрольної редакції відсутня в тексті")
            effective[source.source_id] = effective_date
    added = [_fixture_chunk(content_hash, text, aliases) for content_hash, (text, aliases) in groups.items()]
    augmented = {**manifest, "fingerprint": {**fingerprint, "sources": sources, "entries": entries}}
    return config.model_copy(update={"allowed_sources": allowed}), augmented, chunks + added, effective, digest(fixtures)


def _fixture_source(fixture: dict) -> Source:
    """Будує картку синтетичної копії зі стабільними ID та датами."""
    return Source(source_id=fixture["id"], path="evals/hw3/fixtures.json",
                  raw_sha256=digest(fixture), url=fixture.get("url", f"https://hw3.example/{fixture['id']}"),
                  title=fixture["title"], format="html", language="uk",
                  published_at=fixture.get("published"), document_family=fixture.get("family"),
                  document_version=fixture.get("version"),
                  version_status="known" if "version" in fixture else "unknown", review_status="approved")


def _fixture_chunk(content_hash: str, text: str, aliases: list[Source]) -> Chunk:
    """Створює один уривок зі спільним текстом і окремими копіями."""
    return Chunk(chunk_id=digest({"fixture": content_hash}), document_id=content_hash,
                 dataset_id="pending", content_sha256=content_hash, text=text,
                 title=aliases[0].title, section="", language="uk", aliases=aliases,
                 spans=[(f"{content_hash}:b0", 0, len(text))])
