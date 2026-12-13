"""读取仓库 .github/ISSUE_TEMPLATE 并生成待确认的 Issue 草稿；只读，不自动发布或应用标签。"""

from __future__ import annotations

import base64
import binascii
import re
from typing import Any

from .github import GitHubError

DIRECTORY = ".github/ISSUE_TEMPLATE"
MAX_TEMPLATES = 20
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 128 * 1024
MAX_LINES = 1500
MAX_INDENT = 40
NAME = re.compile(r"[A-Za-z0-9_.-]+\.(?:md|yaml|yml)")
FIELD_TYPES = {"markdown", "input", "textarea", "dropdown", "checkboxes"}


class _Unsupported(ValueError):
    """模板使用了本插件不解析的 YAML 语法。"""


def _strip_comment(line: str) -> str:
    quote = ""
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
        index += 1
    return line


def _unquote(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        inner = text[1:-1]
        if text[0] == '"':
            for source, target in (
                ("\\\\", "\x00"),
                ('\\"', '"'),
                ("\\n", "\n"),
                ("\\t", "\t"),
            ):
                inner = inner.replace(source, target)
            inner = inner.replace("\x00", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner
    # 锚点、别名、标签和流程映射一律拒绝，避免解析器被诱导。
    if text[:1] in "&*!%@{`" or text.startswith("<<"):
        raise _Unsupported(text[:20])
    return text


def _flow(text: str) -> list[str]:
    if (
        not (text.startswith("[") and text.endswith("]"))
        or "{" in text
        or "[" in text[1:-1]
    ):
        raise _Unsupported(text[:20])
    inner = text[1:-1].strip()
    if not inner:
        return []
    parts, current, quote = [], "", ""
    for char in inner:
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        if char == "," and not quote:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    if quote or not current.strip() or any(not part for part in parts):
        raise _Unsupported(text[:20])
    return [*_map_unquote(parts), _unquote(current.strip())]


def _map_unquote(parts: list[str]) -> list[str]:
    return [_unquote(part) for part in parts]


def _key_of(content: str) -> tuple[str, str] | None:
    quote = ""
    index = 0
    while index < len(content):
        char = content[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == ":" and (
            index + 1 == len(content) or content[index + 1].isspace()
        ):
            return content[:index].strip(), content[index + 1 :].strip()
        index += 1
    return None


def _is_item(content: str) -> bool:
    return content == "-" or content.startswith("- ")


def _block(lines: list, index: int, indent: int, indicator: str) -> tuple[str, int]:
    """读取 | 或 > 块标量；内容行保留原样，不剥离注释。"""
    content: list[str | None] = []
    width = None
    while index < len(lines):
        line_indent, raw = lines[index]
        if line_indent is not None and line_indent <= indent:
            break
        if line_indent is None:
            content.append(None)
        else:
            if width is None:
                width = line_indent
            content.append(" " * max(0, line_indent - width) + raw)
        index += 1
    while content and content[-1] is None:
        content.pop()
    if indicator.startswith(">"):
        paragraphs: list[str] = []
        current: list[str] = []
        for line in content:
            if line is None:
                if current:
                    paragraphs.append(" ".join(current))
                    current = []
            else:
                current.append(line.strip())
        if current:
            paragraphs.append(" ".join(current))
        return "\n".join(paragraphs), index
    return "\n".join(line or "" for line in content), index


class _Parser:
    """只认识 GitHub Issue 表单会用到的块结构：映射、序列、标量和块标量。"""

    def __init__(self, lines: list):
        self.lines = list(lines)
        self.i = 0

    def _current(self) -> tuple[int, str] | None:
        while self.i < len(self.lines):
            indent, raw = self.lines[self.i]
            if indent is None:
                self.i += 1
                continue
            content = _strip_comment(raw).rstrip()
            if not content:
                self.i += 1
                continue
            return indent, content
        return None

    def document(self) -> Any:
        first = self._current()
        if first is None:
            return {}
        value = self.block(first[0], 0)
        if self._current() is not None:
            raise _Unsupported("多余的缩进")
        return value

    def block(self, indent: int, depth: int) -> Any:
        if depth > 6:
            raise _Unsupported("嵌套过深")
        if _is_item(self.lines[self.i][1]):
            return self.sequence(indent, depth)
        return self.mapping(indent, depth)

    def mapping(self, indent: int, depth: int) -> dict:
        result: dict = {}
        while True:
            current = self._current()
            if current is None or current[0] < indent:
                return result
            line_indent, content = current
            if line_indent != indent or _key_of(content) is None:
                raise _Unsupported("缩进或字段格式无法识别")
            key = _unquote(_key_of(content)[0])
            rest = _key_of(content)[1]
            if key in result:
                raise _Unsupported("重复字段")
            self.i += 1
            if rest in {"|", "|-", "|+", ">", ">-", ">+"}:
                value, self.i = _block(self.lines, self.i, indent, rest)
            elif rest == "":
                after = self._current()
                if after is not None and after[0] > indent:
                    value = self.block(after[0], depth + 1)
                elif after is not None and after[0] == indent and _is_item(after[1]):
                    # YAML 允许序列项与键同级缩进，遇到下一个同级键时结束。
                    value = self.sequence(indent, depth + 1, loose=True)
                else:
                    value = ""
            elif rest.startswith("["):
                value = _flow(rest)
            elif rest[:1] in "|>" or _is_item(rest):
                raise _Unsupported(rest[:20])
            else:
                value = _unquote(rest)
            result[key] = value

    def sequence(self, indent: int, depth: int, loose: bool = False) -> list:
        result: list = []
        while True:
            current = self._current()
            if current is None or current[0] < indent:
                return result
            line_indent, content = current
            if line_indent != indent:
                raise _Unsupported("列表缩进无法识别")
            if not _is_item(content):
                if loose:
                    return result
                raise _Unsupported("列表缩进无法识别")
            rest = content[1:].strip()
            if not rest:
                self.i += 1
                after = self._current()
                value = (
                    self.block(after[0], depth + 1)
                    if after and after[0] > indent
                    else ""
                )
            elif rest in {"|", "|-", "|+", ">", ">-", ">+"}:
                self.i += 1
                value, self.i = _block(self.lines, self.i, indent, rest)
            elif _key_of(rest) is not None:
                # “- 键: 值” 把该项视为映射，首行按实际列位置对齐。
                offset = len(content) - len(content[1:].lstrip())
                self.lines[self.i] = (line_indent + offset, rest)
                value = self.mapping(line_indent + offset, depth + 1)
            elif _is_item(rest):
                raise _Unsupported(rest[:20])
            else:
                self.i += 1
                value = _flow(rest) if rest.startswith("[") else _unquote(rest)
            result.append(value)


def _parse(text: str) -> Any:
    if len(text) > MAX_FILE_BYTES or text.count("\n") > MAX_LINES:
        raise _Unsupported("内容过长")
    lines: list = []
    for raw in text.splitlines():
        indent = len(raw) - len(raw.lstrip(" "))
        if raw[indent : indent + 1] == "\t":
            raise _Unsupported("使用制表符缩进")
        stripped = raw.strip()
        if not stripped:
            lines.append((None, ""))
            continue
        if indent > MAX_INDENT:
            raise _Unsupported("缩进过深")
        lines.append((indent, stripped))
    if lines and lines[0][1] == "---":
        # 允许显式的文档起始标记。
        lines[0] = (None, "")
    return _Parser(lines).document()


def _text(value: Any, maximum: int) -> str:
    return value.strip()[:maximum] if isinstance(value, str) else ""


def _title_prefix(value: Any) -> str:
    # GitHub 默认写法 title: "[Bug]: " 的尾随空格属于标题，不能去掉。
    return value[:100] if isinstance(value, str) else ""


def _names(value: Any) -> list[str]:
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, list):
        items = [item.strip() for item in value if isinstance(item, str)]
    else:
        return []
    return [item[:100] for item in items if item][:20]


def _markdown(text: str, stem: str) -> dict:
    front: Any = {}
    body = text
    if text.startswith("---\n"):
        _, _, rest = text.partition("\n")
        head, separator, body = rest.partition("\n---")
        if separator:
            front = _parse(head)
            if not isinstance(front, dict):
                raise ValueError("Issue 模板的头部信息必须是键值列表")
        else:
            body = text
    return {
        "format": "markdown",
        "name": _text(front.get("name"), 100) or stem,
        "description": _text(front.get("about"), 300),
        "title_prefix": _title_prefix(front.get("title")),
        "labels": _names(front.get("labels")),
        "body": body.strip(),
    }


def _form(data: Any) -> dict:
    if (
        not isinstance(data, dict)
        or not _text(data.get("name"), 100)
        or not isinstance(data.get("body"), list)
        or len(data["body"]) > 40
    ):
        raise ValueError("Issue 表单模板缺少有效的 name 或 body")
    fields = []
    for item in data["body"]:
        if not isinstance(item, dict) or item.get("type") not in FIELD_TYPES:
            raise ValueError("Issue 表单模板包含不支持的字段类型")
        attributes = (
            item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        )
        validations = (
            item.get("validations") if isinstance(item.get("validations"), dict) else {}
        )
        options = (
            attributes.get("options")
            if isinstance(attributes.get("options"), list)
            else []
        )

        def option(entry: Any) -> tuple[str, bool]:
            if isinstance(entry, dict):
                return _text(entry.get("label"), 200), str(
                    entry.get("required")
                ).lower() == "true"
            return _text(entry, 200), False

        value = attributes.get("value")
        fields.append(
            {
                "type": item["type"],
                "label": _text(attributes.get("label"), 200) or item["type"],
                "description": _text(attributes.get("description"), 1000),
                "value": value[:20000]
                if item["type"] == "markdown" and isinstance(value, str)
                else "",
                "required": str(validations.get("required")).lower() == "true",
                "options": [option(entry) for entry in options[:30]],
            }
        )
    return {
        "format": "form",
        "name": _text(data["name"], 100),
        "description": _text(data.get("description"), 300),
        "title_prefix": _title_prefix(data.get("title")),
        "labels": _names(data.get("labels")),
        "body": "",
        "fields": fields,
    }


class IssueTemplates:
    def __init__(self, client):
        self.client = client
        self.settings = client.settings

    def _repo(self, value: Any, *, write: bool = False) -> str:
        name = self.client._name(value)
        if name.split("/", 1)[0].casefold() != self.settings.identity:
            raise ValueError("只允许读取配置账号名下的 Issue 模板")
        if self.settings.excludes(name):
            raise ValueError("该仓库已被排除，请先在设置中调整")
        if write and not self.settings.allows_issue(name):
            raise ValueError("该仓库不在 Issue 允许列表中，请先在设置中明确授权")
        return name

    async def _read(self, repo: str, filename: str) -> str:
        try:
            data, _ = await self.client._request(
                "GET", f"/repos/{repo}/contents/{DIRECTORY}/{filename}"
            )
        except GitHubError as exc:
            if exc.status == 404:
                raise ValueError("Issue 模板不存在，请刷新模板列表") from None
            raise
        if (
            not isinstance(data, dict)
            or data.get("type") not in (None, "file")
            or data.get("encoding") != "base64"
            or not isinstance(data.get("content"), str)
        ):
            raise GitHubError("Issue 模板内容不可用")
        if type(data.get("size")) is int and data["size"] > MAX_FILE_BYTES:
            raise ValueError("单个 Issue 模板不能超过 64 KiB")
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", data["content"]), validate=True)
        except (binascii.Error, ValueError):
            raise GitHubError("Issue 模板编码无效") from None
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError("单个 Issue 模板不能超过 64 KiB")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Issue 模板必须是 UTF-8 文本") from None

    async def _entries(self, repo: str) -> list[dict]:
        try:
            data, _ = await self.client._request(
                "GET", f"/repos/{repo}/contents/{DIRECTORY}"
            )
        except GitHubError as exc:
            if exc.status == 404:
                return []
            raise
        if not isinstance(data, list):
            raise GitHubError("Issue 模板目录响应无效")
        entries = []
        for entry in data:
            filename = entry.get("name") if isinstance(entry, dict) else None
            if (
                isinstance(filename, str)
                and NAME.fullmatch(filename)
                and entry.get("type") == "file"
                and filename.casefold() not in {"config.yml", "config.yaml"}
            ):
                entries.append(
                    {
                        "name": filename,
                        "form": filename.lower().endswith((".yml", ".yaml")),
                    }
                )
        entries.sort(key=lambda entry: (not entry["form"], entry["name"].casefold()))
        return entries[:MAX_TEMPLATES]

    def _load(self, text: str, entry: dict) -> dict:
        stem = entry["name"].rsplit(".", 1)[0]
        # 仓库里的文件可能是 CRLF 换行，Markdown 头部按 LF 识别。
        text = text.replace("\r\n", "\n")
        try:
            if entry["form"]:
                return _form(_parse(text))
            return _markdown(text, stem)
        except _Unsupported as exc:
            raise ValueError(f"模板使用了暂不支持的 YAML 语法（{exc}）") from None

    async def list(self, repo: Any) -> list[dict]:
        name = self._repo(repo)
        items = []
        total = 0
        for entry in await self._entries(name):
            try:
                text = await self._read(name, entry["name"])
            except ValueError as exc:
                # 单个文件过大或不是 UTF-8 时只标记该模板，不影响其余模板。
                items.append(
                    {
                        "file": entry["name"],
                        "format": "form" if entry["form"] else "markdown",
                        "name": entry["name"],
                        "description": "",
                        "error": str(exc),
                    }
                )
                continue
            total += len(text.encode("utf-8"))
            if total > MAX_TOTAL_BYTES:
                items.append(
                    {
                        "file": entry["name"],
                        "format": "form" if entry["form"] else "markdown",
                        "name": entry["name"],
                        "description": "",
                        "error": "模板总大小超过 128 KiB，之后的模板未读取",
                    }
                )
                break
            try:
                template = self._load(text, entry)
            except ValueError as exc:
                template = {"name": entry["name"], "description": "", "error": str(exc)}
            items.append(
                {
                    "file": entry["name"],
                    "format": "form" if entry["form"] else "markdown",
                    "name": template.get("name") or entry["name"],
                    "description": template.get("description", ""),
                    "error": template.get("error", ""),
                }
            )
        return items

    async def render(self, repo: Any, filename: Any, title: Any, body: Any) -> dict:
        name = self._repo(repo, write=True)
        if not isinstance(filename, str) or not NAME.fullmatch(filename):
            raise ValueError("模板文件名无效")
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 256:
            raise ValueError("标题须为 1–256 个字符")
        if not isinstance(body, str) or len(body) > 60000:
            raise ValueError("补充说明不能超过 60000 个字符")
        entry = {"name": filename, "form": filename.lower().endswith((".yml", ".yaml"))}
        template = self._load(await self._read(name, filename), entry)
        prefix = template["title_prefix"]
        final_title = title.strip()
        if prefix and not final_title.startswith(prefix):
            final_title = prefix + final_title
        if len(final_title) > 256:
            raise ValueError("标题加上模板前缀后超过 256 个字符")
        if template["format"] == "markdown":
            final_body = template["body"]
            missing: list[str] = []
            if final_body and body.strip():
                final_body += "\n\n"
            final_body += f"### 补充说明\n\n{body.strip()}" if body.strip() else ""
        else:
            final_body, missing = self._skeleton(template, body.strip())
        if not final_body.strip():
            raise ValueError("模板正文为空，请改用 bug 命令直接填写正文")
        return {"title": final_title, "body": final_body, "missing": missing}

    @staticmethod
    def _skeleton(template: dict, body: str) -> tuple[str, list[str]]:
        """按表单顺序生成正文骨架；必填项留待管理员填写，不替用户编造内容。"""
        sections: list[str] = []
        missing: list[str] = []
        filled = False
        for field in template["fields"]:
            if field["type"] == "markdown":
                if field["value"].strip():
                    sections.append(field["value"].strip())
                continue
            notes = [f"### {field['label']}"]
            if field["description"]:
                notes += ["", field["description"]]
            if field["type"] == "textarea" and body and not filled:
                notes += ["", body]
                filled = True
            elif field["type"] == "dropdown" and field["options"]:
                notes += [
                    "",
                    "选择：（待填写："
                    + " / ".join(option[0] for option in field["options"])
                    + "）",
                ]
                if field["required"]:
                    missing.append(field["label"])
            elif field["type"] == "checkboxes":
                notes += ["", *(f"- [ ] {option[0]}" for option in field["options"])]
                if field["required"] or any(option[1] for option in field["options"]):
                    missing.append(field["label"])
            else:
                notes += ["", "（待填写）" if field["required"] else "（可选，可留空）"]
                if field["required"]:
                    missing.append(field["label"])
            sections.append("\n".join(notes))
        if body and not filled:
            sections.append(f"### 补充说明\n\n{body}")
        return "\n\n".join(sections), missing
