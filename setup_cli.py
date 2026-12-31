"""Guided setup for web-search-mcp: what is connected, what is not, and how to fix it.
  uv run setup_cli.py                    guided walkthrough of what is not ready, most valuable first
  uv run setup_cli.py status [--json] [group]   groups: keys infra llm logins personal
  uv run setup_cli.py doctor             deep-check everything (logs in, probes Chrome) and list fixes
  uv run setup_cli.py connect <source>   start connecting; hands back for the part only you can do
  uv run setup_cli.py set-key ENV_NAME   prompts without echo, writes .env (chmod 600); never prints it
  uv run setup_cli.py test <source>      fresh check of one source
  uv run setup_cli.py stealth-browser    install the stealth browser (Camoufox), in the version this server can open
  uv run setup_cli.py open-chrome <site> open that site's login page in the agent Chrome
  uv run setup_cli.py export-cookies F   the agent Chrome's logins into F; import-cookies F loads them on a server
  uv run setup_cli.py export-env F       a .env for a Linux server (LLM keys resolved, auth token added)
  uv run setup_cli.py login-save SITE    save a site's username and password for the browser tool (asked here,
                                         never through the agent); login-list, login-remove SITE
  uv run setup_cli.py profile-add NAME [--message FILE]   a profile for another person: own token, Chrome, logins,
                                         watches, files; --message writes the onboarding message for their agent;
                                         profile-list, profile-token NAME [--message FILE], profile-remove NAME
  uv run setup_cli.py agent-token NAME   a token for that person's agent (or owner's): the same browser, but it can't act as the person
  uv run setup_cli.py onboarding FILE    the same message for the owner's own computers (MCP_AUTH_TOKEN)
  uv run setup_cli.py --profile NAME CMD any command above for that person (e.g. telegram-login, login-save SITE)
Set WSM_ENV_FILE to use another env file (tests)."""
import argparse
import asyncio
import getpass
import json
import os
import sys
from pathlib import Path

import accounts

COLOURS = {"ready": "32", "needs_key": "33", "needs_login": "33", "waiting_for_user": "36", "broken": "31",
           "disabled": "90", "unknown": "90"}
USE_COLOUR = sys.stdout.isatty() and "NO_COLOR" not in os.environ


# A stable Camoufox build the camoufox package in uv.lock can open. `python -m camoufox fetch` installs the latest one, which
# has been renamed (Camoucat) and can't be opened, and it only finds builds among GitHub's 30 latest releases, so this one
# is installed by its address. When the package is upgraded, change these too.
STEALTH_BUILD = ("158.0.1", "beta.41")
STEALTH_SHA256 = {
    "mac.arm64": "9038f86d666c9780b6fff199d488737b8596c01f24e3e517845a0ecfb0cf8add",
    "mac.x86_64": "1afd6caa1e82caa41a4f56d8519f673e36b0835700b1c9c904e78a84c5711f3a",
    "lin.arm64": "60e25f6eb95e13d9ec655bc02913d51057e669cb31542e6ace9d2190ab5380af",
    "lin.x86_64": "3f2eb1d0451fa58e45e43e55f5e6181565069791ae60c0574f0ceb1f01341c33",
    "win.x86_64": "2644bd14f1cc345c768f6a70b576bcc87eb3d0bf0df54856d6fe0bbc3027515f",
}


def install_stealth_browser() -> int:
    """Install STEALTH_BUILD (about 1.2 GB to download) and make it the active one; nothing to do when a working one is there."""
    import fetch

    if not (problem := fetch.camoufox_problem()):
        print("the stealth browser is installed and can be opened")
        return 0
    print(problem.split(":")[0])
    from camoufox import multiversion, pkgman
    from camoufox.addons import DefaultAddons, maybe_download_addons
    from camoufox.geolocation import download_mmdb

    repo = pkgman.RepoConfig.get_default()
    version, build = STEALTH_BUILD
    platform = f"{pkgman.OS_NAME}.{repo.get_arch()}"
    if platform not in STEALTH_SHA256:
        print(f"error: no stealth browser build for {platform}", file=sys.stderr)
        return 1
    url = f"https://github.com/daijro/camoufox/releases/download/v{version}-{build}/camoufox-{version}-{build}-{platform}.zip"
    chosen = pkgman.AvailableVersion(version=pkgman.Version(build=build, version=version), url=url, is_prerelease=False,
                                     sha256=STEALTH_SHA256[platform])
    pkgman.CamoufoxFetcher(repo_config=repo, selected_version=chosen).install()  # checks the file against its sha256
    multiversion.set_active(f"browsers/{repo.name.lower()}/{multiversion.version_folder_name(version, build, chosen.sha8)}")
    download_mmdb()
    maybe_download_addons(list(DefaultAddons))
    if problem := fetch.camoufox_problem():
        print(f"error: {problem}", file=sys.stderr)
        return 1
    return 0


