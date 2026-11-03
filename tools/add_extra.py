"""Дописать в extra_words.txt бранные слова, которых нет в hunspell.

Список кандидатов живёт в tools/check_extra.py; сюда попадают только те, что
hunspell в раскладке ru действительно не знает, чтобы файл не пух дублями.
"""

import sys
from pathlib import Path

sys.path.insert(0, "src")

from layout_fixer.hunspell import SpellCheckers
from layout_fixer.xkb import LayoutTables

from check_extra import CANDIDATES

EXTRA = Path("src/layout_fixer/extra_words.txt")


def main() -> None:
    layouts = ["us", "ru"]
    tables = LayoutTables(layouts)
    spell = SpellCheckers(layouts)
    checker = spell.for_layout("ru")

    existing = [
        line.strip()
        for line in EXTRA.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    seen = set(existing)
    to_add = []
    for word in sorted({w for w in CANDIDATES.split() if w}):
        if word in seen:
            continue
        if not all(tables.to_key("ru", ch) is not None for ch in word):
            continue
        if checker.known(word):
            continue
        seen.add(word)
        to_add.append(word)

    if not to_add:
        print("нечего добавлять")
        return
    text = EXTRA.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        text += "\n"
    EXTRA.write_text(text + "\n".join(to_add) + "\n", encoding="utf-8")
    print(f"добавлено {len(to_add)}:")
    print(" ".join(to_add))


if __name__ == "__main__":
    main()
