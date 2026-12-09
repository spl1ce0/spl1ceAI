import asyncio
import io
import logging
import re
from dataclasses import dataclass
from typing import List, Literal, Optional, Tuple

from PIL import Image, ImageDraw

logger = logging.getLogger(__name__)

# Visual styling constants for Discord dark-mode equation cards
CARD_BG_COLOR = (30, 31, 34, 255)      # #1e1f22 (Discord dark embed/code surface)
CARD_BORDER_COLOR = (49, 51, 56, 255)  # #313338 (subtle Discord divider)
TEXT_HEX_COLOR = "#f2f3f5"             # Discord primary dark-mode text
RENDER_DPI = 220
FONT_SIZE = 16
PAD_X = 40
PAD_Y = 24
LINE_SPACING = 20
MIN_CARD_WIDTH = 720
MAX_CARD_WIDTH = 1400
MAX_LATEX_LENGTH = 2000
MAX_EQUATION_LINES = 12
DEFAULT_MAX_EQUATION_IMAGES = 10

_MATPLOTLIB_READY = False


@dataclass
class MathSegment:
    """One piece of a processed AI reply: either plain/Unicode text or a rendered equation."""
    kind: Literal["text", "equation"]
    content: str
    latex: Optional[str] = None
    image_bytes: Optional[bytes] = None


# ---------------------------------------------------------------------------
# Code-span & LaTeX delimiter tokenization
# ---------------------------------------------------------------------------

# Matches fenced code blocks (```...```) or inline code spans (`...`)
_CODE_SPAN_RE = re.compile(
    r"(```[\s\S]*?(?:```|\Z)|`+[^`\n]+?`+)"
)

# Matches display/block math: $$...$$ or \[...\]
_BLOCK_MATH_RE = re.compile(
    r"(?<!\\)\$\$([\s\S]+?)(?<!\\)\$\$|(?<!\\)\\\[([\s\S]+?)(?<!\\)\\\]",
    re.MULTILINE,
)

# Matches unambiguous inline \(...\) or conservative single-line $...$
_INLINE_PAREN_MATH_RE = re.compile(r"(?<!\\)\\\(([^\n]+?)(?<!\\)\\\)")
_INLINE_DOLLAR_MATH_RE = re.compile(
    r"(?<![\\A-Za-z0-9$])\$(?!\s)([^\n$]+?)(?<!\s)(?<!\\)\$(?!\d)"
)

# Heuristic to avoid false-positive currency spans like "$5 to $10" or "$50 and more"
_CURRENCY_PROSE_RE = re.compile(
    r"^\d[\d,.]*(?:\s+[a-zA-Z]{2,}){1,}"
)

# Environments that can be unwrapped into stacked lines for matplotlib mathtext
_MULTILINE_ENVS = (
    "aligned", "align*", "align",
    "equation*", "equation",
    "gather*", "gather",
    "multline*", "multline",
    "split",
)

# Matrix-like environments handled cleanly by the Unicode fallback
_MATRIX_ENVS = ("pmatrix", "bmatrix", "Bmatrix", "vmatrix", "Vmatrix", "matrix", "smallmatrix")


def _split_code_segments(text: str) -> List[Tuple[bool, str]]:
    """Splits text into (is_code, segment) tuples so code blocks are never altered."""
    if not text:
        return []
    parts: List[Tuple[bool, str]] = []
    last = 0
    for match in _CODE_SPAN_RE.finditer(text):
        if match.start() > last:
            parts.append((False, text[last:match.start()]))
        parts.append((True, match.group(0)))
        last = match.end()
    if last < len(text):
        parts.append((False, text[last:]))
    return parts


def _looks_like_inline_math(inner: str) -> bool:
    """Conservative filter to distinguish inline math from currency/prose."""
    stripped = inner.strip()
    if not stripped:
        return False
    # Explicitly reject patterns like "$5 and some words$" when no math markers exist
    if _CURRENCY_PROSE_RE.match(stripped) and not re.search(r"[\\^_=+*/<>|]", stripped):
        return False
    # Reject bare numbers like "$100$" unless paired with math syntax (rare, avoids "$5...$10" collisions)
    if re.fullmatch(r"\d[\d,.]*", stripped):
        return False
    return True


# ---------------------------------------------------------------------------
# Balanced-brace helpers
# ---------------------------------------------------------------------------

def _skip_ws(text: str, idx: int) -> int:
    while idx < len(text) and text[idx].isspace():
        idx += 1
    return idx


def _extract_group(text: str, idx: int, open_ch: str = "{", close_ch: str = "}") -> Tuple[Optional[str], int]:
    """Extracts balanced {...} or [...] group starting at idx. Returns (inner, next_idx)."""
    idx = _skip_ws(text, idx)
    if idx >= len(text) or text[idx] != open_ch:
        return None, idx
    depth = 0
    start = idx + 1
    i = idx
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return None, idx