def login_cmd(cmd: str, site: str) -> int:
    """Saved logins: the agent fills them in with {{username}}/{{password}} or browser(action='login'), only on
    the site itself, and never sees the password."""
    import credentials
    if cmd == "login-list":
        saved = credentials.sites()
        print("\n".join(f"  {s}  ({u or 'no username'})" for s, u in sorted(saved.items())) or "  no saved logins")
        return 0
    if cmd == "login-remove":
        print("  removed" if credentials.remove(site) else f"  no saved login for {site}")
        return 0
    username = input(f"  username or email for {site}: ").strip()
    password = getpass.getpass(f"  password for {site} (not shown): ")
    if not password:
        print("  nothing saved: the password was empty")
        return 1
    saved = credentials.save(site, username, password)
    print(f"  saved the login for {saved}. It is filled in only on {saved} pages (over HTTPS, into forms that "
          f"post to {saved}). Save the host of the sign-in page itself (e.g. accounts.google.com); "
          f"*.{saved.removeprefix('*.')} covers every subdomain.")
    return 0


def paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOUR else text


def line(rec: dict) -> str:
    note = rec["last_error"] or rec["detail"]
    return f"  {paint(f'{rec['status']:<17}', COLOURS[rec['status']])}{rec['source']:<19}{note[:58]}"


def show_status(records: list[dict]) -> None:
    group = None
    for rec in records:
        if rec["group"] != group:
            group = rec["group"]
            print(paint(f"\n{group}", "1"))
        print(line(rec))
    counts: dict[str, int] = {}
    for rec in records:
        counts[rec["status"]] = counts.get(rec["status"], 0) + 1
    print("\n" + "  ".join(paint(f"{n} {s}", COLOURS[s]) for s, n in counts.items()))


def show_connect(result: dict) -> None:
    print(f"{paint(result['status'], COLOURS[result['status']])}  {result['source']}")
    if result.get("url"):
        print(f"  url: {result['url']}")
    if result.get("code"):
        print(f"  code: {result['code']}")
    print(f"  {result['instructions']}")


def prompt_key(name: str) -> None:
    if name not in accounts.ENV_NAMES:
        raise ValueError(f"{name} is not a setting this server reads")
    value = getpass.getpass(f"{name} (input hidden, Enter to skip): ")
    if not value.strip():
        print("  skipped")
        return
    saved = accounts.set_key(name, value)
    print(f"  saved {name} {saved['saved']} to {accounts.env_file()}; restart the server to use it")


async def walkthrough() -> None:
    records = await accounts.status()
    show_status(records)
    todo = [r for r in records if r["status"] != "ready" and r["group"] != "personal"
            and r["group"] != "llm"]
    todo.sort(key=lambda r: -r["value"])
    if not todo or not sys.stdin.isatty():
        return
    print(paint("\nWalkthrough: most valuable first. Enter = next, q = quit.", "1"))
    for rec in todo:
        print(f"\n{paint(rec['title'], '1')}  [{rec['status']}, {rec['cost']}]")
        print(f"  unlocks: {rec['what_it_unlocks']}\n  how: {rec['how_to_get']}")
        if rec["signup_url"]:
            print(f"  url: {rec['signup_url']}")
        keys = [e["name"] for e in rec["env"] if not e["set"]] if rec["status"] == "needs_key" else []
        if keys:
            answer = input("  [k] enter key now, Enter to skip, q to quit: ").strip().lower()
            if answer == "q":
                return
            if answer == "k":
                for name in keys:
                    prompt_key(name)
        elif rec["group"] == "logins" or rec["source"] == "chrome":
            answer = input("  [c] connect now, Enter to skip, q to quit: ").strip().lower()
            if answer == "q":
                return
            if answer == "c":
                show_connect(await accounts.begin_connect(rec["source"]))
        elif input("  Enter = next, q to quit: ").strip().lower() == "q":
            return


