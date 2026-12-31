"""Gives every city in data/cities.json the currency of its country.

Cities with the same symbol share one wallet in the game, so each currency
needs a symbol of its own. Run after adding cities:  python3 tools/currencies.py
"""
import json
from pathlib import Path

EURO = ["Austria", "Belgium", "Bulgaria", "Finland", "France", "Germany", "Greece", "Italy",
        "Netherlands", "Portugal", "Spain"]
SYMBOLS = {
    "Algeria": "DA ", "Argentina": "AR$", "Armenia": "AMD ", "Australia": "A$", "Azerbaijan": "AZN ",
    "Bangladesh": "BDT ", "Belarus": "Br ", "Brazil": "R$", "Canada": "C$", "Chile": "CL$",
    "China": "CN¥", "Colombia": "COL$", "Czechia": "Kč ", "Denmark": "DKK ", "Dominican Republic": "RD$",
    "Ecuador": "$", "Egypt": "E£", "Ethiopia": "ETB ", "Georgia": "GEL ", "Hong Kong S.A.R.": "HK$",
    "Hungary": "Ft ", "India": "₹", "Indonesia": "Rp ", "Iran": "IRR ", "Israel": "₪", "Japan": "¥",
    "Kazakhstan": "₸", "Malaysia": "RM ", "Mexico": "MX$", "Morocco": "MAD ", "Nigeria": "₦",
    "North Korea": "KPW ", "Norway": "NOK ", "Pakistan": "PKR ", "Panama": "$", "Peru": "S/ ",
    "Philippines": "₱", "Poland": "zł ", "Puerto Rico": "$", "Qatar": "QR ", "Romania": "lei ",
    "Russia": "₽", "Saudi Arabia": "SAR ", "Senegal": "CFA ", "Singapore": "S$", "South Africa": "R ",
    "South Korea": "₩", "Sweden": "SEK ", "Taiwan": "NT$", "Tanzania": "TSh ", "Thailand": "THB ",
    "Tunisia": "DT ", "Turkey": "₺", "Ukraine": "₴", "United Arab Emirates": "AED ",
    "United Kingdom": "£", "United States of America": "$", "Uzbekistan": "UZS ", "Venezuela": "Bs ", "Vietnam": "₫",
    **{country: "€" for country in EURO},
}

if __name__ == "__main__":
    path = Path(__file__).resolve().parent.parent / "data/cities.json"
    cities = json.loads(path.read_text(encoding="utf-8"))
    for city in cities:
        city["money"] = SYMBOLS[city["country"]]
    path.write_text(json.dumps(cities, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(cities)} cities, {len({c['money'] for c in cities})} currencies")
