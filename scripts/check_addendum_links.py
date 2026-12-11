"""Fail a source release if the retired Addendum intake links return."""
from pathlib import Path
import sys


def check(root: Path) -> None:
    path = root / "app/static/tdg_knowledge_base.txt"
    text = path.read_text(encoding="utf-8")
    for side in ("buyer", "seller"):
        expected = (f"{side.title()} Addendum Request Form (Jet Docs): "
                    f"https://app.getjetai.com/addendum-desk/new?side={side}")
        lines = [line for line in text.splitlines() if line.startswith(f"{side.title()} Addendum Request Form")]
        if lines != [expected]:
            raise ValueError(f"{side} Addendum intake must have exactly its direct Jet Docs link")
    for form_id in ("1yuGQVA-SZa-bAMyvdrYnop2DP5ioiKSljJgeH7EUsDk",
                    "1mK_fIJilX38DTSfB4xP2sU-XzB5RTul7iTSXRyFti2w"):
        if form_id in text:
            raise ValueError("retired Google Addendum intake link present")


if __name__ == "__main__":
    check(Path(sys.argv[1] if len(sys.argv) > 1 else "."))
    print("PASS: Addendum intake links are side-specific Jet Docs destinations")
