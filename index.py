import helpers
import os
import json
from urllib.parse import urldefrag
import time
import contextlib
from typing import TextIO, BinaryIO
import heapq
import gc
import math

# ignore a particular warning from bs4 to clean up terminal output
import warnings
from bs4 import XMLParsedAsHTMLWarning
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

# merge-specific globals
NORMS_PATH       = "doc_norms.json"  
MIN_NORM_LEN     = 100 # floor, preventing tiny pages from unfairly ranking high
FINAL_INDEX_PATH = "index_final.txt"
LEXICON_PATH     = "lexicon.json"
DOC_COUNT_PATH   = "doc_count.json"

# dump-specific globals
LAST_DUMP_COUNT = 0   # counts how many documents parsed since last dump
PARTIAL_PATHS = []    # lists each partial file name before merge
POSTING_COUNT = 0     # counts how many postings are in memory
MAX_POSTINGS = 100000 # max amount of Postings that can be loaded into memory before dumping


# general globals
DOC_ID_COUNT = 0                # counts how many documents were parsed for ID purposes
SKIPPED_DUPE_COUNT = 0          # counts how many documents were already in SEEN_URLS 
SEEN_URLS = set()               # tracks all seen documents (defragged first)
POSTING_LIST = {}               # tracks each document's Posting data
DOC_DICT = {}                   # tracks each document's ID and URL as a pair
START_TIME = time.time()        # tracks start time for debug logging
DOC_DICT_PATH = "doc_dict.json" # file name of the document dictionary



def index(filepath: str) -> None:
    """
    Attempt to extract the word frequencies from the URL in filepath, updating relevant global values.
    """
    # global, to save reassignment across runtime (mutators/accessors don't need global)
    global DOC_ID_COUNT, SKIPPED_DUPE_COUNT, LAST_DUMP_COUNT, POSTING_COUNT

    with open(filepath, "r", encoding="utf-8") as f:
        file_json = json.load(f)

    # defrag the URL
    url, _ = urldefrag(file_json["url"])

    # if URL was already seen, increment SKIPPED_DUPE_COUNT and exit
    if url in SEEN_URLS:
        SKIPPED_DUPE_COUNT += 1
        return

    # keep only the page text, and drop the rest of the JSON dict
    content = file_json["content"]
    content_len = len(content)
    del file_json

    # attempt to extract word frequencies from the page text
    freqs, title, heading, emphasis = helpers.extract_word_frequency(content)
    del content  # the raw HTML is no longer needed

    # only force a garbage collection on big pages (gc.collect is slow when lots of postings are in memory)
    if content_len > 1_000_000:
        gc.collect()

    # after extract_word_frequency succeeds, increment DOC_ID_COUNT + LAST_DUMP_COUNT and register to DOC_DICT and SEEN_URLS
    DOC_ID_COUNT += 1
    LAST_DUMP_COUNT += 1
    DOC_DICT[DOC_ID_COUNT] = url
    SEEN_URLS.add(url)

    # for every word-frequency pair, append it to the POSTING_LIST
    for word, tf in freqs.items():
        POSTING_LIST.setdefault(word, []).append(
            [DOC_ID_COUNT, tf, title[word], heading[word], emphasis[word], 0, []]
        )

    # one posting per unique term in this document
    POSTING_COUNT += len(freqs)



def dump() -> None:
    """
    Write the data in POSTING_LIST into a new partial file, updating relevant global values. 
    """
    # global, to save reassignment across runtime
    global LAST_DUMP_COUNT, POSTING_COUNT

    # if "partials" directory doesn't exist, make one.
    os.makedirs("partials", exist_ok=True)
    # new file's name is "partials/partial_#.txt". where # is the number, starting from 0. 
    new_file = f"partials/partial_{len(PARTIAL_PATHS)}.txt"

    # writing into newly-created new_file...
    with open(new_file, "w", encoding="utf-8", newline="\n") as file:
        # sort POSTING_LIST and extract each token-postings pair
        for token, postings in sorted(POSTING_LIST.items()):

            # json.dumps() converts list of postings into a JSON-formatted string, with spaceless separators
            postings_json = json.dumps(postings, separators=(",", ":"))
            # Writes to file, example format: "bacon\t[[1,11,1,0,0,0,[]],[2,222,0,22,2,0,[]]]\n"
            file.write(f"{token}\t{postings_json}\n")

    # NOTE: debug statement (POSTING_COUNT is printed before it gets reset below)
    print(f"dumped {new_file} after {LAST_DUMP_COUNT} documents and {POSTING_COUNT} postings; total of {int(time.time() - START_TIME)} seconds elapsed, {SKIPPED_DUPE_COUNT} skipped docs")
    
    # track new_file in PARTIAL_PATHS, clear the POSTING_LIST, and reset the counters
    PARTIAL_PATHS.append(new_file)
    POSTING_LIST.clear()
    helpers.clear_stemmer_cache()
    LAST_DUMP_COUNT = 0
    POSTING_COUNT = 0
    gc.collect()



