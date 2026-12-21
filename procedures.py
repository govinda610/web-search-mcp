"""Replayable browser procedures: the steps a flow ran on a tab, kept as JSON under state/procedures/, so the same
flow can run again without the model. This file holds the rules that need no browser: the names and files, which
element a recorded step means, which values to fill in, and the report. Recording and replaying are in
browser_actions.py, because they call its actions (importing it from here would make the two modules circular).

A step is {"action", "page", "target"?, "fields"?, "args"?}:
- page: host and path of the page it ran on (numeric path segments become *), checked before a replay runs it;
- target: the element, as {"role", "name", "frame", "index"}: the index-th element with that role and name in that
  frame, in document order (a ref number changes on every page load, this does not);
- fields: the fields of a form step, each {"target", "value", "secret"};
- args: the action's own arguments (text, value, key, path, what_for...), with {{param}} where a value is a param.
Values are never a password: a password field is stored as {{password}}, which replay fills from the saved login."""
import json
import re
from datetime import UTC, datetime
from urllib.parse import urlparse

import profiles
import store

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
PARAM_NAME = re.compile(r"[a-z0-9_]{1,40}")
PARAM = re.compile(r"\{\{([a-z0-9_]+)\}\}")
LOGIN = {"username", "password"}  # {{username}} and {{password}} are the saved login's, never a param


def path_of(name: str):
    if not NAME.fullmatch(name):
        raise ValueError(f"a procedure name is lowercase letters, digits, - or _ (got {name[:40]!r})")
    return profiles.state_dir() / "procedures" / f"{name}.json"


def names() -> list[str]:
    return sorted(p.stem for p in (profiles.state_dir() / "procedures").glob("*.json"))


def load(name: str) -> dict:
    path = path_of(name)
    if not path.exists():
        raise ValueError(f"no procedure named {name!r}. Saved: {', '.join(names()) or 'none yet'}")
    return store.load_json(path)


def page_of(url: str) -> str:
    """Host and path with numeric segments as *, so /jobs/123 and /jobs/456 are the same page. "" for a page with
    no host (about:blank)."""
    parts = urlparse(url)
    if not parts.hostname:
        return ""
    segments = ["*" if s.isdigit() else s for s in parts.path.strip("/").split("/") if s]
    return "/".join([parts.hostname or "", *segments])


def slug(label: str) -> str:
    """A param name from a field's label: "Card number" -> card_number."""
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:40] or "value"


def _twins(elements: list[dict], role: str, name: str, frame: int) -> list[dict]:
    """The elements with this role and name in this frame, in document order (label entries have no ref)."""
    return [e for e in elements if e["ref"] and (e["role"], e["name"], e["fidx"]) == (role, name, frame)]


def target_of(elements: list[dict], element: dict) -> dict:
    """What a step means for replay: the element's role and accessible name, its frame, and its index among the
    elements with that role and name in that frame. elements is the snapshot the element's ref came from."""
    twins = _twins(elements, element["role"], element["name"], element["fidx"])
    return {"role": element["role"], "name": element["name"], "frame": element["fidx"], "index": twins.index(element),
            "count": len(twins)}


def find(elements: list[dict], target: dict) -> dict | None:
    """The element a recorded target means in a fresh snapshot, or None when there is no such one now. When the page had
    several look-alikes and now has a different number of them, the index may point at another one: None, so the
    replay stops and the agent takes over rather than acting on the wrong element."""
    twins = _twins(elements, target["role"], target["name"], target["frame"])
    if target.get("count", 1) > 1 and len(twins) != target["count"]:
        return None
    return twins[target["index"]] if target["index"] < len(twins) else None


def _swap_step(step: dict, typed: dict[str, str]) -> dict:
    """The step with each typed value that has a param (typed: value -> param name) replaced by {{param}}. Only the
    values the agent typed are swapped, never the action name or the page."""
    def swap(value):
        return "{{" + typed[value] + "}}" if isinstance(value, str) and value in typed else value

    out = {**step, "args": {key: swap(value) for key, value in step.get("args", {}).items()}}
    if "fields" in step:
        out["fields"] = [{**field, "value": swap(field["value"])} for field in step["fields"]]
    return out


def save(name: str, steps: list[dict], typed: dict[str, str]) -> list[str]:
    """Write the flow as procedure `name`. typed maps a value as the agent typed it to its param name. Returns the
    params a replay needs. A typed value that matches nothing in the flow is an error (the message names the param,
    never the value, which may be a secret)."""
    path = path_of(name)
    for param in typed.values():
        if not PARAM_NAME.fullmatch(param):
            raise ValueError(f"param names are lowercase letters, digits and _ (got {param[:40]!r})")
    swapped = [_swap_step(step, typed) for step in steps]
    text = json.dumps(swapped)
    unused = [param for param in typed.values() if "{{" + param + "}}" not in text]
    if unused:
        raise ValueError(f"these params match no value typed in the flow: {', '.join(unused)}")
    store.save_json(path, {"name": name, "saved": datetime.now(UTC).isoformat(timespec="seconds"), "steps": swapped},
                    private=True)
    return sorted(placeholders(swapped))


def placeholders(steps: list[dict]) -> set[str]:
    """The {{param}} names the steps use, without the saved login's."""
    return set(PARAM.findall(json.dumps(steps))) - LOGIN


def missing(steps: list[dict], values: dict) -> list[str]:
    """The params a replay needs that the caller did not give."""
    return sorted(placeholders(steps) - set(values))


def fill(value, values: dict):
    """The value (a step, or any part of one) with each {{param}} replaced by the value given for it."""
    if isinstance(value, str):
        def param(m):
            name = m.group(1)
            return str(values[name]) if name in values and name not in LOGIN else m.group(0)
        return PARAM.sub(param, value)
    if isinstance(value, dict):
        return {key: fill(item, values) for key, item in value.items()}
    if isinstance(value, list):
        return [fill(item, values) for item in value]
    return value


def describe(step: dict) -> str:
    """One line for a step that did not run: the action, the element, and its stored arguments (placeholders, so no
    value the replay filled in is shown)."""
    if "fields" in step:
        on = ", ".join(f'{f["target"]["role"]} "{f["target"]["name"]}"' for f in step["fields"])
    elif "target" in step:
        on = f'{step["target"]["role"]} "{step["target"]["name"]}"'
    else:
        on = ""
    args = json.dumps(step["args"]) if step.get("args") else ""
    return " ".join(part for part in (step["action"], on, args) if part)


def report(name: str, heads: list[str], rest: list[str], stop: str = "", last: str = "") -> str:
    """What a replay returns. heads: the first line of each step that ran. rest: the steps that did not run, and
    stop says why the replay stopped there (empty: all of them ran, and last is the final step's full output)."""
    ran = "\n".join(f"{i}. {head}" for i, head in enumerate(heads, 1)) or "(none)"
    if not stop:
        return f"[ok] procedure {name}: {len(heads)} steps ran\n{ran}\n{last}"
    left = "\n".join(f"{i}. {line}" for i, line in enumerate(rest, len(heads) + 1))
    return (f"procedure {name} stopped at step {len(heads) + 1} of {len(heads) + len(rest)}: {stop}\n"
            f"ran:\n{ran}\nnot run (finish these by hand, then save the procedure again):\n{left}")
