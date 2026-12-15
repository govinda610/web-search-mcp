from grade_parse import URL, norm


def link_stats(final: str, corpus: str, prompt: str) -> dict:
    """Links in the answer, and those that appear in no tool result (nor the task): likely invented."""
    seen = norm_blob(corpus + "\n" + prompt)
    links = {norm(u) for u in URL.findall(final)}
    made_up = sorted(u for u in links if u and u not in seen)
    return {"links": len(links), "made_up_links": made_up}


def norm_blob(text: str) -> str:
    return " ".join(norm(u) for u in URL.findall(text)) + " " + text.lower()
