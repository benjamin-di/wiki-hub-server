"""Does search put the right page first? Synthetic wikis with the shapes that break naive ranking."""

import sqlite3
import time

import pytest

from wiki_hub import search as search_module
from wiki_hub.search import MAX_TERMS, PHRASE_WORDS, PIECE_STEP, Query, SearchIndex, merge, outline, term_weights
from wiki_hub.semantic import Embedding

NEWS = "".join(f"- 2031-0{n % 9 + 1}-11: updated hotel, flight, dentist, passport, pizza, internet and tax notes, "
               f"preferences and setup; see [[note-{n}]].\n" for n in range(400))
MINUTES = "The committee discussed what the supplier would like to prefer and which hotel lobby finish to use. "
WIKIS = {
    "preferences": {
        "wiki/index.md": "# Preferences\n\nHow the synthetic household likes things done.\n",
        "wiki/travel/hotels.md": "---\ntitle: Hotel Preferences\ntags: [travel]\n---\n\n# Hotel Preferences\n\n"
                                 "## Rules\n\n- Small independent places with a pool.\n- No airport properties.\n",
        "wiki/travel/flights.md": "# Flight Preferences\n\n## Seats\n\nAisle on long sectors, window on short ones.\n",
        "wiki/food/dietary.md": "# Dietary Preferences\n\n## Avoid\n\nNo coriander and no raw onion.\n",
        "wiki/writing/email-tone.md": "# Email Tone\n\nShort sentences. Sign off with a first name.\n",
    },
    "house": {
        "wiki/index.md": "# House\n\nThe synthetic house at Example Lane.\n\n" + NEWS,
        "wiki/log.md": "# Log\n\n" + NEWS,
        "wiki/network/wireguard-vpn.md": "# WireGuard VPN\n\nEndpoint on the gateway, port 51820.\n",
        "wiki/network/internet-line.md": "# Internet Line\n\nFibre from Example Telecom. Contract 0042-77.\n",
        "wiki/equipment/intercom.md": "# Door Intercom\n\n" + "The setup needs a wired port. " * 20
                                      + "\n\n## Remote help\n\nThe installer may use the VPN for support.\n",
        "wiki/decisions/design.md": "# Design Meetings\n\n" + "".join(
            f"## Meeting {n}\n\n{MINUTES * 6}\n\n" for n in range(40)),
        "wiki/people/example-surveyor.md": "# Robin Example\n\nLand surveyor. Measured the garden boundary.\n",
    },
    "records": {
        "wiki/index.md": "# Records\n\nSynthetic identity, tax and insurance records.\n\n" + NEWS,
        "wiki/identity/passport.md": "# Passport\n\n| Field | Value |\n|---|---|\n| Expires | March 2031 |\n",
        "wiki/tax/property-tax-2030.md": "# Property Tax 2030\n\nPaid in two instalments.\n",
        "wiki/tax/property-tax-2029.md": "# Property Tax 2029\n\nPaid in one instalment.\n",
        "wiki/insurance/home.md": "# Home Insurance\n\nPolicy PX-300417 through Example Brokers.\n",
        "wiki/health/dentist.md": "# Example Dental Studio\n\nThe family's dentist. Check-up every six months.\n",
        "reference/0a1b.txt": "Source: raw/tax/form.pdf\n\n" + "Heating, hot water, property tax and insurance. " * 300,
        "reference/0a1c.txt": "Source: raw/menu.pdf\n\nExample Kitchen  範例餐廳  Cantonese\n海鮮餐廳  Seafood\n",
    },
    "places": {
        "wiki/index.md": "# Places\n\nSynthetic restaurants and bars.\n",
        "wiki/restaurants/pizza-corner.md": "# Pizza Corner\n\nThin crust in Example Bay. Liked; would return.\n",
        "wiki/restaurants/harbour-grill.md": "# Harbour Grill\n\nSteaks in Example Bay. Good service, no pizza.\n",
        "wiki/cities/example-bay.md": "# Example Bay\n\n" + "A good district for a good evening in the bay. " * 40,
    },
}
QUESTIONS = [
    ("hotel preferences", "preferences:wiki/travel/hotels.md"),
    ("what kind of hotels do we like?", "preferences:wiki/travel/hotels.md"),
    ("do we prefer an aisle or a window seat", "preferences:wiki/travel/flights.md"),
    ("which foods should I avoid for them", "preferences:wiki/food/dietary.md"),
    ("what tone should an email have", "preferences:wiki/writing/email-tone.md"),
    ("WireGuard VPN setup", "house:wiki/network/wireguard-vpn.md"),
    ("who provides our internet", "house:wiki/network/internet-line.md"),
    ("which surveyor measured the garden", "house:wiki/people/example-surveyor.md"),
    ("when does the passport expire", "records:wiki/identity/passport.md"),
    ("property tax 2030", "records:wiki/tax/property-tax-2030.md"),
    ("PX-300417", "records:wiki/insurance/home.md"),
    ("who is our dentist", "records:wiki/health/dentist.md"),
    ("good pizza in Example Bay", "places:wiki/restaurants/pizza-corner.md"),
    ("餐廳", "records:reference/0a1c.txt"),
    ("海鮮餐廳推薦", "records:reference/0a1c.txt"),
]


