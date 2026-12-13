import base64
import unittest

from github_bridge.github import GitHubError
from github_bridge.issue_templates import (
    MAX_FILE_BYTES,
    MAX_LINES,
    IssueTemplates,
    _form,
    _markdown,
    _parse,
)
from github_bridge.settings import Settings
from tests.helpers import FakeClient

_skeleton = IssueTemplates._skeleton

NAME = "test-owner/demo"
DIR = f"/repos/{NAME}/contents/.github/ISSUE_TEMPLATE"
INTRO = "### :warning: Bug report :warning:\nThanks for taking the time to fill out this bug report!"
AGREE = "I agree to follow this project's Code of Conduct"
UNSUPPORTED_SYNTAX = "模板使用了暂不支持的 YAML 语法"

FORM = """name: Bug report
description: File a bug report
title: "[Bug]: "
labels: ["bug", "triage"]
assignees:
  - octocat
body:
  - type: markdown
    attributes:
      value: |
        ### :warning: Bug report :warning:
        Thanks for taking the time to fill out this bug report!
  - type: input
    id: contact
    attributes:
      label: Contact details
      placeholder: ex. email@example.com
    validations:
      required: false
  - type: textarea
    id: what-happened
    attributes:
      label: What happened?
      description: Also tell us, what did you expect to happen?
      placeholder: Tell us what you see!
      value: A bug happened!
    validations:
      required: true
  - type: dropdown
    id: version
    attributes:
      label: Version
      description: What version of our software are you running?
      options:
        - 1.0.2 (Default)
        - 1.0.3
    validations:
      required: true
  - type: checkboxes
    id: terms
    attributes:
      label: Code of Conduct
      options:
        - label: I agree to follow this project's Code of Conduct
          required: true
"""

PARSED_FORM = {
    "name": "Bug report",
    "description": "File a bug report",
    "title": "[Bug]: ",
    "labels": ["bug", "triage"],
    "assignees": ["octocat"],
    "body": [
        {"type": "markdown", "attributes": {"value": INTRO}},
        {
            "type": "input",
            "id": "contact",
            "attributes": {
                "label": "Contact details",
                "placeholder": "ex. email@example.com",
            },
            "validations": {"required": "false"},
        },
        {
            "type": "textarea",
            "id": "what-happened",
            "attributes": {
                "label": "What happened?",
                "description": "Also tell us, what did you expect to happen?",
                "placeholder": "Tell us what you see!",
                "value": "A bug happened!",
            },
            "validations": {"required": "true"},
        },
        {
            "type": "dropdown",
            "id": "version",
            "attributes": {
                "label": "Version",
                "description": "What version of our software are you running?",
                "options": ["1.0.2 (Default)", "1.0.3"],
            },
            "validations": {"required": "true"},
        },
        {
            "type": "checkboxes",
            "id": "terms",
            "attributes": {
                "label": "Code of Conduct",
                "options": [{"label": AGREE, "required": "true"}],
            },
        },
    ],
}

FIELDS = [
    {
        "type": "markdown",
        "label": "markdown",
        "description": "",
        "value": INTRO,
        "required": False,
        "options": [],
    },
    {
        "type": "input",
        "label": "Contact details",
        "description": "",
        "value": "",
        "required": False,
        "options": [],
    },
    {
        "type": "textarea",
        "label": "What happened?",
        "description": "Also tell us, what did you expect to happen?",
        "value": "",
        "required": True,
        "options": [],
    },
    {
        "type": "dropdown",
        "label": "Version",
        "description": "What version of our software are you running?",
        "value": "",
        "required": True,
        "options": [("1.0.2 (Default)", False), ("1.0.3", False)],
    },
    {
        "type": "checkboxes",
        "label": "Code of Conduct",
        "description": "",
        "value": "",
        "required": False,
        "options": [(AGREE, True)],
    },
]

