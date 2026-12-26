"""Bounded, passive HTML assets for game panels (never authored scripts)."""
from __future__ import annotations

from base64 import b64encode
from html import escape
from html.parser import HTMLParser
from pathlib import Path
import re
from typing import TYPE_CHECKING
import xml.etree.ElementTree as ET

if TYPE_CHECKING:
    from game_engine.game_runtime import RenderedNode

MAX_PANEL_BYTES = 131_072
MAX_EXPANDED_PANEL_BYTES = 1_048_576
MAX_TEMPLATE_DEPTH = 4
TAGS = frozenset("html head body title style div span p section article header footer main aside nav h1 h2 h3 h4 h5 h6 strong em b i small code pre br hr ul ol li dl dt dd table thead tbody tfoot tr th td caption button label input details summary progress meter img template".split())
ATTRIBUTES = frozenset("id class style title role aria-label aria-live aria-hidden colspan rowspan open min max value data-panel-text data-panel-action data-panel-action-bind data-panel-args data-panel-class data-panel-hidden data-panel-disabled data-panel-form data-panel-int".split())

SVG_TAGS = frozenset("svg g rect circle ellipse line polyline polygon path text tspan".split())
SVG_STATIC_ATTR_CANONICAL: dict[str, str] = {
    "viewbox": "viewBox",
    "preserveaspectratio": "preserveAspectRatio",
    "pathlength": "pathLength",
}
SVG_STATIC_ATTRS = frozenset(
    "viewbox preserveaspectratio x y width height cx cy r rx ry x1 y1 x2 y2 d points dx dy rotate pathlength "
    "transform transform-origin fill fill-opacity fill-rule stroke stroke-width stroke-opacity stroke-linecap "
    "stroke-linejoin stroke-miterlimit stroke-dasharray stroke-dashoffset opacity color text-anchor "
    "dominant-baseline font-size font-weight font-family font-style letter-spacing vector-effect paint-order "
    "shape-rendering display visibility".split()
)
SVG_ALLOWED_COMMON_ATTRS = frozenset("id class role aria-label aria-hidden data-panel-text data-panel-hidden data-panel-class".split())
ALLOWED_SVG_DYNAMIC_ATTRS = frozenset(
    "x y x1 y1 x2 y2 cx cy r rx ry width height d points transform fill fill-opacity stroke stroke-width "
    "stroke-opacity stroke-dasharray stroke-dashoffset stroke-linecap stroke-linejoin opacity text-anchor "
    "visibility aria-label".split()
)
ALLOWED_HTML_DYNAMIC_ATTRS = frozenset("value min max aria-label aria-pressed title alt placeholder".split())
ALLOWED_PANEL_STYLE_PROPS = frozenset(
    "width height min-width max-width min-height max-height flex-grow grid-template-columns gap aspect-ratio "
    "color background background-color border-color outline-color opacity transform".split()
)
DYNAMIC_ARG_ATTR_RE = re.compile(r"^data-panel-arg-([a-z][a-z0-9_-]{0,39})$")
FORBIDDEN_ARG_NAMES = frozenset({"__proto__", "constructor", "prototype"})