@pytest.fixture(scope="module")
def corpus():
    indexes = {}
    for slug, pages in WIKIS.items():
        db = indexes[slug] = sqlite3.connect(":memory:")
        SearchIndex.create(db)
        SearchIndex.populate(db, pages.items())
    yield indexes
    for db in indexes.values():
        db.close()


def search(corpus, text, limit=10):
    query = Query(text)
    weights = term_weights([SearchIndex.statistics(db, query) for db in corpus.values()])
    return merge({slug: SearchIndex.select(db, "a" * 40, query, limit, weights) for slug, db in corpus.items()},
                 query, limit)


def test_the_right_page_ranks_first_across_wikis(corpus):
    ranks = {}
    for question, expected in QUESTIONS:
        found = [f"{hit['wiki']}:{hit['path']}" for hit in search(corpus, question)[1]]
        ranks[question] = found.index(expected) + 1 if expected in found else None
    assert all(rank and rank <= 3 for rank in ranks.values()), ranks
    # A ratchet, not a target: raise it when ranking improves. Version 7.0.0 placed 7 first and missed 2 entirely.
    assert sum(rank == 1 for rank in ranks.values()) >= 12, ranks


def test_results_name_missing_terms_and_unknown_terms_find_nothing(corpus):
    match, hits = search(corpus, "dentist zeppelin")
    assert match == "any" and hits[0]["path"] == "wiki/health/dentist.md" and hits[0]["missing"] == ["zeppelin"]
    assert search(corpus, "zeppelin quokka") == ("all", [])
    match, hits = search(corpus, '"hot water" dentist')
    assert [hit["path"] for hit in hits] == ["reference/0a1b.txt"]


def test_result_text_is_bounded_and_points_at_the_matching_section(corpus):
    _, hits = search(corpus, "intercom remote help")
    assert hits[0]["heading"] == "Remote help" and "VPN" in hits[0]["snippet"]
    for question, _ in QUESTIONS:
        for hit in search(corpus, question)[1]:
            assert len(hit["snippet"]) <= 1500 and len(hit["title"]) <= 200 and len(hit["heading"] or "") <= 200


def test_a_pasted_paragraph_keeps_its_phrases_and_most_distinctive_words():
    words = " ".join(f"w{'x' * (n % 9)}{n}" for n in range(90))
    query = Query(words + ' "kept phrase"')
    assert len(query.include) == MAX_TERMS and query.required == {MAX_TERMS - 1}
    assert min(len(clause[0]) for clause in query.include[:-1]) >= 8


def test_long_or_unclosed_front_matter_never_becomes_the_title(corpus):
    from wiki_hub.search import frontmatter, title

    long = "---\ntitle: Travel Index\nupdates:\n" + "".join(f"  - item {n}\n" for n in range(2000)) + "---\n\n# Other\n"
    assert title("wiki/index.md", long) == "Travel Index" and frontmatter(long)[1] == 2005
    rule = "---\n\nOpening prose.\n" + "Plain line.\n" * 300 + "---\n"
    assert frontmatter(rule) == ({}, 1)


