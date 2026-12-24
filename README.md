# GitHub Bridge · AstrBot

自动发现本人 GitHub 仓库，把 Commit、Release、PR、Issue 和仓库变化汇总到管理员私聊。可按仓库细化监控范围（事件类型、指定分支、标签、预发布），提醒 CI 构建失败与恢复、PR 评论和评审，把琐碎动态攒成每日日报；附 SukiSU-Ultra / KSU 风格中文工作台，可在 AstrBot 后台查看、创建、评论和关闭/重开 Issue，支持按仓库 Issue 模板生成草稿，也支持 QQ 私聊查看 Issue、按模板建草稿和回复。

当前版本 **`v1.3.0`** · 支持 AstrBot **4.29.4+**、Python **3.10+**。前端为随包附带的 HTML/CSS/JS，部署无需 Node、npm 或外部 CDN；管理页是 **AstrBot Dashboard 原生插件视图**，不开放独立端口，不需要单独口令，沿用 Dashboard 登录态。版本变更见 [更新日志](CHANGELOG.md)。

## 覆盖范围

| 需求 | 实现 |
| --- | --- |
| 自动发现本人全部仓库 | 周期重新发现，无须维护列表；私有仓库受 Token 可见范围限制，新仓库首次静音建基线 |
| 默认分支 Commit | 基于提交 SHA 增量识别，保留旧提交去重键 |
| Release | 默认含预发布（可关闭），不通知草稿 |
| Pull Request | 轮询检测新建、代码/描述和状态变化，每条保留 PR 链接；AI 开启时读取实际文件差异分析 |
| PR 评论与评审 | 代码行评论、批准、要求修改、评审评论、撤销评审；默认关闭 |
| CI 构建 | Actions 运行失败与随后恢复；默认关闭，不触发重跑 |
| Issue | 新建、评论、关闭/重开/标签/负责人等状态变化，排除 PR |
| 仓库元信息 | Star / Fork 数、默认分支、描述、未关闭 Issue 数等快照变化 |
| 按仓库规则 | 用 JSON 覆盖单个仓库的事件开关、只看指定分支、按标签过滤、是否含预发布 |
| 每日日报 | 把规则里指定的类型攒到设定时刻合并发送，其余类型照常即时推送 |
| 私聊通知 | 目标仅允许 `平台实例ID:FriendMessage:用户ID`，不向群聊主动推送 |
| AI 总结 | 每条公开动态附中文摘要，复用 AstrBot 文本模型；失败回退原始通知，重试复用摘要缓存 |
| 首次静音与重试 | SQLite 基线与通知队列在同一事务提交；每轮上限；失败退避；重复导入幂等 |
| 旧监控迁移 | Shell 插件的 `sent_notifications.json` 与 `failed_notifications.json`；过滤第三方仓库和群目标 |
| QQ 反馈 bug | 允许列表、管理员私聊、完整草稿预览、15 分钟内确认发布；支持提取最近群文本 |
| Issue 模板草稿 | 读取仓库 `.github/ISSUE_TEMPLATE`，后台和 QQ 均可按模板生成待确认的草稿 |
| 中文问题工作台 | 后台查看 Issue 和评论、创建问题、回复评论、关闭/重开；每次写入前预览确认 |
| 状态 / 配置 / 日志 | `/gh status`、`/gh config`、`/gh logs`，仅输出本插件脱敏信息 |
| KSU UI | 绿色实底状态卡、扁平分组、玻璃悬浮导航；浅色/深色/系统/AMOLED；手机与桌面布局 |

本插件专注 GitHub 动态监控、私聊推送与独立的 Issue 反馈/工作台入口，不修改 `mcp_server.json`，也不替换现有 `astrbot-mcp` / `github-mcp`。插件使用自身异步轮询，无需额外配置宿主 cron 或 AstrBot Open API Key。

## 安装与首次配置

