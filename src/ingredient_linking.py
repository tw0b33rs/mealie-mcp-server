"""Links recipe ingredients to Mealie foods and units by name.

Only linked ingredients scale with the servings, merge on the shopping list and
can be skipped as "on hand", so this runs on every saved recipe.
"""

import re
from typing import Any, Dict, Iterable, List, Optional

from mealie import MealieFetcher

_FRACTIONS = {"½": 0.5, "¼": 0.25, "¾": 0.75, "⅓": 0.333, "⅔": 0.667, "⅛": 0.125}
_QUANTITY = re.compile(
    r"(?:(?P<whole>\d+)\s+)?(?P<num>\d+)/(?P<den>\d+)"
    r"|(?P<decimal>\d+(?:[.,]\d+)?)?\s*(?P<symbol>[½¼¾⅓⅔⅛])"
    r"|(?P<number>\d+(?:[.,]\d+)?)"
)
# "Salz nach Geschmack", "Öl zum Braten": wording about a food, not part of its name.
_TRAILING_NOTE = re.compile(
    r"\s+(nach (?:Geschmack|Belieben|Bedarf)|zum \w+|zur \w+|to taste|for \w+)$", re.IGNORECASE
)
_PLURAL_ENDINGS = ("n", "en", "e", "s")
_MIN_STEM = 4


def _key(text: Optional[str]) -> str:
    return " ".join((text or "").split()).rstrip(".").casefold()


class _Index:
    """Name lookup over all foods or units of the household."""

    def __init__(self, records: Iterable[Dict[str, Any]], *, abbreviations: bool):
        self._records: Dict[str, Dict[str, Any]] = {}
        self._abbreviations = abbreviations
        for record in records:
            self.add(record)

    def add(self, record: Dict[str, Any]) -> None:
        names = [record.get("name"), record.get("pluralName")]
        if self._abbreviations:
            names += [record.get("abbreviation"), record.get("pluralAbbreviation")]
        names += [alias.get("name") for alias in record.get("aliases") or []]
        for name in names:
            if _key(name):
                self._records.setdefault(_key(name), record)

    def exact(self, name: str) -> Optional[Dict[str, Any]]:
        return self._records.get(_key(name))

    def find(self, name: str) -> Optional[Dict[str, Any]]:
        """Exact match, else the same word with a regular plural ending."""
        key = _key(name)
        if found := self._records.get(key):
            return found
        for ending in _PLURAL_ENDINGS:
            stem = key.removesuffix(ending)
            candidates = [key + ending] + ([stem] if stem != key else [])
            for candidate in candidates:
                if min(len(key), len(candidate)) >= _MIN_STEM and candidate in self._records:
                    return self._records[candidate]
        return None


def _parse_quantity(match: re.Match) -> float:
    if match["num"]:
        return round(int(match["whole"] or 0) + int(match["num"]) / int(match["den"]), 3)
    if match["symbol"]:
        whole = float((match["decimal"] or "0").replace(",", "."))
        return whole + _FRACTIONS[match["symbol"]]
    return float(match["number"].replace(",", "."))


class IngredientLinker:
    def __init__(self, mealie: MealieFetcher):
        self._mealie = mealie
        self._foods: Optional[_Index] = None
        self._units: Optional[_Index] = None

    @property
    def foods(self) -> _Index:
        if self._foods is None:
            items = self._mealie.get_foods(per_page=-1)["items"]
            self._foods = _Index(items, abbreviations=False)
        return self._foods

    @property
    def units(self) -> _Index:
        if self._units is None:
            items = self._mealie.get_units(per_page=-1)["items"]
            self._units = _Index(items, abbreviations=True)
        return self._units

    def link(self, ingredients: List[Dict[str, Any]]) -> List[str]:
        """Link serialized ingredients in place; returns the lines left without a food.

        Foods and units given by name are created when Mealie does not know them.
        Plain text is only linked to existing foods, since guessing a name from free
        text would fill the food list with duplicates.
        """
        unlinked = []
        for ingredient in ingredients:
            if ingredient.get("referencedRecipe"):
                continue
            if food := ingredient.get("food"):
                if not food.get("id"):
                    ingredient["food"] = self._resolve(
                        self.foods, food["name"], self._mealie.create_food
                    )
            elif note := (ingredient.get("note") or "").strip():
                if ingredient.get("quantity") or ingredient.get("unit"):
                    unlinked.append(note)
                elif parsed := self._parse(note):
                    ingredient.pop("note")
                    ingredient.update(parsed)
                else:
                    unlinked.append(note)
            unit = ingredient.get("unit")
            if unit and not unit.get("id"):
                ingredient["unit"] = self._resolve(
                    self.units, unit["name"], self._mealie.create_unit
                )
        return unlinked

    @staticmethod
    def _resolve(index: _Index, name: str, create) -> Dict[str, Any]:
        name = " ".join(name.split())
        if not name:
            raise ValueError("Food and unit names cannot be empty")
        record = index.find(name)
        if record is None:
            record = create(name)
            index.add(record)
        return {"id": record["id"], "name": record["name"]}

    def _parse(self, text: str) -> Optional[Dict[str, Any]]:
        """Split "500 g Mehl (Type 405)" if it ends in a known food."""
        parsed: Dict[str, Any] = {}
        rest = text
        if match := _QUANTITY.match(rest):
            rest = rest[match.end() :]
            if re.match(r"\s*(?:[-–%]|(?:x|bis|to)\b)", rest) or match["den"] == "0":
                return None  # a range or a size, not one amount
            parsed["quantity"] = _parse_quantity(match)
            rest = rest.strip()
            word, _, after = rest.partition(" ")
            if after and (unit := self.units.exact(word)):
                parsed["unit"] = {"id": unit["id"], "name": unit["name"]}
                rest = after
        split = re.search(r"\s*[,(]", rest)
        name, note = (rest[: split.start()], rest[split.start() :]) if split else (rest, "")
        note = note.strip(" ,")
        if note.startswith("(") and note.endswith(")") and note.count("(") == 1:
            note = note[1:-1]
        if trailing := _TRAILING_NOTE.search(name):
            name = name[: trailing.start()]
            note = ", ".join(part for part in (trailing[1], note) if part)
        food = self.foods.find(name)
        if food is None:
            return None
        parsed["food"] = {"id": food["id"], "name": food["name"]}
        if note:
            parsed["note"] = note
        return parsed