SKELETON = f"""{INTRO}

### Contact details

（可选，可留空）

### What happened?

Also tell us, what did you expect to happen?

登录后白屏

### Version

What version of our software are you running?

选择：（待填写：1.0.2 (Default) / 1.0.3）

### Code of Conduct

- [ ] {AGREE}"""

UNSUPPORTED = (
    ("锚点", "name: &anchor Bug"),
    ("别名", "labels: *anchor"),
    ("类型标签", "name: !!str Bug"),
    ("流程映射", "attributes: {label: A}"),
    ("嵌套流程列表", "labels: [[bug]]"),
    ("尾随逗号", "labels: [bug,]"),
    ("合并键", "<<: *base"),
    ("制表符缩进", "body:\n\t- type: input"),
    (
        "嵌套过深",
        "a:\n b:\n  c:\n   d:\n    e:\n     f:\n      g:\n       h: 1",
    ),
    ("重复字段", "name: A\nname: B"),
    ("跨行标量", "description: first line\n  second line"),
    ("多余文本", "name: A\n  oops"),
    ("指令", "%YAML 1.2\n---\nname: A"),
    ("显式缩进的块标量", "body: |2\n  x"),
    ("序列套序列", "a:\n  - - x"),
    ("列表后的杂项", "labels:\n  - bug\n  oops: "),
)


def encoded(data, size=None):
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(raw).decode(),
        "size": len(raw) if size is None else size,
    }


def item(file, name=None, description="", error=""):
    return {
        "file": file,
        "format": "form" if file.endswith((".yml", ".yaml")) else "markdown",
        "name": name or file,
        "description": description,
        "error": error,
    }


class ParserTests(unittest.TestCase):
    def test_github_form_example_parses_into_plain_data(self):
        self.assertEqual(_parse(FORM), PARSED_FORM)

    def test_items_may_share_key_indentation_and_blocks_keep_comments(self):
        loose = "---\r\nname: Feature request\r\nlabels:\r\n- enhancement\r\n- idea\r\n"
        loose += (
            "assignees:\r\n- octocat\r\nbody:\r\n- type: markdown\r\n  attributes:\r\n"
        )
        loose += (
            "    value: |-\r\n      Thanks!\r\n- type: textarea\r\n  attributes:\r\n"
        )
        loose += "    label: Idea\r\n    value: |\r\n      line one\r\n      # not a comment\r\n"
        loose += "\r\n      after blank\r\n"
        self.assertEqual(
            _parse(loose),
            {
                "name": "Feature request",
                "labels": ["enhancement", "idea"],
                "assignees": ["octocat"],
                "body": [
                    {"type": "markdown", "attributes": {"value": "Thanks!"}},
                    {
                        "type": "textarea",
                        "attributes": {
                            "label": "Idea",
                            "value": "line one\n# not a comment\n\nafter blank",
                        },
                    },
                ],
            },
        )

    def test_comments_quotes_and_folded_scalars(self):
        text = "\n".join(
            [
                "name: Bug report # inline",
                'title: "[Bug] #1: "',
                "url: https://example.com/a#b",
                "about: >-\n  folded one\n  folded two\n\n  second para",
                "empty: []",
                "quoted: 'it''s'",
                'escaped: "a\\"b\\nc"',
            ]
        )
        self.assertEqual(
            _parse(text),
            {
                "name": "Bug report",
                "title": "[Bug] #1: ",
                "url": "https://example.com/a#b",
                "about": "folded one folded two\nsecond para",
                "empty": [],
                "quoted": "it's",
                "escaped": 'a"b\nc',
            },
        )

    def test_unsupported_syntax_is_rejected(self):
        for label, source in UNSUPPORTED:
            with self.subTest(label=label), self.assertRaises(ValueError):
                _parse(source)
        with self.assertRaisesRegex(ValueError, "内容过长"):
            _parse("a: 1\n" * (MAX_LINES + 1))
        with self.assertRaisesRegex(ValueError, "内容过长"):
            _parse("a: " + "x" * MAX_FILE_BYTES)