1. 在 AstrBot 插件管理中上传本插件 ZIP，或将源码放入 `data/plugins/astrbot_plugin_github_bridge`，安装 `requirements.txt` 后重载。
2. 确认自己的 QQ 已加入 AstrBot 管理员名单。
3. 打开 **AstrBot Dashboard → 插件 → GitHub Bridge → 可视化视图 `dashboard`**。页面沿用 Dashboard 登录，无需额外端口、SSH 隧道、反向代理或独立口令。
4. 在管理页填写自己的 GitHub 用户名、Token、管理员私聊目标，再保存。这些字段默认全部留空。私聊格式例如 `qq-bot:FriendMessage:123456`，第一段必须是当前 AstrBot 平台实例 ID，并非适配器名称；用户名、Token 和目标未齐全时不能启用监控。旧版内置预设的升级清理见下方说明，自定义值保留。
5. 点击“测试连接”，确认账号与仓库可见范围；然后启用监控。默认每 120 秒检查一次，每轮最多发送 5 条，剩余通知保留在队列中。
6. 首轮只建立基线。新仓库或重新启用的事件类型也会静音建基线。后续新增事件才推送；已明确导入的旧失败项会正常重试。

Token 不预置；首次安装监控默认暂停。AstrBot 原生插件配置项仅包含 `monitor_enabled`（默认 `true`）：

- `monitor_enabled=false`：每次插件加载时将持久监控状态设为暂停；当前运行期间仍可通过管理页或 `/gh resume` 手动开启。
- `monitor_enabled=true`：保留管理页最后保存的启用状态。

其余监控参数（如轮询周期 `60–86400` 秒、每轮上限 `1–20` 条、分页上限 `1–100` 页、请求超时 `5–120` 秒、AI 总结超时 `3–60` 秒、日报时刻与仓库规则等）均在 Dashboard 管理页配置并持久化到 `settings.json`。检查进行中会拒绝同时改配置，请稍后重试。

### 后台中文问题工作台

在管理页底部打开 **“问题”**，选择自己的仓库即可查看问题列表、正文、标签和评论。可按待解决 / 已关闭 / 全部筛选，支持分页和本页关键词搜索；桌面显示仓库、列表和详情三栏，手机采用纵向布局。

**直接添加 Issue：** 点击“＋ 新建问题”，填写标题和正文 → “预览并核对” → “确认发布”。回复评论和关闭 / 重开也会先生成预览，确认后才请求 GitHub。无需先开启自动监控或配置 QQ 私聊目标，只需保存 GitHub 用户名和 Token。

**按仓库模板新建：** 仓库在 `.github/ISSUE_TEMPLATE` 配置了模板且已加入允许列表时，“新建问题”窗口会显示模板下拉框。先写标题和说明，选模板后点“套用模板”：标题带上模板前缀（如 `[Bug]: `），说明并入模板正文，必填项留出位置并列出仍需补充的字段。之后再走“预览并核对”。模板读取或套用失败不影响直接填写。

- 查看只需 Token 的 Metadata / Issues 读取权限；写入需 **Issues: Read and write**，且仓库已加入设置页的 **“问题写入允许列表”**（与 QQ 创建 Issue 使用同一个 `issue_repositories` 配置）。列表默认为空，因此初始为只读。
- 只支持配置账号名下、Token 可见且未被排除的仓库。已归档或未开启 Issues 的仓库不可写；Pull Request 不在本工作台范围内。
- 正文支持输入 Markdown，但当前详情和预览按安全纯文本显示，不渲染 HTML、不自动载入外部图片；标签只读。
- 每页查询最多 30 个 GitHub 条目并过滤 PR；仅搜索当前页。详情最多预览前 500 条评论（受 `max_pages` 限制），评论正文总量上限为 512 KiB；超限时保留完整评论并明确提示，提供 GitHub 原始讨论链接。
- 预览绑定当前 Dashboard 用户，10 分钟失效；确认一次即消费，重复点击、并发确认和网络失败都不会自动重放写请求。确认前后若 Token、账号或允许列表变化，预览失效。
- 预览会隐藏常见凭据，请核对展示出的实际标题和正文；确认后提交的就是该预览内容。失败提示可能表示响应未到达，请先到 GitHub 检查结果，再重新操作。
- 当前版本提供简化的中文 Issue 工作流，不含代码编辑、仓库设置、分支、Pull Request 合并或 Git 客户端操作。受限 iframe 可能无法打开新窗口，可展开“复制链接”在浏览器访问。

