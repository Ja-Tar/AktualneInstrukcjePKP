import argparse
import json
import re
from datetime import datetime, date
from json import JSONEncoder
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from bs4.element import Tag


def _default(self, obj):
    return getattr(obj.__class__, "to_json", _default.default)(obj)


_default.default = JSONEncoder().default
JSONEncoder.default = _default

HEADING_RE = re.compile(r"^h[1-6]$")
DATE_RE = r"(\d{1,2}\.\d{1,2}\.\d{4})"
# Numer instrukcji na końcu nazwy, np. "... Ir-5 (R-12)", "... Ir 10a", "... Ie-1"
TRAILING_NUMBER_RE = re.compile(r"\s+I[re][- ]?[\w.]+(?:\s*\([^)]*\))?\s*$")


# ==== POBIERANIE ====

def get_html(_url: str) -> BeautifulSoup:
    response = requests.get(_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
    response.encoding = "utf-8"
    response.raise_for_status()
    return BeautifulSoup(response.text, "html.parser")


def read_html(path: str) -> BeautifulSoup:
    """Wczytuje zapisaną lokalnie stronę (przydatne do testów)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        return BeautifulSoup(f.read(), "html.parser")


# ==== MODELE ====

class FileVersion:
    # klucze znane skryptowi; wszystko inne z istniejącego JSON-a jest zachowywane w `extra`
    KNOWN_KEYS = {"name", "number", "resource_url", "wcag", "found_date", "from_date", "to_date"}

    def __init__(self, name: str, number: str, resource_url: str | None, wcag: bool, from_date: date | None,
                 to_date: date | None, found_date: date | None = None, extra: dict | None = None):
        self.name = name
        self.number = number
        self.resource_url = resource_url
        self.wcag = wcag
        self.from_date = from_date
        self.to_date = to_date
        self.found_date = found_date  # kiedy skrypt po raz pierwszy zobaczył plik
        self.extra = extra or {}

    def __repr__(self):
        return (f"FileVersion(name={self.name}, number={self.number}, wcag={self.wcag}, "
                f"from_date={self.from_date}, to_date={self.to_date}, found_date={self.found_date})")

    def to_json(self) -> dict:
        data = {
            "name": self.name,
            "number": self.number,
            "resource_url": self.resource_url,
            "wcag": self.wcag,
        }
        if self.found_date:  # tylko dla nowo znalezionych plików
            data["found_date"] = self.found_date.isoformat()
        data["from_date"] = self.from_date.isoformat() if self.from_date else None
        data["to_date"] = self.to_date.isoformat() if self.to_date else None
        return {**self.extra, **data}

    @classmethod
    def from_json(cls, data: dict) -> "FileVersion":
        return cls(
            name=data.get("name", ""),
            number=data.get("number", ""),
            resource_url=data.get("resource_url"),
            wcag=bool(data.get("wcag", False)),
            from_date=parse_iso_date(data.get("from_date")),
            to_date=parse_iso_date(data.get("to_date")),
            found_date=parse_iso_date(data.get("found_date")),
            extra={k: v for k, v in data.items() if k not in cls.KNOWN_KEYS},
        )

    def update_from(self, new: "FileVersion") -> None:
        """Aktualizuje dane z aktualnej strony. `found_date` zostaje; puste pola nie kasują starych wartości."""
        self.name = new.name or self.name
        self.number = new.number or self.number
        self.resource_url = new.resource_url or self.resource_url
        self.wcag = new.wcag
        self.from_date = new.from_date or self.from_date
        self.to_date = new.to_date or self.to_date


class File:
    def __init__(self, number: str, versions: list[FileVersion], extra: dict | None = None):
        self.number = number
        self.versions = versions
        self.extra = extra or {}

    def to_json(self) -> dict:
        return {
            **self.extra,
            "number": self.number,
            "versions": [version.to_json() for version in self.versions]
        }

    @classmethod
    def from_json(cls, data: dict) -> "File":
        return cls(
            number=data.get("number", ""),
            versions=[FileVersion.from_json(v) for v in data.get("versions", [])],
            extra={k: v for k, v in data.items() if k not in ("number", "versions")},
        )


def parse_iso_date(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


# ==== PARSOWANIE NOWEGO UKŁADU STRONY PLK ====
#
# Struktura (2026):
#   div.page-content
#     div.frame-type-uploads           <- h2 "Ir-1" + lista aktualnych plików
#     div.frame-type-uploads           <- (bez nagłówka) dodatki, np. "Dodatek 4 ..."
#     div.frame-type-accordions_container
#       .accordion__item
#         button > .accordion__item__title__headline  "Archiwum Ir-1"
#         div.frame-type-uploads       <- archiwalne wersje (czasem z własnym h2)
#
# Plik: div.file-list__item > .file-list__item__title > a[href] (adres bezwzględny)

def get_uploads(soup: BeautifulSoup) -> list[Tag]:
    """Wszystkie bloki z plikami w kolejności dokumentu (także te zagnieżdżone w akordeonach)."""
    return [u for u in soup.select(".frame-type-uploads") if isinstance(u, Tag)]


def clean_number(text: str) -> str | None:
    """'Ie-14 - wersja z możliwością podglądu' -> 'Ie-14', 'Archiwum Ir-1' -> 'Ir-1'."""
    text = re.sub(r"^\s*Archiwum\s+", "", text.strip(), flags=re.IGNORECASE)
    number = re.split(r"\s+-\s+", text)[0].strip()
    return number or None


def get_number_header(upload: Tag) -> str | None:
    """Numer z własnego nagłówka bloku (h2 w nowym wyglądzie, h3 w starym)."""
    header = upload.find(HEADING_RE, recursive=False)
    if isinstance(header, Tag):
        return clean_number(header.get_text(" ", strip=True))
    return None


def get_archive_number(upload: Tag) -> str | None:
    """Numer z nagłówka akordeonu ('Archiwum Ir-1'), jeśli blok jest w akordeonie."""
    item = upload.find_parent(class_="accordion__item")
    if not isinstance(item, Tag):
        return None
    headline = item.find(class_="accordion__item__title__headline")
    if isinstance(headline, Tag):
        return clean_number(headline.get_text(" ", strip=True))
    return None


def get_file_versions(upload: Tag) -> list[Tag]:
    """Linki do plików (element <a> z tytułem), bez duplikatów z przycisku 'Pobierz'."""
    links: list[Tag] = []
    seen: set[str] = set()
    for item in upload.select(".file-list__item"):
        link = (item.select_one(".file-list__item__title a[href]")
                or item.select_one("a.file-list__item__link[href]")  # stary wygląd strony
                or item.select_one("a[href]"))
        if not isinstance(link, Tag):
            continue
        href = str(link.get("href", ""))
        if href in seen:
            continue
        seen.add(href)
        links.append(link)
    return links


def to_date(text: str) -> date | None:
    try:
        return datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError:
        return None


def to_path(href: str) -> str:
    """Frontend (web/index.js) ustawia `URL.pathname`, więc zapisujemy samą ścieżkę."""
    parsed = urlparse(href)
    return parsed.path or href


def parse_name(link: Tag, text: str) -> str:
    strong = link.find("strong")
    if isinstance(strong, Tag) and link.contents and isinstance(link.contents[0], str):
        name = link.contents[0].strip()
    else:
        name = re.split(r"\s+-\s+(?:wersja|obowiązu|obowiązy)", text, maxsplit=1)[0].strip()
    return TRAILING_NUMBER_RE.sub("", name).strip()


def process_file_versions(versions: list[Tag], group_number: str = "") -> list[FileVersion]:
    # <a href="https://www.plk-sa.pl/fileadmin/.../Instrukcja_Ir-1_..._WCAG.pdf">
    #   Instrukcja o prowadzeniu ruchu pociągów
    #   <strong>Ir-1 - wersja dostosowana do zasad WCAG</strong>
    #   - obowiązuje od 01.07.2026 r. [do 30.06.2026 r.]
    # </a>
    file_versions = []

    for version in versions:
        text = re.sub(r"\s+", " ", version.get_text(" ", strip=True))

        number_match = re.search(r"\b(I[re]-[\w.]+)", text)
        file_number = number_match.group(1) if number_match else group_number

        from_match = re.search(rf"\bod {DATE_RE}", text)
        to_match = re.search(rf"\bdo {DATE_RE}", text)

        file_versions.append(FileVersion(
            name=parse_name(version, text),
            number=file_number,
            resource_url=to_path(str(version.get("href", ""))),
            wcag="WCAG" in text,
            from_date=to_date(from_match.group(1)) if from_match else None,
            to_date=to_date(to_match.group(1)) if to_match else None,
        ))

    return file_versions


def process_html(soup: BeautifulSoup) -> list[File]:
    """Zwraca instrukcje z wersjami (aktualne najpierw, potem archiwalne)."""
    root = soup.select_one(".page-content") or soup
    groups: dict[str, list[FileVersion]] = {}

    for upload in get_uploads(root):
        # własny nagłówek (np. h2 "Ir-17") ma pierwszeństwo przed nagłówkiem akordeonu ("Archiwum Ir-17")
        number = get_number_header(upload) or get_archive_number(upload)
        if not number:
            # blok bez nagłówka poza akordeonem (np. dodatki, formularze) - to nie wersje instrukcji
            continue

        versions = process_file_versions(get_file_versions(upload), number)
        if versions:
            groups.setdefault(number, []).extend(versions)

    return [File(number, versions) for number, versions in groups.items()]


def load_json(path: str) -> list[File]:
    """Wczytuje wcześniej zapisane dane (brak pliku = pusta lista)."""
    try:
        with open(path, encoding="utf-8") as json_file:
            return [File.from_json(item) for item in json.load(json_file)]
    except FileNotFoundError:
        return []


def save_json(files: list[File], path: str):
    with open(path, "w", encoding="utf-8") as json_file:
        json.dump(files, json_file, ensure_ascii=False, indent=4)


# ==== SCALANIE Z ZAPISANYMI DANYMI ====

def _file_name(resource_url: str | None) -> str:
    return (resource_url or "").rsplit("/", 1)[-1]


def merge_versions(old: list[FileVersion], fetched: list[FileVersion], today: date | None) -> list[FileVersion]:
    """
    Aktualne wersje ze strony idą pierwsze (w kolejności ze strony), potem wersje, których już na stronie nie ma.
    - ten sam `resource_url` -> aktualizacja istniejącego wpisu (zostaje `found_date`),
    - ten sam plik pod inną ścieżką (strona zmieniła katalog) -> też aktualizacja, a nie nowy wpis,
    - w przeciwnym razie nowy wpis z `found_date` = dziś (jeśli podano `today`).
    Nic nie jest usuwane.
    """
    remaining = list(old)
    matches: dict[int, FileVersion] = {}

    for i, new in enumerate(fetched):  # 1) dokładny resource_url
        match = next((v for v in remaining if v.resource_url == new.resource_url), None)
        if match:
            matches[i] = match
            remaining.remove(match)

    for i, new in enumerate(fetched):  # 2) ta sama nazwa pliku, zmieniony katalog
        if i in matches or not _file_name(new.resource_url):
            continue
        match = next((v for v in remaining if _file_name(v.resource_url) == _file_name(new.resource_url)), None)
        if match:
            matches[i] = match
            remaining.remove(match)

    merged: list[FileVersion] = []
    for i, new in enumerate(fetched):
        if i in matches:
            matches[i].update_from(new)
            merged.append(matches[i])
        else:
            new.found_date = today
            merged.append(new)

    return merged + remaining


def merge_files(old: list[File], fetched: list[File], today: date | None) -> list[File]:
    """Zachowuje kolejność i zawartość starych instrukcji, nowe dopisuje na końcu."""
    fetched_by_number = {f.number: f for f in fetched}
    result: list[File] = []

    for old_file in old:
        new_file = fetched_by_number.pop(old_file.number, None)
        if new_file:
            old_file.versions = merge_versions(old_file.versions, new_file.versions, today)
        result.append(old_file)

    for new_file in fetched_by_number.values():  # instrukcje, których jeszcze nie było
        for version in new_file.versions:
            version.found_date = today
        result.append(new_file)

    return result


PAGES = {
    "ruch-i-przewozy-kolejowe": "https://www.plk-sa.pl/klienci-i-kontrahenci/akty-prawne-i-przepisy/instrukcje-pkp-polskich-linii-kolejowych-sa/ruch-i-przewozy-kolejowe",
    "automatyka-i-telekomunikacja": "https://www.plk-sa.pl/klienci-i-kontrahenci/akty-prawne-i-przepisy/instrukcje-pkp-polskich-linii-kolejowych-sa/automatyka-i-telekomunikacja"
}

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Eksport instrukcji PKP PLK do JSON")
    parser.add_argument("--local", action="append", default=[], metavar="NAZWA=PLIK.htm",
                        help="użyj zapisanego pliku HTML zamiast pobierania (np. ruch-i-przewozy-kolejowe=ruch.htm)")
    parser.add_argument("--out", default="./web/configs", help="folder docelowy JSON")
    parser.add_argument("--no-found-date", action="store_true",
                        help="nie dodawaj found_date nowym plikom (np. przy pierwszym wypełnieniu pustych danych)")
    args = parser.parse_args()
    local = dict(item.split("=", 1) for item in args.local)
    found_today = None if args.no_found_date else date.today()

    for page, url in PAGES.items():
        html_document = read_html(local[page]) if page in local else get_html(url)
        fetched = process_html(html_document)
        if not fetched:
            # zmiana układu strony - nie nadpisuj niczego, tylko głośno zgłoś problem
            raise SystemExit(f"Nie znaleziono żadnych instrukcji na stronie '{page}' - sprawdź parser.")

        path = f"{args.out}/{page}.json"
        save_json(merge_files(load_json(path), fetched, found_today), path)
