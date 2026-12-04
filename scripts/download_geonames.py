"""Download the offline gazetteer used to turn GPS fixes into place names.

GeoNames (CC BY 4.0, https://www.geonames.org): worldwide populated places
(cities500), admin level names and country info, plus optional per-country
detail packs that add districts and sub-districts (e.g. ``--countries FR``).
French country names come from Unicode CLDR (Unicode licence).

    python scripts/download_geonames.py --countries FR
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://download.geonames.org/export/dump/"
CLDR_FR = (
    "https://raw.githubusercontent.com/unicode-org/cldr-json/main/cldr-json/"
    "cldr-localenames-full/main/fr/territories.json"
)


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "multipix-gazetteer/1.0"})
    with urllib.request.urlopen(request, timeout=300) as response:
        return response.read()


def unzip_member(data: bytes, member: str, target: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        target.write_bytes(archive.read(member))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, default=ROOT / "data" / "geonames")
    parser.add_argument("--countries", nargs="*", default=["FR"],
                        help="ISO codes of detail packs (districts, communes)")
    args = parser.parse_args()
    args.target.mkdir(parents=True, exist_ok=True)

    print("cities500 ...")
    unzip_member(fetch(BASE + "cities500.zip"), "cities500.txt", args.target / "cities500.txt")
    for name in ("admin1CodesASCII.txt", "admin2Codes.txt", "countryInfo.txt"):
        print(name, "...")
        (args.target / name).write_bytes(fetch(BASE + name))
    for code in args.countries:
        code = code.upper()
        print(f"{code} detail pack ...")
        unzip_member(fetch(BASE + f"{code}.zip"), f"{code}.txt", args.target / f"{code}.txt")
    print("French country names (CLDR) ...")
    territories = json.loads(fetch(CLDR_FR))["main"]["fr"]["localeDisplayNames"]["territories"]
    names = {code: name for code, name in territories.items()
             if len(code) == 2 and code.isalpha() and "-alt-" not in code}
    (args.target / "country_names_fr.json").write_text(
        json.dumps(names, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"done: {args.target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
