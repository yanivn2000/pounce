"""Money in Streamlit text without LaTeX.

Streamlit markdown reads a pair of "$" as a LaTeX formula: in "$1,200 … $300"
the text between turns into math (italic, spaces dropped). This app's text
shows money, never math — install() makes its text elements escape a bare
"$". HTML markdown (unsafe_allow_html) is left as it is; an already escaped
"\\$" is kept.
"""
import re

import streamlit as st
from streamlit.delta_generator import DeltaGenerator

_BARE_DOLLAR = re.compile(r"(?<!\\)\$")
TEXT_ELEMENTS = ("markdown", "caption", "info", "warning", "success", "error")


def escape_dollars(text: str) -> str:
    """'$5 and $6' → '\\$5 and \\$6' (an escaped '\\$' stays as it is)."""
    return _BARE_DOLLAR.sub(r"\\$", text)


def _money_safe(name: str) -> None:
    orig = getattr(DeltaGenerator, name)
    if getattr(orig, "_money_safe", False):
        return

    def safe(self, body, *args, **kwargs):
        html = kwargs.get("unsafe_allow_html",
                          args[0] if args and isinstance(args[0], bool) else False)
        if isinstance(body, str) and not html:
            body = escape_dollars(body)
        return orig(self, body, *args, **kwargs)

    safe._money_safe = True
    safe.__doc__ = orig.__doc__
    setattr(DeltaGenerator, name, safe)


def install() -> None:
    """Patch st.markdown / caption / info / warning / success / error — the
    st.* shortcuts and every container's (columns, expanders, sidebar).
    Safe to call on every rerun."""
    for name in TEXT_ELEMENTS:
        _money_safe(name)
        setattr(st, name, getattr(st._main, name))