def _extract_script_arg(text: str, idx: int) -> Tuple[Optional[str], int]:
    """Extracts either a braced group {abc} or a single token (command or char) after ^ or _."""
    idx = _skip_ws(text, idx)
    if idx >= len(text):
        return None, idx
    if text[idx] == "{":
        return _extract_group(text, idx)
    if text[idx] == "\\":
        m = re.match(r"\\[A-Za-z]+|\\.", text[idx:])
        if m:
            return m.group(0), idx + len(m.group(0))
    return text[idx], idx + 1


def _replace_command_1arg(text: str, commands: Tuple[str, ...], replacer) -> str:
    """Replaces \\cmd{arg} with replacer(arg), supporting arbitrarily nested braces."""
    pattern = re.compile(r"\\(" + "|".join(re.escape(c) for c in commands) + r")(?![A-Za-z])")
    out: List[str] = []
    pos = 0
    while pos < len(text):
        m = pattern.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos:m.start()])
        arg, next_pos = _extract_group(text, m.end())
        if arg is None:
            out.append(m.group(0))
            pos = m.end()
        else:
            out.append(replacer(arg))
            pos = next_pos
    return "".join(out)


def _replace_command_2arg(text: str, commands: Tuple[str, ...], replacer) -> str:
    """Replaces \\cmd{a}{b} with replacer(a, b), supporting nested braces."""
    pattern = re.compile(r"\\(" + "|".join(re.escape(c) for c in commands) + r")(?![A-Za-z])")
    out: List[str] = []
    pos = 0
    while pos < len(text):
        m = pattern.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos:m.start()])
        arg1, p1 = _extract_group(text, m.end())
        if arg1 is None:
            out.append(m.group(0))
            pos = m.end()
            continue
        arg2, p2 = _extract_group(text, p1)
        if arg2 is None:
            out.append(m.group(0))
            pos = m.end()
            continue
        out.append(replacer(arg1, arg2))
        pos = p2
    return "".join(out)


# ---------------------------------------------------------------------------
# Unicode math tables & LaTeX -> Unicode converter
# ---------------------------------------------------------------------------

_SUPERSCRIPT_MAP = {
    "0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴",
    "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹",
    "+": "⁺", "-": "⁻", "−": "⁻", "=": "⁼", "(": "⁽", ")": "⁾",
    "a": "ᵃ", "b": "ᵇ", "c": "ᶜ", "d": "ᵈ", "e": "ᵉ", "f": "ᶠ",
    "g": "ᵍ", "h": "ʰ", "i": "ⁱ", "j": "ʲ", "k": "ᵏ", "l": "ˡ",
    "m": "ᵐ", "n": "ⁿ", "o": "ᵒ", "p": "ᵖ", "r": "ʳ", "s": "ˢ",
    "t": "ᵗ", "u": "ᵘ", "v": "ᵛ", "w": "ʷ", "x": "ˣ", "y": "ʸ", "z": "ᶻ",
    "A": "ᴬ", "B": "ᴮ", "D": "ᴰ", "E": "ᴱ", "G": "ᴳ", "H": "ᴴ",
    "I": "ᴵ", "J": "ᴶ", "K": "ᴷ", "L": "ᴸ", "M": "ᴹ", "N": "ᴺ",
    "O": "ᴼ", "P": "ᴾ", "R": "ᴿ", "T": "ᵀ", "U": "ᵁ", "V": "ⱽ", "W": "ᵂ",
    "β": "ᵝ", "γ": "ᵞ", "δ": "ᵟ", "θ": "ᶿ", "φ": "ᵠ", "χ": "ᵡ",
    " ": " ",
}

_SUBSCRIPT_MAP = {
    "0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄",
    "5": "₅", "6": "₆", "7": "₇", "8": "₈", "9": "₉",
    "+": "₊", "-": "₋", "−": "₋", "=": "₌", "(": "₍", ")": "₎",
    "a": "ₐ", "e": "ₑ", "h": "ₕ", "i": "ᵢ", "j": "ⱼ", "k": "ₖ",
    "l": "ₗ", "m": "ₘ", "n": "ₙ", "o": "ₒ", "p": "ₚ", "r": "ᵣ",
    "s": "ₛ", "t": "ₜ", "u": "ᵤ", "v": "ᵥ", "x": "ₓ",
    "β": "ᵦ", "γ": "ᵧ", "ρ": "ᵨ", "φ": "ᵩ", "χ": "ᵪ",
    " ": " ",
}