def _extract_line_data(line: str) -> tuple[str, str]:
    """
    Split a partial_#.txt line into a (term, postings_json) tuple.
    """
    # recall: the line's format, as defined in the dump() function, is f"{token}\t{postings_json}\n"
    line_data_list: list[str] = line.rstrip("\n").split("\t", 1)
    return (line_data_list[0], line_data_list[1])

def _create_min_heap(min_heap: list[tuple[str, int, str]], files: list[TextIO]) -> None:
    """
    Creates a min-heap of (term, file_num, postings_json) tuples from list[TextIO] streams from partial_#.txt files.

    The min-heap property uses term as a key, with file_num (i.e. the # from partial_#.txt) as a tiebreaker.
    """
    # files are sorted from partial_0.txt to partial_X.txt; therefore, 0-index range can represent file_num. 
    for file_num in range(len(files)):
        # take the next file and save its first line, if it exists
        file = files[file_num]
        line = file.readline()

        # extract term and posting list from the line
        term, postings_json = _extract_line_data(line)

        # push (add to end and bubble up) to min_heap
        heapq.heappush(min_heap, (term, file_num, postings_json))

def _pop_and_merge_term(min_heap: list[tuple[str, int, str]]) -> tuple[list[list], str, list[int]]:
    """
    Pops all lines from the min-heap that contain the smallest term, merges and returns the combined
    postings, alongside the smallest term and files that were extracted from the min-heap.
    """
    # initialize smallest_term, used_files, and combined_postings using the min_heap's top line
    smallest_term, first_file, first_postings_json = heapq.heappop(min_heap)
    used_files: list[int]                 = [first_file]
    combined_postings: list[list]         = json.loads(first_postings_json)

    # extract remaining lines in min_heap that have smallest_term
    while min_heap and min_heap[0][0] == smallest_term:
        _, file_num, postings_json = heapq.heappop(min_heap)
        used_files.append(file_num)
        combined_postings.extend(json.loads(postings_json))

    return combined_postings, smallest_term, used_files

