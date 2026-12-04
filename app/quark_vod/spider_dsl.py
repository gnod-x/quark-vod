"""受限、声明式 Spider 解析工具。

这里只提供可审计的字段提取和 URL 模板能力。规则是数据，不是代码；
不支持 eval/exec、JavaScript、远程脚本、任意 XPath 函数或请求头凭据。
"""
from dataclasses import dataclass, field
from html.parser import HTMLParser
import json
import re
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET


class RuleError(ValueError):
    """规则或输入不符合受限 DSL。"""


_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_SELECTOR = re.compile(
    r"^(?:(?P<tag>[A-Za-z][A-Za-z0-9_-]{0,31}|\*)?"
    r"(?P<id>#[A-Za-z][A-Za-z0-9_-]{0,63})?"
    r"(?P<class>\.[A-Za-z][A-Za-z0-9_-]{0,63})?"
    r"(?:\[(?P<attr>[A-Za-z][A-Za-z0-9_:.-]{0,63})=(?P<value>[A-Za-z0-9 _:.#/-]{1,128})\])?)$")
_TEMPLATE = re.compile(r"\{(keyword|page|id|tid)\}")
_BODY_TEMPLATE = re.compile(r"\{(keyword|page|id|tid)\}")
_FORBIDDEN_BODY_KEY_FRAGMENTS = (
    "authorization", "cookie", "token", "password", "passwd", "pwd",
    "secret", "apikey", "credential", "session",
)


def _bounded_text(value, maximum, label="value"):
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise RuleError("invalid " + label)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise RuleError("invalid " + label)
    return value


@dataclass
class _Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)
    text: list = field(default_factory=list)
    parts: list = field(default_factory=list)

    def plain_text(self):
        values = [part.plain_text() if isinstance(part, _Node) else part
                  for part in self.parts]
        return " ".join(" ".join(values).split())


class _TreeParser(HTMLParser):
    def __init__(self, *, preserve_text=False):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]
        self.count = 0
        self.preserve_text = preserve_text

    def handle_starttag(self, tag, attrs):
        self.count += 1
        if self.count > 50000:
            raise RuleError("HTML node limit exceeded")
        if len(self.stack) > 128:
            raise RuleError("HTML depth limit exceeded")
        node = _Node(tag.lower(), {str(k).lower(): str(v or "") for k, v in attrs})
        self.stack[-1].children.append(node)
        self.stack[-1].parts.append(node)
        if tag.lower() not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self.stack[-1].tag == tag.lower():
            self.stack.pop()

    def handle_endtag(self, tag):
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if data.strip():
            text = data if self.preserve_text else data[:2000]
            self.stack[-1].text.append(text)
            self.stack[-1].parts.append(text)


def _parse_selector(selector):
    selector = _bounded_text(selector, 256, "selector").strip()
    parts = selector.split()
    if not 1 <= len(parts) <= 3:
        raise RuleError("unsupported selector")
    result = []
    for part in parts:
        match = _SELECTOR.fullmatch(part)
        if not match:
            raise RuleError("unsupported selector")
        result.append(match.groupdict())
    return result


def _matches(node, spec):
    tag = spec.get("tag")
    if tag and tag != "*" and node.tag != tag.lower():
        return False
    if spec.get("id") and node.attrs.get("id") != spec["id"][1:]:
        return False
    if spec.get("class") and spec["class"][1:] not in node.attrs.get("class", "").split():
        return False
    if spec.get("attr") and node.attrs.get(spec["attr"].lower()) != spec.get("value"):
        return False
    return True


def _descendants(node):
    for child in node.children:
        yield child
        yield from _descendants(child)


def _select_nodes(root, selector, limit):
    specs = _parse_selector(selector)
    current = [root]
    for spec in specs:
        matched = []
        for parent in current:
            matched.extend(node for node in _descendants(parent) if _matches(node, spec))
            if len(matched) >= limit:
                break
        current = matched[:limit]
    return current


def _parse_html_document(document, *, preserve_text=False):
    if not isinstance(document, str) or len(document) > 2 * 1024 * 1024:
        raise RuleError("HTML document too large")
    parser = _TreeParser(preserve_text=preserve_text)
    parser.feed(document)
    parser.close()
    return parser.root


def _html_value(node, field, *, maximum=4096):
    if field == "text":
        value = node.plain_text()
    elif field.startswith("attr:"):
        value = node.attrs.get(field[5:].lower(), "")
    elif field in {"href", "src", "value", "id", "class"}:
        value = node.attrs.get(field, "")
    else:
        raise RuleError("unsupported HTML field")
    return value if maximum is None else value[:maximum]


