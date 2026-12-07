"""WebAuthn relying-party and step-up window configuration (SA5 BE-01): how it is read, and what the API refuses.

`relying_party` and `step_up_max_age_seconds` are the readers app/step_up.py and app/security.py use. `problems` is
checked once at start-up by app/main.py, and before a deployment by .github/workflows/deploy-environment.yml
(``python -m app.webauthn_config``). Documented in docs/ci-cd.md, "WebAuthn step-up configuration".

The checks refuse a configuration that cannot work in a browser, and a deployed environment left on development
defaults. They change no authentication policy: the RP ID and origins are derived as before, the step-up window
default is unchanged, and the ceremonies verify the same things. A configuration that passes is not an approval of
the step-up policy: first-key enrolment, recovery, independent approval, attestation and the window's length are
open owner decisions.

Only the standard library is imported, so the deployment check runs without a database or the API's settings.
"""
from __future__ import annotations

import ipaddress
import os
import re
import sys
from collections.abc import Mapping
from urllib.parse import urlsplit

DEFAULT_ORIGINS = "http://localhost:5173"  # the API's own ZA_CORS default (app/main.py)
DEFAULT_RP_NAME = "Zoiko Assure"
DEFAULT_STEP_UP_MAX_AGE = "300"
# ZA_ENVIRONMENT values that keep the development defaults (unset counts as development, as for app/devmigrate.py's
# and app/security.py's checks). Any other value is a deployed environment such as staging or production.
DEVELOPMENT_ENVIRONMENTS = frozenset({"", "development", "test"})
_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def relying_party(environ: Mapping[str, str] | None = None) -> tuple[str, str, list[str]]:
    """(RP ID, RP name, accepted origins), derived exactly as app/step_up.py always has: the origins from
    ZA_WEBAUTHN_ORIGINS, else ZA_CORS, else http://localhost:5173 (comma-separated, trimmed, trailing "/" removed); the
    RP ID from ZA_WEBAUTHN_RP_ID, else the first origin's host, else "localhost"; the RP name from ZA_WEBAUTHN_RP_NAME,
    else "Zoiko Assure"."""
    env = _env(environ)
    origins = [o.strip().rstrip("/") for o in (env.get("ZA_WEBAUTHN_ORIGINS")
                                               or env.get("ZA_CORS", DEFAULT_ORIGINS)).split(",") if o.strip()]
    rp_id = env.get("ZA_WEBAUTHN_RP_ID") or (urlsplit(origins[0]).hostname if origins else None) or "localhost"
    return rp_id, env.get("ZA_WEBAUTHN_RP_NAME", DEFAULT_RP_NAME), origins


def step_up_max_age_seconds(environ: Mapping[str, str] | None = None) -> int:
    """ZA_STEP_UP_MAX_AGE_SECONDS as a whole number of seconds (default 300, read as Python's int() reads it). Raises
    ValueError for anything else, and for 0 or less, which would leave no step-up ever fresh."""
    raw = _env(environ).get("ZA_STEP_UP_MAX_AGE_SECONDS", DEFAULT_STEP_UP_MAX_AGE)
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        seconds = None
    if seconds is None or seconds < 1:
        raise ValueError(f"ZA_STEP_UP_MAX_AGE_SECONDS must be a whole number of seconds, 1 or more (it is {raw!r})")
    return seconds


def deployed(environ: Mapping[str, str] | None = None) -> bool:
    """Whether ZA_ENVIRONMENT names a deployed environment (anything but unset, development or test)."""
    return (_env(environ).get("ZA_ENVIRONMENT") or "").strip().lower() not in DEVELOPMENT_ENVIRONMENTS


def _is_localhost(host: str) -> bool:
    return host == "localhost" or host.endswith(".localhost")


def _rp_id_problem(rp_id: str) -> str | None:
    if not rp_id.strip():
        return "ZA_WEBAUTHN_RP_ID is blank: name the domain the security keys belong to, such as assure.example"
    try:
        ipaddress.ip_address(rp_id.strip("[]"))
        return f"ZA_WEBAUTHN_RP_ID is an IP address ({rp_id!r}); WebAuthn needs a domain name"
    except ValueError:
        pass
    if len(rp_id) > 253 or not all(_LABEL.fullmatch(label) for label in rp_id.split(".")):
        return (f"ZA_WEBAUTHN_RP_ID must be a lower-case domain name without scheme, port, path or spaces, such as "
                f"assure.example (it is {rp_id!r})")
    return None