def built(pages):
    db = sqlite3.connect(":memory:")
    SearchIndex.create(db)
    SearchIndex.populate(db, pages.items())
    return {"wiki": db}


def test_one_long_page_cannot_crowd_out_other_matching_pages():
    corpus = built({"wiki/minutes.md": "".join(f"## Part {n}\n\nneedle needle\n\n" for n in range(400)),
                    "wiki/other.md": "# Other\n\n" + "Quiet context. " * 40 + "One needle here.\n"})
    assert {hit["path"] for hit in search(corpus, "needle")[1]} == {"wiki/minutes.md", "wiki/other.md"}


def test_phrases_and_exclusions_match_across_a_cut_in_a_long_passage():
    corpus = built({"wiki/colors.md": "# Colors\n\n" + "quiet filler words " * 120 + "red\n\nblue follows.\n",
                    "wiki/plain.md": "# Colors\n\nA blue wall and a red door.\n"})
    match, hits = search(corpus, '"red blue"')
    assert match == "all" and [hit["path"] for hit in hits] == ["wiki/colors.md"]
    assert "red\n\nblue follows" in hits[0]["snippet"]
    assert [hit["path"] for hit in search(corpus, 'colors -"red blue"')[1]] == ["wiki/plain.md"]


def test_match_describes_the_returned_hits():
    corpus = built({"wiki/alpha.md": "# Alpha\n\nalpha alpha alpha\n",
                    "wiki/long.md": "# Notes\n\n" + "quiet context " * 200 + "alpha\n\n## Later\n\nbravo\n",
                    "wiki/bravo.md": "# Bravo\n\nbravo bravo bravo\n"})
    for limit in (1, 2, 3):
        match, hits = search(corpus, "alpha bravo", limit)
        assert match == ("all" if any("missing" not in hit for hit in hits) else "any")


def test_a_match_deep_inside_a_long_line_is_visible():
    line = "Unrelated words here. " * 300 + "The boiler warranty ends in May. " + "More words. " * 300
    corpus = built({"wiki/log-entry.md": "# Entry\n\nIntro.\n\n" + line + "\n"})
    hit = search(corpus, "boiler warranty")[1][0]
    assert "boiler warranty ends in May" in hit["snippet"] and hit["snippet"].startswith("…")
    assert hit["line"] == hit["match_line"] == 5 and len(hit["snippet"]) <= 1500


def test_archived_pages_stay_findable_below_current_ones():
    corpus = built({"wiki/archive/old-index.md": "# Boiler\n\nboiler boiler warranty 2019\n",
                    "wiki/equipment/boiler.md": "# Heating\n\nThe boiler has a new warranty.\n"})
    assert [hit["path"] for hit in search(corpus, "boiler warranty")[1]] == [
        "wiki/equipment/boiler.md", "wiki/archive/old-index.md"]


def test_a_page_that_covers_the_question_in_several_sections_beats_one_that_repeats_a_part():
    corpus = built({
        "wiki/a-minutes.md": "# Minutes\n\nferry timetable ferry timetable\n",
        "wiki/trip.md": "# Island Trip\n\n## Crossing\n\nThe ferry timetable is seasonal.\n\n"
                        "## Stay\n\nThe cabin has a stove.\n\n## Costs\n\nThe deposit is refundable.\n"})
    assert search(corpus, "ferry timetable cabin deposit")[1][0]["path"] == "wiki/trip.md"


def test_a_page_covering_the_question_is_a_candidate_however_many_pages_repeat_a_part():
    corpus = built({**{f"wiki/apple-{n}.md": "# Fruit\n\napple apple\n" for n in range(11)},
                    **{f"wiki/berry-{n}.md": "# Fruit\n\nberry berry\n" for n in range(11)},
                    "wiki/orchard.md": "# Fruit\n\napple apple\n\n## South\n\nberry berry\n"})
    assert search(corpus, "apple berry", 1)[1][0]["path"] == "wiki/orchard.md"