def merge(partial_paths: list[str]) -> None:
    """
    Combines all partial files' postings into a final index, creating a lexicon (index-of-the-index) for fast seek(). 

    * 1: Open every partial file as streams.
    * 2: Collect every first line into a min-heap.
    * 3: Repeat until the min-heap is empty (meaning, every stream is exhausted) to create the final index:
        * 3a: Pop all min-heap's lines that contain the smallest term, and merge them into one line.
        * 3b: Add postings to the final index and metadata about the final index to lexicon.
        * 3c: Refill the min-heap with the file streams that contributed, if they're not exhausted yet.
    * 4: Save the lexicon and document count.
    """
    # ExitStack() manages multiple files' context managers using enter_context(), closing them in LIFO/stack order.
    with contextlib.ExitStack() as stack:
        ## Step 1 ##
        # open final_index in "write binary" mode
        final_index: BinaryIO = stack.enter_context(open(FINAL_INDEX_PATH, "wb")) 
        offset: int = 0                          # counts the bytes written so far
        lexicon: dict[str, tuple[int, int]] = {} # formatted as {term : (offset, df)}
        doc_len: dict[int, int] = {}             # {doc_id : total token count}, used for norms
        files: list[TextIO] = []                 # holds all file streams

        # list[str] -> list[TextIO] set to "r"
        for path in partial_paths:
            # enter_context() adds open()'s __exit__ to stack's own __exit__, and returns open()'s __enter__ result.
            files.append(stack.enter_context(open(path, "r", encoding="utf-8")))

        ## Step 2 ##
        min_heap: list[tuple[str, int, str]] = [] # (term, file_num, postings_json)
        _create_min_heap(min_heap, files)  # initialize min_heap

        ## Step 3 ##
        while (len(min_heap) > 0):
            ## Step 3a ##
            combined_postings, smallest_term, used_files = _pop_and_merge_term(min_heap)
            
            # add each posting's tf (posting[1]) to its document's running length (posting[0] is the doc_id)
            for posting in combined_postings:
                doc_len[posting[0]] = doc_len.get(posting[0], 0) + posting[1]

            # re-JSON the Pythonic combined_postings
            combined_postings_json: str = json.dumps(combined_postings, separators=(",", ":"))
            line_bytes: bytes = (f"{smallest_term}\t{combined_postings_json}\n").encode("utf-8")

            ## Step 3b ##
            final_index.write(line_bytes)
            lexicon[smallest_term] = (offset, len(combined_postings)) # term : (offset, df)
            offset += len(line_bytes) # increment by byte size

            ## Step 3c ##
            for file_num in used_files:
                # if the file isn't exhausted, add the next term to min_heap.
                if line := files[file_num].readline():
                    term, next_postings_json = _extract_line_data(line)
                    heapq.heappush(min_heap, (term, file_num, next_postings_json))
            
    ## Step 4 ##
    # save lexicon to LEXICON_PATH
    with open(LEXICON_PATH, "w", encoding="utf-8") as file:
        json.dump(lexicon, file)

    # calculate N from DOC_DICT_PATH
    with open(DOC_DICT_PATH, "r", encoding="utf-8") as file:
        n = len(json.load(file))

    # save N to DOC_COUNT_PATH
    with open(DOC_COUNT_PATH, "w", encoding="utf-8") as file:
        json.dump({"N": n}, file)

    # norm = sqrt(token count), with a floor. Skip index 0 due to DOC_ID starting at 1.
    norms: list[float] = [1.0] * (n + 1) # makes n + 1 entries of 1.0
    for doc_id, length in doc_len.items():
        norms[doc_id] = math.sqrt(max(length, MIN_NORM_LEN))
    with open(NORMS_PATH, "w", encoding="utf-8") as file:
        json.dump(norms, file)



def main():
    # walk through every directory found in the "developer" directory
    for dirpath, dirnames, filenames in os.walk("developer"): # NOTE: should be developer on non-debug runs
        # sort any sub-directories and files for index order consistency
        dirnames.sort() 
        filenames.sort()

        # for every file, create its full Path and attempt to index it
        for filename in filenames:
            path = os.path.join(dirpath, filename)
            try:
                index(path)
            except Exception as e:
                print("ERROR indexing file: ", path, type(e).__name__, e)

            # dump to a partial file once enough postings are held in memory
            if POSTING_COUNT >= MAX_POSTINGS:
                dump()

    # dump remaining items in POSTING_LIST, if there are any
    if (POSTING_LIST):
        dump()

    # dump DOC_DICT to DOC_DICT_PATH
    with open(DOC_DICT_PATH, "w", encoding="utf-8") as file:
        json.dump(DOC_DICT, file)

    # create final index, alongside lexicon and document count, N, in META_PATH
    merge(PARTIAL_PATHS)

    # NOTE: debug print statements
    print("Indexing has completed! yippee! here's the debug statements")
    print("elapsed seconds:", int(time.time() - START_TIME))

    print("\nIndex stats (Milestone 1):")
    with open(DOC_COUNT_PATH, "r", encoding="utf-8") as file:
        print("document count:", json.load(file)["N"])
    with open(LEXICON_PATH, "r", encoding="utf-8") as file:
            print("unique terms:", len(json.load(file)))
    print("index KB:", helpers.get_file_size_kb(FINAL_INDEX_PATH))

    print("\nPartial stats:")
    print("partial files:", len(PARTIAL_PATHS))
    total_kb = sum(helpers.get_file_size_kb(p) for p in PARTIAL_PATHS)
    print("partials total KB:", total_kb)
    print("fragment duplicates skipped:", SKIPPED_DUPE_COUNT)

if __name__ == "__main__":
  main()