_BLACKBOARD_MAP = {
    "C": "ℂ", "E": "𝔼", "H": "ℍ", "N": "ℕ",
    "P": "ℙ", "Q": "ℚ", "R": "ℝ", "Z": "ℤ",
}

_LATEX_SYMBOLS = {
    # Greek lowercase
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ",
    "epsilon": "ϵ", "varepsilon": "ε", "zeta": "ζ", "eta": "η",
    "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ",
    "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ",
    "omicron": "ο", "pi": "π", "varpi": "ϖ", "rho": "ρ",
    "varrho": "ϱ", "sigma": "σ", "varsigma": "ς", "tau": "τ",
    "upsilon": "υ", "phi": "ϕ", "varphi": "φ", "chi": "χ",
    "psi": "ψ", "omega": "ω",
    # Greek uppercase
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
    "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ",
    "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
    # Operators & relations
    "pm": "±", "mp": "∓", "times": "×", "cdot": "·", "div": "÷",
    "ast": "∗", "star": "⋆", "circ": "∘", "bullet": "•", "oplus": "⊕", "otimes": "⊗",
    "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥", "ne": "≠", "neq": "≠",
    "ll": "≪", "gg": "≫", "approx": "≈", "equiv": "≡", "sim": "∼",
    "simeq": "≃", "cong": "≅", "propto": "∝", "doteq": "≐", "triangleq": "≜",
    "coloneqq": "≔", "perp": "⊥", "parallel": "∥", "mid": "∣",
    # Calculus & big operators
    "infty": "∞", "partial": "∂", "nabla": "∇",
    "sum": "∑", "prod": "∏", "coprod": "∐",
    "int": "∫", "iint": "∬", "iiint": "∭", "oint": "∮",
    # Logic & set theory
    "forall": "∀", "exists": "∃", "nexists": "∄",
    "in": "∈", "notin": "∉", "ni": "∋",
    "subset": "⊂", "subseteq": "⊆", "supset": "⊃", "supseteq": "⊇",
    "cup": "∪", "cap": "∩", "setminus": "∖", "emptyset": "∅", "varnothing": "∅",
    "land": "∧", "wedge": "∧", "lor": "∨", "vee": "∨", "neg": "¬", "lnot": "¬",
    "therefore": "∴", "because": "∵", "top": "⊤", "bot": "⊥",
    # Arrows
    "to": "→", "rightarrow": "→", "leftarrow": "←", "gets": "←",
    "leftrightarrow": "↔", "Rightarrow": "⇒", "implies": "⇒",
    "Leftarrow": "⇐", "impliedby": "⇐", "Leftrightarrow": "⇔", "iff": "⇔",
    "mapsto": "↦", "uparrow": "↑", "downarrow": "↓",
    # Misc & delimiters
    "dots": "…", "ldots": "…", "cdots": "⋯", "vdots": "⋮", "ddots": "⋱",
    "angle": "∠", "triangle": "△", "degree": "°", "prime": "′",
    "hbar": "ℏ", "ell": "ℓ", "Re": "ℜ", "Im": "ℑ", "aleph": "ℵ",
    "langle": "⟨", "rangle": "⟩", "lfloor": "⌊", "rfloor": "⌋",
    "lceil": "⌈", "rceil": "⌉",
    # Common named math functions (keep readable text)
    "sin": "sin", "cos": "cos", "tan": "tan", "cot": "cot", "sec": "sec", "csc": "csc",
    "arcsin": "arcsin", "arccos": "arccos", "arctan": "arctan",
    "sinh": "sinh", "cosh": "cosh", "tanh": "tanh",
    "log": "log", "ln": "ln", "exp": "exp", "lim": "lim",
    "max": "max", "min": "min", "sup": "sup", "inf": "inf",
    "det": "det", "gcd": "gcd", "lcm": "lcm", "arg": "arg", "deg": "deg",
    "dim": "dim", "ker": "ker", "Pr": "Pr", "bmod": " mod ", "mod": " mod ",
}

_STRIP_ZERO_ARG_COMMANDS = (
    "left", "right", "middle",
    "bigl", "bigr", "bigm", "Bigl", "Bigr", "Bigm",
    "biggl", "biggr", "biggm", "Biggl", "Biggr", "Biggm",
    "big", "Big", "bigg", "Bigg",
    "displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle",
    "limits", "nolimits", "nonumber", "notag",
    "quad", "qquad",
)

_COMBINING_ACCENTS = {
    "vec": "\u20d7",
    "hat": "\u0302",
    "widehat": "\u0302",
    "bar": "\u0304",
    "overline": "\u0304",
    "tilde": "\u0303",
    "widetilde": "\u0303",
    "dot": "\u0307",
    "ddot": "\u0308",
}

