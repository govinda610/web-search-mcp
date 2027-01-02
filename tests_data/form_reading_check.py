"""What the page reader (browser_actions._parse) and the door (door.PAGE) see of a form, in a real Chrome: python tests_data/form_reading_check.py"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import browser_actions  # noqa: E402
import door  # noqa: E402

LONG = "So we can pronounce it correctly, what is the phonetic spelling of your name? (for example, Kristina would be chris-teen-uh)"
FORM = f"""<h1>Apply at Acme</h1>
<div><label for=a>Full name</label><input id=a required value="Nora Quill"></div>
<div><label for=x>Location</label><div><input role=combobox placeholder="Start typing..." value="Ajmer, India"></div></div>
<div><label for=q1>Have you trained a model from scratch?</label><div role=group><button type=button aria-pressed=false>Yes</button><button type=button aria-pressed=true>No</button><input type=checkbox name=q1 style="display:none"></div></div>
<fieldset><label for=z>Data consent</label><p>For four years.</p><span><input type=radio id=r1 name=c checked></span><label for=r1>I agree</label><span><input type=radio id=r2 name=c></span><label for=r2>No, I do not agree</label></fieldset>
<div><label for=w>Country</label><button id=w type=button aria-haspopup=listbox>India</button></div>
<div><label for=w2>Gender</label><button id=w2 type=button aria-haspopup=listbox>Select One</button></div>
<div><label>Mail</label></div><div><input placeholder="Your phone" value="555 0123"></div>
<div><label for=p>{LONG}</label><input id=p required></div>"""
FAILED = []


def ok(name, good, got=""):
    print(("ok   " if good else "FAIL ") + name, "" if good else got, flush=True)
    FAILED.extend([] if good else [name])


async def main():
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        chrome = await p.chromium.launch(channel="chrome", headless=True)
        page = await chrome.new_page()
        await page.set_content(FORM)
        cdp = await page.context.new_cdp_session(page)
        lines = [one["line"] for one in browser_actions._parse((await cdp.send("Accessibility.getFullAXTree"))["nodes"], 0)]
        seen = "\n".join(lines)
        ok("a long question is shown whole, and that it is required", any(LONG in line and line.endswith(" required") for line in lines), seen)
        no = next(i for i, line in enumerate(lines) if '"No"' in line)
        ok("which of two buttons is pressed", lines[no].endswith(" pressed") and not lines[no - 1].endswith("pressed"), seen)
        ok("the question stands above the buttons, once", "trained a model" in lines[no - 2] and seen.count("trained a model") == 1, seen)
        ok("a box known by its placeholder gets its question", any("Location" in line for line in lines), seen)
        ok("a choice keeps its question", "Data consent" in seen and 'text "I agree"' not in seen, seen)
        values = (await page.evaluate(door.PAGE))["values"]
        for pair in (["Full name", "Nora Quill"], ["Location", "Ajmer, India"], ["Have you trained a model from scratch?", "No"], ["Data consent", "I agree"], ["Country", "India"], ["Your phone", "555 0123"]):
            ok(f"the door reads: {pair[0]}", pair in values, values)
        ok("...and nothing that was not answered", not any(value.lower().startswith("select") or question == "Gender" for question, value in values), values)
        await chrome.close()
    sys.exit(1 if FAILED else 0)

asyncio.run(main())