def _origin_problem(origin: str, rp_id: str, source: str) -> str | None:
    """Why `origin` (an entry of `source`) can never complete a WebAuthn ceremony for `rp_id`, or None."""
    try:
        u = urlsplit(origin)
        host, port = u.hostname, u.port
    except ValueError:
        host = port = u = None
    if (u is None or u.scheme not in ("https", "http") or not host or u.path or u.query or u.fragment
            or "@" in u.netloc or "*" in origin):
        return (f"{source}: {origin!r} is not an origin; write scheme://host[:port] with no path, such as "
                f"https://app.assure.example")
    if origin != origin.lower():
        return f"{source}: {origin!r} must be written in lower case, as browsers send it"
    if (u.scheme, port) in (("https", 443), ("http", 80)):
        return f"{source}: {origin!r} names its default port, which browsers leave out; remove :{port}"
    if u.scheme == "http" and not _is_localhost(host):
        return f"{source}: {origin!r} uses http; browsers allow WebAuthn over http only on localhost, so use https"
    if not (host == rp_id or host.endswith("." + rp_id)):
        return (f"{source}: {origin!r} cannot use the RP ID {rp_id!r}; its host must be {rp_id} or end with "
                f".{rp_id}")
    return None


def problems(environ: Mapping[str, str] | None = None) -> list[str]:
    """Every reason the WebAuthn and step-up configuration is refused; empty when it is accepted.

    Everywhere: the step-up window is a whole number of seconds, 1 or more; an RP name that is set is not blank; an RP
    ID that is set is a lower-case domain name; ZA_WEBAUTHN_ORIGINS, when set, lists only origins that can use the RP
    ID; an RP ID set with the origins left to ZA_CORS needs at least one ZA_CORS origin that can use it.
    In a deployed environment (see `deployed`): ZA_WEBAUTHN_RP_ID and ZA_WEBAUTHN_ORIGINS are both set, and the RP ID
    is not localhost, so every origin is https. With neither variable set outside a deployed environment, the
    development defaults derived from ZA_CORS are used unchecked, as before."""
    env = _env(environ)
    out: list[str] = []
    try:
        step_up_max_age_seconds(env)
    except ValueError as e:
        out.append(str(e))
    name = env.get("ZA_WEBAUTHN_RP_NAME")
    if name is not None and not name.strip():
        out.append("ZA_WEBAUTHN_RP_NAME is blank: leave it unset for 'Zoiko Assure', or name the service")
    explicit_rp, explicit_origins = env.get("ZA_WEBAUTHN_RP_ID") or "", env.get("ZA_WEBAUTHN_ORIGINS") or ""
    if deployed(env):
        stage = env.get("ZA_ENVIRONMENT", "").strip()
        for var, value in (("ZA_WEBAUTHN_RP_ID", explicit_rp), ("ZA_WEBAUTHN_ORIGINS", explicit_origins)):
            if not value:
                out.append(f"{var} is required when ZA_ENVIRONMENT is {stage!r}: deployed environments do not derive "
                           f"WebAuthn settings from ZA_CORS")
    if not (explicit_rp or explicit_origins):
        return out  # the development defaults (in a deployed environment, already refused above)
    try:
        rp_id, _, origins = relying_party(env)
    except ValueError as e:  # an origin urlsplit cannot read decides the RP ID
        return out + [f"the WebAuthn origins cannot be read: {e}"]
    if explicit_rp and (p := _rp_id_problem(explicit_rp)):
        return out + [p]
    if deployed(env) and _is_localhost(rp_id):
        out.append(f"ZA_WEBAUTHN_RP_ID is {rp_id!r}, a development value, in deployed environment "
                   f"{env.get('ZA_ENVIRONMENT', '').strip()!r}")
    if explicit_origins:
        if not origins:
            out.append("ZA_WEBAUTHN_ORIGINS lists no origin")
        out += [p for o in origins if (p := _origin_problem(o, rp_id, "ZA_WEBAUTHN_ORIGINS"))]
    elif not deployed(env) and not any(_origin_problem(o, rp_id, "ZA_CORS") is None for o in origins):
        out.append(f"no ZA_CORS origin can use ZA_WEBAUTHN_RP_ID {rp_id!r}: set ZA_WEBAUTHN_ORIGINS to the frontend "
                   f"origin(s) on that domain")
    return out


def main(argv: list[str] | None = None) -> int:
    """``python -m app.webauthn_config [--frontend-url URL]``: check this environment's configuration, as the API does
    at start-up. With --frontend-url, that origin must also be one of the accepted origins. Prints each problem on
    its own line and exits 1, or prints the accepted configuration and exits 0."""
    import argparse
    parser = argparse.ArgumentParser(prog="python -m app.webauthn_config", description=main.__doc__)
    parser.add_argument("--frontend-url", default="", help="the frontend's origin, which must be accepted")
    args = parser.parse_args(argv)
    found = problems()
    if not found:
        rp_id, rp_name, origins = relying_party()
        frontend = args.frontend_url.strip().rstrip("/")
        if frontend and frontend not in origins:
            found.append(f"ZA_WEBAUTHN_ORIGINS must list the frontend origin {frontend!r} (it lists {origins})")
    if found:
        print("\n".join(found))
        return 1
    stage = (os.environ.get("ZA_ENVIRONMENT") or "").strip() or "unset (development)"
    print(f"WebAuthn configuration accepted for ZA_ENVIRONMENT={stage}: RP ID {rp_id!r}, origins {origins}, "
          f"RP name {rp_name!r}, step-up window {step_up_max_age_seconds()} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