_SIMPLE_ATOM_RE = re.compile(
    r"^(?:[0-9]+|[A-Za-zα-ωΑ-Ωπ∞θφψλμσρτΔΣΩ])(?:[⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉′]*)$"
)


def _is_simple_atom(text: str) -> bool:
    s = text.strip()
    return bool(s) and bool(_SIMPLE_ATOM_RE.fullmatch(s))


def _to_script(text: str, mapping: dict, fallback_prefix: str) -> str:
    """Converts text to Unicode superscript/subscript when every char maps cleanly."""
    s = text.strip()
    if not s:
        return ""
    # Handle common \prime / ' inside superscripts
    if fallback_prefix == "^" and set(s) <= {"′", "'"}:
        return "′" * len(s)
    if all(ch in mapping for ch in s):
        return "".join(mapping[ch] for ch in s)
    if len(s) == 1 or _is_simple_atom(s):
        return f"{fallback_prefix}{s}"
    return f"{fallback_prefix}({s})"


def _convert_environments_to_unicode(text: str) -> str:
    """Flattens LaTeX environments (aligned, cases, matrices) for readable Unicode fallback."""
    def _replace_env(match: re.Match) -> str:
        env = match.group(1)
        body = match.group(2).strip()
        rows = [r.strip() for r in re.split(r"\\\\", body) if r.strip()]
        if env == "cases":
            formatted_rows = []
            for row in rows:
                cols = [c.strip() for c in row.split("&")]
                if len(cols) >= 2:
                    formatted_rows.append(f"{cols[0]} ({', '.join(cols[1:])})")
                else:
                    formatted_rows.append(cols[0])
            return "; ".join(formatted_rows)
        if env in _MATRIX_ENVS:
            formatted_rows = []
            for row in rows:
                cols = [c.strip() for c in row.split("&")]
                formatted_rows.append(", ".join(cols))
            return "[" + "; ".join(formatted_rows) + "]"
        # aligned / align / equation / gather / etc.
        cleaned_rows = [re.sub(r"\s*&\s*", " ", row).strip() for row in rows]
        return "\n".join(cleaned_rows)

    env_re = re.compile(r"\\begin\{([A-Za-z*]+)\}([\s\S]*?)\\end\{\1\}")
    prev = None
    while prev != text:
        prev = text
        text = env_re.sub(_replace_env, text)
    return text


def _replace_sqrt_unicode(text: str) -> str:
    """Replaces \\sqrt[n]{x} and \\sqrt{x} with Unicode radical notation."""
    out: List[str] = []
    pos = 0
    pattern = re.compile(r"\\sqrt(?![A-Za-z])")
    while pos < len(text):
        m = pattern.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos:m.start()])
        cursor = _skip_ws(text, m.end())
        root_index = None
        if cursor < len(text) and text[cursor] == "[":
            root_index, cursor = _extract_group(text, cursor, "[", "]")
        radicand, next_pos = _extract_group(text, cursor)
        if radicand is None:
            out.append("√")
            pos = m.end()
            continue
        inner = latex_to_unicode(radicand)
        if root_index is not None:
            idx_clean = latex_to_unicode(root_index).strip()
            if idx_clean == "3":
                prefix = "∛"
            elif idx_clean == "4":
                prefix = "∜"
            elif all(ch in _SUPERSCRIPT_MAP for ch in idx_clean):
                prefix = "".join(_SUPERSCRIPT_MAP[ch] for ch in idx_clean) + "√"
            else:
                prefix = f"root({idx_clean}, "
                out.append(f"{prefix}{inner})")
                pos = next_pos
                continue
        else:
            prefix = "√"
        if _is_simple_atom(inner) and len(inner) <= 2:
            out.append(f"{prefix}{inner}")
        else:
            out.append(f"{prefix}({inner})")
        pos = next_pos
    return "".join(out)