### 按仓库规则、构建与评审、日报

这几项都在管理页“设置”里配置，开关保存后立即生效；新开启的类型第一次检查只静音建立基线，不补发历史。

**按仓库规则。** 在“仓库规则”里填一段 JSON，键为 `owner/repo` 或本人的仓库名，每一项都可以省略：

```json
{
  "demo-app": {
    "events": ["commits", "issues", "actions", "pr_reviews"],
    "branches": ["dev"],
    "include_prerelease": false,
    "labels": ["bug"],
    "digest": ["commits", "metadata"]
  }
}
```

| 字段 | 作用 |
| --- | --- |
| `events` | 可填 `commits`、`releases`、`pull_requests`、`issues`、`metadata`、`actions`、`pr_reviews`。填写后**整体替换**该仓库的全局开关，没列出的类型不再监控 |
| `branches` | 只监控列出的分支（精确名称，最多 10 个），**默认分支不包含在内，需要一并列出**。提交游标按分支保存，同一提交出现在多个分支只通知一次；新加入的分支先静音建基线 |
| `include_prerelease` | 是否通知 Pre-release |
| `labels` | 只通知带其中任一标签的 PR 和 Issue 动态，留空不过滤 |
| `digest` | 这些类型不逐条推送，攒进日报；需要先开启“每日日报” |

保存时会检查 JSON 格式和字段取值，写错不会保存。规则里的分支不存在时，本轮提示并跳过它，不影响该仓库的其他采集。修改规则或关闭日报后，已暂存的日报事件转为普通待发通知。

**CI 构建。** 开关默认关闭，需要 Token 的 **Actions 读取权限**。新建的 Actions 运行失败（failure、timed_out、action_required、startup_failure）时通知；同一工作流在同一分支随后运行成功时补一条“已恢复”。同一次失败只通知一次，重跑后再次失败会重新通知。进行中的运行逐轮查询到结束；失败记录最多跟踪 10 条、7 天，超出的不再等待恢复通知。插件只读运行结果，不触发重跑，也不取消运行。

**PR 评论与评审。** 开关默认关闭，需要 Token 的 **Pull requests 读取权限**。通知批准、要求修改、评审评论、撤销评审和代码行评论。评审要逐个 PR 读取，因此每轮只看最近更新的 20 个打开的 PR，更新时间没变的 PR 不重复请求；打开的 PR 很多时可适当调大检查间隔。提交评审前未提交的草稿评审不通知，正式提交后才通知。

**每日日报。** 开关默认关闭。在规则里用 `digest` 列出进入日报的类型，例如 `"digest": ["commits", "metadata"]` 表示提交和仓库信息不再逐条推送，其余类型照常即时发送。到达“日报发送时刻”（0–23 时，默认 9）后的第一次检查发送一条“GitHub 日报 · 日期（N 条）”，每行是类型、仓库、标题和链接；时区偏移相对 UTC，北京时间填 8。每天最多汇总 500 条，其余并入下一次。发送失败的日报事件转为普通通知单独重试；`/gh status` 和管理页“推送”里的“日报待发”可查看数量。插件离线错过时刻时，当天恢复后的第一次检查补发。

### AI 更新总结

管理页的“AI 更新总结”提供以下选项：

- **附加 AI 总结**：默认开启。普通动态保留原文和链接，追加 1–2 句中文总结；PR 展示标题、2–4 句中文分析（最多 240 字）和链接，省去重复的长描述、SHA 和状态字段。PR 请求先只给模型发送链接，模型调用专用的 `read_target_pr` 只读工具获取该 PR 描述和实际文件差异，再生成总结；其他动态使用本条事件的标题、正文和链接。
- **总结模型 ID**：默认留空，使用推送目标私聊会话的当前文本模型（若该会话没有选择则沿用 AstrBot 默认模型）。也可填写 AstrBot 中的文本模型提供商 ID，使用较轻量的模型控制成本。
- **总结超时**：默认 15 秒，可设为 3–60 秒。模型不可用、返回空内容或超时，会继续推送原始内容。一次故障后暂停新摘要请求 60 秒，避免本轮通知全部等待超时；管理页会显示降级提示。
- **允许总结私有内容**：默认关闭。公开动态须同时具备入队时和当前仓库的公开标记才会调用模型；私有仓库、旧版队列、旧监控导入和可见性未知的内容默认仅发原文。确需总结时再显式开启，该内容会由所选模型服务处理。

