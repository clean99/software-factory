"""The text of a mail as its writer typed it."""
from html.parser import HTMLParser
import re

BLOCKS = {"address", "article", "blockquote", "center", "div", "dl", "dt", "dd", "form", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "ol", "p", "pre",
          "section", "table", "tbody", "tr", "ul"}
UNSEEN = {"head", "script", "style", "title"}
MARKS = {"b": "**", "strong": "**", "code": "`"}
# Gmail puts the mail that is answered, with its "On … wrote:" line, and the signature into boxes of their own.
GMAIL_BOXES = {"gmail_quote", "gmail_signature", "gmail_signature_prefix"}


def _bare(link):
    return re.sub(r"^https?://(?:www\.)?|/$", "", link.strip())


class _Typed(HTMLParser):
    """HTML as Markdown lines, without Gmail's boxes. A quoted block keeps a ">" on each line. What stands in the box of the
    answered mail but in no quote is kept apart: there the owner answered line by line."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text, self.unseen, self.kept, self.quotes, self.boxed = "", 0, 0, 0, 0
        self.quote_found, self.links, self.lists = False, [], []
        self.among_quotes, self.quoting = "", 0  # quoting: how deep in the quotes of the box

    def new_line(self):
        if self.text and not self.text.endswith("\n"):
            self.text += "\n"

    def begin_line(self):
        if self.quotes and (not self.text or self.text.endswith("\n")):
            self.text += "> " * self.quotes

    def put(self, text):
        if text:
            self.begin_line()
            self.text += text

    def handle_starttag(self, tag, attrs):
        about = dict(attrs)
        names = set((about.get("class") or "").split())
        if self.boxed:
            self.boxed += tag == "div"
            if tag == "blockquote" or self.quoting or names & {"gmail_attr", *GMAIL_BOXES}:
                self.quoting += tag in {"blockquote", "div"}
            elif tag in {"br", "div", "p"}:
                self.among_quotes += "\n"
            return
        box = GMAIL_BOXES & names
        if tag == "div" and box:
            self.new_line()
            self.boxed = 1
            self.quoting = 0 if "gmail_quote" in box else 1  # nobody answers inside a signature
            self.quote_found = self.quote_found or "gmail_quote" in box
        elif tag in UNSEEN:
            self.unseen += 1
        elif tag == "br":
            self.text += "\n"
        elif tag == "a":
            self.begin_line()
            self.links.append((about.get("href") or "", len(self.text)))
        elif tag in MARKS and not self.kept:
            self.put(MARKS[tag])
        elif tag in BLOCKS:
            self.new_line()
            self.kept += tag == "pre"
            self.quotes += tag == "blockquote"
            if tag in {"ol", "ul"}:
                self.lists.append(tag)
            elif tag == "li":
                self.put("1. " if self.lists[-1:] == ["ol"] else "- ")

    def handle_endtag(self, tag):
        if self.boxed:
            self.boxed -= tag == "div"
            self.quoting = max(0, self.quoting - (tag in {"blockquote", "div"}))
        elif tag in UNSEEN:
            self.unseen = max(0, self.unseen - 1)
        elif tag == "a" and self.links:
            href, start = self.links.pop()
            label = self.text[start:]
            # Gmail links an address by itself; only a link under other words needs its address written out.
            if href.startswith("http") and label.strip() and "\n" not in label and _bare(label) != _bare(href):
                self.text = f"{self.text[:start]}[{label}]({href})"
        elif tag in MARKS and not self.kept:
            if self.text.endswith(MARKS[tag]):  # nothing between the tags
                self.text = self.text.removesuffix(MARKS[tag])
            else:
                self.put(MARKS[tag])
        elif tag in BLOCKS:
            self.new_line()
            self.kept = max(0, self.kept - (tag == "pre"))
            self.quotes = max(0, self.quotes - (tag == "blockquote"))
            if tag in {"ol", "ul"} and self.lists:
                self.lists.pop()
            elif tag == "p":
                self.text += "\n"

    def handle_data(self, data):
        if self.boxed and not self.quoting:
            self.among_quotes += data
        if self.unseen or self.boxed:
            return
        if not self.kept:
            data = re.sub(r"[ \t\r\n]+", " ", data)
            if not self.text or self.text.endswith("\n"):
                data = data.lstrip(" ")
        self.put(data)


def _part(msg, kind):
    for part in msg.walk():
        if part.get_content_type() != kind or "attachment" in str(part.get("Content-Disposition") or "").lower():
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        try:
            return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            return payload.decode("utf-8", errors="replace")
    return ""


def typed(msg):
    """(text, whether the mail it answers is already cut off, what was typed between the lines of that mail). The HTML part
    comes first: it holds the lines as they were typed, while Gmail breaks those of the plain part after some 70 characters,
    and GitHub shows every such break (2026-12-24)."""
    parser = _Typed()
    parser.feed(_part(msg, "text/html"))
    parser.close()
    lines = (line.rstrip() for line in parser.text.replace("\xa0", " ").splitlines())
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if text or parser.quote_found:
        return text, parser.quote_found, parser.among_quotes.replace("\xa0", " ").strip()
    return _part(msg, "text/plain"), False, ""