def _apply_scripts_unicode(text: str) -> str:
    """Converts ^... and _... superscripts/subscripts into Unicode."""
    out: List[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in ("^", "_") and (i == 0 or text[i - 1] != "\\"):
            raw_arg, next_i = _extract_script_arg(text, i + 1)
            if raw_arg is not None:
                converted_arg = latex_to_unicode(raw_arg)
                if ch == "^":
                    out.append(_to_script(converted_arg, _SUPERSCRIPT_MAP, "^"))
                else:
                    out.append(_to_script(converted_arg, _SUBSCRIPT_MAP, "_"))
                i = next_i
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def latex_to_unicode(expr: str) -> str:
    """Converts a LaTeX math expression into clean, readable Unicode text."""
    if not expr:
        return ""
    s = expr.strip()

    # Strip outer math delimiters if passed directly
    if s.startswith("$$") and s.endswith("$$") and len(s) >= 4:
        s = s[2:-2].strip()
    elif s.startswith(r"\[") and s.endswith(r"\]") and len(s) >= 4:
        s = s[2:-2].strip()
    elif s.startswith(r"\(") and s.endswith(r"\)") and len(s) >= 4:
        s = s[2:-2].strip()
    elif s.startswith("$") and s.endswith("$") and len(s) >= 2:
        s = s[1:-1].strip()

    # Flatten environments (aligned, cases, matrices)
    s = _convert_environments_to_unicode(s)

    # Strip non-visual metadata commands (\label{...}, \tag{...}, \color{...})
    s = _replace_command_1arg(s, ("label", "tag", "color"), lambda _arg: "")
    s = _replace_command_2arg(s, ("textcolor",), lambda _c, inner: latex_to_unicode(inner))

    # Handle \pmod{m}
    s = _replace_command_1arg(s, ("pmod",), lambda arg: f" (mod {latex_to_unicode(arg)})")

    # Handle \mathbb{R} etc.
    s = _replace_command_1arg(
        s,
        ("mathbb",),
        lambda arg: "".join(_BLACKBOARD_MAP.get(ch, ch) for ch in arg.strip()),
    )

    # Unwrap styling/text wrapper commands
    s = _replace_command_1arg(
        s,
        (
            "text", "textbf", "textit", "textrm", "textsf", "texttt",
            "mathrm", "mathbf", "mathit", "mathsf", "mathtt", "mathcal", "mathfrak",
            "operatorname", "boxed", "boldsymbol", "bm",
        ),
        lambda arg: arg,
    )

    # Handle \overset / \underset / \stackrel
    s = _replace_command_2arg(s, ("overset", "stackrel"), lambda _top, base: latex_to_unicode(base))
    s = _replace_command_2arg(s, ("underset",), lambda sub, base: f"{latex_to_unicode(base)}_{latex_to_unicode(sub)}")

    # Handle fractions: \frac, \dfrac, \tfrac
    def _fmt_frac(num_raw: str, den_raw: str) -> str:
        num = latex_to_unicode(num_raw).strip()
        den = latex_to_unicode(den_raw).strip()
        num_str = num if _is_simple_atom(num) else f"({num})"
        den_str = den if _is_simple_atom(den) else f"({den})"
        return f"{num_str}/{den_str}"

    s = _replace_command_2arg(s, ("frac", "dfrac", "tfrac"), _fmt_frac)

    # Handle binomials: \binom, \dbinom, \tbinom
    s = _replace_command_2arg(
        s,
        ("binom", "dbinom", "tbinom"),
        lambda n, k: f"C({latex_to_unicode(n)}, {latex_to_unicode(k)})",
    )

    # Handle roots: \sqrt[n]{x} and \sqrt{x}
    s = _replace_sqrt_unicode(s)

    # Handle accents (\vec, \hat, \bar, \overline, \tilde, \dot, \ddot)
    for cmd, comb in _COMBINING_ACCENTS.items():
        s = _replace_command_1arg(
            s,
            (cmd,),
            lambda arg, _comb=comb: (
                f"{latex_to_unicode(arg)}{_comb}"
                if len(latex_to_unicode(arg)) == 1
                else latex_to_unicode(arg)
            ),
        )

    # Strip sizing / display directives
    strip_re = re.compile(r"\\(?:" + "|".join(_STRIP_ZERO_ARG_COMMANDS) + r")(?![A-Za-z])")
    s = strip_re.sub(" ", s)

    # Handle escaped punctuation & spacing commands
    s = s.replace(r"\\", "\n")
    s = s.replace(r"\|", "‖")
    s = s.replace(r"\{", "{").replace(r"\}", "}")
    s = s.replace(r"\%", "%").replace(r"\_", "_").replace(r"\$", "$").replace(r"\&", "&")
    s = re.sub(r"\\[,;:! ]", " ", s)

    # Replace remaining named symbols/commands
    def _replace_symbol(m: re.Match) -> str:
        name = m.group(1)
        if name in _LATEX_SYMBOLS:
            return _LATEX_SYMBOLS[name]
        return name

    s = re.sub(r"\\([A-Za-z]+)", _replace_symbol, s)

    # Convert superscripts & subscripts
    s = _apply_scripts_unicode(s)

    # Strip remaining bare grouping braces (that weren't literal \{ \})
    # Note: we keep literal { } from cases by only removing braces around single/simple groups if unmatched
    s = re.sub(r"\{([^{}]*)\}", r"\1", s)

    # Tidy spacing per line while preserving intentional line breaks
    lines = []
    for line in s.splitlines():
        cleaned = re.sub(r"[ \t]{2,}", " ", line).strip()
        cleaned = re.sub(r"\(\s+", "(", cleaned)
        cleaned = re.sub(r"\s+\)", ")", cleaned)
        cleaned = re.sub(r"\s+,", ",", cleaned)
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Matplotlib mathtext normalizer & PNG renderer
# ---------------------------------------------------------------------------

_MATHTEXT_SYMBOL_REWRITES = {
    "tfrac": "frac",
    "textbf": "mathbf",
    "textit": "mathit",
    "textrm": "mathrm",
    "textsf": "mathsf",
    "texttt": "mathtt",
    "boldsymbol": "mathbf",
    "bm": "mathbf",
    "le": "leq",
    "ge": "geq",
    "ne": "neq",
    "implies": "Rightarrow",
    "impliedby": "Leftarrow",
    "iff": "Leftrightarrow",
    "land": "wedge",
    "lor": "vee",
    "lnot": "neg",
    "gets": "leftarrow",
}

_MATHTEXT_STRIP_COMMANDS = (
    "displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle",
    "limits", "nolimits", "nonumber", "notag",
    "bigl", "bigr", "bigm", "Bigl", "Bigr", "Bigm",
    "biggl", "biggr", "biggm", "Biggl", "Biggr", "Biggm",
    "big", "Big", "bigg", "Bigg",
)


def _prepare_lines_for_mathtext(latex: str) -> Optional[List[str]]:
    """Normalizes LaTeX for matplotlib.mathtext and splits multi-line display equations.

    Returns None if the expression uses unsupported LaTeX environments (e.g. matrices, cases)
    or exceeds safety bounds.
    """
    s = latex.strip()
    if not s or len(s) > MAX_LATEX_LENGTH:
        return None

    # Strip outer delimiters if present
    if s.startswith("$$") and s.endswith("$$") and len(s) >= 4:
        s = s[2:-2].strip()
    elif s.startswith(r"\[") and s.endswith(r"\]") and len(s) >= 4:
        s = s[2:-2].strip()

    # Unwrap supported multi-line display environments (aligned, align*, equation*, etc.)
    env_names = "|".join(re.escape(e) for e in _MULTILINE_ENVS)
    unwrap_re = re.compile(rf"\\begin\{{({env_names})\}}([\s\S]*?)\\end\{{\1\}}")
    prev = None
    while prev != s:
        prev = s
        s = unwrap_re.sub(lambda m: m.group(2), s)

    # If any other \begin{...} remains (matrices, cases, array, etc.), let caller fall back to Unicode
    if r"\begin{" in s or r"\end{" in s:
        return None

    # Strip non-visual metadata & unwrap unsupported styling wrappers
    s = _replace_command_1arg(s, ("label", "tag", "color"), lambda _a: "")
    s = _replace_command_2arg(s, ("textcolor",), lambda _c, inner: inner)
    s = _replace_command_1arg(s, ("boxed",), lambda inner: inner)
    s = _replace_command_1arg(s, ("pmod",), lambda arg: rf"\ (\mathrm{{mod}}\ {arg})")
    s = re.sub(r"\\bmod(?![A-Za-z])", r"\\ \\mathrm{mod}\\ ", s)

    # Strip layout/sizing directives unsupported by matplotlib mathtext
    strip_re = re.compile(r"\\(?:" + "|".join(_MATHTEXT_STRIP_COMMANDS) + r")(?![A-Za-z])")
    s = strip_re.sub(" ", s)

    # Rewrite common LaTeX aliases to matplotlib mathtext equivalents
    def _rewrite_cmd(m: re.Match) -> str:
        name = m.group(1)
        return "\\" + _MATHTEXT_SYMBOL_REWRITES.get(name, name)

    s = re.sub(r"\\([A-Za-z]+)", _rewrite_cmd, s)

    # Split on LaTeX line breaks (\\) and strip alignment tabs (&)
    raw_lines = re.split(r"\\\\(?:\[[^\]]*\])?", s)
    lines: List[str] = []
    for raw in raw_lines:
        # Remove unescaped alignment '&'
        cleaned = re.sub(r"(?<!\\)&", " ", raw)
        # Collapse newlines inside a single logical equation line
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned:
            lines.append(cleaned)

    if not lines or len(lines) > MAX_EQUATION_LINES:
        return None
    return lines


def _ensure_matplotlib():
    global _MATPLOTLIB_READY
    import matplotlib
    if not _MATPLOTLIB_READY:
        matplotlib.use("Agg")
        _MATPLOTLIB_READY = True
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    return Figure, FigureCanvasAgg


def _render_single_mathtext_line(line: str, Figure, FigureCanvasAgg) -> Image.Image:
    """Renders one normalized mathtext line to a tightly-cropped RGBA Pillow image."""
    # Pass 1: measure bounding box
    fig = Figure(figsize=(0.1, 0.1), dpi=RENDER_DPI)
    fig.patch.set_alpha(0.0)
    canvas = FigureCanvasAgg(fig)
    text_obj = fig.text(
        0.0,
        0.0,
        f"${line}$",
        color=TEXT_HEX_COLOR,
        fontsize=FONT_SIZE,
        math_fontfamily="stix",
    )
    canvas.draw()
    bbox = text_obj.get_window_extent(renderer=canvas.get_renderer())
    if bbox.width <= 0 or bbox.height <= 0:
        raise ValueError("Empty mathtext render")

    # Pass 2: render onto sized transparent figure with small safety margin
    margin_px = 16
    w_in = (bbox.width + margin_px * 2) / RENDER_DPI
    h_in = (bbox.height + margin_px * 2) / RENDER_DPI
    fig2 = Figure(figsize=(max(w_in, 0.2), max(h_in, 0.2)), dpi=RENDER_DPI)
    fig2.patch.set_alpha(0.0)
    canvas2 = FigureCanvasAgg(fig2)
    fig2.text(
        0.5,
        0.5,
        f"${line}$",
        color=TEXT_HEX_COLOR,
        fontsize=FONT_SIZE,
        math_fontfamily="stix",
        ha="center",
        va="center",
    )
    canvas2.draw()
    buf = io.BytesIO()
    fig2.savefig(buf, format="png", dpi=RENDER_DPI, transparent=True)
    buf.seek(0)
    img = Image.open(buf).convert("RGBA")
    crop_box = img.getbbox()
    if not crop_box:
        raise ValueError("Blank mathtext image")
    return img.crop(crop_box)


def render_latex_to_png(latex: str) -> Optional[bytes]:
    """Renders a LaTeX block equation into a dark-mode Discord-styled PNG.

    Thread-safe (uses matplotlib's OO Figure API without pyplot global state).
    Returns None if the expression cannot be cleanly rendered by matplotlib mathtext.
    """
    lines = _prepare_lines_for_mathtext(latex)
    if not lines:
        return None

    try:
        Figure, FigureCanvasAgg = _ensure_matplotlib()
        line_images = [_render_single_mathtext_line(line, Figure, FigureCanvasAgg) for line in lines]
    except Exception as exc:
        logger.debug("Matplotlib mathtext render failed for %r: %s", latex[:120], exc)
        return None

    content_w = max(im.width for im in line_images)
    content_h = sum(im.height for im in line_images) + LINE_SPACING * (len(line_images) - 1)

    # Downscale very wide equations smoothly before placing on the card
    max_inner_w = MAX_CARD_WIDTH - PAD_X * 2
    if content_w > max_inner_w:
        scale = max_inner_w / float(content_w)
        scaled_images = []
        for im in line_images:
            new_w = max(1, int(round(im.width * scale)))
            new_h = max(1, int(round(im.height * scale)))
            scaled_images.append(im.resize((new_w, new_h), Image.Resampling.LANCZOS))
        line_images = scaled_images
        content_w = max(im.width for im in line_images)
        content_h = sum(im.height for im in line_images) + LINE_SPACING * (len(line_images) - 1)

    card_w = max(MIN_CARD_WIDTH, content_w + PAD_X * 2)
    card_h = content_h + PAD_Y * 2

    card = Image.new("RGBA", (card_w, card_h), CARD_BG_COLOR)
    draw = ImageDraw.Draw(card)
    draw.rectangle([0, 0, card_w - 1, card_h - 1], outline=CARD_BORDER_COLOR, width=1)

    y = PAD_Y
    for im in line_images:
        x = (card_w - im.width) // 2
        card.alpha_composite(im, dest=(x, y))
        y += im.height + LINE_SPACING

    out = io.BytesIO()
    card.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


# ---------------------------------------------------------------------------
# End-to-end reply parsing & hybrid rendering
# ---------------------------------------------------------------------------

def convert_inline_math_in_text(text: str) -> str:
    """Converts inline $...$ and \\(...\\) expressions to Unicode while preserving code."""
    if not text or ("$" not in text and r"\(" not in text):
        return text

    out: List[str] = []
    for is_code, seg in _split_code_segments(text):
        if is_code:
            out.append(seg)
            continue
        seg = _INLINE_PAREN_MATH_RE.sub(lambda m: latex_to_unicode(m.group(1)), seg)

        def _replace_dollar(m: re.Match) -> str:
            inner = m.group(1)
            if not _looks_like_inline_math(inner):
                return m.group(0)
            return latex_to_unicode(inner)

        seg = _INLINE_DOLLAR_MATH_RE.sub(_replace_dollar, seg)
        out.append(seg)
    return "".join(out)


def parse_math_segments(text: str) -> List[MathSegment]:
    """Parses raw AI output into interleaved text (Unicode inline math) and block equation segments."""
    if not text:
        return []

    raw_segments: List[MathSegment] = []

    for is_code, part in _split_code_segments(text):
        if is_code:
            raw_segments.append(MathSegment(kind="text", content=part))
            continue

        last = 0
        for match in _BLOCK_MATH_RE.finditer(part):
            if match.start() > last:
                before = convert_inline_math_in_text(part[last:match.start()])
                raw_segments.append(MathSegment(kind="text", content=before))
            raw_latex = (match.group(1) if match.group(1) is not None else match.group(2)).strip()
            if raw_latex:
                raw_segments.append(
                    MathSegment(
                        kind="equation",
                        content=latex_to_unicode(raw_latex),
                        latex=raw_latex,
                    )
                )
            last = match.end()

        if last < len(part):
            tail = convert_inline_math_in_text(part[last:])
            raw_segments.append(MathSegment(kind="text", content=tail))

    # Merge adjacent text segments and merge back-to-back block equations separated only by whitespace
    merged: List[MathSegment] = []
    for seg in raw_segments:
        if seg.kind == "text":
            if merged and merged[-1].kind == "text":
                merged[-1].content += seg.content
            else:
                merged.append(seg)
        else:
            # If the previous segment is whitespace-only text and the one before it is an equation,
            # combine consecutive block equations into a single stacked equation card.
            if (
                len(merged) >= 2
                and merged[-1].kind == "text"
                and not merged[-1].content.strip()
                and merged[-2].kind == "equation"
            ):
                merged.pop()
                prev_eq = merged[-1]
                prev_eq.latex = f"{prev_eq.latex} \\\\ {seg.latex}"
                prev_eq.content = f"{prev_eq.content}\n{seg.content}".strip()
            elif merged and merged[-1].kind == "equation":
                prev_eq = merged[-1]
                prev_eq.latex = f"{prev_eq.latex} \\\\ {seg.latex}"
                prev_eq.content = f"{prev_eq.content}\n{seg.content}".strip()
            else:
                merged.append(seg)

    return merged


def _fold_segments(segments: List[MathSegment]) -> Tuple[List[MathSegment], bool]:
    """Folds unrendered equations back into surrounding text as Unicode and tidies boundaries."""
    folded: List[MathSegment] = []
    has_images = False

    for seg in segments:
        if seg.kind == "equation" and seg.image_bytes:
            has_images = True
            if folded and folded[-1].kind == "text":
                folded[-1].content = folded[-1].content.rstrip()
                if not folded[-1].content:
                    folded.pop()
            folded.append(seg)
        else:
            piece = seg.content if seg.kind == "text" else f"\n{seg.content}\n"
            if folded and folded[-1].kind == "text":
                folded[-1].content += piece
            else:
                folded.append(MathSegment(kind="text", content=piece))

    # Clean leading/trailing whitespace on text segments bordering equation images
    cleaned: List[MathSegment] = []
    for seg in folded:
        if seg.kind == "text":
            text_val = seg.content.strip() if has_images else seg.content.strip("\n")
            if text_val:
                cleaned.append(MathSegment(kind="text", content=text_val))
        else:
            cleaned.append(seg)

    return cleaned, has_images


def render_math_segments_sync(
    text: str,
    max_images: int = DEFAULT_MAX_EQUATION_IMAGES,
) -> Tuple[List[MathSegment], bool]:
    """Synchronous entry point: parses math and renders block equations to PNGs."""
    segments = parse_math_segments(text)
    if not segments:
        return [], False

    rendered_count = 0
    for seg in segments:
        if seg.kind == "equation" and seg.latex and rendered_count < max_images:
            png_bytes = render_latex_to_png(seg.latex)
            if png_bytes:
                seg.image_bytes = png_bytes
                rendered_count += 1

    return _fold_segments(segments)


async def render_math_segments(
    text: str,
    max_images: int = DEFAULT_MAX_EQUATION_IMAGES,
) -> Tuple[List[MathSegment], bool]:
    """Async entry point: converts inline math to Unicode and renders block equations off-thread."""
    if not text:
        return [], False
    # Fast path when no LaTeX markers appear at all
    if "$" not in text and r"\(" not in text and r"\[" not in text:
        return [MathSegment(kind="text", content=text)], False
    return await asyncio.to_thread(render_math_segments_sync, text, max_images)
