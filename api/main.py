"""Umiejętności w ofertach pracy (IBE PIB). REST API nad bazą agregatów (data/agg.duckdb).

Uruchomienie:  .venv/bin/uvicorn api.main:app --port 8000
Dokumentacja:  http://localhost:8000/docs

API czyta wyłącznie agregaty: żadna pojedyncza oferta nie jest tu dostępna.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import duckdb
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("AGG_DB", ROOT / "data" / "agg.duckdb"))
WEB_BUILD = ROOT / "web" / "build"

CATEGORIES: dict[str, str] = {
    "prof": "zawodowe",
    "soft": "miękkie",
    "lang": "językowe",
    "it": "cyfrowe (IT)",
    "green": "zielone",
    "ai": "sztuczna inteligencja (AI)",
}
Window = Literal["ytd", "quarter"]
Category = Literal["prof", "soft", "lang", "it", "green", "ai"]

app = FastAPI(
    title="Umiejętności w ofertach pracy - IBE PIB (wersja testowa)",
    description=(
        "Zapotrzebowanie na umiejętności w internetowych ofertach pracy w Polsce. "
        "Dane zagregowane z 10 największych serwisów z ofertami pracy; odsetki liczone "
        "względem liczby unikatowych ofert. Każdy punkt końcowy zwracający tabelę "
        "przyjmuje `format=csv`."
    ),
    version="0.1.0",
)
app.add_middleware(GZipMiddleware, minimum_size=1500)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"])

# Pamięć podręczna odpowiedzi: baza jest tylko do odczytu, więc to samo zapytanie ma zawsze
# tę samą odpowiedź (do restartu aplikacji po podmianie bazy).
_RESP: dict[str, tuple[bytes, dict[str, str]]] = {}
_RESP_MAX = 3000
_CACHE_CONTROL = "public, max-age=3600"


@app.middleware("http")
async def _cache_api(request: Request, call_next):
    if request.method != "GET" or not request.url.path.startswith("/api/"):
        return await call_next(request)
    key = "|".join((
        request.url.path,
        request.url.query,
        "gz" if "gzip" in request.headers.get("accept-encoding", "") else "",
        "o" if "origin" in request.headers else "",
    ))
    hit = _RESP.get(key)
    if hit:
        return Response(content=hit[0], headers=hit[1])
    resp = await call_next(request)
    body = b"".join([chunk async for chunk in resp.body_iterator])
    headers = {k: v for k, v in resp.headers.items() if k.lower() != "content-length"}
    if resp.status_code == 200:
        headers["Cache-Control"] = _CACHE_CONTROL
        if len(_RESP) < _RESP_MAX:
            _RESP[key] = (body, headers)
    return Response(content=body, status_code=resp.status_code, headers=headers)


_con: duckdb.DuckDBPyConnection | None = None
_con_pid = 0


def _db() -> duckdb.DuckDBPyConnection:
    """Połączenie otwierane przy pierwszym zapytaniu, osobno w każdym procesie
    (serwery WSGI rozwidlają procesy po imporcie aplikacji)."""
    global _con, _con_pid
    if _con is None or _con_pid != os.getpid():
        _con = duckdb.connect(str(DB_PATH), read_only=True)
        _con_pid = os.getpid()
    return _con


def q(sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cur = _db().cursor()
    cur.execute(sql, list(params))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def out(rows: list[dict[str, Any]], fmt: str, **extra: Any) -> Any:
    """Tabela jako JSON ({rows, ...}) albo CSV."""
    if fmt == "csv":
        buf = io.StringIO()
        if rows:
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        return PlainTextResponse(buf.getvalue(), media_type="text/csv; charset=utf-8")
    return {**extra, "rows": rows}


# --- Okresy ---------------------------------------------------------------------


def _shift(d: date, months: int) -> date:
    idx = d.year * 12 + d.month - 1 + months
    return date(idx // 12, idx % 12 + 1, 1)


@lru_cache
def _meta() -> dict[str, Any]:
    m = q("SELECT * FROM meta")[0]
    gaps = q("SELECT month, category FROM gaps")
    return {**m, "gaps": gaps}


def _all_months() -> list[date]:
    m = _meta()
    out_, d = [], m["first_month"]
    while d <= m["last_month"]:
        out_.append(d)
        d = _shift(d, 1)
    return out_


def window_months(window: Window) -> tuple[list[date], list[date], str, str]:
    """Miesiące okresu bieżącego i porównawczego (rok wcześniej) + etykiety.

    Okres kończy się na ostatnim miesiącu, dla którego są umiejętności. Nowsze miesiące
    (same oferty) widać w szeregach czasowych, ale nie wchodzą do porównań.
    """
    last: date = _meta()["last_skill_month"]
    if window == "quarter":
        # ostatni pełny kwartał
        end = last if last.month % 3 == 0 else _shift(last, -(last.month % 3))
        cur = [_shift(end, -2), _shift(end, -1), end]
        qn = ["I", "II", "III", "IV"][(end.month - 1) // 3]
        labels = (f"{qn} kw. {end.year}", f"{qn} kw. {end.year - 1}")
    else:
        cur = [date(last.year, m, 1) for m in range(1, last.month + 1)]
        rng = "I" if last.month == 1 else f"I–{_roman(last.month)}"
        labels = (f"{rng} {last.year}", f"{rng} {last.year - 1}")
    prev = [_shift(d, -12) for d in cur]
    return cur, prev, labels[0], labels[1]


def _roman(n: int) -> str:
    return ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII"][n - 1]


def _gap_set() -> set[tuple[str, date]]:
    return {(g["category"], g["month"]) for g in _meta()["gaps"]}


def win_values(window: Window, cats: list[str]) -> tuple[str, dict[str, bool]]:
    """Tabela VALUES (category, month, side) z pominięciem miesięcy z luką w danych.

    Jeżeli w danej kategorii miesiąc ma lukę, wypada on z obu porównywanych okresów.
    Zwraca też informację, dla których kategorii okres został zawężony.
    """
    cur, prev, _, _ = window_months(window)
    gaps = _gap_set()
    vals, narrowed = [], {}
    for c in cats:
        for a, b in zip(cur, prev):
            if (c, a) in gaps or (c, b) in gaps:
                narrowed[c] = True
                continue
            vals.append(f"('{c}', DATE '{a}', 'cur')")
            vals.append(f"('{c}', DATE '{b}', 'prev')")
    return "(VALUES " + ", ".join(vals) + ") AS win(category, month, side)", narrowed


def _kzis_ok(kzis: str) -> str:
    if kzis and (not kzis.isdigit() or len(kzis) not in (1, 2, 6)):
        raise HTTPException(422, "kzis: podaj 1, 2 albo 6 cyfr kodu KZiS")
    return kzis


def kzis_name(code: str) -> str | None:
    r = q("SELECT name FROM kzis WHERE code = ?", [code])
    return r[0]["name"] if r else None


# --- Rdzeń: tabela umiejętności ------------------------------------------------------


@lru_cache(maxsize=512)
def skill_table(window: Window, kzis: str, category: str | None) -> tuple[dict[str, Any], ...]:
    """Umiejętności z liczbą ofert i odsetkiem w okresie bieżącym i rok wcześniej."""
    cats = [category] if category else list(CATEGORIES)
    win, _ = win_values(window, cats)
    like = kzis + "%"
    if len(kzis) == 6:
        if window != "ytd":
            raise HTTPException(422, "Dla pojedynczego zawodu dostępny jest tylko okres ytd")
        last = _meta()["last_skill_month"]
        agg = f"""
            SELECT x.skill_id, CASE WHEN x.year = {last.year} THEN 'cur' ELSE 'prev' END AS side,
                   sum(x.n) AS n
            FROM skill_k6 x JOIN skills s USING (skill_id)
            WHERE x.kzis6 = ? AND s.category IN ({", ".join(repr(c) for c in cats)})
            GROUP BY ALL"""
        params = [like, kzis]
    else:
        agg = f"""
            SELECT x.skill_id, win.side, sum(x.n) AS n
            FROM skill_m x JOIN skills s USING (skill_id)
            JOIN {win} ON win.month = x.month AND win.category = s.category
            WHERE x.kzis2 LIKE ?
            GROUP BY ALL"""
        params = [like, like]
    rows = q(
        f"""
        WITH base AS (
            SELECT win.category, win.side, sum(o.n) AS n
            FROM {win} JOIN offers_m o ON o.month = win.month
            WHERE o.kzis6 LIKE ? GROUP BY ALL
        ), agg AS ({agg}), p AS (
            SELECT skill_id,
                   coalesce(sum(n) FILTER (side = 'cur'), 0) AS n_cur,
                   coalesce(sum(n) FILTER (side = 'prev'), 0) AS n_prev
            FROM agg GROUP BY skill_id
        )
        SELECT s.skill_id, s.name, s.category, p.n_cur::BIGINT AS n, p.n_prev::BIGINT AS n_prev,
               100.0 * p.n_cur / bc.n AS share,
               100.0 * p.n_prev / bp.n AS share_prev
        FROM p JOIN skills s USING (skill_id)
        LEFT JOIN base bc ON bc.category = s.category AND bc.side = 'cur'
        LEFT JOIN base bp ON bp.category = s.category AND bp.side = 'prev'
        ORDER BY p.n_cur DESC, s.name
        """,
        params,
    )
    for r in rows:
        sc, sp = r["share"] or 0.0, r["share_prev"] or 0.0
        r["share"], r["share_prev"] = round(sc, 3), round(sp, 3)
        r["delta_pp"] = round(sc - sp, 3)
        r["change_pct"] = round(100 * (sc / sp - 1), 1) if sp > 0 else None
        # ile razy wzrósł odsetek ofert (None: rok wcześniej umiejętność nie występowała)
        r["ratio"] = round(sc / sp, 1) if sp > 0 else None
    return tuple(rows)


def _window_info(window: Window, kzis: str = "") -> dict[str, Any]:
    cur, prev, lc, lp = window_months(window)
    _, narrowed = win_values(window, list(CATEGORIES))
    return {
        "window": window,
        "label": lc,
        "label_prev": lp,
        "kzis": kzis or None,
        "kzis_name": kzis_name(kzis) if kzis else None,
        "narrowed_categories": sorted(narrowed),
    }


# --- Meta ---------------------------------------------------------------------------


@app.get("/api/meta", tags=["meta"], summary="Zakres danych, słowniki, uwagi o jakości")
def meta() -> dict[str, Any]:
    m = _meta()
    ytd = window_months("ytd")
    qtr = window_months("quarter")
    return {
        "first_month": m["first_month"],
        "last_month": m["last_month"],
        "last_skill_month": m["last_skill_month"],
        "offers_all": m["offers_all"],
        "offers_unique": m["offers_unique"],
        "offers_with_skills": m["offers_with_skills"],
        "skill_mentions": m["skill_mentions"],
        "built_at": m["built_at"],
        "n_skills": q("SELECT count(*) AS n FROM skills")[0]["n"],
        "n_occupations": q("SELECT count(DISTINCT kzis6) AS n FROM offers_m")[0]["n"],
        "categories": [{"id": k, "label": v} for k, v in CATEGORIES.items()],
        "sources": q("SELECT source, label FROM sources ORDER BY label"),
        "windows": {
            "ytd": {"label": ytd[2], "label_prev": ytd[3]},
            "quarter": {"label": qtr[2], "label_prev": qtr[3]},
        },
        "quality": {
            "gaps": m["gaps"],
            "no_dedup_months": [r["month"] for r in q("SELECT month FROM dedup_m WHERE no_dedup ORDER BY month")],
            # miesiące dołożone z osobnych plików: deduplikacja uproszczona, bez umiejętności
            "extra_months": q("SELECT month, n_all, n FROM extra_months ORDER BY month"),
        },
    }


# --- Oferty --------------------------------------------------------------------------


@app.get("/api/offers/timeseries", tags=["oferty"], summary="Liczba ofert miesiąc po miesiącu")
def offers_timeseries(
    by: Literal["total", "source", "kzis1"] = "total",
    kzis: str = Query("", description="Filtr: 1, 2 albo 6 cyfr kodu KZiS"),
    format: Literal["json", "csv"] = "json",
) -> Any:
    like = _kzis_ok(kzis) + "%"
    if by == "source":
        key, join = "s.label", "JOIN sources s USING (source_id)"
    elif by == "kzis1":
        key, join = "k.name", "JOIN kzis k ON k.code = o.kzis6[1:1]"
    else:
        key, join = "'ogółem'", ""
    rows = q(
        f"""
        SELECT o.month, {key} AS series, sum(o.n)::BIGINT AS n, sum(o.n_all)::BIGINT AS n_all
        FROM offers_m o {join}
        WHERE o.kzis6 LIKE ? GROUP BY ALL ORDER BY 1, 2
        """,
        [like],
    )
    return out(rows, format, kzis=kzis or None, kzis_name=kzis_name(kzis) if kzis else None)


@app.get("/api/offers/structure", tags=["oferty"], summary="Struktura ofert: źródła albo grupy zawodów")
def offers_structure(
    by: Literal["source", "kzis1", "kzis2", "kzis6"] = "kzis1",
    window: Window = "ytd",
    limit: int = Query(50, ge=1, le=3000),
    format: Literal["json", "csv"] = "json",
) -> Any:
    cur, prev, _, _ = window_months(window)
    if by == "source":
        key, name, join = "s.source", "s.label", "JOIN sources s USING (source_id)"
    else:
        n = int(by[-1])
        key, name = f"o.kzis6[1:{n}]", "k.name"
        join = f"LEFT JOIN kzis k ON k.code = o.kzis6[1:{n}]"
    rows = q(
        f"""
        WITH t AS (
            SELECT {key} AS code, any_value({name}) AS name,
                   coalesce(sum(o.n) FILTER (o.month IN ?), 0)::BIGINT AS n,
                   coalesce(sum(o.n) FILTER (o.month IN ?), 0)::BIGINT AS n_prev
            FROM offers_m o {join} GROUP BY 1
        )
        SELECT code, name, n, n_prev,
               round(100.0 * n / sum(n) OVER (), 2) AS share,
               round(100.0 * n_prev / sum(n_prev) OVER (), 2) AS share_prev
        FROM t ORDER BY n DESC LIMIT ?
        """,
        [cur, prev, limit],
    )
    for r in rows:
        r["delta_pp"] = round(r["share"] - r["share_prev"], 2)
    return out(rows, format, **_window_info(window))


# --- Umiejętności ---------------------------------------------------------------------


@app.get("/api/skills/top", tags=["umiejętności"], summary="Najczęściej poszukiwane umiejętności")
def skills_top(
    category: Category | None = None,
    kzis: str = Query("", description="Filtr: 1, 2 albo 6 cyfr kodu KZiS"),
    window: Window = "ytd",
    limit: int = Query(10, ge=1, le=500),
    format: Literal["json", "csv"] = "json",
) -> Any:
    rows = list(skill_table(window, _kzis_ok(kzis), category))[:limit]
    return out(rows, format, **_window_info(window, kzis))


@app.get("/api/skills/movers", tags=["umiejętności"], summary="Umiejętności zyskujące i tracące na znaczeniu")
def skills_movers(
    category: Category | None = None,
    kzis: str = "",
    window: Window = "ytd",
    by: Literal["pp", "pct"] = Query("pp", description="pp: zmiana w punktach procentowych; pct: zmiana względna"),
    min_share: float = Query(0.2, ge=0, description="Minimalny odsetek ofert (%) w którymkolwiek z okresów"),
    limit: int = Query(10, ge=1, le=100),
) -> dict[str, Any]:
    rows = [
        r
        for r in skill_table(window, _kzis_ok(kzis), category)
        if max(r["share"], r["share_prev"]) >= min_share and r["n"] + r["n_prev"] >= 100
    ]
    if by == "pct":
        rows = [r for r in rows if r["change_pct"] is not None]
        key = lambda r: r["change_pct"]  # noqa: E731
    else:
        key = lambda r: r["delta_pp"]  # noqa: E731
    up = sorted((r for r in rows if key(r) > 0), key=key, reverse=True)[:limit]
    down = sorted((r for r in rows if key(r) < 0), key=key)[:limit]
    return {**_window_info(window, kzis), "by": by, "rising": up, "falling": down}


@app.get("/api/skills/new", tags=["umiejętności"], summary="Nowe umiejętności w wymaganiach pracodawców")
def skills_new(
    category: Category | None = None,
    kzis: str = "",
    window: Window = "ytd",
    min_n: int = Query(150, ge=1, description="Minimalna liczba ofert w okresie bieżącym"),
    min_ratio: float = Query(2.0, ge=1, description="Ile razy musiał wzrosnąć odsetek ofert"),
    limit: int = Query(20, ge=1, le=200),
    format: Literal["json", "csv"] = "json",
) -> Any:
    rows, seen = [], set()
    # Ta sama nazwa bywa w dwóch kategoriach (np. IT i AI): pokazujemy ją raz, z kategorią AI.
    table = sorted(skill_table(window, _kzis_ok(kzis), category), key=lambda r: r["category"] != "ai")
    for r in table:
        if r["n"] < min_n or r["name"] in seen:
            continue
        if r["ratio"] is None or r["ratio"] >= min_ratio:
            rows.append(r)
            seen.add(r["name"])
    rows.sort(key=lambda r: -r["n"])  # najpierw te, których dotyczy najwięcej ofert
    return out(rows[:limit], format, **_window_info(window, kzis))


@app.get("/api/skills/search", tags=["umiejętności"], summary="Wyszukiwarka umiejętności")
def skills_search(
    q_: str = Query("", alias="q"),
    category: Category | None = None,
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    text = q_.strip().lower()
    rows = [
        r
        for r in skill_table("ytd", "", category)
        if not text or text in r["name"].lower()
    ]
    # najpierw trafienia od początku nazwy, potem najpopularniejsze
    rows.sort(key=lambda r: (not r["name"].lower().startswith(text), -r["n"]))
    return {"rows": rows[:limit]}


@app.get("/api/skills/trend", tags=["umiejętności"], summary="Trend wybranych umiejętności w czasie")
def skills_trend(
    ids: str = Query(..., description="Identyfikatory umiejętności rozdzielone przecinkami (maks. 8)"),
    kzis: str = Query("", description="Filtr: 1 albo 2 cyfry kodu KZiS"),
    freq: Literal["month", "quarter"] = "month",
    format: Literal["json", "csv"] = "json",
) -> Any:
    try:
        id_list = [int(x) for x in ids.split(",") if x.strip()][:8]
    except ValueError:
        raise HTTPException(422, "ids: oczekiwano liczb rozdzielonych przecinkami") from None
    if not id_list:
        raise HTTPException(422, "ids: podaj co najmniej jedną umiejętność")
    if len(_kzis_ok(kzis)) == 6:
        raise HTTPException(422, "Trend miesięczny jest dostępny dla grup zawodów (1-2 cyfry)")
    like = kzis + "%"
    trunc = "month" if freq == "month" else "quarter"
    skills = {r["skill_id"]: r for r in q("SELECT * FROM skills WHERE skill_id IN ?", [id_list])}
    # Miesiące z luką w kategorii umiejętności wypadają z licznika i z podstawy.
    rows = q(
        f"""
        WITH ids AS (SELECT skill_id, category FROM skills WHERE skill_id IN ?),
        months AS (SELECT month, sum(n) AS base FROM offers_m
                   WHERE kzis6 LIKE ? AND month <= (SELECT last_skill_month FROM meta) GROUP BY month),
        grid AS (
            SELECT i.skill_id, m.month, m.base
            FROM ids i CROSS JOIN months m
            WHERE (i.category, m.month) NOT IN (SELECT category, month FROM gaps)
        ),
        x AS (SELECT skill_id, month, sum(n) AS n FROM skill_m
              WHERE skill_id IN ? AND kzis2 LIKE ? GROUP BY ALL)
        SELECT g.skill_id, date_trunc('{trunc}', g.month)::DATE AS period,
               coalesce(sum(x.n), 0)::BIGINT AS n, sum(g.base)::BIGINT AS base,
               round(100.0 * coalesce(sum(x.n), 0) / sum(g.base), 3) AS share,
               count(*) AS months
        FROM grid g LEFT JOIN x USING (skill_id, month)
        GROUP BY ALL ORDER BY 1, 2
        """,
        [id_list, like, id_list, like],
    )
    full = 1 if freq == "month" else 3
    for r in rows:
        r["name"] = skills[r["skill_id"]]["name"]
        r["category"] = skills[r["skill_id"]]["category"]
        r["partial"] = r.pop("months") < full
    return out(rows, format, freq=freq, kzis=kzis or None, kzis_name=kzis_name(kzis) if kzis else None)


@app.get("/api/skills/{skill_id}", tags=["umiejętności"], summary="Karta umiejętności")
def skill_detail(skill_id: int, window: Window = "ytd") -> dict[str, Any]:
    s = q("SELECT * FROM skills WHERE skill_id = ?", [skill_id])
    if not s:
        raise HTTPException(404, "Nie ma takiej umiejętności")
    cat = s[0]["category"]
    table = skill_table(window, "", cat)
    row = next((r for r in table if r["skill_id"] == skill_id), None)
    rank = next((i + 1 for i, r in enumerate(table) if r["skill_id"] == skill_id), None)
    win, _ = win_values(window, [cat])
    groups = q(
        f"""
        WITH base AS (SELECT o.kzis6[1:2] AS kzis2, sum(o.n) AS n
                      FROM {win} JOIN offers_m o ON o.month = win.month
                      WHERE win.side = 'cur' GROUP BY 1),
        x AS (SELECT s.kzis2, sum(s.n) AS n FROM skill_m s JOIN {win} ON win.month = s.month
              WHERE s.skill_id = ? AND win.side = 'cur' GROUP BY 1)
        SELECT b.kzis2 AS code, k.name, coalesce(x.n, 0)::BIGINT AS n, b.n::BIGINT AS offers,
               round(100.0 * coalesce(x.n, 0) / b.n, 2) AS share
        FROM base b LEFT JOIN x USING (kzis2) LEFT JOIN kzis k ON k.code = b.kzis2
        WHERE b.n >= 1000 ORDER BY share DESC LIMIT 10
        """,
        [skill_id],
    )
    last = _meta()["last_skill_month"]
    occupations = q(
        f"""
        WITH base AS (SELECT o.kzis6, sum(o.n) AS n FROM {win} JOIN offers_m o ON o.month = win.month
                      WHERE win.side = 'cur' GROUP BY 1)
        SELECT x.kzis6 AS code, k.name, x.n::BIGINT AS n, b.n::BIGINT AS offers,
               round(100.0 * x.n / b.n, 2) AS share
        FROM skill_k6 x JOIN base b USING (kzis6) LEFT JOIN kzis k ON k.code = x.kzis6
        WHERE x.skill_id = ? AND x.year = ? AND b.n >= 500
        ORDER BY share DESC LIMIT 10
        """,
        [skill_id, last.year],
    ) if window == "ytd" else []
    return {
        **_window_info(window),
        "skill": s[0],
        "stats": row,
        "rank_in_category": rank,
        "top_groups": groups,
        "top_occupations": occupations,
    }


# --- Kategorie umiejętności ------------------------------------------------------------


@app.get("/api/categories/trend", tags=["kategorie"], summary="Odsetek ofert z daną kategorią umiejętności")
def categories_trend(
    kzis: str = "",
    freq: Literal["month", "quarter"] = "quarter",
    format: Literal["json", "csv"] = "json",
) -> Any:
    """Odsetek liczony wśród ofert, w których rozpoznano co najmniej jedną umiejętność."""
    like = _kzis_ok(kzis) + "%"
    trunc = "month" if freq == "month" else "quarter"
    cols = ", ".join(f"sum({c})::BIGINT AS {c}" for c in CATEGORIES)
    raw = q(
        f"""
        SELECT month, sum(n_with_skills)::BIGINT AS base, {cols},
               sum(sum_skills)::BIGINT AS sum_skills, sum(sum_cats)::BIGINT AS sum_cats
        FROM cat_m WHERE kzis6 LIKE ? GROUP BY month ORDER BY month
        """,
        [like],
    )
    gaps = _gap_set()
    acc: dict[tuple[date, str], dict[str, Any]] = {}
    full = 1 if freq == "month" else 3
    for r in raw:
        m: date = r["month"]
        period = m if trunc == "month" else date(m.year, (m.month - 1) // 3 * 3 + 1, 1)
        for c in CATEGORIES:
            a = acc.setdefault((period, c), {"n": 0, "base": 0, "months": 0})
            if (c, m) in gaps:
                continue
            a["n"] += r[c]
            a["base"] += r["base"]
            a["months"] += 1
    rows = [
        {
            "period": p,
            "category": c,
            "label": CATEGORIES[c],
            "n": a["n"],
            "base": a["base"],
            "share": round(100 * a["n"] / a["base"], 2) if a["base"] else None,
            "partial": a["months"] < full,
        }
        for (p, c), a in sorted(acc.items(), key=lambda kv: (kv[0][0], list(CATEGORIES).index(kv[0][1])))
    ]
    return out(rows, format, freq=freq, kzis=kzis or None, kzis_name=kzis_name(kzis) if kzis else None)


@app.get("/api/categories/top-occupations", tags=["kategorie"], summary="Zawody o najwyższym zapotrzebowaniu na kategorię")
def categories_top_occupations(
    min_offers: int = Query(500, ge=50),
    limit: int = Query(3, ge=1, le=20),
) -> dict[str, Any]:
    cur, _, label, _ = window_months("ytd")
    gaps = _gap_set()
    result = {}
    for c in CATEGORIES:
        months = [m for m in cur if (c, m) not in gaps]
        result[c] = q(
            f"""
            SELECT c.kzis6 AS code, k.name, sum(c.n_with_skills)::BIGINT AS offers,
                   round(100.0 * sum(c.{c}) / sum(c.n_with_skills), 2) AS share
            FROM cat_m c LEFT JOIN kzis k ON k.code = c.kzis6
            WHERE c.month IN ? GROUP BY ALL HAVING sum(c.n_with_skills) >= ?
            ORDER BY share DESC, offers DESC LIMIT ?
            """,
            [months, min_offers, limit],
        )
    return {"label": label, "min_offers": min_offers, "categories": result}


# --- Zawody ----------------------------------------------------------------------------


GeoLevel = Literal["woj", "pow"]
GeoPeriod = Literal["cur", "prev"]
_GEO = {
    "woj": ("nuts2", "nuts2 IS NOT NULL"),
    "pow": ("nuts2 || '|' || lau1", "nuts2 IS NOT NULL AND lau1 IS NOT NULL"),
}


def _geo_months(period: GeoPeriod) -> tuple[list[date], str, dict[str, str]]:
    """Miesiące okresu mapy: ten sam zakres co w raporcie (styczeń - ostatni miesiąc z umiejętnościami)."""
    cur, prev, lc, lp = window_months("ytd")
    return (cur, lc, {"cur": lc, "prev": lp}) if period == "cur" else (prev, lp, {"cur": lc, "prev": lp})


def _gap_month_numbers(category: str) -> set[int]:
    """Numery miesięcy z luką w danej kategorii (pomijane w obu latach, jak w skill_geo)."""
    return {m.month for c, m in _gap_set() if c == category}


@app.get("/api/regions", tags=["regiony"], summary="Oferty pracy według województw albo powiatów")
def regions(
    level: GeoLevel = "woj",
    kzis: str = "",
    skill_id: int | None = None,
    cat: str = "",
    period: GeoPeriod = "cur",
    format: Literal["json", "csv"] = "json",
) -> Any:
    """Liczba unikatowych ofert w województwach (`level=woj`) albo powiatach (`level=pow`,
    identyfikator `województwo|powiat`) oraz odsetek ofert z wybranej grupy zawodów (`kzis`,
    1 lub 2 cyfry), z wybraną umiejętnością (`skill_id`) albo z co najmniej jedną umiejętnością
    z kategorii (`cat`: it, ai, green, lang, soft, prof). `lq` to odsetek w obszarze
    podzielony przez odsetek w całej Polsce."""
    kzis = _kzis_ok(kzis)
    if len(kzis) > 2:
        raise HTTPException(400, "Podaj kod grupy zawodów o 1 lub 2 cyfrach.")
    key, cond = _GEO[level]
    months, label, periods = _geo_months(period)
    skill = None
    if cat and cat not in CATEGORIES:
        raise HTTPException(400, "Nieznana kategoria umiejętności.")
    if skill_id is not None or cat:
        if skill_id is not None:
            found = q("SELECT skill_id, name, category FROM skills WHERE skill_id = ?", [skill_id])
            if not found:
                raise HTTPException(404, "Nie ma takiej umiejętności.")
            skill, cat = found[0], ""
            src, crit, arg = "skill_geo", "skill_id = ?", skill_id
        else:
            src, crit, arg = "cat_geo", "category = ?", cat
        gapm = _gap_month_numbers(skill["category"] if skill else cat)
        base_months = [m for m in months if m.month not in gapm]
        rows = q(
            f"""
            WITH b AS (
                SELECT {key} AS region, sum(n)::BIGINT AS n,
                       coalesce(sum(n) FILTER (month IN ?), 0)::BIGINT AS base
                FROM geo_m WHERE {cond} AND month IN ? GROUP BY 1
            ), s AS (
                SELECT {key} AS region, sum(n)::BIGINT AS n_group
                FROM {src} WHERE {cond} AND year = ? AND {crit} GROUP BY 1
            )
            SELECT b.region, b.n, b.base, coalesce(s.n_group, 0)::BIGINT AS n_group
            FROM b LEFT JOIN s USING (region) WHERE b.n > 0 ORDER BY b.n DESC
            """,
            [base_months, months, months[0].year, arg],
        )
    else:
        k = len(kzis)
        rows = q(
            f"""
            SELECT {key} AS region, sum(n)::BIGINT AS n, sum(n)::BIGINT AS base,
                   coalesce(sum(n) FILTER (kzis2[1:{k}] = ?), 0)::BIGINT AS n_group
            FROM geo_m WHERE {cond} AND month IN ? GROUP BY 1 HAVING sum(n) > 0 ORDER BY 2 DESC
            """,
            [kzis, months],
        )
    tot = sum(r["n"] for r in rows) or 1
    tot_b = sum(r["base"] for r in rows) or 1
    tot_g = sum(r["n_group"] for r in rows)
    for r in rows:
        base = r.pop("base")
        r["share"] = round(100.0 * r["n"] / tot, 3)
        r["group_share"] = round(100.0 * r["n_group"] / base, 2) if base else None
        r["lq"] = round((r["n_group"] / base) / (tot_g / tot_b), 2) if base and tot_g else None
    rest = q(
        f"""
        SELECT coalesce(sum(n) FILTER (NOT abroad), 0)::BIGINT AS unknown,
               coalesce(sum(n) FILTER (abroad), 0)::BIGINT AS abroad
        FROM geo_m WHERE month IN ? AND NOT coalesce({cond}, false)
        """,
        [months],
    )[0]
    unknown, abroad = rest["unknown"], rest["abroad"]
    # Grupy do wyboru: tylko te z realną liczbą ofert (siły zbrojne mają ich w bazie kilkanaście).
    groups = q(
        f"""
        SELECT g.code, k.name, g.n FROM (
            SELECT kzis2[1:1] AS code, sum(n)::BIGINT AS n FROM geo_m WHERE {cond} AND month IN ?
            GROUP BY 1 HAVING sum(n) >= 1000
        ) g JOIN kzis k ON k.code = g.code ORDER BY g.code
        """,
        [months],
    )
    return out(
        rows,
        format,
        level=level,
        period=period,
        label=label,
        periods=periods,
        groups=groups,
        kzis=kzis,
        kzis_name=kzis_name(kzis) if kzis else None,
        skill=skill,
        cat=cat or None,
        total=tot,
        group_share=round(100.0 * tot_g / tot_b, 2),
        without_region=unknown,
        without_region_share=round(100.0 * unknown / (tot + unknown + abroad), 1),
        abroad=abroad,
        abroad_share=round(100.0 * abroad / (tot + unknown + abroad), 1),
    )


# Krótkie nazwy dużych grup zawodów w dopełniaczu, do zdań typu "12% ofert dla ...".
_GROUP_FOR = {
    "11": "wyższych urzędników i dyrektorów generalnych", "12": "kierowników ds. zarządzania i handlu",
    "13": "kierowników produkcji i usług", "14": "kierowników w hotelarstwie, handlu i usługach",
    "21": "inżynierów i specjalistów nauk ścisłych", "22": "specjalistów ds. zdrowia",
    "23": "nauczycieli i wychowawców", "24": "specjalistów ds. ekonomii i zarządzania",
    "25": "specjalistów IT", "26": "prawników i specjalistów dziedzin społecznych i kultury",
    "31": "techników", "32": "średniego personelu ds. zdrowia",
    "33": "średniego personelu biznesu i administracji", "34": "średniego personelu prawa, spraw społecznych i kultury",
    "35": "techników informatyków", "41": "sekretarek i pracowników biurowych",
    "42": "pracowników obsługi klienta", "43": "pracowników ds. finansowych i ewidencji materiałowej",
    "44": "pozostałych pracowników obsługi biura", "51": "pracowników usług osobistych",
    "52": "sprzedawców", "53": "pracowników opieki osobistej", "54": "pracowników ochrony",
    "61": "rolników", "62": "leśników i rybaków", "71": "robotników budowlanych",
    "72": "robotników obróbki metali i mechaników", "73": "rzemieślników i robotników poligraficznych",
    "74": "elektryków i elektroników", "75": "robotników przetwórstwa spożywczego, drzewnego i odzieżowego",
    "81": "operatorów maszyn", "82": "monterów", "83": "kierowców i operatorów pojazdów",
    "91": "pomocy domowych i sprzątaczek", "92": "robotników pomocniczych w rolnictwie i leśnictwie",
    "93": "robotników do prac prostych w przemyśle, budownictwie i transporcie",
    "94": "pomocy kuchennych", "96": "ładowaczy nieczystości i innych pracowników prac prostych",
}


# Przykłady na mapę na stronie głównej. Wybór miejsc i krótka etykieta są redakcyjne,
# liczby zawsze liczone z bazy (odsetek w powiecie i w Polsce, ten sam okres co w raporcie).
_HERO_PICKS: list[dict[str, Any]] = [
    {"region": "mazowieckie|warszawa", "kind": "cat", "key": "ai", "tag": "AI",
     "phrase": "ofert wymaga umiejętności z zakresu AI", "side": "right"},
    {"region": "podkarpackie|mielecki", "kind": "skill", "key": "obsługiwać urządzenia sterowane numerycznie",
     "cat": "prof", "tag": "przemysł lotniczy", "phrase": "ofert wymaga obsługi maszyn CNC", "side": "right"},
    {"region": "dolnośląskie|oławski", "kind": "group", "key": "72", "tag": "przemysł zbrojeniowy",
     "phrase": "ofert dla robotników obróbki metali i mechaników", "side": "left"},
    {"region": "łódzkie|kutnowski", "kind": "skill", "key": "instalować panele fotowoltaiczne",
     "cat": "green", "tag": "zielone", "phrase": "ofert wymaga montażu paneli fotowoltaicznych", "side": "left"},
]


def _hero_picks(months: list[date]) -> list[dict[str, Any]]:
    key, cond = _GEO["pow"]
    by_month = q(f"SELECT {key} AS region, month, sum(n)::BIGINT AS n FROM geo_m WHERE {cond} AND month IN ? GROUP BY 1, 2", [months])
    out_rows = []
    for p in _HERO_PICKS:
        if p["kind"] == "group":
            gapm: set[int] = set()
            num = q(
                f"""SELECT coalesce(sum(n) FILTER ({key} = ?), 0)::BIGINT AS k, sum(n)::BIGINT AS k_pl
                    FROM geo_m WHERE {cond} AND month IN ? AND kzis2 = ?""",
                [p["region"], months, p["key"]],
            )[0]
            link = {"kzis": p["key"][:1]}
        else:
            category = p["key"] if p["kind"] == "cat" else p["cat"]
            gapm = _gap_month_numbers(category)
            if p["kind"] == "cat":
                src, crit, arg, link = "cat_geo", "category = ?", p["key"], {"cat": p["key"]}
            else:
                sid = q("SELECT skill_id FROM skills WHERE name = ? AND category = ?", [p["key"], p["cat"]])
                if not sid:
                    continue
                src, crit, arg = "skill_geo", "skill_id = ?", sid[0]["skill_id"]
                link = {"skill": arg}
            num = q(
                f"""SELECT coalesce(sum(n) FILTER ({key} = ?), 0)::BIGINT AS k, sum(n)::BIGINT AS k_pl
                    FROM {src} WHERE {cond} AND year = ? AND {crit}""",
                [p["region"], months[0].year, arg],
            )[0]
        base = sum(r["n"] for r in by_month if r["region"] == p["region"] and r["month"].month not in gapm)
        base_pl = sum(r["n"] for r in by_month if r["month"].month not in gapm)
        if not base or not base_pl or not num["k_pl"] or num["k"] < 30:
            continue
        out_rows.append({
            "region": p["region"], "tag": p["tag"], "phrase": p["phrase"], "side": p["side"], "link": link,
            "n": base, "n_group": num["k"],
            "share": round(100.0 * num["k"] / base, 2), "share_pl": round(100.0 * num["k_pl"] / base_pl, 2),
        })
    return out_rows


@app.get("/api/regions/highlights", tags=["regiony"], summary="Powiaty o najbardziej nietypowej strukturze ofert")
def region_highlights(
    min_offers: int = Query(3000, ge=50), min_group: int = Query(300, ge=10), limit: int = Query(40, ge=1, le=200)
) -> dict[str, Any]:
    """Dla każdego powiatu z co najmniej `min_offers` ofertami: duża grupa zawodów (2 cyfry KZiS),
    której udział najbardziej przewyższa udział w całej Polsce (co najmniej 8% ofert powiatu
    i `min_group` ofert). Posortowane od największej przewagi."""
    key, cond = _GEO["pow"]
    months, label, _ = _geo_months("cur")
    rows = q(
        f"""
        WITH g AS (SELECT {key} AS region, kzis2 AS code, sum(n)::BIGINT AS n_group
                   FROM geo_m WHERE {cond} AND month IN ? GROUP BY 1, 2),
             t AS (SELECT region, sum(n_group)::BIGINT AS n FROM g GROUP BY 1),
             p AS (SELECT code, sum(n_group) * 1.0 / (SELECT sum(n_group) FROM g) AS sp FROM g GROUP BY 1)
        SELECT g.region, t.n, g.code, k.name, g.n_group,
               round(100.0 * g.n_group / t.n, 1) AS share, round(100 * p.sp, 1) AS share_pl,
               round(g.n_group * 1.0 / t.n / p.sp, 2) AS lq
        FROM g JOIN t USING (region) JOIN p USING (code) LEFT JOIN kzis k ON k.code = g.code
        WHERE t.n >= ? AND g.n_group >= ? AND g.n_group * 1.0 / t.n >= 0.08
        QUALIFY row_number() OVER (PARTITION BY g.region ORDER BY g.n_group * 1.0 / t.n / p.sp DESC) = 1
        ORDER BY lq DESC LIMIT ?
        """,
        [months, min_offers, min_group, limit],
    )
    for r in rows:
        short = _GROUP_FOR.get(r["code"])
        r["phrase"] = f"ofert dla {short}" if short else f"ofert z grupy „{r['name']}”"
    return {"label": label, "months": months, "picks": _hero_picks(months), "rows": rows}


@app.get("/api/regions/profile", tags=["regiony"], summary="Profil województwa albo powiatu")
def region_profile(
    region: str,
    level: GeoLevel = "woj",
    period: GeoPeriod = "cur",
    digits: int = Query(2, ge=1, le=2),
    limit: int = Query(10, ge=1, le=50),
) -> dict[str, Any]:
    """Wybrany obszar na tle Polski: grupy zawodów z największą liczbą ofert oraz umiejętności,
    które pojawiają się tam wyraźnie częściej niż w całym kraju."""
    key, cond = _GEO[level]
    months, label, _ = _geo_months(period)
    rows = q(
        f"""
        WITH t AS (
            SELECT kzis2[1:{digits}] AS code,
                   coalesce(sum(n) FILTER ({key} = ?), 0)::BIGINT AS n,
                   sum(n)::BIGINT AS n_pl
            FROM geo_m WHERE {cond} AND month IN ? GROUP BY 1
        )
        SELECT t.code, k.name, t.n,
               round(100.0 * t.n / nullif(sum(t.n) OVER (), 0), 2) AS share,
               round(100.0 * t.n_pl / sum(t.n_pl) OVER (), 2) AS share_pl
        FROM t LEFT JOIN kzis k ON k.code = t.code
        ORDER BY t.n DESC
        """,
        [region, months],
    )
    total = sum(r["n"] for r in rows)
    if not total:
        raise HTTPException(404, "Nie ma takiego obszaru w danych.")
    for r in rows:
        r["lq"] = round(r["share"] / r["share_pl"], 2) if r["share_pl"] else None

    # Podstawa odsetka dla każdej kategorii umiejętności (bez miesięcy z luką w danych).
    by_month = q(
        f"""
        SELECT month, coalesce(sum(n) FILTER ({key} = ?), 0)::BIGINT AS n, sum(n)::BIGINT AS n_pl
        FROM geo_m WHERE {cond} AND month IN ? GROUP BY 1
        """,
        [region, months],
    )
    base = {}
    for c in CATEGORIES:
        gapm = _gap_month_numbers(c)
        ok = [m for m in by_month if m["month"].month not in gapm]
        base[c] = (sum(m["n"] for m in ok), sum(m["n_pl"] for m in ok))
    sk = q(
        f"""
        WITH r AS (SELECT skill_id, sum(n)::BIGINT AS n FROM skill_geo WHERE {cond} AND year = ? AND {key} = ? GROUP BY 1),
             pl AS (SELECT skill_id, sum(n)::BIGINT AS n FROM skill_geo WHERE {cond} AND year = ? GROUP BY 1)
        SELECT s.skill_id, s.name, s.category, r.n, pl.n AS n_pl
        FROM r JOIN pl USING (skill_id) JOIN skills s USING (skill_id)
        WHERE r.n >= 30
        """,
        [months[0].year, region, months[0].year],
    )
    typical = []
    for r in sk:
        b, b_pl = base[r["category"]]
        if not b or not b_pl:
            continue
        share, share_pl = 100.0 * r["n"] / b, 100.0 * r["n_pl"] / b_pl
        if share >= 2 and share_pl > 0:
            typical.append({**r, "share": round(share, 2), "share_pl": round(share_pl, 2), "lq": round(share / share_pl, 2)})
    typical.sort(key=lambda r: -r["lq"])
    return {
        "region": region,
        "level": level,
        "label": label,
        "n": total,
        "rows": [r for r in rows if r["n"]][:limit],
        "skills": typical[:8],
    }


@app.get("/api/occupations/groups", tags=["zawody"], summary="Duże grupy zawodowe: specjalizacja i intensywność")
def occupation_groups(
    min_offers: int = Query(1000, ge=100),
    format: Literal["json", "csv"] = "json",
) -> Any:
    """Dla każdej dużej grupy zawodowej (2 cyfry KZiS) w bieżącym roku:

    - `avg_skills`, `avg_categories`: średnia liczba umiejętności i kategorii w ofercie,
    - `lq_*`: wskaźnik specjalizacji, czyli odsetek ofert z daną kategorią w grupie
      podzielony przez ten sam odsetek w całym kraju (1 = jak w kraju).
    """
    cur, _, label, _ = window_months("ytd")
    gaps = _gap_set()
    rows: dict[str, dict[str, Any]] = {}
    base = q(
        """
        SELECT c.kzis6[1:2] AS code, any_value(k.name) AS name,
               sum(n_with_skills)::BIGINT AS offers,
               round(sum(sum_skills) / sum(n_with_skills), 2) AS avg_skills,
               round(sum(sum_cats) / sum(n_with_skills), 2) AS avg_categories
        FROM cat_m c LEFT JOIN kzis k ON k.code = c.kzis6[1:2]
        WHERE c.month IN ? GROUP BY 1 HAVING sum(n_with_skills) >= ? ORDER BY 1
        """,
        [cur, min_offers],
    )
    for r in base:
        rows[r["code"]] = r
    for c in CATEGORIES:
        months = [m for m in cur if (c, m) not in gaps]
        part = q(
            f"""
            SELECT kzis6[1:2] AS code, sum({c}) / sum(n_with_skills) AS share,
                   sum(sum({c})) OVER () / sum(sum(n_with_skills)) OVER () AS national
            FROM cat_m WHERE month IN ? GROUP BY 1
            """,
            [months],
        )
        for p in part:
            if p["code"] in rows:
                rows[p["code"]][f"share_{c}"] = round(100 * p["share"], 2)
                rows[p["code"]][f"lq_{c}"] = round(p["share"] / p["national"], 2) if p["national"] else None
    nat = q(
        """
        SELECT round(sum(sum_skills) / sum(n_with_skills), 2) AS avg_skills,
               round(sum(sum_cats) / sum(n_with_skills), 2) AS avg_categories
        FROM cat_m WHERE month IN ?
        """,
        [cur],
    )[0]
    return out(list(rows.values()), format, label=label, national=nat, min_offers=min_offers)


@app.get("/api/occupations/search", tags=["zawody"], summary="Wyszukiwarka zawodów i grup zawodowych")
def occupations_search(
    q_: str = Query("", alias="q"),
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    cur, _, _, _ = window_months("ytd")
    text = q_.strip().lower()
    rows = q(
        """
        WITH n AS (
            SELECT kzis6 AS code, sum(n) AS n FROM offers_m WHERE month IN ? GROUP BY 1
            UNION ALL SELECT kzis6[1:2], sum(n) FROM offers_m WHERE month IN ? GROUP BY 1
            UNION ALL SELECT kzis6[1:1], sum(n) FROM offers_m WHERE month IN ? GROUP BY 1
        )
        SELECT k.code, k.level, k.name, n.n::BIGINT AS offers
        FROM kzis k JOIN n USING (code)
        WHERE k.level IN (1, 2, 6) AND (? = '' OR lower(k.name) LIKE '%' || ? || '%' OR k.code LIKE ? || '%')
        ORDER BY (k.level = 6 AND ? = ''), n.n DESC LIMIT ?
        """,
        [cur, cur, cur, text, text, text, text, limit],
    )
    return {"rows": rows}


@app.get("/api/occupations/{code}", tags=["zawody"], summary="Profil zawodu albo grupy zawodowej")
def occupation_profile(code: str, per_category: int = Query(5, ge=1, le=30)) -> dict[str, Any]:
    if not code.isdigit() or len(code) not in (1, 2, 6):
        raise HTTPException(422, "Podaj 1, 2 albo 6 cyfr kodu KZiS")
    name = kzis_name(code)
    if name is None:
        raise HTTPException(404, "Nie ma takiego kodu KZiS")
    cur, prev, label, label_prev = window_months("ytd")
    like = code + "%"
    series = q(
        "SELECT month, sum(n)::BIGINT AS n FROM offers_m WHERE kzis6 LIKE ? GROUP BY 1 ORDER BY 1", [like]
    )
    tot = q(
        """
        SELECT coalesce(sum(n) FILTER (month IN ? AND kzis6 LIKE ?), 0)::BIGINT AS n,
               coalesce(sum(n) FILTER (month IN ? AND kzis6 LIKE ?), 0)::BIGINT AS n_prev,
               sum(n) FILTER (month IN ?)::BIGINT AS total,
               sum(n) FILTER (month IN ?)::BIGINT AS total_prev
        FROM offers_m
        """,
        [cur, like, prev, like, cur, prev],
    )[0]
    gaps = _gap_set()
    cats = []
    for c, lab in CATEGORIES.items():
        months = [m for m in cur if (c, m) not in gaps]
        r = q(
            f"""
            SELECT sum({c}) FILTER (kzis6 LIKE ?) / nullif(sum(n_with_skills) FILTER (kzis6 LIKE ?), 0) AS share,
                   sum({c}) / sum(n_with_skills) AS national
            FROM cat_m WHERE month IN ?
            """,
            [like, like, months],
        )[0]
        cats.append(
            {
                "category": c,
                "label": lab,
                "share": round(100 * r["share"], 2) if r["share"] is not None else None,
                "national": round(100 * r["national"], 2),
                "skills": list(skill_table("ytd", code, c))[:per_category],
            }
        )
    inten = q(
        """
        SELECT round(sum(sum_skills) FILTER (kzis6 LIKE ?) / nullif(sum(n_with_skills) FILTER (kzis6 LIKE ?), 0), 2) AS avg_skills,
               round(sum(sum_skills) / sum(n_with_skills), 2) AS national_avg_skills
        FROM cat_m WHERE month IN ?
        """,
        [like, like, cur],
    )[0]
    children = []
    if len(code) < 6:
        nxt = len(code) + 1 if len(code) == 1 else 6
        children = q(
            f"""
            SELECT o.kzis6[1:{nxt}] AS code, any_value(k.name) AS name, sum(o.n)::BIGINT AS offers
            FROM offers_m o LEFT JOIN kzis k ON k.code = o.kzis6[1:{nxt}]
            WHERE o.kzis6 LIKE ? AND o.month IN ? GROUP BY 1 ORDER BY offers DESC LIMIT 12
            """,
            [like, cur],
        )
    return {
        "code": code,
        "name": name,
        "level": len(code),
        "label": label,
        "label_prev": label_prev,
        "offers": tot["n"],
        "offers_prev": tot["n_prev"],
        "share": round(100 * tot["n"] / tot["total"], 2),
        "share_prev": round(100 * tot["n_prev"] / tot["total_prev"], 2),
        **inten,
        "series": series,
        "categories": cats,
        "children": children,
    }


# --- Najważniejsze liczby (dla prasy) ----------------------------------------------------


def _pl(v: float, digits: int = 1) -> str:
    return f"{v:,.{digits}f}".replace(",", " ").replace(".", ",")


def _signed(v: float, digits: int = 2) -> str:
    return ("+" if v >= 0 else chr(0x2212)) + _pl(abs(v), digits)


def _skill(r: dict[str, Any]) -> str:
    """Nazwa do wyświetlenia: technologie zostają małymi literami."""
    return r["name"] if r["category"] in ("it", "ai") else _cap(r["name"])


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


_ORD = {2: "druga", 3: "trzecia", 4: "czwarta", 5: "piąta", 6: "szósta", 7: "siódma", 8: "ósma", 9: "dziewiąta", 10: "dziesiąta"}
_PROG = ("python", "java", "javascript", "typescript", "c#", "c++", "php", "go", "kotlin", "scala")


def _co_ktora(share: float) -> str:
    """Odsetek słownie ("mniej więcej co piąta"), tylko gdy pasuje z dobrym przybliżeniem."""
    if share <= 0:
        return ""
    x = 100 / share
    n = round(x)
    return f"mniej więcej co {_ORD[n]}" if n in _ORD and abs(x - n) <= 0.35 else ""


_CAT_INSTR = {"prof": "zawodowymi", "soft": "miękkimi", "lang": "językowymi", "it": "cyfrowymi", "green": "zielonymi", "ai": "AI"}


@app.get("/api/headlines", tags=["raport"], summary="Najważniejsze liczby okresu, gotowe do cytowania")
def headlines(window: Window = "ytd") -> dict[str, Any]:
    """Siedem liczb otwierających raport. Każda ma zdanie do cytowania (`text`)
    i krótki podpis (`short`), który czyta się razem z liczbą."""
    cur, prev, label, label_prev = window_months(window)
    t = q(
        """
        SELECT sum(n) FILTER (month IN ?)::BIGINT AS n, sum(n) FILTER (month IN ?)::BIGINT AS n_prev,
               sum(n_all) FILTER (month IN ?)::BIGINT AS n_all, sum(n_all) FILTER (month IN ?)::BIGINT AS n_all_prev
        FROM offers_m
        """,
        [cur, prev, cur, prev],
    )[0]
    gaps = _gap_set()

    def cat_share(c: str, months: list[date], like: str = "%") -> float:
        ms = [m for m in months if (c, m) not in gaps and (c, _shift(m, 12)) not in gaps and (c, _shift(m, -12)) not in gaps]
        r = q(f"SELECT 100.0 * sum({c}) / sum(n_with_skills) AS s FROM cat_m WHERE month IN ? AND kzis6 LIKE ?", [ms, like])[0]
        return r["s"] or 0.0

    items: list[dict[str, Any]] = []

    # 1. Rynek: zmiana liczby ogłoszeń (wszystkie ogłoszenia, bo ta seria jest spójna w całym okresie).
    vol_change = 100 * (t["n_all"] / t["n_all_prev"] - 1)
    more = "więcej" if vol_change >= 0 else "mniej"
    items.append(
        {
            "id": "volume",
            "kicker": "Rynek",
            "value": _signed(vol_change, 1),
            "unit": "%",
            "title": f"{more} ogłoszeń o pracę niż rok wcześniej",
            "short": f"{more} ogłoszeń o pracę niż rok wcześniej",
            "text": (
                f"W okresie {label} w 10 największych serwisach ukazało się {_pl(t['n_all'] / 1e6, 2)} mln ogłoszeń o pracę, "
f"o {_pl(abs(vol_change))}% {more} niż rok wcześniej ({_pl(t['n_all_prev'] / 1e6, 2)} mln)."
            ),
        }
    )

    # 2. Kogo dotyczą ogłoszenia: zmiana liczby ogłoszeń w wielkich grupach zawodów.
    groups = q(
        """
        SELECT o.kzis6[1:1] AS code, k.name,
               sum(o.n_all) FILTER (o.month IN ?)::BIGINT AS n_all,
               sum(o.n_all) FILTER (o.month IN ?)::BIGINT AS n_all_prev
        FROM offers_m o JOIN kzis k ON k.code = o.kzis6[1:1]
        GROUP BY ALL ORDER BY 1
        """,
        [cur, prev],
    )
    # Kontrola odporności: w miesiącach z deduplikacją w obu latach liczymy to samo na ofertach unikatowych.
    nodedup = {r["month"] for r in q("SELECT month FROM dedup_m WHERE no_dedup")}
    safe = [m for m in cur if m not in nodedup and _shift(m, -12) not in nodedup]
    uniq: dict[str, float] = {}
    if len(safe) >= 3:
        for r in q(
            """
            SELECT kzis6[1:1] AS code, sum(n) FILTER (month IN ?) AS a, sum(n) FILTER (month IN ?) AS b
            FROM offers_m GROUP BY 1
            """,
            [safe, [_shift(m, -12) for m in safe]],
        ):
            if r["b"]:
                uniq[r["code"]] = 100 * (r["a"] / r["b"] - 1)
    for g in groups:
        g["share"] = round(100 * g["n_all"] / t["n_all"], 1)
        g["change_pct"] = round(100 * (g["n_all"] / g["n_all_prev"] - 1), 1) if g["n_all_prev"] else None
        g["robust"] = g["code"] not in uniq or (uniq[g["code"]] * (g["change_pct"] or 0) > 0 and abs(uniq[g["code"]]) >= 2)
    groups = [g for g in groups if g["share"] >= 1 and g["change_pct"] is not None]
    lead = max(groups, key=lambda g: g["n_all"])
    others = [g for g in groups if g is not lead and g["robust"] and g["share"] >= 3]
    opp = max(others, key=lambda g: -g["change_pct"] if lead["change_pct"] >= 0 else g["change_pct"], default=None)
    txt = (
        f"Ogłoszeń w grupie „{lead['name']}”, największej na rynku ({_pl(lead['share'])}% wszystkich), ukazało się o "
        f"{_pl(abs(lead['change_pct']))}% {'więcej' if lead['change_pct'] >= 0 else 'mniej'} niż rok wcześniej."
    )
    if opp and opp["change_pct"] * lead["change_pct"] < 0:
        txt += (
            f" Najbardziej {'przybyło' if opp['change_pct'] > 0 else 'ubyło'} ogłoszeń w grupie „{opp['name']}”: "
            f"{_signed(opp['change_pct'], 1)}%."
        )
    items.append(
        {
            "id": "groups",
            "kicker": "Zawody",
            "value": _signed(lead["change_pct"], 1),
            "unit": "%",
            "title": f"ogłoszeń w grupie „{lead['name']}”",
            "short": f"ogłoszeń w grupie „{lead['name']}” wobec roku wcześniej",
            "text": txt,
            "kzis": lead["code"],
        }
    )

    # 3. Przekrój kategorii: w ilu ofertach jest co najmniej jedna umiejętność z kategorii, rok do roku.
    cats = [{"category": c, "label": CATEGORIES[c], "share": cat_share(c, cur), "share_prev": cat_share(c, prev)} for c in CATEGORIES]
    for r in cats:
        # Różnica z zaokrąglonych wartości, żeby zgadzała się z liczbami pokazanymi obok.
        r["delta_pp"] = round(r["share"], 1) - round(r["share_prev"], 1)
    by_cat = {r["category"]: r for r in cats}
    gap_months = {m for _, m in gaps} | {_shift(m, 12) for _, m in gaps} | {_shift(m, -12) for _, m in gaps}

    def per_offer(months: list[date]) -> float:
        ms = [m for m in months if m not in gap_months]
        r = q("SELECT sum(sum_skills) * 1.0 / sum(n_with_skills) AS a FROM cat_m WHERE month IN ?", [ms])[0]
        return r["a"] or 0.0

    po_c, po_p = per_offer(cur), per_offer(prev)
    flat = min((r for r in cats if r["category"] not in ("prof", "ai")), key=lambda r: abs(r["delta_pp"]))
    items.append(
        {
            "id": "cats",
            "kicker": "Wymagania w ofercie",
            "value": _pl(po_c),
            "unit": "",
            "title": f"umiejętności wymienia przeciętna oferta, rok wcześniej {_pl(po_p)}",
            "short": f"umiejętności w przeciętnej ofercie, rok wcześniej {_pl(po_p)}",
            "text": (
                f"Przeciętna oferta wymienia {_pl(po_c)} umiejętności, rok wcześniej {_pl(po_p)}. "
                f"Najbardziej przybyło ofert z umiejętnościami miękkimi ({_pl(by_cat['soft']['share_prev'])}% → {_pl(by_cat['soft']['share'])}%), "
                f"ubyło ofert z umiejętnościami cyfrowymi ({_pl(by_cat['it']['share_prev'])}% → {_pl(by_cat['it']['share'])}%). "
                f"Najmniej zmienił się odsetek ofert z umiejętnościami {_CAT_INSTR[flat['category']]}: "
                f"{_pl(flat['share_prev'])}% → {_pl(flat['share'])}%."
            ),
        }
    )

    # 4. Umiejętności miękkie: które wymagania rosną, a które tracą.
    soft = [r for r in skill_table(window, "", "soft") if max(r["share"], r["share_prev"]) >= 1]
    s_up = sorted(soft, key=lambda r: -r["delta_pp"])
    s_down = sorted(soft, key=lambda r: r["delta_pp"])
    sc = by_cat["soft"]
    items.append(
        {
            "id": "soft",
            "kicker": "Umiejętności miękkie",
            "value": _signed(sc["delta_pp"], 1),
            "unit": "p.p.",
            "title": f"ofert z umiejętnościami miękkimi: {_pl(sc['share'])}% wobec {_pl(sc['share_prev'])}%",
            "short": "więcej ofert z umiejętnościami miękkimi niż rok wcześniej",
            "text": (
                f"Umiejętności miękkich wymaga {_pl(sc['share'])}% ofert, rok wcześniej {_pl(sc['share_prev'])}%. "
                f"Najbardziej wzrósł odsetek ofert z wymaganiem „{s_up[0]['name']}” (z {_pl(s_up[0]['share_prev'])}% do "
                f"{_pl(s_up[0]['share'])}%; to dziś najczęstsze wymaganie w ofertach), „{s_up[1]['name']}” i „{s_up[2]['name']}”. "
                f"Najbardziej spadł odsetek ofert z wymaganiem „{s_down[0]['name']}”: z {_pl(s_down[0]['share_prev'])}% do "
                f"{_pl(s_down[0]['share'])}%."
            ),
            "skill_id": s_up[0]["skill_id"],
            "category": "soft",
        }
    )
    soft_rows = s_up[:6] + [r for r in reversed(s_down[:2]) if r not in s_up[:6]]

    # 5. Umiejętności cyfrowe: odsetek ofert spada, najczęstsze narzędzia tracą.
    it = sorted(skill_table(window, "", "it"), key=lambda r: -r["share"])
    ic = by_cat["it"]
    it_down = sorted((r for r in it if r["share_prev"] >= 1), key=lambda r: r["delta_pp"])[:3]
    it_up = max((r for r in it if r["share"] >= 0.5), key=lambda r: r["delta_pp"])
    items.append(
        {
            "id": "digital",
            "kicker": "Umiejętności cyfrowe",
            "value": _signed(ic["delta_pp"], 1),
            "unit": "p.p.",
            "title": f"ofert z umiejętnościami cyfrowymi: {_pl(ic['share'])}% wobec {_pl(ic['share_prev'])}%",
            "short": f"{'mniej' if ic['delta_pp'] < 0 else 'więcej'} ofert z umiejętnościami cyfrowymi niż rok wcześniej",
            "text": (
                f"Umiejętności cyfrowych wymaga {_pl(ic['share'])}% ofert, rok wcześniej {_pl(ic['share_prev'])}%. "
                f"Rzadziej pojawiają się najpopularniejsze narzędzia: "
                + ", ".join(f"{r['name']} ({_pl(r['share_prev'])}% → {_pl(r['share'])}%)" for r in it_down)
                + f". Wśród częstszych wymagań najbardziej zyskuje {it_up['name']} ({_pl(it_up['share_prev'], 2)}% → {_pl(it_up['share'], 2)}%)."
            ),
            "skill_id": it[0]["skill_id"],
            "category": "it",
        }
    )

    # 6. AI: grupa zawodowa, w której te wymagania są najczęstsze, na tle całego rynku.
    ai_c, ai_p = cat_share("ai", cur), cat_share("ai", prev)
    ai_groups = q(
        """
        SELECT kzis6[1:2] AS code, 100.0 * sum(ai) / sum(n_with_skills) AS s
        FROM cat_m WHERE month IN ? GROUP BY 1 HAVING sum(n_with_skills) >= 3000 ORDER BY 2 DESC LIMIT 1
        """,
        [cur],
    )
    g = ai_groups[0]
    g_prev = cat_share("ai", prev, g["code"] + "%")
    g_name = kzis_name(g["code"]) or g["code"]
    is_it = g["code"] == "25"
    names = [r["name"] for r in sorted(skill_table(window, "", "ai"), key=lambda r: -r["share"]) if r["name"] not in ("python", "ai")][:3]
    items.append(
        {
            "id": "ai",
            "kicker": "Sztuczna inteligencja",
            "value": f"+{_pl(100 * (ai_c / ai_p - 1), 0)}" if ai_p else _pl(ai_c, 2),
            "unit": "%",
            "title": f"wzrost odsetka ofert z wymaganiami AI: {_pl(ai_c, 2)}% wobec {_pl(ai_p, 2)}%",
            "short": "wzrost odsetka ofert z wymaganiami AI w ciągu roku",
            "text": (
                f"Odsetek ofert z wymaganiami dotyczącymi AI wzrósł z {_pl(ai_p, 2)}% do {_pl(ai_c, 2)}%"
                f"{', choć ofert z umiejętnościami cyfrowymi ubyło' if by_cat['it']['delta_pp'] < 0 else ''}. W grupie „{g_name}” takich ofert jest {_pl(g['s'])}%, rok wcześniej {_pl(g_prev)}%. "
                f"Najczęściej wymieniane: {', '.join(names)}."
            ),
            "category": "ai",
            "kzis": g["code"],
            "kzis_label": "specjaliści IT" if is_it else g_name,
        }
    )

    # 7. Języki: który język zyskuje, który stoi w miejscu.
    lang = [r for r in skill_table(window, "", "lang") if r["name"] not in ("polski", "obcy")]
    en = next(r for r in lang if r["name"] == "angielski")
    mover = max((r for r in lang if r["share"] >= 1), key=lambda r: abs(r["delta_pp"]))
    lc_ = by_cat["lang"]
    if mover is en:
        mover = max((r for r in lang if r["share"] >= 1 and r is not en), key=lambda r: abs(r["delta_pp"]))
    items.append(
        {
            "id": "english",
            "kicker": "Języki",
            "value": _signed(round(mover["share"], 1) - round(mover["share_prev"], 1), 1),
            "unit": "p.p.",
            "title": f"ofert z wymaganiem „{mover['name']}”: {_pl(mover['share'])}% wobec {_pl(mover['share_prev'])}%",
            "short": f"zmiana odsetka ofert z wymaganiem „{mover['name']}”",
            "text": (
                f"Języka {mover['name']}ego wymaga {_pl(mover['share'])}% ofert, rok wcześniej {_pl(mover['share_prev'])}%. "
                f"Angielski pozostaje najczęstszy, ale się nie zmienia: {_pl(en['share'])}% wobec {_pl(en['share_prev'])}%. "
                f"Jakiegokolwiek języka wymaga {_pl(lc_['share'])}% ofert (rok wcześniej {_pl(lc_['share_prev'])}%)."
            ) if mover["name"].endswith("ki") else (
                f"Odsetek ofert z wymaganiem „{mover['name']}” zmienił się z {_pl(mover['share_prev'])}% na {_pl(mover['share'])}%. "
                f"Angielskiego wymaga {_pl(en['share'])}% ofert (rok wcześniej {_pl(en['share_prev'])}%)."
            ),
            "skill_id": mover["skill_id"],
            "category": "lang",
        }
    )
    return {
        "window": window, "label": label, "label_prev": label_prev, "items": items, "groups": groups,
        "cats": [{**r, "share": round(r["share"], 2), "share_prev": round(r["share_prev"], 2)} for r in cats],
        "soft": soft_rows,
    }


# --- Strona (zbudowany frontend) -----------------------------------------------------------

if WEB_BUILD.exists():
    app.mount("/_app", StaticFiles(directory=WEB_BUILD / "_app"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> FileResponse:
        target = (WEB_BUILD / path).resolve()
        if path and target.is_file() and WEB_BUILD.resolve() in target.parents:
            return FileResponse(target)
        return FileResponse(WEB_BUILD / "index.html")
