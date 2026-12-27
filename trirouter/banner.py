"""The startup banner and the colors of the help. Art and color only on a real terminal: pipes, logs and scripts keep
their plain output."""
import os
import re
import sys

from . import __version__, manual, platforms as P

ART = (
    "████████╗██████╗ ██╗██████╗  ██████╗ ██╗   ██╗████████╗███████╗██████╗ ",
    "╚══██╔══╝██╔══██╗██║██╔══██╗██╔═══██╗██║   ██║╚══██╔══╝██╔════╝██╔══██╗",
    "   ██║   ██████╔╝██║██████╔╝██║   ██║██║   ██║   ██║   █████╗  ██████╔╝",
    "   ██║   ██╔══██╗██║██╔══██╗██║   ██║██║   ██║   ██║   ██╔══╝  ██╔══██╗",
    "   ██║   ██║  ██║██║██║  ██║╚██████╔╝╚██████╔╝   ██║   ███████╗██║  ██║",
    "   ╚═╝   ╚═╝  ╚═╝╚═╝╚═╝  ╚═╝ ╚═════╝  ╚═════╝    ╚═╝   ╚══════╝╚═╝  ╚═╝",
)
SPLITS = (20, 46)       # the columns between "tri", "rou" and "ter"
COLORS = (208, 43, 99)  # one per tool, from the 256-color palette: macOS Terminal has no truecolor
TEAL = f"\033[38;5;{COLORS[1]}m"  # the color of the mark, for command and flag names
BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"
# a section title; an indented name: a flag with its value, or a command of the overview (two spaces after it)
TITLE_RE = re.compile(r"^(?:trirouter(?= \d)|[A-Z][A-Z ]+$|[A-Z][a-z]+:(?=$| ))", re.M)
NAME_RE = re.compile(r"^( {2,8})(--?[\w-].*?(?=  |$)|[a-z]+(?=  ))", re.M)


def _shaded(row):
    a, b = SPLITS
    return "".join(f"\033[38;5;{c}m{part}" for c, part in zip(COLORS, (row[:a], row[a:b], row[b:]))) + RESET


def render(status="", stream=None):
    """The banner for `stream` (default stdout) with an optional status line; '' when it cannot show one."""
    stream = stream or sys.stdout
    info = [line for line in (f"Welcome to trirouter {__version__}: {manual.TAGLINE}", status) if line]
    text = "\n".join(ART + tuple(info))
    if not P.is_terminal(stream):
        return ""
    import shutil
    if shutil.get_terminal_size().columns <= len(ART[0]):
        return ""
    try:
        text.encode(stream.encoding or "ascii")
    except (UnicodeEncodeError, LookupError):
        return ""
    if "NO_COLOR" in os.environ or not P.enable_ansi(stream):
        return f"\n{text}\n"
    return "\n" + "\n".join([_shaded(row) for row in ART] + [DIM + line + RESET for line in info]) + "\n"


def paint(page, stream=None):
    """A help page with bold titles and teal names when `stream` (default stdout) shows colors, else unchanged."""
    stream = stream or sys.stdout
    if "NO_COLOR" in os.environ or not P.is_terminal(stream) or not P.enable_ansi(stream):
        return page
    return NAME_RE.sub(rf"\1{TEAL}\2{RESET}", TITLE_RE.sub(rf"{BOLD}\g<0>{RESET}", page))