def select_html_nodes(document, selector, limit=100):
    """Select bounded nodes for an adapter that needs row-scoped extraction."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise RuleError("invalid selector limit")
    root = _parse_html_document(document)
    return _select_nodes(root, selector, limit)


def select_html(document, selector, field="text", limit=100):
    """Select bounded HTML fields with a small CSS subset."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise RuleError("invalid selector limit")
    if field not in {"text", "href", "src", "value", "id", "class"} and not re.fullmatch(r"attr:[A-Za-z][A-Za-z0-9_-]{0,63}", field):
        raise RuleError("unsupported HTML field")
    root = _parse_html_document(document)
    return [_html_value(node, field) for node in _select_nodes(root, selector, limit)]


def select_json(document, path, limit=100):
    """Select JSON values with keys, quoted keys, indexes and array wildcards."""
    if isinstance(document, str):
        if len(document) > 2 * 1024 * 1024:
            raise RuleError("JSON document too large")
        try:
            document = json.loads(document)
        except (TypeError, ValueError) as exc:
            raise RuleError("invalid JSON document") from exc
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise RuleError("invalid selector limit")
    path = _bounded_text(path, 512, "JSON path")
    if not path.startswith("$"):
        raise RuleError("unsupported JSON path")
    tokens = []
    position = 1
    while position < len(path):
        if path[position] == ".":
            match = re.match(r"\.([A-Za-z_][A-Za-z0-9_-]{0,63})", path[position:])
            if not match:
                raise RuleError("unsupported JSON path")
            tokens.append(("key", match.group(1)))
            position += len(match.group(0))
        elif path[position] == "[":
            match = re.match(r"\[(\*|[0-9]{1,4}|'([A-Za-z_][A-Za-z0-9_.-]{0,63})'|\"([A-Za-z_][A-Za-z0-9_.-]{0,63})\")\]", path[position:])
            if not match:
                raise RuleError("unsupported JSON path")
            token = match.group(1)
            if token == "*":
                tokens.append(("wildcard", token))
            elif token.isdigit():
                tokens.append(("index", int(token)))
            else:
                tokens.append(("key", match.group(2) or match.group(3)))
            position += len(match.group(0))
        else:
            raise RuleError("unsupported JSON path")
        if len(tokens) > 16:
            raise RuleError("JSON path depth limit exceeded")
    if not tokens:
        raise RuleError("unsupported JSON path")
    values = [document]
    for kind, token in tokens:
        next_values = []
        for value in values:
            if kind == "index":
                if isinstance(value, list) and int(token) < len(value):
                    next_values.append(value[int(token)])
            elif kind == "wildcard" and isinstance(value, list):
                next_values.extend(value[:limit - len(next_values)])
            elif isinstance(value, dict) and token in value:
                next_values.append(value[token])
        values = next_values[:limit]
    return values[:limit]


def render_url(template, *, keyword="", page=1, id="", tid=""):
    """Render only four fixed URL variables; caller still enforces same-origin."""
    template = _bounded_text(template, 1024, "URL template")
    if template.startswith("javascript:") or "{{" in template or "}}" in template:
        raise RuleError("unsafe URL template")
    scrubbed = _TEMPLATE.sub("", template)
    if "{" in scrubbed or "}" in scrubbed or re.search(r"\$\{|%\{", template):
        raise RuleError("invalid URL template")
    values = {"keyword": keyword, "page": page, "id": id, "tid": tid}
    rendered = template
    for key, value in values.items():
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise RuleError("invalid URL variable")
        text = _bounded_text(str(value), 512, "URL variable") if str(value) else ""
        if key in {"id", "tid"} and text and (not re.fullmatch(r"[A-Za-z0-9_.:-]+", text) or ".." in text):
            raise RuleError("invalid URL identifier")
        rendered = rendered.replace("{" + key + "}", quote(text, safe=""))
    if (not rendered.startswith("/") or rendered.startswith("//") or "#" in rendered or
            "\\" in rendered or any(ord(c) < 33 for c in rendered)):
        raise RuleError("URL template must be a relative path")
    route = unquote(rendered.split("?", 1)[0])
    if any(segment in {".", ".."} for segment in route.split("/")):
        raise RuleError("URL template path traversal")
    return rendered


