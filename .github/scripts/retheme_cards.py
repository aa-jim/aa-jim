"""Recolour the generated profile-summary cards to the old red palette.

The action regenerates every run, so this rewrites the radical theme's
yellow/purple/cyan colours in place before the cards are committed:

    #141321  background/borders   -> #0d1117
    #fe428e  title (pink)         -> #ff4d6d
    #f8d847  icons/numbers (yellow) -> #ff4d6d
    #a9fef7  labels (cyan)        -> #c9d1d9
    #ae81ff  chart (purple)       -> #ff4d6d

Official GitHub language colours used in the language cards are left as-is.
"""

from pathlib import Path
import re

PALETTE = {
    "#141321": "#0d1117",
    "#fe428e": "#ff4d6d",
    "#f8d847": "#ff4d6d",
    "#a9fef7": "#c9d1d9",
    "#ae81ff": "#ff4d6d",
}

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}")


def retheme(text: str) -> str:
    def replace(match: re.Match) -> str:
        colour = match.group(0).lower()
        return PALETTE.get(colour, match.group(0))

    return HEX_RE.sub(replace, text)


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    cards_dir = root / "profile-summary-card-output" / "radical"
    files = sorted(cards_dir.glob("*.svg"))
    if not files:
        raise SystemExit(f"No card SVGs found in {cards_dir}")

    changed = 0
    for path in files:
        original = path.read_text(encoding="utf-8")
        updated = retheme(original)
        if updated != original:
            path.write_text(updated, encoding="utf-8", newline="")
            changed += 1
        print(f"{path.name}: {'re-themed' if updated != original else 'unchanged'}")

    print(f"Re-themed {changed}/{len(files)} cards")


if __name__ == "__main__":
    main()