async def run(args) -> int:
    if args.cmd is None:
        await walkthrough()
    elif args.cmd == "status":
        records = await accounts.status(args.group or "", refresh=args.refresh)
        print(json.dumps(records, indent=1)) if args.json else show_status(records)
    elif args.cmd == "doctor":
        report = await accounts.doctor()
        if args.json:
            print(json.dumps(report, indent=1))
            return 0
        show_status(report["records"])
        print(paint("\nTo fix, most valuable first:", "1"))
        for fix in report["fix"]:
            print(f"  {fix['source']:<19}{fix['status']:<17}{fix['how_to_get'][:80]}")
    elif args.cmd == "connect":
        show_connect(await accounts.begin_connect(args.source))
    elif args.cmd == "open-chrome":
        show_connect(await accounts.begin_connect(f"chrome:{args.site.removeprefix('chrome:')}"))
    elif args.cmd == "test":
        rec = await accounts.test(args.source)
        print(line(rec))
        return 0 if rec["status"] == "ready" else 1
    elif args.cmd == "set-key":
        prompt_key(args.name)
    elif args.cmd in ("login-save", "login-list", "login-remove"):
        return login_cmd(args.cmd, getattr(args, "site", ""))
    elif args.cmd in ("export-cookies", "import-cookies", "export-env"):
        from pathlib import Path

        import migrate
        target = Path(args.file).expanduser()
        if args.cmd == "export-cookies":
            sites = [s for s in (args.sites or "").split(",") if s.strip()] or None
            n = await migrate.export_cookies(target, sites)
            print(f"  {n} cookies{' of ' + str(len(sites)) + ' sites' if sites else ' (every site)'} written to {target}"
                  " (0600; copy with scp, never git)")
        elif args.cmd == "import-cookies":
            print(f"  {await migrate.import_cookies(target)} cookies loaded into the agent Chrome")
        else:
            out = migrate.export_env(accounts.env_file(), target)
            print(f"  {len(out['written'])} settings written to {out['file']} (0600): " + ", ".join(out["written"]))
    return 0


def write_onboarding(target: str, token: str) -> str:
    """deploy/ONBOARDING.md with this server's address and the person's token filled in, written 0600: the one
    message a person's agent needs to install ws and walk them through every login."""
    server = os.environ.get("PUBLIC_URL", "").rstrip("/")
    if not server:
        raise ValueError("PUBLIC_URL is not set in .env: the message needs the server's public address")
    text = (Path(__file__).with_name("deploy") / "ONBOARDING.md").read_text()
    path = Path(target).expanduser()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(text.replace("__SERVER__", server).replace("__TOKEN_LINE__", "MCP_AUTH" + f"_TOKEN={token}")
                  .replace("__TOKEN__", token))
    os.chmod(path, 0o600)
    return str(path)


