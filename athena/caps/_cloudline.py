"""The line typed in a cloud worker's window, as Claude Code's own box takes it: keys in, the text, the cursor and what to do out.
Pure: `Line.take` is given what was read from the terminal and returns the actions it asks for."""
import re

from athena.caps import _cloudpaint

PASTE_ON, PASTE_OFF = "\x1b[200~", "\x1b[201~"
_KEY = re.compile(r"\x1b(?:\[[0-9;?<>=]*[ -/]*[@-~]|O.|[\r\n\x7f]|[bf])")
_PARTIAL = re.compile(r"\x1b(?:\[[0-9;?<>=]*|O)?$")
_LEFT, _RIGHT, _HOME, _END = ("\x1b[D", "\x1bOD"), ("\x1b[C", "\x1bOC"), ("\x1b[H", "\x1bOH", "\x1b[1~"), ("\x1b[F", "\x1bOF", "\x1b[4~")
_NEWLINE = ("\x1b\r", "\x1b\n", "\x1b[13;2u", "\x1b[27;2;13~")  # option+enter, and shift+enter where a terminal says so


class Line:
    def __init__(self):
        self.text, self.at, self.held, self.pasting = "", 0, "", False

    def put(self, text):
        text = _cloudpaint.plain(text)
        self.text, self.at = self.text[:self.at] + text + self.text[self.at:], self.at + len(text)

    def _cut(self, start):
        self.text, self.at = self.text[:start] + self.text[self.at:], start

    def _word(self) -> int:
        """Where the word before the cursor starts."""
        return len(re.sub(r"\S*\s*$", "", self.text[:self.at]))

    def take(self, read) -> list:
        """[(action, text)]: send (with the text), quit, open, view, or clear for a ctrl+c with nothing typed."""
        read, self.held, out = self.held + read, "", []
        while read:
            if self.pasting:
                inside, ended, read = read.partition(PASTE_OFF)
                if not ended:  # the end may itself be cut in two
                    keep = next((n for n in range(len(PASTE_OFF) - 1, 0, -1) if inside.endswith(PASTE_OFF[:n])), 0)
                    self.put(inside[:len(inside) - keep])
                    self.held = inside[len(inside) - keep:]
                    break
                self.put(inside)
                self.pasting = False
                continue
            if read.startswith(PASTE_ON):
                self.pasting, read = True, read[len(PASTE_ON):]
                continue
            key = _KEY.match(read)
            if key:
                self._key(key.group())
                read = read[key.end():]
                continue
            if _PARTIAL.match(read):
                self.held = read if read != "\x1b" else ""  # Esc alone does nothing here
                break
            char, read = read[0], read[1:]
            action = self._char(char)
            if action:
                out.append(action)
        return out

    def _key(self, key):
        if key in _LEFT:
            self.at = max(0, self.at - 1)
        elif key in _RIGHT:
            self.at = min(len(self.text), self.at + 1)
        elif key in _HOME:
            self.at = 0
        elif key in _END:
            self.at = len(self.text)
        elif key == "\x1bb":
            self.at = self._word()
        elif key == "\x1bf":
            self.at += len(re.match(r"\s*\S*", self.text[self.at:]).group())
        elif key == "\x1b\x7f":
            self._cut(self._word())
        elif key == "\x1b[3~":
            self.text = self.text[:self.at] + self.text[self.at + 1:]
        elif key in _NEWLINE:
            self.put("\n")

    def _char(self, char):
        if char == "\r":
            if self.text[:self.at].endswith("\\"):  # as in Claude Code: a backslash, then enter, is a new line
                self._cut(self.at - 1)
                self.put("\n")
                return None
            text = self.text.strip()
            if text:
                self.text, self.at = "", 0
                return "send", text
        elif char == "\n":  # ctrl+j
            self.put("\n")
        elif char in ("\x7f", "\x08"):
            self._cut(max(0, self.at - 1))
        elif char == "\x01":
            self.at = 0
        elif char == "\x05":
            self.at = len(self.text)
        elif char == "\x0b":
            self.text = self.text[:self.at]
        elif char == "\x15":
            self._cut(0)
        elif char == "\x17":
            self._cut(self._word())
        elif char == "\x03":
            if not self.text:
                return "clear", None
            self.text, self.at = "", 0
        elif char == "\x04":
            if not self.text:
                return "quit", None
        elif char == "\x0f":
            return "open", None
        elif char == "\t":
            return "view", None
        elif char.isprintable():
            self.put(char)
        return None

    def rows(self, width, most) -> tuple:
        """(its lines at this width, the cursor's row and column among them): at most `most`, the ones around the cursor."""
        width, rows, spot = max(4, width), [""], (0, 0)
        for n, char in enumerate(self.text + " "):  # one more, for a cursor at the end
            if n == self.at:
                if _cloudpaint.width_of(rows[-1]) >= width:
                    rows.append("")
                spot = (len(rows) - 1, _cloudpaint.width_of(rows[-1]))
            if n == len(self.text):
                break
            if char == "\n":
                rows.append("")
                continue
            if _cloudpaint.width_of(rows[-1] + char) > width:
                rows.append("")
            rows[-1] += char
        first = max(0, min(spot[0], len(rows) - most) if spot[0] < len(rows) - most else len(rows) - most)
        return rows[first:first + most], (spot[0] - first, spot[1])
