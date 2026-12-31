"""Puts the lists written by several build machines back into one.

    python3 tools/merge_index.py OUT.json IN.json [IN.json ...]

For each city the most recently built entry wins."""
import json
import sys


def merge(lists):
    cities = {}
    for index in lists:
        for entry in index.get("cities", []):
            if entry["name"] not in cities or entry["built"] > cities[entry["name"]]["built"]:
                cities[entry["name"]] = entry
    return {"version": 2, "cities": [cities[name] for name in sorted(cities)]}


if __name__ == "__main__":
    loaded = []
    for path in sys.argv[2:]:
        with open(path, encoding="utf-8") as f:
            loaded.append(json.load(f))
    result = merge(loaded)
    with open(sys.argv[1], "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)
    print("%d cities in the list" % len(result["cities"]))
