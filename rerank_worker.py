"""The cross-encoder (and tool search's embedding model) in its own process (started by rerank.py, one JSON request per line on stdin, one JSON reply
per line on stdout). The server ends it after RERANK_IDLE_SECONDS unused, which hands all of the model's memory
back to the system: freed ONNX memory inside a long-lived process is never returned."""
import json
import sys


def main() -> None:
    try:
        import onnxruntime
        import rerank

        onnxruntime.disable_telemetry_events()  # it reports usage to Microsoft, and that code crashed this process twice on exit
        model = rerank.make_model()
    except Exception as e:  # noqa: BLE001 - the parent falls back to BM25
        print(json.dumps({"error": f"{type(e).__name__}: {e}"[:300]}), flush=True)
        return
    print(json.dumps({"ready": True}), flush=True)
    embedder = None  # tool search's model, loaded on the first embed request
    for line in sys.stdin:  # EOF (the server exited or closed the pipe) ends the worker
        request = json.loads(line)
        try:
            if request.get("op") == "embed":
                if embedder is None:
                    import toolcards

                    embedder = toolcards.make_embedder()
                # small batches: one batch of 41 cards peaked ~300 MB above the model itself
                vectors = [[float(x) for x in v] for v in embedder.embed(request["texts"], batch_size=2)]
                print(json.dumps({"vectors": vectors}), flush=True)
                continue
            scores = [float(s) for s in model.rerank(request["query"], request["texts"], batch_size=8)]
            print(json.dumps({"scores": scores}), flush=True)
        except Exception as e:  # noqa: BLE001 - one bad batch must not end the worker
            print(json.dumps({"error": f"{type(e).__name__}: {e}"[:300]}), flush=True)


if __name__ == "__main__":
    main()
