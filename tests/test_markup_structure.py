"""Markup structure guards for the single-page UI.

Two bug classes these catch, both of which shipped silently:

1. A view div accidentally nested inside another view. The views are toggled with
   `.view { display: none } / .view.active { display: block }`, so a view nested
   inside a *hidden* view renders blank with no JS error -- the two-column split on
   Optimization once swallowed Universe and Documentation this way.
2. JS reaching for an element that the markup no longer has. `getElementById(x)` on
   a removed node throws and aborts the rest of the render pass; deleting the
   Optimization card hero and status log without updating `render()` is that shape.
"""

import re
from html.parser import HTMLParser

from roster_optimizer.web_app import HTML

VIEWS = {"roster", "networks", "optimization", "universe", "docs"}


class _DivWalker(HTMLParser):
    """Track div nesting depth. html.parser keeps <script>/<style> bodies as raw
    text, so markup inside JS template literals does not count."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.view_depths = {}

    def handle_starttag(self, tag, attrs):
        if tag != "div":
            return
        attrs = dict(attrs)
        cls = (attrs.get("class") or "").split()
        if "view" in cls:
            self.view_depths[attrs.get("data-view")] = self.depth
        self.depth += 1

    def handle_endtag(self, tag):
        if tag == "div":
            self.depth -= 1


def test_views_are_siblings_not_nested():
    w = _DivWalker()
    w.feed(HTML)
    assert set(w.view_depths) == VIEWS, f"view divs: {sorted(w.view_depths)}"
    depths = set(w.view_depths.values())
    assert len(depths) == 1, f"views at differing div depths: {w.view_depths}"
    # Any depth is fine as long as they all share it; a shared non-zero depth means
    # every view sits in one common container rather than inside each other.
    assert w.depth == 0, f"unbalanced div tags: depth {w.depth} at end of document"


def test_no_static_id_referenced_by_js_is_missing():
    """Every literal getElementById('x') target must exist as id="x" somewhere.

    A quoted prefix (getElementById('tab-' + name)) is legal, but it has to match at
    least one id the page really declares."""
    js = HTML[HTML.rindex("<script>"):]
    looked_up = set(re.findall(r"getElementById\(\s*['\"]([A-Za-z0-9_-]+)['\"]", js))
    assert looked_up, "no literal element ids found in the client script"
    # declared ids, including ids assembled at runtime: the value is cut at the
    # quote or at the start of the expression (id="net-detail-${n.id}")
    present = set(re.findall(r"\bid=[\"']([A-Za-z0-9_-]+)", HTML))

    prefixes = {x for x in looked_up if x.endswith("-")}
    static = looked_up - prefixes

    missing = {x for x in static if x not in present}
    assert not missing, f"JS looks up ids the page never creates: {sorted(missing)}"
    dangling = {p for p in prefixes if not any(x.startswith(p) for x in present)}
    assert not dangling, f"JS builds ids from a prefix nothing matches: {sorted(dangling)}"
