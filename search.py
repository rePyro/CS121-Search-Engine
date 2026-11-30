import helpers
import index_API

import time

# Terms appearing on >=X% of pages will be considered too common to be informative
COMMON_DF_FRACTION = 0.20

class SearchResult:
    url: str
    score: float

    def __init__(self, url: str, score: float):
        self.url = url
        self.score = score


def search(query: str, k: int = 5) -> list[SearchResult]:
    """Returns the top k search results and handles boolean AND search logic"""
    # Use set to remove duplicates
    search_terms: list[str] = list(set(helpers.tokenize(query)))
    if not search_terms:
        return []

    N = index_API.num_docs()

    # Ignore terms missing from the index; drop very common terms (unless every term is common, defaulting to known)
    known = [t for t in search_terms if index_API.get_df(t) > 0]
    search_terms = [t for t in known if index_API.get_df(t) <= COMMON_DF_FRACTION * N] or known
    if not search_terms:
        return []

    postings_container = {search_term: index_API.get_postings(search_term) for search_term in search_terms}

    # NOTE: redundant, now that missing terms are dropped by the known = list comphrension.
    # # Since "AND" logic is used for all the terms, an empty set means the intersection is the null set
    # if (any(len(p) == 0 for p in postings_container.values())):
    #     return []

    ### Handle 'AND' intersections below ###
    # Sort it to start with the smallest set to keep the intersection as small as it will be
    search_terms.sort(key=lambda t: len(postings_container[t]))
    intersection = {p.doc_id for p in postings_container[search_terms[0]]}
    for t in search_terms[1:]:
        intersection &= {p.doc_id for p in postings_container[t]}

    # If found pages are less than k, relax the intersection (AND) into a union (OR) so pages with only some terms are found
    full_matches = intersection
    if len(intersection) < k:
        intersection = {p.doc_id for ps in postings_container.values() for p in ps}

    # Get the sum of the scores for each term in the search
    scores = {doc_id: 0.0 for doc_id in intersection}
    for t, postings in postings_container.items():
        df = index_API.get_df(t)
        for p in postings:
            # If the doc_id is one of the ones that is in the intersection (from the 'AND join')
            if p.doc_id in intersection:
                scores[p.doc_id] += p.calculateScore(df, N)

    # Normalize by document length so long pages don't win just by repeating terms
    for doc_id in scores:
        scores[doc_id] /= index_API.get_norm(doc_id)

    # Sorts all results top-to-bottom based on score while prioritizing full-match entries over partial-match entries. 
    # entry[0] represents doc_id, entry[1] represents score.
    top = sorted(scores.items(), key=lambda entry: (entry[0] in full_matches, entry[1]), reverse=True)    
    top = top[:k] # reduces the top results to k.
    return [
        SearchResult(
            url=index_API.get_url(doc_id),
            score=score
        ) for doc_id, score in top
    ]


def prompt_loop():
    """Prompt loop: read query, call search(), print results"""
    while True:
        try:
            query = input("Search query: ")
            print()
        except EOFError:
            break

        start_time = time.perf_counter()
        results: list[SearchResult] = search(query, k = 5)
        for i, result in enumerate(results):
            # Ex: 1. https://example.com
            print(f"{i+1}. {result.url}")

        end_time = time.perf_counter()
        execution_time_ms = (end_time - start_time) * 1000
        print(f"Execution time: {execution_time_ms:.6f} ms")
        
        input()
        helpers.clear_terminal()


if __name__ == "__main__":
    print("Loading index...")
    index_API.load_index()
    helpers.clear_terminal()
    prompt_loop()