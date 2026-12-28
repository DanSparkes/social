from __future__ import annotations

import re


def normalize_css(css: str) -> str:
    spaced = re.sub(
        r"\s*([{}:;,])\s*",
        lambda match: {
            "{": " {",
            "}": "} ",
            ":": ": ",
            ";": "; ",
            ",": ", ",
        }[match.group(1)],
        css,
    )
    spaced = re.sub(r"\s*/\s*", " / ", spaced)
    spaced = re.sub(r"(?<=[: ])\.(\d+)", r"0.\1", spaced)
    spaced = re.sub(r"([^;{}])\s*}", r"\1; }", spaced)
    return re.sub(r"\s+", " ", spaced).strip()
