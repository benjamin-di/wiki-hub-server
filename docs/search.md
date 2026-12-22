# Search

Search looks through maintained pages (`wiki/`) and extracted source text
(`reference/`) in every wiki the caller can read, or in one named wiki. Each
wiki has its own disposable index in the state directory, tied to an accepted
Git revision. After a change, only files whose content changed are indexed
again. SQLite 3.43 or later is required; the container image includes it.

## Writing a query

- Ask in plain words. Common question words are ignored beside real terms.
- `"Quoted phrases"` must appear in a page, unless no page has them. A longer
  quote matches on its first 24 words.
- `-word` leaves out pages containing that word.
- Chinese and Japanese text needs no spaces; parts of a run also match.

## Reading results

Pages are indexed by section, so a hit points at the matching section of a long
page. A page appears once, at its best section, and earns part of its score from
terms found elsewhere on it. Terms count for more the rarer they are across all
wikis the caller can read, never across wikis they cannot.
Maintained pages rank above extracted source text. The index and log pages rank
low because they mention everything, and so does anything under `wiki/archive/`,
which is the place for history worth keeping.

`match` describes the whole answer:

| Value | Meaning |
|---|---|
| `all` | At least one page has every term (or nothing was found) |
| `any` | The best pages have only some of the terms |
| `similar` | No page has any of the terms; these are close in meaning |

A hit's `missing` lists the terms its page lacks. Read the page before relying
on such a hit.

## Search by meaning

Word matching cannot connect "Zahnarzt" to a page about a dentist. The optional
`wiki-embedder` service adds that. It runs a small multilingual model on the
CPU from the application image, holds no credentials, stores nothing and makes
no outside connection. Give it a private network shared only with the server;
never publish its port.
Allow it 1 GiB of memory. The image turns off ONNX Runtime's usage reporting;
outside the image, set `ORT_DISABLE_TELEMETRY=1` before starting any service.

Set `WIKI_EMBEDDER_URL` on the server (for example `http://embedder:8400`; see
the [Compose example](../examples/compose.yml)). The server then embeds
maintained pages in the background after a search finds pages without a vector,
and keeps the vectors in each wiki's index. Archived wikis are not embedded, and
deleting a wiki deletes its vectors.

The service only improves ranking, and meaning counts for less than the words
themselves. While it is stopped, busy or unset, search
matches words. Pages found by meaning alone must pass a similarity floor, so an
unrelated question still finds nothing. Quoted phrases and bare identifiers
always use words alone.

## Testing quality

`tests/test_search_quality.py` ranks synthetic questions against synthetic wikis
shaped like the ones that break ranking: huge index pages, long meeting notes
and near-duplicate titles. Raise its threshold when ranking improves. Tune
against your own content with a private list of questions and the page each
should find; keep a second list you never tune against.

`python -m wiki_hub.capacity` measures speed, not relevance.
