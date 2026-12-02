"""Markup structure guards for the single-page UI.

Three bug classes these catch, all of which shipped silently at some point:

1. A view div accidentally nested inside another view. The views are toggled with
   `.view { display: none } / .view.active { display: block }`, so a view nested
   inside a *hidden* view renders blank with no JS error -- the two-column split on
   Optimization once swallowed Universe and Documentation this way.
2. JS reaching for an element that the markup no longer has. `getElementById(x)` on
   a removed node throws and aborts the rest of the render pass; deleting the
   Optimization card hero and status log without updating `render()` is that shape.
3. Half of a tabled section left behind. The Optimization section was removed in
   one move (view, wiring, endpoints); a stray lookup or a restored id re-opens the
   gap between what the page declares and what its script assumes.
"""

import re
from html.parser import HTMLParser

from roster_optimizer.web_app import HTML

VIEWS = {"roster", "networks", "optimization", "universe", "docs"}

# The tabled Optimization section's elements. They must be absent from the markup
# AND unreferenced by the client script: a page that reaches for a node it never
# created is the bug class, in either direction.
TABLED_IDS = [
    "opt-strip", "opt-tabs", "optimize-btn", "optimizing", "objective-rows",
    "scope-rail-lines", "roster-table", "roster-rows", "roster-empty",
    "roster-count", "aside-table", "aside-rows", "aside-empty", "aside-count",
    "pool-count", "pool-rows", "plan-table", "plan-rows", "plan-count",
    "plan-hint", "plan-final", "plan-updating", "uni-inscope",
]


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
    least one id the page really declares. There is no exemption list: the page that
    is served is the page the script runs against.
    """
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


def test_tabled_section_is_absent_from_markup_and_script():
    """The Optimization section is tabled: no ids, no lookups, no wiring.

    Its code lives at commit dab823e (`git show dab823e:src/roster_optimizer/web_app.py`)
    and comes back as one change. What must not happen is the current half state:
    markup gone while the script still wires it, or markup back while the endpoints
    stay removed.
    """
    js = HTML[HTML.rindex("<script>"):]
    present = set(re.findall(r"\bid=[\"']([A-Za-z0-9_-]+)", HTML))
    declared = [x for x in TABLED_IDS if x in present]
    assert not declared, f"tabled ids back in the markup: {sorted(declared)}"
    wired = [x for x in TABLED_IDS
             if re.search(rf"getElementById\(\s*['\"]{re.escape(x)}['\"]", js)]
    assert not wired, f"the script still reaches for tabled elements: {sorted(wired)}"


def test_the_section_seam_stays_visible():
    """Removing the section must not hide the fact that it is coming.

    The nav entry (with its "soon" badge) and the panel that says "Under
    construction" are the user-facing seam: the view is reachable and tells the
    user so, rather than vanishing from the sidebar.
    """
    nav = re.search(r'<a class="nav-item" data-view="optimization".*?</a>', HTML, re.S)
    assert nav, "no Optimization entry in the sidebar"
    assert "soon" in nav.group(0), "the sidebar entry lost its badge"
    panel = re.search(r'<div class="view" data-view="optimization">(.*?)</div><!-- /view\[optimization\] -->',
                      HTML, re.S)
    assert panel, "the optimization view div is missing or its marker comment moved"
    assert "Under construction" in panel.group(1), "the view no longer says what it is"
