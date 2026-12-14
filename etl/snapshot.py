"""Paczka gotowych odpowiedzi API dla domyślnych widoków strony (web/static/snapshot.json).

Strona ładuje ją jednym plikiem razem z resztą zasobów i nie musi pytać API o to,
co widać zaraz po wejściu. Zapytania spoza paczki (filtry, wyszukiwarka) idą do API.
Uruchamiać po każdym przebudowaniu bazy, przed `npm run build`:

    .venv/bin/python etl/snapshot.py
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from a2wsgi import ASGIMiddleware  # noqa: E402

from api.main import app  # noqa: E402

# Zapytania, które strona wysyła bez żadnej akcji użytkownika (zebrane z przeglądarki).
URLS = [
    "/api/meta",
    "/api/regions?level=pow",
    "/api/regions/highlights",
    "/api/occupations/groups",
    "/api/categories/top-occupations?limit=5",
    "/api/skills/movers?window=ytd&by=pp&limit=8&min_share=0.2",
    "/api/skills/new?window=ytd&limit=18&min_n=150&min_ratio=3",
    "/api/skills/top?window=ytd&category=prof&limit=10",
    "/api/categories/trend?freq=quarter",
    "/api/offers/structure?by=source&window=ytd&limit=20",
    "/api/offers/timeseries",
    "/api/categories/trend?freq=month",
    "/api/headlines?window=ytd",
    "/api/skills/top?window=ytd&limit=20",
    "/api/skills/top?window=ytd&category=it&limit=8",
    "/api/skills/top?window=ytd&category=lang&limit=6",
    "/api/offers/structure?by=kzis1&window=ytd&limit=20",
    "/api/offers/structure?by=kzis1",
    "/api/regions?level=pow&period=cur",
    "/api/regions?level=woj&period=cur",
    "/api/regions/profile?region=mazowieckie%7Cwarszawa&level=pow&period=cur&digits=2&limit=8",
]
# Te same widoki dla drugiego okresu (ostatni kwartał).
URLS += [u.replace("window=ytd", "window=quarter") for u in URLS if "window=ytd" in u]

_wsgi = ASGIMiddleware(app)


def get(url: str) -> tuple[int, bytes]:
    path, _, query = url.partition("?")
    status: list[str] = []
    environ = {
        "REQUEST_METHOD": "GET", "PATH_INFO": path, "QUERY_STRING": query, "SCRIPT_NAME": "",
        "SERVER_NAME": "localhost", "SERVER_PORT": "80", "SERVER_PROTOCOL": "HTTP/1.1",
        "wsgi.version": (1, 0), "wsgi.url_scheme": "http", "wsgi.input": io.BytesIO(b""),
        "wsgi.errors": sys.stderr, "wsgi.multithread": True, "wsgi.multiprocess": False, "wsgi.run_once": False,
    }
    body = b"".join(_wsgi(environ, lambda s, h, e=None: status.append(s)))
    return int(status[0].split()[0]), body


def main() -> None:
    out: dict[str, object] = {}
    for u in URLS:
        code, body = get(u)
        if code != 200:
            raise SystemExit(f"{u}: HTTP {code}")
        out[u] = json.loads(body)
        # Śledzenie zapytań zależnych od odpowiedzi: wykres AI w grupie zawodów z nagłówków.
        if u.startswith("/api/headlines"):
            for it in out[u]["items"]:  # type: ignore[index]
                if it.get("id") == "ai" and it.get("kzis"):
                    extra = f"/api/categories/trend?freq=month&kzis={it['kzis']}"
                    if extra not in out:
                        c, b = get(extra)
                        if c == 200:
                            out[extra] = json.loads(b)
    dst = ROOT / "web" / "static" / "snapshot.json"
    dst.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{dst.relative_to(ROOT)}: {len(out)} odpowiedzi, {dst.stat().st_size / 1024:.0f} kB")


if __name__ == "__main__":
    main()
