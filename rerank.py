"""Passage reranking: fastembed cross-encoder, falling back to a small BM25 when the model
can't be loaded (not installed, offline, disk full, ...). Used to pick the paragraphs most
relevant to a query out of a fetched page or a batch of research passages."""
import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import genuine
from store import STATE

_MODEL_NAME = "Xenova/ms-marco-MiniLM-L-6-v2"
_CANDIDATE_CAP = 64  # a cross-encoder call above this many passages is slow; BM25 shortlists first
_model = None
_model_failed = os.environ.get("RERANK", "1") == "0"  # RERANK=0: BM25 only, no model (very small servers)
_IDLE_UNLOAD_SECS = int(os.environ.get("RERANK_IDLE_SECONDS", "600"))  # the model worker exits after this long unused
_LENGTH_BUCKETS = (128, 256, 512)  # every batch is padded up to one of these, so ONNX sees 3 shapes, not one per batch
_last_used = 0.0
_SCORE_CACHE_SIZE = 5000  # (query, passage) pairs kept
_scores: OrderedDict[str, float] = OrderedDict()  # LRU
_score_lock = threading.Lock()
_load_lock = threading.Lock()  # pages are reranked in parallel threads; load the model once
_queue = ThreadPoolExecutor(1, thread_name_prefix="rerank")  # every request shares one model, so scoring waits its turn here
MODEL_WAIT = 6  # seconds a request waits for its scores (normally 1-3); after that it takes BM25's order, so many at once slow nobody down for long
_late = None  # the scoring job that outlasted MODEL_WAIT: until it ends the model is stuck, so nobody waits for it
_infer_lock = threading.Lock()  # concurrent ONNX runs each keep their own multi-hundred-MB arena; run one at a time


def make_model():
    """The fastembed cross-encoder, set up for low memory. Built inside rerank_worker.py's process."""
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    # enable_cpu_mem_arena=False: the default arena grows with every new input shape and never shrinks
    # (ORT on macOS/arm64; RSS after 200 mixed-length calls: 560 MB with it, 380 MB without)
    model = TextCrossEncoder(model_name=_MODEL_NAME, cache_dir=str(STATE / "models"), threads=3,
                             enable_cpu_mem_arena=False)
    model.model.tokenizer.enable_padding()  # batch-longest; _pad_to_bucket then rounds the batch up
    model.model._preprocess_onnx_input = _pad_to_bucket
    return model