PR 监控开关 `monitor_pull_requests` 默认开启，独立于 Issue 监控。升级首次加载和重新启用时静默建立基线，不补发历史 PR；后续按更新时间窗口检测当前变化。两次轮询之间的多次变更会合并为最终可见状态，不能逐条还原每次推送或状态往返。分页未覆盖上轮窗口时不推进快照，并显示检查错误，可提高 `max_pages` 后重试。

PR 总结需要所选模型支持工具调用。固定两轮请求、一次读取：首轮只有 PR 链接和单个无参数工具，目标绑定当前通知，模型不能切换仓库或 URL，也不会获得其他 AstrBot 工具；第二轮接收读取结果后生成总结。工具内部通过 GitHub API 读取**当前 PR 累计差异**，不把它当作本次推送增量。最多读取 20 个文件、每个 patch 1800 字符、上下文约 16000 字符；分页受 `max_pages` 和最多 3 页限制。截断、二进制或缺少 patch 会明确标记；模型未调用读取工具、完全没有可用 patch、读取失败、超时或 head/base SHA、描述、状态等版本信息已变化时跳过分析，仍发送描述和 PR 链接（隐藏 SHA 等技术字段）。差异只在内存中用于本次模型请求，不写入事件正文或数据库；两轮生成和读取共享总结超时。私有内容默认门禁继续生效，PR 请求前后还会重新核对当前仓库可见性。

摘要成功或失败均保存在 SQLite 独立表，不修改原始事件正文。发送失败后的重试和进程重启会复用已生成的摘要，避免重复花费；已失败的摘要在该通知重试时不重新生成。关闭 AI 总结后不会附带缓存摘要。摘要是 AI 生成内容，请结合原始动态判断。

同一轮队列会为每条动态分别生成或读取摘要，然后按顺序合并成一条或多条 QQ 私聊，动态之间以分隔线区分；每轮上限仍按事件数计算。单条消息最多 3500 字符，组装超限时自动拆成多条；超长单条动态也会分片，保留摘要、正文和原始链接。仓库元信息通知由本地根据具体字段生成摘要；未关闭议题计数是 GitHub 原始统计，可能包含 PR，摘要不会据此声称新增了相同数量的 Issue。只有某条动态的全部分片成功后才记为已送达；部分发送成功、超时或取消会标记“送达状态未知”并等待人工核对，避免自动重发造成重复。

例如两条 PR 会合并为一条消息（以下内容为格式示例）：

```text
[GitHub · PR 更新]
owner/repo
更新代码 PR #7 修复导入校验

AI 总结：导入函数新增空值分支，输入为空时返回空列表；仅分析可见的累计差异。
https://github.com/owner/repo/pull/7

──────────

[GitHub · PR 更新]
owner/repo
新建 PR #8 调整配置读取

AI 总结：配置读取补充默认值处理，未提供字段时采用默认配置；未执行测试。
https://github.com/owner/repo/pull/8
```

### 从 1.0.0 / 1.0.1 升级：清理旧内置预设

1.0.2 首次加载时会检查旧 `settings.json`。只有字段值与旧版内置用户名、Issue 允许列表或私聊目标**完全一致**时才清空；自行修改过的值、Token、排除列表、检查间隔和推送记录保持不变。发现需要清理的字段时先备份原配置，再暂停监控并保存清理结果；页面显示清理提示。

备份位于同一数据目录，文件名为 `settings.before-preset-cleanup.<随机后缀>.json`，Linux 权限为 `0600`。它可能含原有 Token，请与配置文件同等保管，不会放进安装包。备份失败会终止清理，原配置不改写。

清理完成后，填写自己的用户名、私聊目标，按需配置 Issue 允许列表并保存，检查接收人无误后手动恢复监控。该迁移只执行一次；即使某个旧值确实是自己的配置，也需在升级后重新明确填写，之后不会被再次清空。

