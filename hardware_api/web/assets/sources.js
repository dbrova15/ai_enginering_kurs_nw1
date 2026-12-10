/** Групує уривки за URL документа, зберігає номери цитат та унікальні сторінки. */
export function groupCitations(citations) {
  const documents = new Map();
  for (const [index, citation] of citations.entries()) {
    const { url, title, page, chunk_id: chunkId } = citation;
    if (!documents.has(url)) {
      documents.set(url, { url, title, references: [], pages: new Set() });
    }
    const documentSource = documents.get(url);
    documentSource.references.push({ chunkId, number: index + 1 });
    if (page != null) {
      documentSource.pages.add(page);
    }
  }
  return documents.values();
}

/** Створює один запис документа з посиланням, номерами цитат і сторінками. */
function sourceItem(source) {
  const row = document.createElement("li");
  row.tabIndex = -1;

  const numbers = document.createElement("span");
  numbers.className = "source-citations";
  numbers.textContent = source.references.map(({ number }) => `[${number}]`).join(" ");

  const title = document.createElement("a");
  title.textContent = source.title;
  if (/^https?:\/\//i.test(source.url)) {
    title.href = source.url;
    title.target = "_blank";
    title.rel = "noopener noreferrer";
  }
  row.append(numbers, title);
  if (source.pages.size) {
    const page = document.createElement("span");
    page.className = "source-page";
    page.textContent = `стор. ${[...source.pages].sort((left, right) => left - right).join(", ")}`;
    row.append(page);
  }
  return row;
}

/** Наповнює список і пов’язує ID кожного уривка з рядком його документа. */
export function renderSources(citations, list) {
  const targets = new Map();
  for (const source of groupCitations(citations)) {
    const row = sourceItem(source);
    list.append(row);
    for (const { chunkId, number } of source.references) {
      targets.set(chunkId, { number, row });
    }
  }
  return targets;
}
