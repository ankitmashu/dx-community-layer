"""
Allowlist check for uploaded SVG images.

SVG is XML that can carry scripts and load external resources, so a signature
check is not enough. Anything outside plain static drawing is rejected; the
file is never rewritten.
"""

import re
import xml.etree.ElementTree as ElementTree

_SVG_NS = "http://www.w3.org/2000/svg"

_ALLOWED_ELEMENTS = frozenset(
    """
    svg g defs symbol use switch title desc metadata style image view
    path rect circle ellipse line polyline polygon text tspan textPath
    linearGradient radialGradient stop pattern clipPath mask marker
    filter feBlend feColorMatrix feComponentTransfer feComposite
    feConvolveMatrix feDiffuseLighting feDisplacementMap feDistantLight
    feDropShadow feFlood feFuncA feFuncB feFuncG feFuncR feGaussianBlur
    feMerge feMergeNode feMorphology feOffset fePointLight
    feSpecularLighting feSpotLight feTile feTurbulence
    """.split()
)

# Metadata written by common drawing tools; none of it is rendered or executed.
_EDITOR_NAMESPACES = frozenset(
    {
        "http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd",
        "http://www.inkscape.org/namespaces/inkscape",
        "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
        "http://creativecommons.org/ns#",
        "http://purl.org/dc/elements/1.1/",
    }
)

_EMBEDDED_RASTER = re.compile(r"data:image/(png|jpeg|gif|webp);base64,", re.I)
# url(...) may only point at an element inside the same file.
_EXTERNAL_URL = re.compile(r"url\((?![\"']?#)", re.I)


def _split_name(name: str) -> tuple[str, str]:
    if name.startswith("{"):
        namespace, _, local = name[1:].partition("}")
        return namespace, local
    return "", name


def _is_safe_value(value: str) -> bool:
    compact = re.sub(r"[\x00-\x20]", "", value).lower()
    return not (
        "javascript:" in compact
        or "@import" in compact
        or _EXTERNAL_URL.search(compact)
    )


def _is_safe_css(css: str) -> bool:
    # Backslash escapes and comments can disguise url() and @import.
    return "\\" not in css and "/*" not in css and _is_safe_value(css)


def is_safe_svg(content: bytes) -> bool:
    try:
        text = content.decode("utf-8-sig")
        lowered = text.lower()
        # No DTDs (entity expansion) and no stylesheet processing instructions.
        if "<!doctype" in lowered or "<!entity" in lowered:
            return False
        if "<?xml-stylesheet" in lowered:
            return False
        root = ElementTree.fromstring(text)
    except (UnicodeDecodeError, ElementTree.ParseError, ValueError):
        return False

    if root.tag != f"{{{_SVG_NS}}}svg":
        return False

    for element in root.iter():
        namespace, local = _split_name(element.tag)
        if namespace == _SVG_NS:
            if local not in _ALLOWED_ELEMENTS:
                return False
        elif namespace not in _EDITOR_NAMESPACES:
            return False

        if local == "style" and not _is_safe_css("".join(element.itertext())):
            return False

        for name, value in element.attrib.items():
            attribute = _split_name(name)[1].lower()
            if attribute.startswith("on"):
                return False
            if attribute == "href":
                if not (value.startswith("#") or _EMBEDDED_RASTER.match(value)):
                    return False
            elif attribute == "style":
                if not _is_safe_css(value):
                    return False
            elif not _is_safe_value(value):
                return False

    return True