### GitHub Token

推荐 GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens：

- Resource owner 选择本人；Repository access 选择 **All repositories** 才能自动覆盖新建私有仓库。选择仓库子集时，插件只能监控获授权部分。
- 仅监控：**Metadata: Read-only、Contents: Read-only、Issues: Read-only、Pull requests: Read-only**。启用“PR 更新”或“PR 评论与评审”时请为已有 Token 补充 Pull requests 读取权限；启用“CI 构建”时补充 **Actions: Read-only**；读取 Issue 模板需要 Contents 读取权限（已有）。不使用对应功能可关闭开关。
- 需要 QQ 建 issue、回复评论或后台创建/评论/关闭重开：将 **Issues** 改为 **Read and write**。
- 不需要 Administration、Actions 写权限，也不需要修改代码权限；先在 GitHub 仓库设置中启用 Issues。
- 设置合理过期日期。使用 classic PAT 时，私有仓库通常需要 `repo`，权限更宽，优先使用 fine-grained Token。

可以把 Token 作为容器环境变量 `GITHUB_BRIDGE_TOKEN` 注入；环境变量优先于文件，启用这种方式时应在容器中修改/清除 Token 后重启。管理页留空保存会保留当前 Token，API 仅返回 `token_configured`，不会回显 Token。

凭据文件在 Linux 下写为 `0600`，独立数据目录同样限制为 `0700`。AstrBot / 宿主备份可能包含本插件数据；不要分享整个数据目录。管理页 API 由 Dashboard 的插件扩展路由统一鉴权，页面中的 bridge 调用不会直接接触 Token 或 Dashboard Cookie。

## QQ 命令

只有 **AstrBot 管理员私聊**可以使用；群聊和普通用户调用不会得到本插件回复。命令前缀跟随 AstrBot 的 `wake_prefix`（下面以 `/` 为例），也支持别名 `/github桥`。

| 命令 | 说明 |
| --- | --- |
| `/gh help`（或 `/gh 帮助`） | 查看命令帮助 |
| `/gh status` | 查看监控状态、仓库数、待推/日报待发队列及最近错误 |
| `/gh panel` | 查看 Dashboard 插件视图管理页入口说明 |
| `/gh check` | 立即触发一轮检查（需已启用监控） |
| `/gh pause` / `/gh resume` | 暂停或恢复监控 |
| `/gh retry` | 将失败通知重新排队等待发送 |
| `/gh config` | 查看本插件脱敏后的当前配置 |
| `/gh logs` | 查看最近 5 条失败记录与本轮检查错误 |
| `/gh baseline <仓库> 确认` | 暂停监控后重建单仓库基线（跳过未抓取历史，保留已入队通知） |
| `/gh issue <链接或 仓库#编号>` | 只读查看本人仓库的 Issue 摘要 |
| `/gh templates <仓库>` | 列出该仓库 `.github/ISSUE_TEMPLATE` 中的可用模板 |
| `/gh new <仓库> <模板> \| <标题> \| <补充说明>` | 按模板生成 Issue 草稿（需确认后才发布） |
| `/gh bug <仓库> \| <标题> \| <正文>` | 创建 Issue 草稿（需确认后才发布） |
| `/gh reply <链接或 仓库#编号> \| <评论内容>` | 生成 Issue 评论草稿（需确认后才发布） |
| `/gh fromgroup <群号> <仓库> \| <标题> \| <补充说明>` | 提取指定群最近 20 条群文本并生成 Issue 草稿 |
| `/gh confirm <草稿码>` | 确认并向 GitHub 发布对应草稿 |
| `/gh cancel <草稿码>` | 取消对应草稿 |