def _identifier_template_parts(template):
    template = _bounded_text(template, 1024, "identifier template")
    if template.count("{id}") != 1:
        raise RuleError("identifier template needs one fixed id variable")
    literal = template.replace("{id}", "")
    if (not template.startswith("/") or template.startswith("//") or
            not re.fullmatch(r"[A-Za-z0-9_./:-]*", literal)):
        raise RuleError("identifier template must be a literal relative path")
    route = template.replace("{id}", "identifier")
    if "//" in route or any(segment in {".", ".."} for segment in route.split("/")):
        raise RuleError("identifier template path traversal")
    return tuple(template.split("{id}", 1))


def _identifier_origin(base):
    base = _bounded_text(base, 2048, "identifier origin")
    if (any(ord(char) < 33 for char in base) or
            any(char in base for char in ("\\", "%", "?", "#"))):
        raise RuleError("invalid identifier origin")
    try:
        parsed = urlsplit(base)
        host = parsed.hostname
        if (parsed.scheme != "https" or not host or
                not re.fullmatch(r"[A-Za-z0-9.-]+", host) or
                parsed.netloc.casefold() != host or parsed.port is not None or
                parsed.username is not None or parsed.password is not None or
                host == "pan.quark.cn" or host.endswith(".pan.quark.cn") or
                any(segment in {".", ".."} for segment in parsed.path.split("/"))):
            raise RuleError("invalid identifier origin")
    except ValueError:
        raise RuleError("invalid identifier origin") from None
    return "https://" + host


def extract_url_identifier(value, template, base):
    """Extract one bounded ID using literal path prefixes and suffixes only.

    Paths never undergo decoding or regex replacement. Absolute links must
    match the configured HTTPS origin before their path is inspected.
    """
    prefix, suffix = _identifier_template_parts(template)
    origin = _identifier_origin(base)
    value = _bounded_text(value, 2048, "identifier link")
    if (any(ord(char) < 33 for char in value) or
            any(char in value for char in ("\\", "%", "?", "#"))):
        raise RuleError("invalid identifier link")
    try:
        parsed = urlsplit(value)
        if parsed.scheme or parsed.netloc:
            if _identifier_origin(value) != origin:
                raise RuleError("identifier link outside configured origin")
        elif not value.startswith("/") or value.startswith("//"):
            raise RuleError("identifier link must be root relative")
    except ValueError:
        raise RuleError("invalid identifier link") from None
    path = parsed.path
    if (not path.startswith("/") or "//" in path or
            any(segment in {".", ".."} for segment in path.split("/")) or
            not path.startswith(prefix) or (suffix and not path.endswith(suffix))):
        raise RuleError("identifier path mismatch")
    end = len(path) - len(suffix) if suffix else len(path)
    identifier = path[len(prefix):end]
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", identifier) or ".." in identifier:
        raise RuleError("invalid URL identifier")
    return identifier


