"""Convierte HTML sencillo (h1-h6, p, ul/ol/li, strong/em, a, br) a JSON rich text de Shopify."""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser

HEADINGS = {f"h{i}": i for i in range(1, 7)}
BOLD = {"strong", "b"}
ITALIC = {"em", "i"}


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root: list[dict] = []
        self.stack: list[tuple[str, dict]] = []  # (tag, node) de contenedores abiertos
        self.bold = 0
        self.italic = 0
        self.link: list[str] = []

    def _children(self) -> list[dict]:
        return self.stack[-1][1]["children"] if self.stack else self.root

    def _inline_target(self) -> list[dict]:
        """Lista donde insertar texto; abre un párrafo implícito si hay texto suelto en la raíz."""
        if not self.stack:
            node = {"type": "paragraph", "children": []}
            self.root.append(node)
            self.stack.append(("p", node))
            self._implicit = True
        return self._children()

    _implicit = False

    def _open(self, tag: str, node: dict) -> None:
        self._close_implicit()
        self._children().append(node)
        self.stack.append((tag, node))

    def _close_implicit(self) -> None:
        if self._implicit and self.stack and self.stack[0][0] == "p" and len(self.stack) == 1:
            self.stack.pop()
        self._implicit = False

    def handle_starttag(self, tag, attrs):
        if tag in HEADINGS:
            self._open(tag, {"type": "heading", "level": HEADINGS[tag], "children": []})
        elif tag == "p":
            self._open(tag, {"type": "paragraph", "children": []})
        elif tag in ("ul", "ol"):
            self._open(tag, {"type": "list", "listType": "unordered" if tag == "ul" else "ordered", "children": []})
        elif tag == "li":
            if not self.stack or self.stack[-1][0] not in ("ul", "ol"):
                raise ValueError("<li> fuera de una lista.")
            self._open(tag, {"type": "list-item", "children": []})
        elif tag in BOLD:
            self.bold += 1
        elif tag in ITALIC:
            self.italic += 1
        elif tag == "a":
            self.link.append(dict(attrs).get("href") or "")
        elif tag == "br":
            self._inline_target().append({"type": "text", "value": "\n"})
        else:
            raise ValueError(f"Etiqueta no admitida en rich text: <{tag}>.")

    def handle_endtag(self, tag):
        if tag in HEADINGS or tag in ("p", "ul", "ol", "li"):
            if not self.stack or self.stack[-1][0] != tag:
                raise ValueError(f"HTML mal anidado en </{tag}>.")
            self.stack.pop()
        elif tag in BOLD:
            self.bold -= 1
        elif tag in ITALIC:
            self.italic -= 1
        elif tag == "a":
            if self.link: self.link.pop()

    def handle_data(self, data):
        if not data.strip() and (not self.stack or self.stack[-1][0] in ("ul", "ol")):
            return  # espacios entre bloques
        data = re.sub(r"\s+", " ", data)
        if not data:
            return
        target = self._inline_target()
        text: dict = {"type": "text", "value": data}
        if self.bold: text["bold"] = True
        if self.italic: text["italic"] = True
        if self.link and self.link[-1]:
            target.append({"type": "link", "url": self.link[-1], "children": [text]})
        else:
            target.append(text)


def html_to_richtext(html: str) -> str:
    p = _Parser()
    p.feed(html)
    p.close()
    if p.stack and not (p._implicit and len(p.stack) == 1):
        raise ValueError("HTML con etiquetas sin cerrar.")
    def clean(nodes):
        out = []
        for n in nodes:
            if "children" in n:
                n["children"] = clean(n["children"])
                if n["type"] in ("paragraph", "heading", "list-item") and n["children"]:
                    first, last = n["children"][0], n["children"][-1]
                    if first.get("type") == "text": first["value"] = first["value"].lstrip()
                    if last.get("type") == "text": last["value"] = last["value"].rstrip()
                    n["children"] = [c for c in n["children"] if c.get("type") != "text" or c["value"]]
                if not n["children"]:
                    if n["type"] == "paragraph": continue
                    if n["type"] != "heading": continue
                    continue
            out.append(n)
        return out
    root = clean(p.root)
    if not root:
        raise ValueError("El HTML no contiene texto.")
    return json.dumps({"type": "root", "children": root}, ensure_ascii=False, separators=(",", ":"))