class _Worker:
    """The model in a child process (rerank_worker.py). Ending the process is the only way its memory goes back
    to the system, so the idle unloader closes it; the next call starts a new one (about 2 s)."""

    def __init__(self):
        here = Path(__file__).parent
        self.proc = subprocess.Popen([sys.executable, str(here / "rerank_worker.py")], cwd=here, text=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        hello = json.loads(self.proc.stdout.readline() or '{"error": "the worker exited at start"}')
        if not hello.get("ready"):
            self.close()
            raise RuntimeError(hello.get("error"))

    def rerank(self, query: str, texts: list[str], batch_size: int = 8) -> list[float]:
        self.proc.stdin.write(json.dumps({"query": query, "texts": texts}) + "\n")
        self.proc.stdin.flush()
        reply = json.loads(self.proc.stdout.readline() or '{"error": "the worker exited"}')
        if "scores" not in reply:
            raise RuntimeError(reply.get("error"))
        return reply["scores"]

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.proc.stdin.write(json.dumps({"op": "embed", "texts": texts}) + "\n")
        self.proc.stdin.flush()
        reply = json.loads(self.proc.stdout.readline() or '{"error": "the worker exited"}')
        if "vectors" not in reply:
            raise RuntimeError(reply.get("error"))
        return reply["vectors"]

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.proc.stdin.close()  # EOF: the worker leaves its loop and exits
            self.proc.wait(5)
        with contextlib.suppress(Exception):
            self.proc.kill()


def _load_model():
    """The worker, started on first use; None (and remembered) if the model can't load (fastembed missing,
    offline, disk full...), so callers use BM25."""
    global _model, _model_failed
    with _load_lock:
        if _model is not None or _model_failed:
            return _model
        try:
            _model = _Worker()
            _start_idle_unloader()
        except Exception:  # noqa: BLE001 - any load failure falls back to BM25
            _model_failed = True
        return _model


def _pad_to_bucket(inputs: dict, **_) -> dict:
    """Pads a batch's tensors up to the next bucket length (fastembed's preprocess hook, so its own
    tokenize -> tensors -> session.run path is untouched). Padded positions carry attention mask 0."""
    import numpy as np  # only needed once the embedding model is loaded

    length = inputs["input_ids"].shape[1]
    target = next((b for b in _LENGTH_BUCKETS if b >= length), length)
    pad = target - length
    if pad:
        for name, fill in (("input_ids", 0), ("token_type_ids", 0), ("attention_mask", 0)):  # 0 = [PAD]
            if name in inputs:
                inputs[name] = np.pad(inputs[name], ((0, 0), (0, pad)), constant_values=fill)
    return inputs


def _start_idle_unloader():
    threading.Thread(target=_unload_when_idle, daemon=True).start()


def _unload_when_idle():
    """Release the model (and its ONNX memory) once it has sat unused; the next call reloads it."""
    global _model
    while True:
        time.sleep(30)
        with _load_lock, _infer_lock:
            if _model is not None and time.time() - _last_used > _IDLE_UNLOAD_SECS:
                _model.close()
                _model = None
                return


def _restart(dead) -> "_Worker":
    """Called holding _infer_lock, which the idle unloader also needs, so nothing else touches _model meanwhile.
    (Not _load_lock too: the unloader takes the two the other way round.)"""
    global _model
    dead.close()
    _model = _Worker()
    return _model


def embed(texts: list[str]) -> list[list[float]]:
    """Embedding vectors from the worker (tool search's model). Raises when the worker can't start or embed."""
    global _last_used
    worker = _load_model()
    if worker is None:
        raise RuntimeError("the model worker is unavailable")
    with _infer_lock:
        _last_used = time.time()
        try:
            return worker.embed(texts)
        except Exception:
            if worker.proc.poll() is None:
                raise  # the worker is fine; the embedder itself failed
            return _restart(worker).embed(texts)


def _run(model, query: str, texts: list[str]) -> list[float]:
    """Cross-encoder scores, remembering each (query, passage) so a repeated query costs nothing."""
    global _last_used
    keys = [hashlib.md5(f"{query}\x00{t}".encode()).hexdigest() for t in texts]
    with _score_lock:
        scores = {k: _scores[k] for k in keys if k in _scores}
        for k in scores:
            _scores.move_to_end(k)
    missing = [i for i, k in enumerate(keys) if k not in scores]
    if missing:
        with _infer_lock:
            _last_used = time.time()
            try:
                fresh = model.rerank(query, [texts[i] for i in missing], batch_size=8)
            except Exception:  # the worker died (killed, out of memory): start a fresh one once
                fresh = _restart(model).rerank(query, [texts[i] for i in missing], batch_size=8)
        with _score_lock:
            for i, score in zip(missing, fresh):
                scores[keys[i]] = _scores[keys[i]] = score
            while len(_scores) > _SCORE_CACHE_SIZE:
                _scores.popitem(last=False)
    return [scores[k] for k in keys]


def _model_scores(query: str, texts: list[str]) -> list[float] | None:
    """Cross-encoder scores, or None when the model can't load or doesn't get to them within MODEL_WAIT: callers then
    use BM25. Scoring that has begun is finished anyway and remembered, so the same question again gets it."""
    global _late
    if _late is not None and not _late.done():
        return None

    def score():
        model = _load_model()
        return None if model is None else _run(model, query, texts)
    job = _queue.submit(score)
    try:
        return job.result(MODEL_WAIT)
    except TimeoutError:
        if not job.cancel():  # it is the one running, not one in the queue
            _late = job
        return None


def _tokenize(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def _bm25(query: str, passages: list[str], top_k: int) -> list[tuple[float, str]]:
    """Minimal BM25 (k1=1.5, b=0.75): no index, just scores this one passage list against query."""
    q_terms = _tokenize(query)
    docs = [_tokenize(p) for p in passages]
    lengths = [len(d) for d in docs]
    avgdl = (sum(lengths) / len(lengths)) or 1
    df = Counter()
    for d in docs:
        df.update(set(d))
    n = len(docs)
    idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in q_terms}
    k1, b = 1.5, 0.75
    scored = []
    for p, d, length in zip(passages, docs, lengths):
        tf = Counter(d)
        score = sum(idf[t] * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * length / avgdl)) for t in q_terms)
        scored.append((score, p))
    return sorted(scored, key=lambda x: x[0], reverse=True)[:top_k]


def rerank(query: str, passages: list[str], top_k: int = 8) -> list[tuple[float, str]]:
    """The top_k passages most relevant to query, each with its score (higher = more
    relevant), best first. Cross-encoder when it answers in time; BM25 otherwise."""
    return _rerank(query, passages, top_k)[0]


def _rerank(query: str, passages: list[str], top_k: int) -> tuple[list[tuple[float, str]], bool]:
    """rerank(), and whether the scores are the cross-encoder's."""
    if not passages:
        return [], False
    candidates = passages
    if len(candidates) > _CANDIDATE_CAP:  # BM25 shortlist keeps the cross-encoder call fast
        candidates = [p for _, p in _bm25(query, candidates, _CANDIDATE_CAP)]
    scores = _model_scores(query, candidates)
    if scores is None:
        return _bm25(query, passages, top_k), False
    return sorted(zip(scores, candidates), key=lambda x: x[0], reverse=True)[:top_k], True


async def arerank(query: str, passages: list[str], top_k: int = 8) -> list[tuple[float, str]]:
    """rerank() off the event loop: the cross-encoder call is CPU-bound."""
    return await asyncio.to_thread(rerank, query, passages, top_k)