- Issue 允许列表默认留空，留空不允许创建 Issue。需要该功能时，显式填写自己的仓库，例如 `repo-name,project-*`；所有条目限定在配置用户名之下，列表不会自动补回。
- `issue` 接受 `https://github.com/owner/repo/issues/12`、从地址栏复制的 `github.com/owner/repo/issues/12`、`owner/repo#12` 和本人的 `repo#12`，只读查看不要求仓库在允许列表内；PR 编号会被拒绝。正文超过 800 字或带评论时只显示摘要和完整链接。
- `templates 仓库` 列出该仓库的 Issue 模板；`new 仓库 模板 | 标题 | 补充说明` 用模板名、文件名或去掉扩展名的文件名匹配唯一模板，生成草稿并提示仍需补充的必填项。私聊里模板正文超过 6000 字时提示改用管理页。
- `reply` 先读取 Issue 确认编号和标题，再生成评论草稿；回复需要该仓库在允许列表内，且 Token 有 Issues 写权限。
- `bug` / `fromgroup` / `new` / `reply` **只创建内存草稿**，不会立即写 GitHub；确认后才提交。重载插件或超过 15 分钟后草稿失效。确认码绑定创建它的私聊。
- 群历史仅在管理员明确调用时读取最近 20 条，提取文本，不包含发送者 QQ、昵称、图片 URL。会隐藏常见 Token/密码格式，但仍须人工核对预览中的个人信息和业务秘密。没有 OCR，图片内容请补充到正文。
- 网络超时可能发生在 GitHub 已受理之后。插件不会自动重放 issue 写入；请先检查目标仓库，避免重复创建。
- `/gh panel` 只返回 Dashboard 插件视图入口，不再生成口令。

## 从旧 GitHub 监控迁移

1. **先暂停旧插件及旧 cron 脚本**，保留旧数据文件，不删除。
2. 新插件保持暂停，在管理页设置正确的本人用户名与管理员私聊目标。
3. 到旧 `data/plugin_data/GitHub监控插件` 目录取出 `sent_notifications.json`、`failed_notifications.json`；在新管理页的迁移入口选择文件或粘贴 JSON。
4. 查看导入数量、失败通知排队数和跳过原因，再启用新插件，建立首次基线。
5. 对照管理员私聊和新面板记录确认；旧数据继续作为只读历史保留。

兼容格式根据 Shell `astrbot_plugin_github_monitor_shell` v1.6.1 公开源码核实（提交 `4bce6022266dc70a56d489423c57b72361048e5a`），兼容有/无分支的仓库键，分支名可含 `/`。文档中的原部署为 v1.5.0，若其文件结构不同，先保持暂停并检查导入结果。

旧插件可能对部分目标发送成功、部分目标失败，因此已发送记录不能用来丢弃失败项。新插件保留当前管理员私聊的明确失败记录，按 Commit SHA 去重；群目标和第三方仓库被跳过。导入只读 JSON，不读取服务端任意路径，不修改原文件。重复导入不会重复排队。

当前迁移入口默认导入已发送（`sent_notifications.json`）与失败（`failed_notifications.json`）两份文件。如果旧部署中仍有 `pending_forward_notifications.json` 的待转发项，可将其作为失败 JSON 导入（相同的 `repo_info/new_commits/targets` 结构），仅当前管理员私聊会被保留。旧 `repo_issues_state.json` 不导入，新机制直接静音建立新基线。

## 运行与边界

