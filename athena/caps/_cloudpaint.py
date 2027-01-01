"""How a cloud worker's window looks: a session's events drawn as Claude Code draws them in a terminal, in its own colours (read off
the screen of 2.1.358, dark and light). Pure: text in, terminal lines out. A line is built as cells, (character, style), so it can be
wrapped at any width with its colours kept. The text came from another machine: only what is painted here reaches the terminal as an
escape sequence, and of a command's own output only its colours."""
import difflib
import json
import re
import unicodedata

OFF = "\x1b[0m"
_rgb = "38;2;{};{};{}".format
_back = "48;2;{};{};{}".format
DARK = {"grey": _rgb(168, 168, 168), "ok": _rgb(78, 186, 101), "error": _rgb(255, 107, 128), "code": _rgb(177, 185, 249),
        "you": _back(50, 50, 50) + ";" + _rgb(255, 255, 255), "keyword": "94",
        "minus": _back(61, 1, 0) + ";" + _rgb(225, 115, 115), "gone": _back(61, 1, 0) + ";" + _rgb(248, 248, 242),
        "plus": _back(2, 40, 0) + ";" + _rgb(120, 225, 120), "came": _back(2, 40, 0) + ";" + _rgb(248, 248, 242)}
LIGHT = {"grey": _rgb(95, 95, 95), "ok": _rgb(25, 122, 59), "error": _rgb(171, 0, 63), "code": _rgb(76, 76, 238),
         "you": _back(240, 240, 240) + ";" + _rgb(0, 0, 0), "keyword": "34",
         "minus": _back(255, 220, 220) + ";" + _rgb(185, 20, 35), "gone": _back(255, 220, 220) + ";" + _rgb(51, 51, 51),
         "plus": _back(220, 255, 220) + ";" + _rgb(20, 110, 45), "came": _back(220, 255, 220) + ";" + _rgb(51, 51, 51)}
