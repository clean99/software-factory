"""The text of a mail as its writer typed it, whatever mail program sent it."""
import html
from html.parser import HTMLParser
import re

BLOCKS = {"address", "article", "blockquote", "center", "div", "dl", "dt", "dd", "form", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "ol", "p", "pre",
          "section", "table", "tbody", "tr", "ul"}
UNSEEN = {"head", "script", "style", "title"}


class _Lines(HTMLParser):
    """HTML as plain lines. A quoted block begins with ">", so that it is cut like the quote of a plain-text mail."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text, self.unseen, self.kept = "", 0, 0

    def new_line(self):
        if self.text and not self.text.endswith("\n"):
            self.text += "\n"

    def handle_starttag(self, tag, attrs):
        if tag in UNSEEN:
            self.unseen += 1
        elif tag == "br":
            self.text += "\n"
        elif tag in BLOCKS:
            self.new_line()
            self.kept += tag == "pre"
            self.text += {"li": "- ", "blockquote": "> "}.get(tag, "")

    def handle_endtag(self, tag):
        if tag in UNSEEN:
            self.unseen = max(0, self.unseen - 1)
        elif tag in BLOCKS:
            self.new_line()
            self.kept = max(0, self.kept - (tag == "pre"))
            if tag == "p":
                self.text += "\n"

    def handle_data(self, data):
        if self.unseen:
            return
        if not self.kept:
            data = re.sub(r"[ \t\r\n]+", " ", data)
            if not self.text or self.text.endswith("\n"):
                data = data.lstrip(" ")
        self.text += data


def from_html(source):
    parser = _Lines()
    parser.feed(source)
    parser.close()
    lines = (line.rstrip() for line in parser.text.replace("\xa0", " ").splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _part(msg, kind):
    for part in msg.walk():
        if part.get_content_type() != kind or "attachment" in str(part.get("Content-Disposition") or "").lower():
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        charset = (part.get_content_charset() or "utf-8").lower()
        try:
            # Mail that names the older gb2312 or gbk often holds characters only gb18030 has.
            return payload.decode("gb18030" if charset in {"gb2312", "gbk"} else charset, errors="replace")
        except LookupError:
            return payload.decode("utf-8", errors="replace")
    return ""


def _from_qq(msg):
    return any(name.lower().startswith("x-qq-") for name in msg.keys()) or "qqmail" in str(msg.get("X-Mailer") or "").lower()


def body(msg):
    """The plain text of a mail. QQ Mail writes HTML entities into its plain part, or sends no plain part at all."""
    plain = _part(msg, "text/plain")
    if plain.strip():
        return html.unescape(plain).replace("\xa0", " ") if _from_qq(msg) else plain
    return from_html(_part(msg, "text/html"))
