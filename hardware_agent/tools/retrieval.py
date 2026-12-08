"""Дозволений профіль HW3 над будівником і пошуком ДЗ2."""

from contextlib import contextmanager
from pathlib import Path

from hardware_agent.corpus import Profile
from hardware_agent.tools.contracts import Evidence, SearchArgs, SearchResult, SearchTimings
from hardware_rag.artifacts import digest, read_json, write_json
from hardware_rag.config import ROOT, load_config
from hardware_rag.retrieval.embeddings import Embedder
from hardware_rag.retrieval.index import build_index, open_index
from hardware_rag.retrieval.rerank import Reranker
from hardware_rag.retrieval.search import Retriever
from hardware_rag.retrieval.tokenization import ModelTokens


def paths_for(profile: Profile):
    """Повертає ізольовані шляхи HW3, які не можуть змінити покажчик ДЗ2."""
    directory = f".rag/hw3/{profile.id}"
    rag = load_config().model_copy(update={"indexes": f"{directory}/indexes", "k": 5})
    return rag, ROOT / directory / "catalog.json"


def index_manifest(profile: Profile) -> dict:
    """Фіксує хеш саме дозволених чанків і аліасів для локального Qdrant."""
    return {"dataset_id": profile.id,
            "chunks_sha256": digest([item.model_dump(mode="json") for item in profile.chunks])}


def prepare(profile: Profile) -> dict:
    """Будує обидва канали з дозволених чанків і публікує каталог MCP."""
    rag, catalog_path = paths_for(profile)
    assets = rag.path("assets", ROOT)
    tokens = ModelTokens(assets)
    result = build_index(index_manifest(profile), profile.chunks, Embedder(assets, tokens), tokens, rag, ROOT)
    catalog = {"profile_id": profile.id, "cards": {key: card.model_dump()
                                                   for key, card in profile.cards.items()}}
    write_json(catalog_path, catalog, replace=True)
    return {**profile.identity, **result, "profile_id": profile.id}


def checked_catalog(profile: Profile) -> Path:
    """Перевіряє належність і вміст опублікованого каталогу перед запуском MCP."""
    _, path = paths_for(profile)
    data = read_json(path)
    if data != {"profile_id": profile.id,
                "cards": {key: card.model_dump() for key, card in profile.cards.items()}}:
        raise ValueError("Каталог не збігається з дозволеним профілем")
    return path


@contextmanager
def retrieval(profile: Profile):
    """Відкриває вузький пошук ДЗ2 та закриває сховище при виході."""
    rag, _ = paths_for(profile)
    assets = rag.path("assets", ROOT)
    tokens = ModelTokens(assets)
    encoder = Embedder(assets, tokens)
    ranker = Reranker(assets, tokens)
    client = open_index(index_manifest(profile), profile.chunks, encoder, rag, ROOT)
    try:
        yield Retriever(profile.chunks, client, encoder, tokens, rag, ranker)
    finally:
        client.close()


def search(profile: Profile, retriever: Retriever, args: SearchArgs, *, measured: bool = False) -> SearchResult:
    """Повертає дозволені уривки й за запитом вимірює етапи пошуку."""
    timing = {} if measured else None
    found = (retriever.search(args.query, args.language, args.document_format, timing=timing) if measured
             else retriever.search(args.query, args.language, args.document_format))
    hits = []
    for item in found:
        chunk = item["chunk"]
        if chunk.dataset_id != profile.id:
            raise ValueError("Видача належить іншому індексу")
        alias = chunk.source_for(args.document_format)
        card = profile.cards[alias.source_id]
        if card.title != alias.title or card.url != alias.url:
            raise ValueError("Походження не збігається з каталогом")
        has_pages = alias == chunk.aliases[0] and alias.format == "pdf"
        hits.append(Evidence(chunk_id=chunk.chunk_id, doc_id=chunk.document_id,
                             text=profile.mask(chunk.text), source=card,
                             page_start=chunk.page_start if has_pages else None,
                             page_end=chunk.page_end if has_pages else None))
    return SearchResult(hits=hits, timings=SearchTimings.model_validate(timing) if measured else None)