def profile_cmd(args) -> int:
    """Profiles: one per person, each with its own token, Chrome, logins, watches and files (profiles.py)."""
    import profiles

    if args.cmd == "profile-list":
        for name in profiles.names():
            info = profiles.registry().get(name, {})
            where = "state/" if name == profiles.OWNER else f"state/profiles/{name}/"
            print(f"{name:<16} {where:<26} chrome {profiles.chrome_url(name) or '(none on this server)'}"
                  + (f"  since {info['created']}" if info.get("created") else "  (token: MCP_AUTH_TOKEN)"))
        return 0
    if args.cmd == "profile-remove":
        url = profiles.chrome_url(args.name) if args.name in profiles.registry() else None
        if url:  # its Chrome: the idle stopper only looks after profiles that still exist
            import chrome
            try:
                asyncio.run(chrome.stop(url))
            except Exception:  # noqa: BLE001, S110 - not running
                pass
        profiles.remove(args.name, delete_files=args.delete_files)
        print(f"removed {args.name}" + (" and its files" if args.delete_files else
                                        f"; its files stay in state/profiles/{args.name}/ (--delete-files removes them)"))
        return 0
    if args.message and not os.environ.get("PUBLIC_URL"):  # checked before any token is made or replaced
        raise ValueError("PUBLIC_URL is not set in .env: the message needs the server's public address")
    token = profiles.add(args.name) if args.cmd == "profile-add" else profiles.new_token(args.name)
    print(f"{'made profile' if args.cmd == 'profile-add' else 'new token for'} {args.name}. Its token, shown only now:\n\n"
          f"  {token}\n\nGive it to that person only. It works at once (no restart). "
          f"Their sign-in page: PUBLIC_URL/signin?token=<token>")
    if args.message:
        print(f"\nThe message for their agent (install, sign-ins, Google, history): {write_onboarding(args.message, token)}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="web-search-mcp setup")
    p.add_argument("--profile", default="", help="act for this profile (setup_cli.py profile-list)")
    sub = p.add_subparsers(dest="cmd")
    for name, text in (("profile-add", "a profile for another person; prints its token once"),
                       ("profile-token", "a new token for a profile (the old one stops working)")):
        pa = sub.add_parser(name, help=text)
        pa.add_argument("name")
        pa.add_argument("--message", metavar="FILE", help="also write the onboarding message for their agent (0600)")
    at = sub.add_parser("agent-token", help="a token for a person's agent (NAME, or owner): same browser, but it can't answer approvals or act as the person")
    at.add_argument("name")
    sub.add_parser("profile-list", help="the profiles on this server")
    sub.add_parser("onboarding", help="the onboarding message for the owner's own computers, with MCP_AUTH_TOKEN"
                   ).add_argument("file")
    pr = sub.add_parser("profile-remove", help="forget a profile (its token stops working)")
    pr.add_argument("name")
    pr.add_argument("--delete-files", action="store_true", help="also delete its folder, logins included")
    st = sub.add_parser("status")
    st.add_argument("group", nargs="?", default="")
    st.add_argument("--json", action="store_true")
    st.add_argument("--refresh", action="store_true", help="ignore the 60 s cache")
    d = sub.add_parser("doctor")
    d.add_argument("--json", action="store_true")
    sub.add_parser("connect").add_argument("source")
    sub.add_parser("test").add_argument("source")
    sub.add_parser("set-key").add_argument("name", metavar="ENV_NAME")
    sub.add_parser("login-save", help="save a site's login for the browser tool (password asked without echo)"
                   ).add_argument("site")
    sub.add_parser("login-list", help="the saved logins (sites and usernames)")
    sub.add_parser("login-remove", help="forget a saved login").add_argument("site")
    sub.add_parser("open-chrome").add_argument("site")
    sub.add_parser("stealth-browser", help="install the stealth browser (Camoufox) in the version this server can open (about 1.2 GB)")
    sub.add_parser("telegram-login", help="log in to Telegram (phone, code, 2FA) in this terminal; read-only use")
    ec = sub.add_parser("export-cookies", help="the agent Chrome's cookies into FILE (0600), for a server")
    ec.add_argument("file")
    ec.add_argument("--sites", help="only these sites, comma-separated (github.com,reddit.com,z-library): a server gets "
                    "just the logins it needs")
    sub.add_parser("import-cookies", help="cookies from export-cookies into this machine's agent Chrome").add_argument("file")
    sub.add_parser("export-env", help="a .env for a Linux server into FILE (0600): LLM keys resolved, auth token added"
                   ).add_argument("file")
    args = p.parse_args()
    if args.profile:
        import profiles
        if args.profile not in profiles.names():
            print(f"error: no profile {args.profile!r}; see profile-list", file=sys.stderr)
            return 2
        profiles.PROFILE.set(args.profile)
    if args.cmd == "stealth-browser":
        return install_stealth_browser()
    if args.cmd == "onboarding":
        if not os.environ.get("MCP_AUTH_TOKEN"):
            print("error: MCP_AUTH_TOKEN is not set: this server has no token to hand out", file=sys.stderr)
            return 2
        print(f"written: {write_onboarding(args.file, os.environ['MCP_AUTH_TOKEN'])}")
        return 0
    if args.cmd == "agent-token":
        import profiles
        try:
            print(profiles.agent_token(args.name))
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        return 0
    if args.cmd and args.cmd.startswith("profile-"):
        try:
            return profile_cmd(args)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    if args.cmd == "telegram-login":  # runs its own event loop, so it must not be inside run()
        import personal_chat
        try:
            personal_chat.telegram_login()
        except (PermissionError, RuntimeError, KeyboardInterrupt) as e:
            print(f"error: {e}" if str(e) else "", file=sys.stderr)
            return 2
        return 0
    try:
        return asyncio.run(run(args))
    except (ValueError, KeyboardInterrupt) as e:
        print(f"error: {e}" if str(e) else "", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