def test_a_page_found_by_meaning_shows_the_same_section_at_any_limit():
    corpus = built({**{f"wiki/both-{n}.md": "# Fruit\n\napple berry apple berry\n" for n in range(11)},
                    "wiki/apple.md": "# Fruit\n\napple apple\n",
                    "wiki/prices.md": "# Market\n\n## Foods\n\n" + "apple " * 6 + "\n\n## Prices\n\nberry\n"})
    db = corpus["wiki"]
    page = db.execute("SELECT id FROM pages WHERE path='wiki/prices.md'").fetchone()[0]
    db.execute("INSERT INTO vectors VALUES(?,?,?)", (page, "model", bytes([100, 0])))
    query = Query("apple berry")
    query.similar = Embedding("model", 0.84, [bytes([100, 0])])
    for limit in (1, 2, 10):
        found, _ = SearchIndex.select(db, "a" * 40, query, limit)
        assert [hit["heading"] for hit in found if hit["path"] == "wiki/prices.md"] == ["Prices"], limit


def test_the_best_word_match_stays_above_a_weaker_one_that_is_closer_in_meaning():
    def hit(name, score, similarity):
        return {"path": f"wiki/{name}.md", "terms": {0: score} if score else {}, "page_terms": {0} if score else set(),
                "similarity": similarity}

    hits = [hit("words", 3.0, 0.85), hit("between", 2.5, None), hit("meaning", 2.0, 0.95),
            hit("other-wording", 0, 0.92), hit("another-wording", 0, 0.91)]
    ranked = merge({"wiki": (hits, {"sections": 100, "counts": [3]})}, Query("boiler"), 10)[1]
    assert [hit["path"] for hit in ranked[:2]] == ["wiki/words.md", "wiki/meaning.md"]


def test_the_best_page_survives_when_a_term_is_common_only_in_its_own_wiki():
    corpus = {
        "small": built({**{f"wiki/orchid-{n}.md": "# Plant\n\norchid\n" for n in range(11)},
                        **{f"wiki/daisy-{n}.md": "# Plant\n\ndaisy\n" for n in range(14)}})["wiki"],
        "large": built({f"wiki/orchid-{n}.md": "# Plant\n\norchid\n" for n in range(200)})["wiki"]}
    first = search(corpus, "orchid daisy", 1)[1][0]
    assert first["path"].startswith("wiki/daisy") and first["path"] == search(corpus, "orchid daisy", 5)[1][0]["path"]


@pytest.mark.parametrize("before", [1, 12, 23])
def test_phrases_up_to_the_limit_match_wherever_a_passage_is_cut(before):
    words = [f"word{n}" for n in range(PHRASE_WORDS)]
    text = "quiet | filler | " * 150 + " | ".join(words[:before]) + "\n\n" + " ".join(words[before:]) + " end.\n"
    corpus = built({"wiki/long.md": "# Colors\n\n" + text, "wiki/other.md": "# Colors\n\nPlain.\n"})
    longer = " ".join([*words, "end", "beyond"])
    for phrase in (" ".join(words), longer):
        assert [hit["path"] for hit in search(corpus, f'"{phrase}"')[1]] == ["wiki/long.md"]
        assert [hit["path"] for hit in search(corpus, f'colors -"{phrase}"')[1]] == ["wiki/other.md"]


@pytest.mark.parametrize("text,shown", [("The cafe\u0301 opens late.", "cafe\u0301 opens"), ("附近餐廳推薦", "餐廳"),
                                        ("The BOILER, warranted.", "BOILER")])
@pytest.mark.parametrize("filler", [900, 5000, 60_000])
def test_snippets_show_the_match_in_any_script_and_after_long_context(text, shown, filler):
    line = ("ab cd " * filler)[:filler] + text + " tail" * 400
    corpus = built({"wiki/entry.md": "# Entry\n\n" + "Context before. " * 55 + "\n" + line + "\n"})
    for question in ("café", "餐廳", "boiler"):
        for hit in search(corpus, question)[1]:
            assert shown in hit["snippet"] and hit["match_line"] == 4 and len(hit["snippet"]) <= 1500


def test_headings_parse_in_linear_time_and_drop_only_closing_marks():
    started = time.process_time()
    assert outline("# a" + " " * 200_000 + "b\n" + "#" + " " * 200_000 + "\n")[0]["level"] == 1
    built({"wiki/wide.md": "Intro.\n" * 4000 + "# a" + " " * 200_000 + "b" + " #" * 50_000 + "x\n"})
    assert time.process_time() - started < 3
    assert [item["heading"] for item in outline("# C#\n## Plain ##\n### ###\n#### Keep # this\n")] == [
        "C#", "Plain", "Keep # this"]