BOLD, FAINT, ITALIC, UNDER = "1", "2", "3", "4"
OUTPUT_LINES, TOLD_LINES, DIFF_LINES, COMMAND_LINES = 4, 12, 30, 2
_CONTROL = re.compile(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# A colour as the events tool leaves it: its escape character gone, `[32m` still there. Not one that is written out as source
# (`\033[32m`), and not a name like opus[1m].
_COLOUR = re.compile(r"(?<!\\033)(?<!\\x1b)(?<!\\x1B)(?<!\\e)(?<!\\u001b)\[((?:\d{1,3}(?:;\d{1,3})*)?)m(?!\])")
_INLINE = re.compile(r"`([^`\n]+)`|\*\*(?=\S)(.+?)(?<=\S)\*\*|\[([^\]\n]+)\]\((https?://[^\s)]+)\)|(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_TOKEN = re.compile(r"(?P<note>(?:#|//).*$)|(?P<text>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')|(?P<number>\b\d+(?:\.\d+)?\b)|(?P<word>[A-Za-z_]\w*)")
_KEYWORDS = frozenset("""and as assert async await break case class const continue def default defer del do elif else enum except export extends
false False finally fn for from func function go if impl import in interface is lambda let match mod mut new nil None nonlocal not null or
package pass pub raise range return select self static struct super switch this throw true True try type use var void while with yield
then fi done esac local echo""".split())
_BUILTINS = frozenset("print len str int float list dict set tuple bool open range enumerate zip map filter sorted sum min max any all append make".split())
_SAYS = ("command", "file_path", "notebook_path", "pattern", "query", "url", "description", "prompt", "skill", "recap")


def plain(text) -> str:
    return _CONTROL.sub("", str(text or "").replace("\r\n", "\n").replace("\r", "\n")).expandtabs(4)


def width_of(text) -> int:
    """How wide a terminal draws it: two cells for East Asian and emoji characters, none for combining ones."""
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def cells(text, style="") -> list:
    return [(c, style) for c in text]


def _wide(line) -> int:
    return width_of("".join(c for c, _ in line))


def paint(line) -> str:
    """Cells as terminal text, each run of one style closed after itself."""
    out, at = [], 0
    while at < len(line):
        end = at
        while end < len(line) and line[end][1] == line[at][1]:
            end += 1
        run = "".join(c for c, _ in line[at:end])
        out.append(f"\x1b[{line[at][1]}m{run}{OFF}" if line[at][1] else run)
        at = end
    return "".join(out)


def cut(line, width) -> list:
    """The cells that fit, an ellipsis at the end when some don't."""
    if _wide(line) <= width:
        return line
    while line and _wide(line) > width - 1:
        line = line[:-1]
    return line + [("…", line[-1][1] if line else "")]


def wrap(line, width) -> list:
    """Lines of at most `width`, broken at spaces where there is one."""
    width, out = max(4, width), []
    while _wide(line) > width:
        used, end = 0, 0
        while used + width_of(line[end][0]) <= width:
            used += width_of(line[end][0])
            end += 1
        space = next((at for at in range(end, 0, -1) if line[at][0] == " "), None)
        out.append(line[:space or end])
        line = line[space + 1 if space else end:]
    return [*out, line]


def fill(line, width, style) -> list:
    return line + cells(" " * max(0, width - _wide(line)), style)


def _join(first, rest) -> str:
    return ";".join(part for part in (first, rest) if part)


def inline(text, look, style="") -> list:
    """One line of markdown: `code`, **bold**, *italic* and links."""
    out, at = [], 0
    for found in _INLINE.finditer(text):
        out += cells(text[at:found.start()], style)
        code, bold, name, url, slanted = found.groups()
        if code:
            out += cells(code, _join(style, look["code"]))
        elif bold:
            out += inline(bold, look, _join(style, BOLD))
        elif name:
            out += cells(name, _join(style, UNDER)) + cells(f" ({url})" if url != name else "", _join(style, look["grey"]))
        else:
            out += inline(slanted, look, _join(style, ITALIC))
        at = found.end()
    return out + cells(text[at:], style)


def source(text, look) -> list:
    """A line of code, coloured as Claude Code does: keywords, names being defined or built in, strings, comments and numbers."""
    out, at, before = [], 0, ""
    for found in _TOKEN.finditer(text):
        out += cells(text[at:found.start()])
        word, style = found.group(), ""
        if found["note"]:
            style = "32"
        elif found["text"]:
            style = "31"
        elif found["number"]:
            style = "32"
        elif word in _KEYWORDS:
            style = look["keyword"]
        elif before in ("def", "class", "func", "function", "fn"):
            style = "33"
        elif word in _BUILTINS:
            style = "36"
        out += cells(word, style)
        at, before = found.end(), word
    return out + cells(text[at:])


def _table(rows, width, look):
    """A markdown table in boxes, or None when it is wider than the window."""
    grid = [[inline(cell.strip(), look) for cell in re.split(r"(?<!\\)\|", row.strip().strip("|"))] for row in rows]
    count = max(len(row) for row in grid)
    grid = [row + [[]] * (count - len(row)) for row in grid]
    wide = [max(_wide(row[at]) for row in grid) for at in range(count)]
    if sum(wide) + 3 * count + 1 > width:
        return None

    def rule(left, mid, right):
        return cells(left + mid.join("─" * (w + 2) for w in wide) + right)

    def row_of(row):
        return [cell for at, content in enumerate(row) for cell in (*cells("│ "), *fill(content, wide[at], ""), (" ", ""))] + cells("│")
    out = [rule("┌", "┬", "┐"), row_of(grid[0])]
    for row in grid[1:]:
        out += [rule("├", "┼", "┤"), row_of(row)]
    return [*out, rule("└", "┴", "┘")]


def markdown(text, width, look) -> list:
    """Lines of cells for what Claude says."""
    lines, out, at = text.split("\n"), [], 0
    while at < len(lines):
        line = lines[at]
        at += 1
        fence = re.match(r"\s*(```+|~~~+)", line)
        if fence:
            while at < len(lines) and not lines[at].strip().startswith(fence[1]):
                out += wrap(source(lines[at], look), width)
                at += 1
            at += 1
            continue
        if line.lstrip().startswith("|") and at < len(lines) and re.fullmatch(r"\s*\|?[\s:|-]*-[\s:|-]*\|?\s*", lines[at]):
            rows, end = [line], at + 1
            while end < len(lines) and lines[end].lstrip().startswith("|"):
                rows.append(lines[end])
                end += 1
            boxed = _table(rows, width, look)
            if boxed:
                out, at = out + boxed, end
                continue
        head = re.match(r"(#{1,6})\s+(.*)", line)
        item = re.match(r"(\s*)([-*+]|\d+[.)])\s+(.*)", line)
        if head:
            out += wrap(inline(head[2], look, f"{BOLD};{ITALIC};{UNDER}" if len(head[1]) == 1 else BOLD), width)
        elif re.fullmatch(r"\s*([-*_])(\s*\1){2,}\s*", line):
            out.append(cells("─" * min(width, 40), look["grey"]))
        elif line.startswith(">"):
            out += [cells("▎ ", FAINT) + part for part in wrap(inline(line.lstrip("> "), look, ITALIC), width - 2)]
        elif item:
            mark = item[1] + ("-" if item[2] in "-*+" else item[2]) + " "
            for n, part in enumerate(wrap(inline(item[3], look), width - len(mark))):
                out.append(cells(mark if n == 0 else " " * len(mark)) + part)
        else:
            out += wrap(inline(line, look), width)
    return out


def coloured(text) -> list:
    """Lines of cells for a command's output, in the colours it printed."""
    text = plain(re.sub(r"\x1b(\[[\d;]*m)", r"\1", str(text or "")))
    out, active = [], []
    for line in text.split("\n"):
        row, at = [], 0
        for found in _COLOUR.finditer(line):
            if not found[1] and not active:
                continue
            row += cells(line[at:found.start()], ";".join(active))
            for code in found[1].split(";") if found[1] else ["0"]:
                active = [] if int(code) == 0 else [*active, code]
            at = found.end()
        out.append(row + cells(line[at:], ";".join(active)))
    return out


def under(lines, width, look, limit=OUTPUT_LINES) -> list:
    """Lines hung under a tool call, as its result."""
    lines = [line for line in lines if "".join(c for c, _ in line).strip()] or [cells("(No output)", look["grey"])]
    shown = [cut(line, max(10, width - 5)) for line in lines[:limit]]
    if len(lines) > limit:
        shown.append(cells(f"… +{len(lines) - limit} lines", look["grey"]))
    return [cells("  ⎿  " if at == 0 else "     ", look["grey"]) + line for at, line in enumerate(shown)]


def _count(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def diff(old, new, width, look) -> list:
    """An edit: how much came and went, then the lines, with three around them."""
    before, after, rows = plain(old).split("\n"), plain(new).split("\n"), []
    if not old:
        before = []
    for kind, a, b, c, d in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if kind == "equal":
            same = before[a:b]
            rows += [(" ", line) for line in (same if len(same) <= 6 else [*same[:3], "…", *same[-3:]])]
        else:
            rows += [("-", line) for line in before[a:b]] + [("+", line) for line in after[c:d]]
    came, gone = sum(sign == "+" for sign, _ in rows), sum(sign == "-" for sign, _ in rows)
    said = ", ".join(part for part in (came and f"added {_count(came, 'line')}", gone and f"removed {_count(gone, 'line')}") if part)
    out = [cells("  ⎿  ", look["grey"]) + cells((said or "no change").capitalize())]
    room = max(10, width - 6)
    for sign, line in rows[:DIFF_LINES]:
        if sign == " ":
            out.append(cells("       ") + cut(source(line, look), room - 1))
        else:
            edge, text = (look["minus"], look["gone"]) if sign == "-" else (look["plus"], look["came"])
            out.append(cells("     ") + fill(cut(cells(f" {sign}", edge) + cells(line, text), room), room, text))
    if len(rows) > DIFF_LINES:
        out.append(cells(f"     … +{len(rows) - DIFF_LINES} lines", look["grey"]))
    return out


def told(text, width, look, note=None) -> list:
    """What was said to Claude, on its own bar."""
    lines = [part for line in plain(text).strip("\n").split("\n") for part in wrap(cells(line, look["you"]), width - 3)]
    shown = lines[:TOLD_LINES] + ([cells(f"… +{len(lines) - TOLD_LINES} lines", look["you"])] if len(lines) > TOLD_LINES else [])
    out = [fill(cells("❯ " if at == 0 else "  ", look["you"]) + line, width, look["you"]) for at, line in enumerate(shown)]
    return out + ([cells(f"  {note}", look["grey"])] if note else [])


def _given(event) -> dict:
    try:
        found = json.loads(event["text"])
    except ValueError:  # a long one arrives cut
        return {}
    return found if isinstance(found, dict) else {}


def said_by_an_edit(text) -> bool:
    """What Edit and Write answer when they worked: the diff says it better."""
    return bool(re.match(r"(The file \S+ has been updated|File created) successfully", text))


def result(event, width, look) -> list:
    """What a tool answered."""
    if event["kind"] == "error":
        text = plain(event["text"]).strip("\n")
        return under([cells(line, look["error"]) for line in ("Error: " + text).split("\n")], width, look)
    return under(coloured(event["text"].strip("\n")), width, look)


def call(event, answer, width, look, state=None) -> list:
    """A tool call and what came of it: a grey dot while it runs, green or red after. `state`: the dot of one among others that ran
    beside it, whose own answer can't be told; what it changed is shown all the same."""
    tool = plain(event["what"].partition("Claude calls ")[2] or "a tool")
    tool = tool.rpartition("__")[2] if tool.startswith("mcp__") else tool
    given = _given(event)
    said = next((given[key] for key in _SAYS if isinstance(given.get(key), str) and given[key]), "") if given else event["text"]
    name = "Update" if tool == "Edit" else tool
    dot = look[state or ("grey" if answer is None else "error" if answer["kind"] == "error" else "ok")]
    rows = [part for line in plain(said).strip("\n").split("\n") for part in wrap(cells(line), width - width_of(name) - 5)]
    more = len(rows) > COMMAND_LINES
    rows = rows[:COMMAND_LINES]
    out = [cells("⏺ ", dot) + cells(name, BOLD) + cells("(") + rows[0]]
    out += [cells(" " * (width_of(name) + 3)) + row for row in rows[1:]]
    out[-1] = out[-1] + cells("…)" if more else ")")
    if answer is not None and answer["kind"] == "error":
        return out + result(answer, width, look)
    if answer is not None or state:
        if tool == "Edit" and isinstance(given.get("old_string"), str) and isinstance(given.get("new_string"), str):
            return out + diff(given["old_string"], given["new_string"], width, look)
        if tool == "Write" and isinstance(given.get("content"), str):
            lines = plain(given["content"]).rstrip("\n").split("\n")
            return out + under([cells(f"Wrote {_count(len(lines), 'line')}"), *(source(line, look) for line in lines)], width, look, OUTPUT_LINES + 1)
    if state:
        return out
    if answer is None:
        return out + [cells("  ⎿  Running…", look["grey"])]
    if tool == "Read":
        read = "image" if answer["text"].strip() == "[image]" else _count(len(answer["text"].splitlines()), "line")
        return out + under([cells(f"Read {read}")], width, look)
    return out + result(answer, width, look)