- GitHub 是轮询而非 webhook，延迟至少包含轮询周期和 API 响应时间。Star/Fork 是数量差异，轮询间发生又撤销、最终数量相同的变化无法识别，也不会提供每个 Star 的人员名单。
- GitHub API 的 `open_issues_count` 本身包含未关闭 PR，面板展示该原始统计值；Issue 动态推送单独排除 PR。
- 私有仓库和新仓库能否看见取决于 Token 授权。插件无法发现 GitHub 对 Token 完全隐藏的资源。
- 分页或提交历史无法完整确认时会保留旧游标并显示错误，不把截断的结果当完整结果推进。遇到体量很大的仓库可在管理页“高级连接设置”提高 `max_pages`（1–100，默认 20）；同时考虑 API 配额。发生强制推送或历史锚点删除后，可先 `/gh pause`，再 `/gh baseline owner/repo 确认`，最后 `/gh resume`；这会明确跳过尚未抓取的历史并静音重建基线，保留已入队通知。
- 失败发送指数退避，连续 8 次后等待手动重试。每轮重试也计入条数上限。修改目标后旧目标队列保留，不会误投到新账号；改回目标可继续处理。
- 构建失败、PR 评审和代码行评论都按“首次静音、之后只报新增”处理；两次轮询之间发生的多次变化可能只保留最终可见状态。评审只看最近更新的 20 个打开 PR、失败构建最多跟踪 10 条 7 天，超出范围的情况可能漏报，宁可少报也不重复报。
- 日报按 `digest_hour` 与 `digest_utc_offset` 计算当天时刻，使用服务器本地时钟的 UTC 时间；每天最多 500 条，攒得更多时其余并入下一天。日报只发标题和链接，不调用模型。
- Issue 模板只读取 `.github/ISSUE_TEMPLATE` 下的 Markdown 和 YAML 表单；单个 64 KiB、合计 128 KiB、最多 20 个，必须是 UTF-8。解析器只支持 Issue Forms 常用语法，锚点、别名、标签、跨行标量等写法会标记为“暂不可用”，不会被解释执行。模板里的 labels 和 assignees 不会自动应用，字段内容也不会交给模型编写。
- AstrBot `send_message=True` 表示适配器调用已成功返回，不是 QQ 客户端已读回执。如果进程恰在平台发送和本地记账之间退出，会把通知标为“送达状态未知”，等待管理员核对后手动重试，避免启动后直接重复发送。
- 本插件不会启停旧监控、修改 MCP 工具权限、重启 AstrBot、打开仓库 Issues 或创建真实验收 issue。运行这些外部操作前应在部署环境中明确决定。

## 数据位置

```text
AstrBot/data/plugin_data/astrbot_plugin_github_bridge/
  settings.json       # 监控配置与 Token，0600
  bridge.sqlite3      # 仓库快照、去重键、通知队列与轮询锁
```

备份数据库时暂停插件，或使用 SQLite 的备份接口；启用 WAL 时不要在运行中只复制主数据库文件。卸载插件不会由本插件删除数据。

## 本地开发 / 界面预览

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -t . -v
python -m ruff check .
python -m ruff format --check .
python tools/preview.py --port 8766
```

打开 `http://127.0.0.1:8766`。预览工具直接加载生产 `views/dashboard/`，放入与官方相同限制的 iframe，并模拟 `AstrBotPluginView` bridge；不再维护独立页面副本。页面标注演示，使用临时数据，不连接 GitHub、不发 QQ、不发布 issue。服务只监听本机，关闭后数据丢弃。生产安装包不包含 `tools/` 或 `tests/`。

测试使用标准库 unittest 与 aiohttp test utilities，无需运行 AstrBot。插件入口测试按已核实的 AstrBot 4.29.4 API 模拟宿主；实际生产 QQ / GitHub 联调仍须在配置好凭据与平台的 AstrBot 实例完成。

开发检查需要单独安装 `ruff`（不属于插件运行依赖）。用 Node.js 22.7+ 执行 `node --test tests/import_files.test.mjs` 可验证旧记录导入的文件读取和取消逻辑，无需安装前端依赖。可用 `python tools/preview.py --event-delay 12` 模拟通知响应乱序，验证快速筛选。

发布包生成：`python tools/package.py`。包中不包含 Token、数据库、测试临时目录或下载的需求文档。完整规范对照、修复项和验证范围见 [Wiki 审查记录](docs/WIKI_REVIEW.md)。

## 许可

AGPL-3.0-or-later，详见 [LICENSE](LICENSE)。界面参考 [SukiSU-Ultra](https://github.com/SukiSU-Ultra/SukiSU-Ultra) 的状态卡、徽章和悬浮导航设计重新实现，未复制上游 Compose / Miuix 源码。旧监控迁移格式参考 [Shell GitHub 监控插件](https://github.com/1592363624/astrbot_plugin_github_monitor_shell) 的公开数据结构，未移植其实现代码。

开发接口依据 [AstrBot 插件开发指南](https://docs.astrbot.app/dev/star/plugin-new.html)、[插件配置](https://docs.astrbot.app/dev/star/guides/plugin-config.html)、[插件可视化视图](https://docs.astrbot.app/dev/star/guides/plugin-pages.html) 和 [插件发布](https://docs.astrbot.app/dev/star/plugin-publish.html)，并用 `v4.29.4` 源码核对 API 签名。