class PanelParser(HTMLParser):
    def __init__(self, svg_assets: dict[str, RenderedNode] | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.in_style = False
        self.nodes = 0
        self.svg_depth = 0
        self.template_depth = 0
        self.uses_dynamic_src = False
        self.svg_assets = svg_assets
        self.asset_bytes = 0

    def _validate_svg_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        from game_engine.game_runtime import _validate_svg_attr

        attributes: list[str] = []
        for name, value in attrs:
            if name in SVG_ALLOWED_COMMON_ATTRS:
                attributes.append(f' {name}="{escape(value or "", quote=True)}"')
                continue
            if name in SVG_STATIC_ATTRS:
                canonical = SVG_STATIC_ATTR_CANONICAL.get(name, name)
                attr_value = value or ""
                _validate_svg_attr(canonical, attr_value)
                attributes.append(f' {canonical}="{escape(attr_value, quote=True)}"')
                continue
            if name.startswith("data-panel-attr-"):
                attr_suffix = name.removeprefix("data-panel-attr-")
                if attr_suffix not in ALLOWED_SVG_DYNAMIC_ATTRS:
                    raise ValueError(f"Unsupported panel SVG dynamic attribute: {name}")
                attributes.append(f' {name}="{escape(value or "", quote=True)}"')
                continue
            raise ValueError(f"Unsupported panel SVG attribute: {name}")
        self.parts.append(f"<{tag}{''.join(attributes)}>")
        if tag == "svg":
            self.svg_depth += 1
        self.in_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.nodes += 1
        if self.nodes > 2048:
            raise ValueError(f"Unsupported panel HTML element or element budget: {tag}")
        if self.svg_depth > 0:
            if tag not in SVG_TAGS:
                raise ValueError(f"Unsupported panel SVG element: {tag}")
            self._validate_svg_starttag(tag, attrs)
            return
        if tag == "svg":
            self._validate_svg_starttag(tag, attrs)
            return
        if tag not in TAGS:
            raise ValueError(f"Unsupported panel HTML element or element budget: {tag}")
        if tag == "template":
            self.template_depth += 1
            if self.template_depth > MAX_TEMPLATE_DEPTH:
                raise ValueError("Panel template nesting exceeds its budget.")
        attributes: list[str] = []
        image_source = False
        dynamic_image_source = False
        input_type = False
        for name, value in attrs:
            if tag == "img" and name == "src":
                from game_engine.game_runtime import normalize_game_svg_path

                if image_source:
                    raise ValueError("Panel images require exactly one SVG source.")
                image_source = True
                source = normalize_game_svg_path(value or "")
                if self.svg_assets is not None:
                    if source not in self.svg_assets:
                        raise ValueError(f"Unknown panel SVG asset: {source}")
                    svg = ET.tostring(_svg_element(self.svg_assets[source]), encoding="utf-8")
                    source = "data:image/svg+xml;base64," + b64encode(svg).decode("ascii")
                    self.asset_bytes += len(source)
                    if self.asset_bytes > MAX_EXPANDED_PANEL_BYTES:
                        raise ValueError("Expanded panel SVG images exceed their size budget.")
                attributes.append(f' src="{escape(source, quote=True)}"')
                continue
            if tag == "img" and name == "data-panel-src":
                if dynamic_image_source:
                    raise ValueError("Panel images accept at most one data-panel-src attribute.")
                dynamic_image_source = True
                self.uses_dynamic_src = True
                attributes.append(f' data-panel-src="{escape(value or "", quote=True)}"')
                continue
            if tag == "img" and name in {"alt", "width", "height"}:
                attributes.append(f' {name}="{escape(value or "", quote=True)}"')
                continue
            if tag == "template" and name in {"data-panel-repeat", "data-panel-key"}:
                attributes.append(f' {name}="{escape(value or "", quote=True)}"')
                continue
            if tag == "input" and name == "type":
                normalized_type = (value or "").lower()
                if input_type or normalized_type not in {"radio", "checkbox", "text"}:
                    raise ValueError(f"Unsupported panel input type: {value}")
                input_type = True
                attributes.append(f' type="{escape(normalized_type, quote=True)}"')
                continue
            if tag == "input" and name in {"name", "checked", "placeholder", "maxlength", "required"}:
                attributes.append(f" {name}" if value is None else f' {name}="{escape(value, quote=True)}"')
                continue
            if tag == "label" and name == "for":
                attributes.append(f' for="{escape(value or "", quote=True)}"')
                continue
            if name.startswith("data-panel-style-"):
                prop_name = name.removeprefix("data-panel-style-")
                if prop_name not in ALLOWED_PANEL_STYLE_PROPS:
                    raise ValueError(f"Unsupported panel HTML attribute: {name}")
                attributes.append(f' {name}="{escape(value or "", quote=True)}"')
                continue
            if name.startswith("data-panel-attr-"):
                attr_suffix = name.removeprefix("data-panel-attr-")
                if attr_suffix not in ALLOWED_HTML_DYNAMIC_ATTRS:
                    raise ValueError(f"Unsupported panel HTML attribute: {name}")
                attributes.append(f' {name}="{escape(value or "", quote=True)}"')
                continue
            if name.startswith("data-panel-arg-"):
                match = DYNAMIC_ARG_ATTR_RE.match(name)
                if match is None or match.group(1) in FORBIDDEN_ARG_NAMES:
                    raise ValueError(f"Unsupported panel HTML attribute: {name}")
                attributes.append(f' {name}="{escape(value or "", quote=True)}"')
                continue
            if name not in ATTRIBUTES:
                raise ValueError(f"Unsupported panel HTML attribute: {name}")
            attributes.append(f' {name}="{escape(value or "", quote=True)}"')
        if tag == "img" and not image_source and not dynamic_image_source:
            raise ValueError("Panel images require an SVG source.")
        if tag == "input" and not input_type:
            raise ValueError("Unsupported panel input type: missing")
        self.parts.append(f"<{tag}{''.join(attributes)}>")
        self.in_style = tag == "style"

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in {"img", "input", "br", "hr"}:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self.svg_depth > 0:
            if tag not in SVG_TAGS:
                raise ValueError(f"Unsupported panel SVG element: {tag}")
            self.parts.append(f"</{tag}>")
            if tag == "svg":
                self.svg_depth -= 1
            self.in_style = False
            return
        if tag not in TAGS:
            raise ValueError(f"Unsupported panel HTML element: {tag}")
        if tag == "template" and self.template_depth > 0:
            self.template_depth -= 1
        self.parts.append(f"</{tag}>")
        self.in_style = False

    def handle_data(self, data: str) -> None:
        if self.in_style:
            if "<" in data:
                raise ValueError("Panel CSS cannot contain HTML markup.")
            self.parts.append(data)
        else:
            self.parts.append(escape(data))

    def handle_decl(self, decl: str) -> None:
        if decl.lower() != "doctype html":
            raise ValueError("Only the HTML doctype is supported in panels.")


def _svg_element(node: RenderedNode) -> ET.Element:
    element = ET.Element("text" if node.kind == "svg_text" else node.kind)
    if node.kind == "svg":
        element.set("xmlns", "http://www.w3.org/2000/svg")
    for name, value in node.props.items():
        if name == "text":
            element.text = str(value)
        else:
            element.set(name, str(value))
    for child in node.children:
        element.append(_svg_element(child))
    return element


def validate_panel_bundle(
    content: bytes, svg_assets: dict[str, RenderedNode] | None = None,
) -> tuple[str, dict[str, str]]:
    if len(content) > MAX_PANEL_BYTES:
        raise ValueError("Panel HTML exceeds its size budget.")
    parser = PanelParser(svg_assets)
    parser.feed(content.decode("utf-8"))
    parser.close()
    result = "".join(parser.parts)
    result_bytes = len(result.encode("utf-8"))
    if result_bytes > MAX_EXPANDED_PANEL_BYTES:
        raise ValueError("Expanded panel HTML exceeds its size budget.")
    assets: dict[str, str] = {}
    if parser.uses_dynamic_src and svg_assets is not None:
        total_asset_bytes = 0
        for key in sorted(svg_assets):
            svg = ET.tostring(_svg_element(svg_assets[key]), encoding="utf-8")
            encoded = "data:image/svg+xml;base64," + b64encode(svg).decode("ascii")
            total_asset_bytes += len(encoded)
            if result_bytes + total_asset_bytes > MAX_EXPANDED_PANEL_BYTES:
                raise ValueError("Expanded panel SVG images exceed their size budget.")
            assets[key] = encoded
    return result, assets


def validate_panel_html(content: bytes, svg_assets: dict[str, RenderedNode] | None = None) -> str:
    return validate_panel_bundle(content, svg_assets)[0]


def load_panel_bundle(
    game_dir: Path, svg_assets: dict[str, RenderedNode] | None = None,
) -> tuple[str, dict[str, str]]:
    from game_engine.game_runtime import load_game_svg_assets

    path = game_dir / "panel.html"
    if not path.resolve().is_relative_to(game_dir.resolve()):
        raise ValueError("Panel HTML must stay inside the game directory.")
    with path.open("rb") as stream:
        return validate_panel_bundle(
            stream.read(MAX_PANEL_BYTES + 1),
            load_game_svg_assets(game_dir) if svg_assets is None else svg_assets,
        )


def load_panel_html(game_dir: Path, svg_assets: dict[str, RenderedNode] | None = None) -> str:
    return load_panel_bundle(game_dir, svg_assets)[0]