def test_phrases_cross_a_cut_with_combining_accents_and_wide_gaps():
    accented = " ".join(["re\u0301sume\u0301"] * 14)
    corpus = built({"wiki/accents.md": "# Colors\n\n" + "quiet filler " * 250 + accented + "\n\nblue ends.\n",
                    "wiki/gap.md": "# Colors\n\n" + "quiet filler " * 250 + "red" + " " * 4100 + "\n\ngreen ends.\n"})
    assert [hit["path"] for hit in search(corpus, f'"{accented} blue"')[1]] == ["wiki/accents.md"]
    assert [hit["path"] for hit in search(corpus, '"red green"')[1]] == ["wiki/gap.md"]
    assert [hit["path"] for hit in search(corpus, 'colors -"red green"')[1]] == ["wiki/accents.md"]


@pytest.mark.parametrize("shift", range(4))
def test_a_piece_of_a_word_is_never_shown_as_the_match(shift):
    # The second piece of this line would begin inside "cart".
    opening = "x" * (PIECE_STEP - 8 + shift) + " words cart "
    line = opening + "plain words " * 300 + "fine art here. " + "tail " * 300
    corpus = built({"wiki/entry.md": "# Entry\n\n" + line + "\n"})
    assert "fine art here" in search(corpus, "art")[1][0]["snippet"]


def test_symbols_between_words_count_alike_with_and_without_a_cut():
    pages = {"wiki/cut.md": "# Colors\n\n" + "quiet filler " * 250 + "red 🙂\n\ngreen ends.\n",
             "wiki/whole.md": "# Colors\n\nred 🙂 green ends.\n"}
    corpus = built(pages)
    assert {hit["path"] for hit in search(corpus, '"red 🙂 green"')[1]} == set(pages)
    assert {hit["path"] for hit in search(corpus, 'colors -"red 🙂 green"')[1]} == set()
    assert {hit["path"] for hit in search(corpus, 'colors -"red green"')[1]} == set(pages)


@pytest.mark.parametrize("opening", ["x" * 600 + "art ", "x" * 5000 + "art ", "e\u0301" * 600 + "art "])
def test_the_end_of_a_very_long_word_is_not_a_match(opening):
    corpus = built({"wiki/entry.md": "# Entry\n\n" + opening + "plain words " * 400 + "fine art here. more\n"})
    assert "fine art here" in search(corpus, "art")[1][0]["snippet"]


def test_a_match_at_the_very_end_of_a_long_final_line_is_shown():
    corpus = built({"wiki/entry.md": "# Entry\n\n" + "ab cd " * 500 + "餐廳"})
    assert "餐廳" in search(corpus, "餐廳")[1][0]["snippet"]


def test_consecutive_very_long_words_are_searched_once(monkeypatch):
    corpus = built({"wiki/entry.md": "# Entry\n\n" + "x" * 400_000 + " " + "y" * 400_000 + " boiler here.\n"})
    sizes, plain = [], search_module.spaced
    monkeypatch.setattr(search_module, "spaced", lambda text: sizes.append(len(text)) or plain(text))
    assert "boiler here" in search(corpus, "boiler")[1][0]["snippet"]
    assert sum(sizes) < 5_000_000


@pytest.mark.parametrize("symbol", ["", "🙂"])
def test_a_long_phrase_keeps_the_part_of_a_hyphenated_word_that_fits(symbol):
    words = " ".join(f"word{n}" for n in range(PHRASE_WORDS - 1))
    corpus = built({"wiki/red.md": f"# Colors\n\n{words} {symbol}red-green end.\n",
                    "wiki/blue.md": f"# Colors\n\n{words} {symbol}blue-green end.\n"})
    assert [hit["path"] for hit in search(corpus, f'"{words} {symbol}red-green"')[1]] == ["wiki/red.md"]
    assert [hit["path"] for hit in search(corpus, f'colors -"{words} {symbol}red-green"')[1]] == ["wiki/blue.md"]