class TemplateTests(unittest.TestCase):
    def test_markdown_front_matter(self):
        template = _markdown(
            '---\nname: "Bug 报告"\nabout: 报告问题\ntitle: "[Bug]: "\n'
            "labels: bug, triage\n---\n\nBody here\n",
            "bug",
        )
        self.assertEqual(
            template,
            {
                "format": "markdown",
                "name": "Bug 报告",
                "description": "报告问题",
                "title_prefix": "[Bug]: ",
                "labels": ["bug", "triage"],
                "body": "Body here",
            },
        )
        plain = _markdown("Just a body", "feature_request")
        self.assertEqual(
            (plain["name"], plain["title_prefix"], plain["labels"]),
            ("feature_request", "", []),
        )
        with self.assertRaisesRegex(ValueError, "键值列表"):
            _markdown("---\n- name: Bug\n---\n", "bug")

    def test_form_fields_and_limits(self):
        form = _form(PARSED_FORM)
        self.assertEqual(
            (form["title_prefix"], form["labels"], form["fields"]),
            ("[Bug]: ", ["bug", "triage"], FIELDS),
        )
        for broken in (
            [],
            {"body": []},
            {"name": "Bug"},
            {"name": "Bug", "body": "x"},
            {"name": "Bug", "body": [1]},
            {"name": "Bug", "body": [{"type": "upload"}]},
            {"name": "Bug", "body": [{"type": "input"}] * 41},
        ):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                _form(broken)
        long_markdown = {
            "name": "Bug",
            "body": [{"type": "markdown", "attributes": {"value": "x" * 20001}}],
        }
        self.assertEqual(len(_form(long_markdown)["fields"][0]["value"]), 20000)

    def test_skeleton_leaves_required_fields_for_the_admin(self):
        self.assertEqual(
            _skeleton(_form(PARSED_FORM), "登录后白屏"),
            (SKELETON, ["Version", "Code of Conduct"]),
        )
        body, missing = _skeleton(_form(PARSED_FORM), "")
        self.assertEqual(missing, ["What happened?", "Version", "Code of Conduct"])
        self.assertIn("（待填写）", body)
        self.assertNotIn("补充说明", body)
        simple = _form(
            {
                "name": "Bug",
                "body": [
                    {
                        "type": "input",
                        "attributes": {"label": "版本"},
                        "validations": {"required": True},
                    },
                    {"type": "textarea", "attributes": {"label": "描述"}},
                    {"type": "textarea", "attributes": {"label": "复现"}},
                ],
            }
        )
        # 补充说明放进第一个文本域，之后的必填项留给管理员填写。
        self.assertEqual(
            _skeleton(simple, "白屏"),
            (
                "### 版本\n\n（待填写）\n\n### 描述\n\n白屏\n\n### 复现\n\n（可选，可留空）",
                ["版本"],
            ),
        )
        bare = _form({"name": "Bug", "body": [{"type": "input"}]})
        # 没有文本域时，补充说明单独成节。
        self.assertEqual(
            _skeleton(bare, "白屏"),
            ("### input\n\n（可选，可留空）\n\n### 补充说明\n\n白屏", []),
        )


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def templates(self, files, entries=None, **settings):
        if entries is None:
            entries = [{"name": name, "type": "file"} for name in files]
        client = FakeClient(
            Settings(
                github_owner="test-owner",
                github_token="unit-test-secret",
                issue_repositories="demo",
                **settings,
            ),
            {
                DIR: entries,
                **{
                    f"{DIR}/{name}": data if isinstance(data, dict) else encoded(data)
                    for name, data in files.items()
                },
            },
        )
        self.addAsyncCleanup(client.close)
        return IssueTemplates(client), client

    async def test_listing_filters_sorts_and_reports_broken_templates(self):
        entries = [
            {"name": "feature_request.yml", "type": "file"},
            {"name": "bug.md", "type": "file"},
            {"name": "config.yml", "type": "file"},
            {"name": "README.txt", "type": "file"},
            {"name": "docs", "type": "dir"},
            {"name": "broken.yml", "type": "file"},
            {"name": "broken.md", "type": "file"},
            {"name": "notes.md", "type": "symlink"},
            "oops",
        ]
        bug = '---\r\nname: Bug\r\ntitle: "[Bug]: "\r\nlabels: bug, triage\r\n---\r\nBody here\r\n'
        broken = UNSUPPORTED_SYNTAX + "（&anchor Bug）"
        templates, client = self.templates(
            {
                "feature_request.yml": FORM,
                "bug.md": bug,
                "broken.yml": "name: &anchor Bug",
                "broken.md": "---\nname: &anchor Bug\n---\nBody",
            },
            entries,
        )
        self.assertEqual(
            await templates.list(NAME),
            [
                item("broken.yml", error=broken),
                item("feature_request.yml", "Bug report", "File a bug report"),
                item("broken.md", error=broken),
                item("bug.md", "Bug"),
            ],
        )
        self.assertNotIn(f"{DIR}/config.yml", client.paths())
        self.assertNotIn(f"{DIR}/README.txt", client.paths())

    async def test_directory_without_templates_or_with_invalid_response(self):
        templates, client = self.templates({})
        client.routes[DIR] = GitHubError("not found", status=404)
        self.assertEqual(await templates.list(NAME), [])
        client.routes[DIR] = {"message": "moved"}
        with self.assertRaisesRegex(GitHubError, "目录响应无效"):
            await templates.list(NAME)
        client.routes[DIR] = [{"name": "bug.md", "type": "file"}]
        for broken in (
            "not a file object",
            {"type": "dir", "encoding": "base64", "content": "eA=="},
            {"encoding": "utf-8", "content": "eA=="},
        ):
            with self.subTest(broken=broken):
                client.routes[f"{DIR}/bug.md"] = broken
                with self.assertRaisesRegex(GitHubError, "内容不可用"):
                    await templates.list(NAME)

    async def test_oversized_or_binary_templates_are_reported_not_loaded(self):
        files = {
            "a-plain.md": "x" * (MAX_FILE_BYTES + 1),
            "b-binary.md": b"\xff\xfe\x00\x01",
            "c-lying.md": encoded("y" * (MAX_FILE_BYTES + 1), size=10),
            "d-empty.md": "",
            "e-plain.md": "Just a body",
        }
        templates, _ = self.templates(files)
        items = {entry["file"]: entry for entry in await templates.list(NAME)}
        self.assertEqual(
            {name: (entry["name"], entry["error"]) for name, entry in items.items()},
            {
                "a-plain.md": ("a-plain.md", "单个 Issue 模板不能超过 64 KiB"),
                "b-binary.md": ("b-binary.md", "Issue 模板必须是 UTF-8 文本"),
                "c-lying.md": ("c-lying.md", "单个 Issue 模板不能超过 64 KiB"),
                "d-empty.md": ("d-empty", ""),
                "e-plain.md": ("e-plain", ""),
            },
        )
        # 编码损坏属于接口异常：整次读取失败，而不是悄悄漏掉一个模板。
        templates, _ = self.templates(
            {"bug.md": {"type": "file", "encoding": "base64", "content": "%%%"}}
        )
        with self.assertRaisesRegex(GitHubError, "编码无效"):
            await templates.list(NAME)

    async def test_total_size_and_count_are_bounded(self):
        size = 45000  # 单个文件合法，三个合计超过 128 KiB
        files = {f"{key}.md": "x" * size for key in "abc"}
        files["d.md"] = "small"
        templates, client = self.templates(files)
        items = await templates.list(NAME)
        self.assertEqual(
            [(entry["file"], entry["error"]) for entry in items],
            [
                ("a.md", ""),
                ("b.md", ""),
                ("c.md", "模板总大小超过 128 KiB，之后的模板未读取"),
            ],
        )
        self.assertNotIn(f"{DIR}/d.md", client.paths())
        names = [f"{index:02}.md" for index in range(30)]
        templates, _ = self.templates(
            {name: "Body" for name in names},
            [{"name": name, "type": "file"} for name in names],
        )
        self.assertEqual(len(await templates.list(NAME)), 20)

    async def test_only_own_non_excluded_repositories_are_read(self):
        templates, client = self.templates({"bug.md": "Body"})
        with self.assertRaisesRegex(ValueError, "配置账号名下"):
            await templates.list("other/demo")
        with self.assertRaisesRegex(ValueError, "配置账号名下"):
            await templates.render("other/demo", "bug.md", "标题", "")
        templates, client = self.templates(
            {"bug.md": "Body"}, excluded_repositories="demo"
        )
        with self.assertRaisesRegex(ValueError, "已被排除"):
            await templates.list(NAME)
        self.assertEqual(client.paths(), [])

    async def test_markdown_template_prefixes_title_and_appends_notes(self):
        bug = '---\nname: Bug\ntitle: "[Bug]: "\nlabels: bug\n---\nBody here\n'
        templates, client = self.templates({"bug.md": bug})
        rendered = await templates.render(
            NAME, "bug.md", " 登录失败 ", "  点登录后白屏  "
        )
        self.assertEqual(
            rendered,
            {
                "title": "[Bug]: 登录失败",
                "body": "Body here\n\n### 补充说明\n\n点登录后白屏",
                "missing": [],
            },
        )
        self.assertEqual(client.paths(), [f"{DIR}/bug.md"])
        rendered = await templates.render(NAME, "bug.md", "[Bug]: 登录失败", "")
        self.assertEqual(
            (rendered["title"], rendered["body"]), ("[Bug]: 登录失败", "Body here")
        )
        templates, _ = self.templates(
            {"bug.md": bug.replace('title: "[Bug]: "', 'title: "' + "x" * 250 + '"')}
        )
        with self.assertRaisesRegex(ValueError, "超过 256"):
            await templates.render(NAME, "bug.md", "标" * 250, "")

    async def test_form_template_makes_a_draft_without_inventing_answers(self):
        templates, _ = self.templates({"bug.yml": FORM})
        rendered = await templates.render(NAME, "bug.yml", "登录失败", "登录后白屏")
        self.assertEqual(
            rendered,
            {
                "title": "[Bug]: 登录失败",
                "body": SKELETON,
                "missing": ["Version", "Code of Conduct"],
            },
        )

    async def test_render_refuses_invalid_requests_before_reading(self):
        templates, client = self.templates({"bug.md": "Body"})
        client.settings.issue_repositories = ""
        with self.assertRaisesRegex(ValueError, "允许列表"):
            await templates.render(NAME, "bug.md", "标题", "")
        client.settings.issue_repositories = "demo"
        for bad in ("../bug.md", "sub/bug.md", "bug.txt", "bug.md?", ["bug.md"], None):
            with (
                self.subTest(bad=bad),
                self.assertRaisesRegex(ValueError, "文件名无效"),
            ):
                await templates.render(NAME, bad, "标题", "")
        pairs = (
            ("", ""),
            (" ", "x"),
            ("x" * 257, ""),
            ("x", "y" * 60001),
            (None, ""),
            ("x", None),
        )
        for title, body in pairs:
            with self.subTest(title=title, body=body), self.assertRaises(ValueError):
                await templates.render(NAME, "bug.md", title, body)
        self.assertEqual(client.paths(), [])
        client.routes[f"{DIR}/gone.md"] = GitHubError("not found", status=404)
        with self.assertRaisesRegex(ValueError, "不存在"):
            await templates.render(NAME, "gone.md", "标题", "")
        templates, _ = self.templates({"bug.md": ""})
        with self.assertRaisesRegex(ValueError, "正文为空"):
            await templates.render(NAME, "bug.md", "标题", "")