def split_passages(text: str, size: int = 600) -> list[str]:
    """Paragraph-aware chunks of about `size` chars: paragraphs are packed together up to
    the limit; a paragraph longer than size is split on its own."""
    text = re.sub(r"(?s)\A---\n.*?\n---\n", "", text)  # trafilatura's metadata header
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks, buf = [], ""
    for p in paragraphs:
        if len(p) > size:
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.extend(p[i:i + size] for i in range(0, len(p), size))
            continue
        if buf and len(buf) + len(p) + 2 > size:
            chunks.append(buf)
            buf = p
        else:
            buf = f"{buf}\n\n{p}" if buf else p
    if buf:
        chunks.append(buf)
    return chunks


def best_passages(text: str, query: str, limit: int = 1500) -> str:
    """The passages most relevant to query, in document order, joined within limit chars.
    Reranked drop-in replacement for server._best_passages' keyword-overlap heuristic."""
    return best_passages_scored(text, query, limit)[0]


OFF_TOPIC_SCORE = -8.0  # cross-encoder logit of the best passage: about -11 for unrelated text, -1.5 for a near miss, +9 for a match


def best_passages_scored(text: str, query: str, limit: int = 1500) -> tuple[str, float | None]:
    """best_passages plus the cross-encoder score of the best passage (None when only BM25 is available)."""
    chunks = split_passages(text, size=min(600, limit))  # a chunk bigger than limit would get cut off
    chunks = list(dict.fromkeys(chunks))  # a repeated paragraph (nav, code sample) would be picked twice
    if not chunks:
        return "", None
    order = {p: i for i, p in enumerate(chunks)}
    ranked, by_model = _rerank(query, chunks, top_k=len(chunks))
    picked, total = [], 0
    for _, p in ranked:
        if total + len(p) > limit and picked:
            break
        picked.append(p)
        total += len(p)
    picked.sort(key=lambda p: order[p])
    return "\n\n".join(picked)[:limit], (ranked[0][0] if by_model else None)


RESULT_FLOOR = -9.0  # cross-encoder logit of a result's title+snippet: -10.5 to -11.5 for unrelated pages (Bing's junk), +5 or more for a match; -9 kept 9 of 10 hand-labelled on-topic hits and dropped 36% of the junk in the hardest band
MIN_KEPT = 3


def _above_floor(order: list[int], score_of: dict[int, float]) -> list[int]:
    """order without the clearly off-topic results; never fewer than MIN_KEPT (the best-scoring dropped ones come back)."""
    kept = [i for i in order if score_of[i] >= RESULT_FLOOR]
    if len(kept) < MIN_KEPT:
        best_dropped = sorted((i for i in order if i not in kept), key=lambda i: -score_of[i])[:MIN_KEPT - len(kept)]
        kept = [i for i in order if i in kept or i in best_dropped]
    return kept


def on_topic_count(query: str, results: list[dict]) -> int | None:
    """How many search results clear RESULT_FLOOR for query; None when the cross-encoder is unavailable.
    Scores are cached, so rank_results on the same results costs nothing extra."""
    if not query.isascii():
        return None
    texts = [f"{r['title']}. {r.get('snippet', '')}"[:800] for r in results]
    scores = _model_scores(query, texts)
    return None if scores is None else sum(s >= RESULT_FLOOR for s in scores)


def rank_results(query: str, results: list[dict], top: int = 25, genuine_mode: str = "") -> list[dict]:
    """Order search results by relevance: BM25 over title+snippet fused (reciprocal rank) with the
    engines' own order picks the `top` candidates; the cross-encoder then scores those (text cut to
    about 256 tokens) and its order is fused with the engines' once more, so a clear mismatch drops
    but a good engine ranking is not thrown away. Results scoring below RESULT_FLOOR are removed (never below MIN_KEPT). genuine.apply then labels each result and (when on) moves
    marketing/farm pages down and first-hand/community pages up by at most GENUINE_SHIFT ranks."""
    if len(results) < 2:
        return genuine.apply(query, results, genuine_mode)
    texts = [f"{r['title']}. {r.get('snippet', '')}"[:800] for r in results]
    bm25 = {t: s for s, t in _bm25(query, texts, len(texts))}
    by_bm25 = {i: rank for rank, i in enumerate(sorted(range(len(texts)), key=lambda i: -bm25[texts[i]]))}
    shortlist = sorted(range(len(results)), key=lambda i: -(1 / (60 + i) + 1 / (60 + by_bm25[i])))[:top]
    scores = _model_scores(query, [texts[i] for i in shortlist])
    if scores is None:
        return genuine.apply(query, [results[i] for i in shortlist], genuine_mode)
    by_ce = {i: rank for rank, (_, i) in enumerate(sorted(zip(scores, shortlist), key=lambda x: -x[0]))}
    order = sorted(shortlist, key=lambda i: -(1 / (60 + i) + 1 / (60 + by_ce[i])))
    if query.isascii():  # the English cross-encoder scores other scripts as off-topic
        order = _above_floor(order, dict(zip(shortlist, scores)))
    fused = [results[i] for i in order]
    return genuine.apply(query, fused, genuine_mode)  # GENUINE_RANKING: label, or also nudge hype/farm pages down a bounded number of ranks