def render_json_body(template, *, keyword="", page=1, id="", tid=""):
    """Render a bounded flat JSON object using only fixed scalar variables."""
    _validate_json_body(template)
    values = {"keyword": keyword, "page": page, "id": id, "tid": tid}
    rendered = {}
    for key, value in template.items():
        if not isinstance(value, str):
            rendered[key] = value
            continue
        scrubbed = _BODY_TEMPLATE.sub("", value)
        if "{" in scrubbed or "}" in scrubbed:
            raise RuleError("invalid JSON body template")
        def replace(match):
            variable = match.group(1)
            variable_value = values[variable]
            if isinstance(variable_value, bool) or not isinstance(variable_value, (str, int)):
                raise RuleError("invalid JSON body variable")
            replacement = str(variable_value)
            if len(replacement) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in replacement):
                raise RuleError("invalid JSON body variable")
            return replacement

        output = _BODY_TEMPLATE.sub(replace, value)
        if len(output) > 2048:
            raise RuleError("JSON body value too large")
        rendered[key] = output
    try:
        encoded = json.dumps(rendered, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RuleError("invalid JSON body") from exc
    if len(encoded) > 16 * 1024:
        raise RuleError("JSON request body too large")
    return rendered


def _validate_json_body(template):
    if not isinstance(template, dict) or not 1 <= len(template) <= 32:
        raise RuleError("invalid JSON body template")
    for key, value in template.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", key):
            raise RuleError("invalid JSON body key")
        normalized_key = re.sub(r"[^a-z0-9]", "", key.casefold())
        if any(fragment in normalized_key for fragment in _FORBIDDEN_BODY_KEY_FRAGMENTS):
            raise RuleError("credential fields are forbidden in JSON body")
        if isinstance(value, str):
            if len(value) > 2048 or any(ord(char) < 32 or ord(char) == 127 for char in value):
                raise RuleError("invalid JSON body value")
            scrubbed = _BODY_TEMPLATE.sub("", value)
            if "{" in scrubbed or "}" in scrubbed:
                raise RuleError("invalid JSON body template")
        elif value is not None and not isinstance(value, (bool, int)):
            raise RuleError("invalid JSON body value")
        elif isinstance(value, int) and not isinstance(value, bool) and abs(value) > 2**31:
            raise RuleError("invalid JSON body value")
    try:
        encoded = json.dumps(template, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RuleError("invalid JSON body") from exc
    if len(encoded) > 16 * 1024:
        raise RuleError("JSON request body too large")


def select_xml(document, path, limit=100):
    """Select XML elements by explicit child names and an optional terminal attribute."""
    if isinstance(document, str):
        if len(document) > 2 * 1024 * 1024 or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", document, re.I):
            raise RuleError("unsafe XML document")
        try:
            document = ET.fromstring(document)
        except ET.ParseError as exc:
            raise RuleError("invalid XML document") from exc
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise RuleError("invalid selector limit")
    path = _bounded_text(path, 256, "XML path")
    tokens = path.strip("/").split("/")
    if not tokens or len(tokens) > 16:
        raise RuleError("unsupported XML path")
    attr = None
    if tokens[-1].startswith("@"):
        attr = tokens.pop()[1:]
    if not tokens or any(token != "*" and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", token) for token in tokens):
        raise RuleError("unsupported XML path")
    current = [document]
    for index, token in enumerate(tokens):
        next_nodes = []
        for node in current:
            if index == 0 and node.tag == token:
                next_nodes.append(node)
            else:
                next_nodes.extend(node.findall("./" + token))
        current = next_nodes[:limit]
    if attr:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", attr):
            raise RuleError("unsupported XML attribute")
        return [node.attrib[attr] for node in current if attr in node.attrib][:limit]
    return current[:limit]


_FIELD_NAMES = {"vod_id", "vod_name", "vod_pic", "vod_year", "vod_remarks",
                "vod_content", "vod_play_from", "vod_play_url"}


def extract_html_fields(document, mapping, limit=100):
    """Map reviewed HTML selectors to a fixed VOD field allow-list."""
    if not isinstance(mapping, dict) or len(mapping) > len(_FIELD_NAMES):
        raise RuleError("invalid field mapping")
    _validate_field_mapping(mapping)
    result = []
    columns = {}
    for field_name, spec in mapping.items():
        if field_name not in _FIELD_NAMES or not isinstance(spec, dict):
            raise RuleError("invalid field mapping")
        if set(spec) - {"selector", "extract", "attr", "all"}:
            raise RuleError("invalid field mapping")
        selector = spec.get("selector")
        extract = spec.get("extract", "text")
        attr = spec.get("attr")
        if extract not in {"text", "attr"}:
            raise RuleError("invalid field mapping")
        if extract == "attr":
            if not isinstance(attr, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", attr):
                raise RuleError("invalid field mapping")
            field = "attr:" + attr.lower()
        else:
            if attr is not None:
                raise RuleError("invalid field mapping")
            field = "text"
        if spec.get("all") is True:
            root = _parse_html_document(document, preserve_text=field == "text")
            values = [_collect_html_values(root, selector, field)]
        else:
            values = select_html(document, selector, field, limit)
        columns[field_name] = values
    count = max((len(values) for values in columns.values()), default=0)
    if any(len(values) != count for values in columns.values()):
        raise RuleError("field mapping result lengths differ")
    for index in range(min(count, limit)):
        result.append({key: values[index] for key, values in columns.items() if index < len(values)})
    return result


def extract_html_rows(document, row_selector, mapping, limit=100):
    """Extract a fixed field map relative to each selected result/detail row."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise RuleError("invalid selector limit")
    if not isinstance(mapping, dict) or not mapping or len(mapping) > len(_FIELD_NAMES):
        raise RuleError("invalid field mapping")
    _validate_field_mapping(mapping)
    preserve_text = any(spec.get("all") is True and spec.get("extract", "text") == "text"
                        for spec in mapping.values())
    root = _parse_html_document(document, preserve_text=preserve_text)
    rows = []
    for row_node in _select_nodes(root, row_selector, limit):
        row = {}
        for field_name, spec in mapping.items():
            extract = spec.get("extract", "text")
            field = "attr:" + spec["attr"].lower() if extract == "attr" else "text"
            if spec.get("all") is True:
                row[field_name] = _collect_html_values(row_node, spec["selector"], field)
                continue
            found = _select_nodes(row_node, spec["selector"], 1)
            if not found:
                row[field_name] = ""
                continue
            row[field_name] = _html_value(found[0], field)
        rows.append(row)
    return rows


def _collect_html_values(root, selector, field):
    # Evaluate every final match rather than truncating intermediate selector
    # columns; otherwise empty containers could hide an over-limit tail.
    specs = _parse_selector(selector)
    nodes = []

    def visit(parent, reachable):
        for child in parent.children:
            advanced = {index + 1 for index in reachable
                        if index < len(specs) and _matches(child, specs[index])}
            if len(specs) in advanced:
                nodes.append(child)
                if len(nodes) > 30:
                    raise RuleError("HTML multi-value field node limit exceeded")
            visit(child, reachable | advanced)

    visit(root, {0})
    values = []
    byte_count = 0
    for node in nodes:
        value = _html_value(node, field, maximum=None)
        try:
            byte_count += len(value.encode("utf-8")) + bool(values)
        except UnicodeError:
            raise RuleError("invalid HTML multi-value field") from None
        if byte_count > 16 * 1024:
            raise RuleError("HTML multi-value field size exceeded")
        values.append(value)
    return "\n".join(values)


def extract_html_link_rows(document, row_selector, title_selector, link_selector,
                           limit=100):
    """Return bounded row titles and every selected anchor href per row."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise RuleError("invalid selector limit")
    _parse_selector(row_selector)
    _parse_selector(title_selector)
    _parse_selector(link_selector)
    root = _parse_html_document(document)
    rows = []
    for row_node in _select_nodes(root, row_selector, limit):
        title_nodes = _select_nodes(row_node, title_selector, 1)
        link_nodes = _select_nodes(row_node, link_selector, 100)
        rows.append({
            "title": _html_value(title_nodes[0], "text")[:1000] if title_nodes else "",
            "links": [_html_value(node, "href")[:2048] for node in link_nodes],
        })
    return rows


def validate_rule(rule, *, path_kind="json", field_kind="html"):
    """Validate a JSON-like rule object without loading or executing code."""
    if path_kind not in {"json", "xml"} or field_kind not in {"html", "json", "xml"}:
        raise RuleError("invalid rule path kind")
    if not isinstance(rule, dict) or set(rule) - {"name", "search", "detail", "fields"}:
        raise RuleError("invalid Spider rule")
    name = _bounded_text(rule.get("name", "rule"), 64, "rule name")
    fields = rule.get("fields", {})
    if not isinstance(fields, dict) or len(fields) > len(_FIELD_NAMES):
        raise RuleError("invalid Spider rule fields")
    _validate_field_mapping(fields, field_kind)
    for section in ("search", "detail"):
        value = rule.get(section, {})
        if not isinstance(value, dict) or set(value) - {
                "selector", "field", "path", "id_template", "url_template",
                "fields", "page_param", "next_selector", "page_count_path",
                "partial_path", "method", "body", "headers"}:
            raise RuleError("invalid Spider rule section")
        for key in value:
            if key == "fields":
                if not isinstance(value[key], dict) or len(value[key]) > len(_FIELD_NAMES):
                    raise RuleError("invalid Spider rule fields")
                _validate_field_mapping(value[key], field_kind)
                continue
            if key == "body":
                _validate_json_body(value[key])
                continue
            if key == "headers":
                validate_headers(value[key])
                continue
            if not isinstance(value[key], str):
                raise RuleError("invalid Spider rule field")
            _bounded_text(value[key], 1024, "rule field")
        method = value.get("method", "GET")
        if method not in {"GET", "POST"}:
            raise RuleError("unsupported Spider request method")
        if (method == "POST") != ("body" in value):
            raise RuleError("POST requires a structured JSON body")
        if "page_param" in value and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", value["page_param"]):
            raise RuleError("invalid Spider page parameter")
        for path_key in ("page_count_path", "partial_path"):
            if path_key in value:
                _validate_document_path(value[path_key], path_kind)
        if "selector" in value:
            _parse_selector(value["selector"])
        if "next_selector" in value:
            _parse_selector(value["next_selector"])
        if "path" in value:
            _validate_document_path(value["path"], path_kind)
        if "id_template" in value:
            _identifier_template_parts(value["id_template"])
        if "url_template" in value:
            render_url(value["url_template"], keyword="test", page=1, id="test-id", tid="test-type")
    return {"name": name, "search": dict(rule.get("search", {})),
            "detail": dict(rule.get("detail", {})), "fields": dict(fields)}


def _validate_document_path(path, kind):
    if kind == "json":
        select_json({}, path)
    elif kind == "xml":
        select_xml("<root/>", path)
    else:
        raise RuleError("invalid document path kind")


def _validate_field_mapping(fields, kind="html"):
    if kind in {"json", "xml"}:
        if any(key not in _FIELD_NAMES or not isinstance(value, dict) or
               set(value) != {"path"} for key, value in fields.items()):
            raise RuleError("invalid document field mapping")
        for spec in fields.values():
            _validate_document_path(spec["path"], kind)
        return
    if any(key not in _FIELD_NAMES or not isinstance(value, dict) or
           set(value) - {"selector", "extract", "attr", "all"} for key, value in fields.items()):
        raise RuleError("invalid Spider rule fields")
    for field_name, spec in fields.items():
        if "all" in spec and (field_name != "vod_play_url" or spec["all"] is not True):
            raise RuleError("only play URL fields may collect all matching nodes")
        if not isinstance(spec.get("selector"), str):
            raise RuleError("invalid Spider rule fields")
        _parse_selector(spec["selector"])
        if spec.get("extract", "text") not in {"text", "attr"}:
            raise RuleError("invalid Spider rule fields")
        if spec.get("extract") == "attr":
            attr = spec.get("attr")
            if not isinstance(attr, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", attr):
                raise RuleError("invalid Spider rule fields")
        elif "attr" in spec:
            raise RuleError("invalid Spider rule fields")


def extract_document_rows(document, row_path, mapping, *, kind, limit=100):
    """Map bounded JSON/XML document rows to the fixed VOD field allow-list."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise RuleError("invalid selector limit")
    if not isinstance(mapping, dict) or not mapping or len(mapping) > len(_FIELD_NAMES):
        raise RuleError("invalid document field mapping")
    _validate_field_mapping(mapping, kind)
    if kind == "json":
        if isinstance(document, str):
            if len(document) > 2 * 1024 * 1024:
                raise RuleError("JSON document too large")
            try:
                document = json.loads(document)
            except (TypeError, ValueError) as exc:
                raise RuleError("invalid JSON document") from exc
        selected = select_json(document, row_path, limit=limit)
    elif kind == "xml":
        if isinstance(document, str) and re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", document, re.I):
            raise RuleError("unsafe XML document")
        selected = select_xml(document, row_path, limit=limit)
    else:
        raise RuleError("invalid document path kind")

    rows = []
    malformed = 0
    for item in selected[:limit]:
        if kind == "json" and not isinstance(item, dict):
            malformed += 1
            continue
        if kind == "xml" and not isinstance(item, ET.Element):
            malformed += 1
            continue
        row = {}
        for field_name, spec in mapping.items():
            values = (select_json(item, spec["path"], limit=1) if kind == "json"
                      else select_xml(item, spec["path"], limit=1))
            if not values:
                row[field_name] = ""
                continue
            value = values[0]
            if kind == "xml" and isinstance(value, ET.Element):
                value = (value.text or "") if not list(value) else ET.tostring(value, encoding="unicode")
            elif isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            elif value is None:
                value = ""
            else:
                value = str(value)
            row[field_name] = value[:4096]
        rows.append(row)
    return rows, malformed


def validate_headers(headers):
    """Validate only public representation headers; credentials are forbidden."""
    if not isinstance(headers, dict) or len(headers) > 4:
        raise RuleError("invalid request headers")
    allowed = {"user-agent": "User-Agent", "accept": "Accept",
               "accept-language": "Accept-Language", "content-type": "Content-Type"}
    result = {}
    for name, value in headers.items():
        if not isinstance(name, str) or name.lower() not in allowed:
            raise RuleError("invalid request headers")
        value = _bounded_text(value, 256, "header")
        if "\r" in value or "\n" in value:
            raise RuleError("invalid request headers")
        if name.lower() == "content-type" and value.lower() != "application/json":
            raise RuleError("unsupported content type")
        result[allowed[name.lower()]] = value
    return result
