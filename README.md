# Umiejętności w ofertach pracy – IBE PIB (wersja testowa)

Serwis pokazujący zapotrzebowanie na umiejętności w internetowych ofertach pracy
w Polsce: interaktywny raport, eksplorator trendów, profile zawodów i otwarte API.
Wersja „tylko Polska” portalu Pracownia (monitor ofert pracy), oparta na bazie ofert z badania
popytu na umiejętności (DuckDB).

## Uruchomienie

```bash
./run.sh            # http://localhost:8000  (strona + API + /docs)
```

Skrypt przy pierwszym uruchomieniu zbuduje agregaty i frontend, jeśli ich nie ma.
Wymaga środowiska `.venv` (`uv venv && uv pip install -r requirements.txt`) i Node.js.

## Jak to jest zbudowane

```
db.duckdb (dane jednostkowe, 4,4 mln ofert, 38 mln par oferta-umiejętność)
   │  etl/build_agg.py   (ok. 15 s)
   ▼
data/agg.duckdb (same liczniki, ok. 28 MB)
   │  api/main.py        FastAPI + DuckDB (tylko odczyt)
   ▼
/api/...  ──►  web/ (SvelteKit, aplikacja jednostronicowa serwowana przez FastAPI)
```

| Katalog | Co zawiera |
|---|---|
| `etl/build_agg.py` | Przelicza surową bazę na tabele agregatów. Ścieżkę do `db.duckdb` można podać jako argument. |
| `api/main.py` | REST API. Dokumentacja pod `/docs`. Każda tabela także jako CSV (`format=csv`). |
| `web/` | Frontend: raport (`/`), trendy (`/trendy`), zawody (`/zawody`), metodologia, dane i API. |
| `data/agg.duckdb` | Wynik ETL (nie trafia do repozytorium). |

### Tabele agregatów

| Tabela | Ziarno | Do czego |
|---|---|---|
| `offers_m` | miesiąc × serwis × zawód (6 cyfr KZiS) | liczba ofert (`n` unikatowe, `n_all` wszystkie) |
| `skill_m` | miesiąc × duża grupa (2 cyfry) × umiejętność | rankingi, trendy, zmiany r/r |
| `skill_k6` | rok × zawód (6 cyfr) × umiejętność | profil pojedynczego zawodu |
| `cat_m` | miesiąc × zawód | oferty z każdą kategorią umiejętności, intensywność wymagań |
| `gaps` | miesiąc × kategoria | wykryte luki w danych źródłowych |
| `dedup_m` | miesiąc | miesiące bez deduplikacji |
| `skills`, `kzis`, `sources`, `meta` | słowniki i metadane | |

### Zasady liczenia (zgodne z raportem PDF)

- tylko oferty unikatowe (`is_original`), bez serwisu `gratkapl` (raport obejmuje 10 serwisów);
  daje to 3 780 201 ofert z 4 182 190 zebranych, tak jak w raporcie;
- odsetek = oferty z umiejętnością / wszystkie unikatowe oferty w okresie (i w grupie zawodowej);
- porównanie rok do roku zawsze na tych samych miesiącach.

### Uwagi o jakości danych źródłowych

ETL wykrywa je automatycznie i zapisuje w tabelach `gaps` i `dedup_m`:

1. **Październik 2026, umiejętności miękkie**: w danych jest ich ok. 1,7% zamiast ok. 72%
   (awaria ekstrakcji). API pomija ten miesiąc, i październik 2025, przy odsetkach dla tej kategorii.
2. **Lipiec–październik 2026 bez deduplikacji**: `is_original` jest prawdą dla wszystkich ofert,
   więc liczby ofert z tych miesięcy są zawyżone. Strona oznacza to na wykresie.

## Aktualizacja danych

```bash
.venv/bin/python etl/build_agg.py /ścieżka/do/db.duckdb
```

Po przebudowaniu agregatów trzeba zrestartować API (trzyma plik otwarty do odczytu).

## Praca nad frontendem

```bash
./run.sh                      # API na :8000
cd web && npm run dev         # strona z przeładowaniem na :5173, /api idzie do :8000
npm run build                 # wynik w web/build, serwowany przez FastAPI
```

Kolorystyka (pomarańcz i grafit IBE PIB) jest w `web/src/app.css`, kolory kategorii
umiejętności w `web/src/lib/cats.ts`.

## Nowy miesiąc bez umiejętności

Gdy są już oferty z nowego miesiąca, ale jeszcze bez rozpoznanych umiejętności, wystarczy
wrzucić pliki do `data/extra/` i przebudować agregaty:

- `OJA year RRRR month M.parquet` – oferty ze wszystkich serwisów (kod zawodu z kolumny `class_1`),
- `CBOP RRRR-MM-01.csv.gz` – kody zawodów dla ofert CBOP (łączone po adresie oferty).

Taki miesiąc pojawia się w liczbie ofert i strukturze zawodów, ale rankingi umiejętności
i porównania rok do roku kończą się na ostatnim miesiącu z umiejętnościami (`meta.last_skill_month`).
Pliki nie mają oznaczenia powtórzeń, więc miesiąc jest liczony bez deduplikacji i tak oznaczany
na wykresie. Kiedy miesiąc trafi do bazy głównej, plik z `data/extra/` jest pomijany.

## Strona raportu

Raport zaczyna się opowieścią przewijaną (`web/src/lib/components/report/Story.svelte`): siedem kroków
z liczbą i komentarzem, a obok przyklejony wykres, który zmienia się razem z tekstem. Liczby i zdania
pochodzą z `/api/headlines` (w tym `categories`), wykresy z `/api/offers/timeseries`,
`/api/categories/trend`, `/api/skills/trend` i `/api/skills/top`. Pod opowieścią są sekcje do samodzielnego
przeglądania. Serwis jest oznaczony jako wersja testowa (pasek w `Header.svelte`).

## Mapa (województwa i powiaty)

- Lokalizacja ofert pochodzi z miesięcznych plików `data/oja/OJA year RRRR month M.parquet` (kolumny `nuts2`, `lau1`, `location`);
  23 pliki, I 2025 – XI 2026. Pliki łączą się z bazą umiejętności po `oja_id` (100% zgodności dla I 2025 – X 2026).
- ETL (`etl/build_agg.py`) buduje: `geo_m` (miesiąc x obszar x grupa zawodów), `skill_geo` (rok x obszar x umiejętność)
  i `cat_geo` (rok x obszar x kategoria umiejętności, oferty z co najmniej jedną taką umiejętnością).
- Oferty pracy za granicą (ok. 8% ofert) mają w plikach często błędnie przypisany polski powiat
  (np. „Niemcy” -> wieluński, „zagranica” -> kolbuszowski, „Berlin” -> rzeszowski). ETL rozpoznaje je po opisie miejsca
  pracy i polu kraju (`is_abroad`) i nie liczy ich w żadnym obszarze.
- Nazwy powiatów są ujednolicane (jeleniogórski -> karkonoski, podwójne łączniki). Granice: `web/static/geo/`.
- API: `/api/regions` (parametry `level`, `period`, `kzis`, `skill_id`, `cat`), `/api/regions/profile`,
  `/api/regions/highlights` (pole `picks`: przykłady na mapę na stronie głównej; wybór miejsc w `_HERO_PICKS`
  w `api/main.py` jest redakcyjny, liczby są liczone z bazy).
- Strona `/mapa` przyjmuje w adresie `r` (obszar) oraz `cat`, `kzis` albo `skill`.

## Wdrożenie

- **PythonAnywhere (strona + API):** https://mpalinski.pythonanywhere.com. Wejście `wsgi.py`, zależności `requirements-wsgi.txt`. Na koncie jest Python 3.10 (DuckDB 1.5.x), więc baza idzie jako kopia w starszym formacie: `ATTACH 'deploy/agg.duckdb' AS dst (STORAGE_VERSION 'v1.2.0'); COPY FROM DATABASE src TO dst`.
- **Repozytorium wdrożeniowe:** `ibe-datascience/umiejetnosci-oferty-pracy`, gałąź `main` (API, `web/build`, baza agregatów). Aktualizacja: push, potem `git pull` w konsoli PythonAnywhere i Reload w zakładce Web.
- **GitHub Pages (sama strona, dane z API na PythonAnywhere):** https://ibe-datascience.github.io/umiejetnosci-oferty-pracy/, gałąź `gh-pages`. Budowanie:
  `BUILD_DIR=build-pages BASE_PATH=/umiejetnosci-oferty-pracy VITE_API_BASE=https://mpalinski.pythonanywhere.com npm run build`, potem `cp build-pages/index.html build-pages/404.html` i pusty plik `.nojekyll`.
- Linki wewnętrzne w kodzie strony muszą zaczynać się od `{BASE}` (z `$lib/api`), a adresy API od `API`; inaczej wersja w podkatalogu się rozsypie.
- **Szybkość:** `etl/snapshot.py` zapisuje `web/static/snapshot.json` z gotowymi odpowiedziami API dla domyślnych widoków; strona czyta go przed pytaniem API. Uruchamiać po każdej zmianie bazy lub API, przed `npm run build`. API dodatkowo pamięta odpowiedzi w pamięci procesu i wysyła `Cache-Control: max-age=3600`.
