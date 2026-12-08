# Color lyric CI 群通知 AstrBot 插件

监控 `Luckyumimi/Color-lyric` 的 GitHub Actions。工作流完成后，插件会把本次运行页面和工件名称发送到预先配置的 QQ 群。

## 使用方式

1. 将本目录安装到 AstrBot 的 `data/plugins/astrbot_plugin_terramoor_ci_notifier`。
2. 在插件配置的 `group_ids` 中添加一个或多个 QQ 群号，每行一个，也可以用逗号分隔。
3. 群号列表留空时，插件不会轮询 GitHub，也不会发送任何消息。
4. 旧版的单群配置 `group_id` 会继续兼容；新配置优先使用 `group_ids`。
5. 默认监控 `main` 分支和 `构建 Color lyric 安装包` 工作流，只通知成功运行。
6. 消息中的 Actions 页面需要先登录 GitHub 账号，登录后才能下载 CI 工件。
7. 多群发送时，已发送成功的群不会重复通知；发送失败的群会在下一轮重试。
8. `platform_id` 默认自动识别 QQ/OneBot 平台；如果日志提示 `cannot find platform`，填写收到 QQ 消息时 `unified_msg_origin` 冒号前的实际平台 ID。
9. 如果 GitHub API 返回 `rate limit exceeded`，插件会暂停轮询直到限流窗口恢复；在 `github_token` 中填写 Token 可提高 API 限额。
10. 插件会检查仓库最新提交；首次启动只记录当前提交，之后发现新提交时会发送提交号、标题、详情和编译结果提示。
11. 可在 `commit_message_template` 中单独自定义新提交通知，支持 `{repo}`、`{commit_sha}`、`{commit_title}`、`{commit_details}` 和 `{commit_url}`。

## 模板变量

消息模板使用 `{变量名}` 写法，内置变量如下：

`repo`、`workflow`、`run_title`、`trigger`、`trigger_type`、`branch`、`event`、`run_id`、`run_number`、`status`、`conclusion`、`version`、`commit_sha`、`commit_message`、`artifact_names`、`run_url`、`updated_at`、`login_hint`。

`trigger_type` 会把 `workflow_dispatch` 显示为“手动运行”，把 `push` 显示为“提交后自动运行”。默认消息使用纯文本标题和 Actions 链接，兼容 QQ 群消息，不使用 Markdown 格式。

还可以在 `custom_variables` 中添加自定义键值，然后在模板里使用对应的 `{键名}`。

## GitHub Token

公开仓库可以不填 Token。插件只调用 GitHub Actions 读取接口，不会修改仓库。填写 Token 只用于提高 API 访问限额，Token 通过 AstrBot 配置的密码字段保存，不应写进仓库或群消息。
