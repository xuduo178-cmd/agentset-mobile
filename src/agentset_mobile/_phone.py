"""Fixed, packaged phone shell. No path is resolved from user input."""

from base64 import b64encode
from functools import cache
from hashlib import sha256
from importlib.resources import files


_ASSETS = {
    "/": ("index.html", b"text/html; charset=utf-8"),
    "/style.css": ("style.css", b"text/css; charset=utf-8"),
    "/app.js": ("app.js", b"text/javascript; charset=utf-8"),
    "/outbox.js": ("outbox.js", b"text/javascript; charset=utf-8"),
    "/migration.js": ("migration.js", b"text/javascript; charset=utf-8"),
    "/voice.js": ("voice.js", b"text/javascript; charset=utf-8"),
    "/migration": ("migration.html", b"text/html; charset=utf-8"),
    "/migration-review.js": ("migration-review.js", b"text/javascript; charset=utf-8"),
    "/migration-export": ("export.html", b"text/html; charset=utf-8"),
    "/export.js": ("export.js", b"text/javascript; charset=utf-8"),
    "/service-worker.js": ("service-worker.js", b"text/javascript; charset=utf-8"),
}
_POLICY = (
    b"default-src 'none'; script-src 'self'%s; style-src 'self'; connect-src 'self'; "
    b"worker-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def is_shell(path: str) -> bool:
    return path in _shell()


@cache
def _shell():
    package = files("agentset_mobile").joinpath("phone")
    assets = {route: (package.joinpath(name).read_bytes(), media_type)
              for route, (name, media_type) in _ASSETS.items()}
    prompt = package.joinpath("shell-reload.js").read_bytes()
    bootstrap = package.joinpath("shell-bootstrap.js").read_bytes().replace(
        b"__RELOAD_PROMPT__", prompt,
    )
    legacy = package.joinpath("legacy-reload.js").read_bytes().replace(
        b"__RELOAD_PROMPT__", prompt,
    )
    digest = sha256()
    for body in [*(body for body, _ in assets.values()), bootstrap, legacy]:
        digest.update(sha256(body).digest())
    release = digest.hexdigest().encode("ascii")
    prefix = "/_phone/" + release.decode("ascii")
    inline_hash = b" 'sha256-" + b64encode(sha256(bootstrap).digest()) + b"'"
    served = {}
    for route, (body, media_type) in assets.items():
        if media_type.startswith(b"text/html"):
            body = body.replace(b"__SHELL_BOOTSTRAP__", bootstrap)
            body = body.replace(b"__SHELL_DIGEST__", release)
            served[route] = (body, media_type, _POLICY % inline_hash)
        elif route == "/service-worker.js":
            # Existing registrations check this stable URL for Worker updates.
            served[route] = (body.replace(b"__SHELL_DIGEST__", release), media_type, _POLICY % b"")
        else:
            served[prefix + route] = (body, media_type, _POLICY % b"")
            # Pre-versioning Workers fetch a missing script from its bare URL.
            # That URL must never serve a new application module to an old document.
            if route.endswith(".js"):
                served[route] = (legacy, media_type, _POLICY % b"")
    served[prefix + "/index.html"] = served["/"]
    # Neither the legacy nor current Worker intercepts this recovery navigation.
    served["/reload"] = served["/"]
    return served


async def send_shell(send, path: str, *, head: bool):
    body, media_type, policy = _shell()[path]
    await send({
        "type": "http.response.start", "status": 200,
        "headers": [
            (b"content-type", media_type),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
            (b"content-security-policy", policy),
            (b"referrer-policy", b"no-referrer"),
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"permissions-policy", b"microphone=(self), camera=(), geolocation=()"),
        ],
    })
    await send({"type": "http.response.body", "body": b"" if head else body})
