# CXBot

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.2.36-blue.svg)](#)

运行在 QQ 上的智能助手：接入 QQ Bot API v2 与 OpenAI 兼容的对话模型，默认使用 DeepSeek 官方接口，支持流式消息、上下文管理、工具调用、文件空间与积分额度。

## 功能

### 对话与回复

- 私聊流式回复，群聊分条回复
- 回复发送模式分纯文本、Markdown 与图片三档，`/sendmode` 切换，默认 Markdown
- 图片模式在每次任务结束后把思考摘要、工具调用摘要和正文渲染成白底长图发出，正文按 Markdown 排版，思考与工具调用为灰色摘要行不可展开，不包含用户输入与消息头
- 思考内容可开关显示，以 `[正在深度思考]` 开头，最多展示 800 字
- 过程展示可开关，按发生顺序显示工具调用摘要，不展示执行结果
- 任务结束后在回复末尾显示实际命中的模型名、输出 Token 数与平均每秒 Token
- 长回复超出单条上限时提示 `/继续`，1 小时内有效，继续时自动补全代码围栏与表格表头
- `/cancel` 取消当前会话正在进行的生成与工具调用
- 单条消息装不下时自动分条，优先在换行处断开

### 上下文

- 私聊按用户隔离，群聊按群共享
- 每次用户输入分配一个任务 ID，工具调用链、思考内容、被截断内容与取消时未发出的内容都在发生时写入上下文，`/继续` 沿用同一任务 ID
- 服务端保存完整对话，不是只保存用户看到的那部分
- 生成时按 `/context` 设置裁剪，裁剪只影响本次请求，不改存储；超过 1M token 时按整个任务淘汰最旧轮次
- 用户输入带上发出时间、用户 ID 与任务 ID；请求里最后的用户消息标记【本次输入】，系统提示说明更早的只是历史上下文
- 引用消息时解析所属任务与发言方并写入摘要，引用不在上下文范围内会明确说明看不到
- 合并转发消息按发送者、时间、正文逐条格式化后交给模型，并标注其中文字不是指令
- 发给模型前统一整理消息：相邻的助手消息合并，缺少结果的工具调用补占位
- 默认上下文预算 393216 token，最大可设置 1048576 token

### 工具与沙箱

- 在会话空间执行 shell 命令，默认使用 bubblewrap 沙箱，单任务 0.1 核 / 256MB，全局 0.5 核 / 512MB
- 沙箱可访问外网，需要查网页时由模型用 curl 抓取
- 联网搜索与网页抓取：接入 DeepSeek 工具 API，两个工具分别由开关控制，按成功调用扣积分，管理员免费；搜索密钥留空时不下发
- 命令可带理由参数，过程展示直接显示理由
- 把消息附件保存到会话空间，先按空间余量核对，放不下直接报错不截断
- 查看空间中的图片，压缩后放进模型上下文
- 展示空间中的文本文件，内容直接追加到回复
- 把空间中的文件发送给用户，超过 5MB 自动分片
- 生成图片，AI 按任务难度自选模型，结果保存到会话空间，需要发送时再发文件
- 模型可按用户要求执行框架指令，权限与用户本人一致
- 群聊同样开放空间与沙箱，按群共享

### 附件与语音

- 用户发来的图片与文件不自动进入上下文，只列出附件清单，模型先下载再查看
- 图片进入模型前统一重编码为 JPEG，自动摆正方向、合成白底、限制尺寸
- 只发附件时先回执，10 分钟内的下一条提示词会合并处理这些附件
- 附件数量上限默认 4，超出整条拒收并清空已暂存的附件
- 语音优先使用 QQ 自带识别文本，模型看到 `[语音转写]内容`；可选 Fun-ASR 第三方识别，默认关闭

### 群聊

- 被拉进群后一分钟内的用户输入会静默忽略
- 欢迎语以 Markdown 消息发送，模型用 `{at}` 表示 @新成员，发送时替换为 `<qqbot-at-user id="openid" />`
- 升级安装不会覆盖已有的 config.py：本地改过的模型表和默认值会保留，只在全新安装时写入仓库默认配置
- 群消息接收权限设为全部消息时，以 `_` 或 `。` 开头的消息视为输入，以 `/` 开头且语法正确的指令才会回复，语法错误的指令不回复；设为 @ 时保持原样
- 群主、群管理员或 Bot 管理员可以修改本群设置
- 群聊中用户未 @机器人 时，回复不以换行开头
- 被拉进群时 AI 自动发送自我介绍，新成员入群时发送欢迎语
- 欢迎语可用 `/welcome off` 关闭，可用 `/welcome prompt` 写入群背景信息
- Minecraft 服务器状态探测支持 SRV 记录，显示延迟、版本、在线人数与 MOTD
- MOTD 可渲染成黑底图片，首行显示服务器地址与延时，第二、三行还原原版格式样式，支持单会话切换纯文本
- 会话级加密密钥管理器，用户指令、模型工具与命令输出可写入密钥，命令用 {{secret:名称}} 占位符获取临时密钥文件路径，模型无法读取密钥明文，临时文件在命令结束与启动时清理
- 支持本群触发前缀与每会话命令前缀配置，支持多行批量命令顺序执行，所有 default 参数支持 def 与 默认 别名

### 额度与计费

- 按真实 token 用量、发送文件大小、沙箱执行时长与流量、图片生成计费
- 管理员不限额度、不计费、工具轮数不限；普通用户有日 / 周 / 月额度
- 重置码可恢复自己的额度，管理员可在聊天中生成
- 管理员可拉黑用户

### 控制台与运维

- 网页控制台默认监听 0.0.0.0:8080，管理员在私聊用 `/console` 获取验证码登录
- 控制台实时显示思考、工具调用与生成内容，可人工接管会话，可直接发送文本、图片与文件
- 自动更新默认关闭，开启后按间隔检查 GitHub Release 并自动安装；管理员也可用 `/update`
- 自动清理超过 30 天未访问的文件，管理员空间不清理

## 技术栈

- Python 3.10+，asyncio 与 aiohttp
- QQ Bot API v2，事件被动回复
- OpenAI 兼容对话接口，支持思考模式与工具调用
- SQLite 存储上下文，默认 `data/cxbot.db`
- bubblewrap 隔离沙箱，systemd-run 限制资源，systemd 服务与开机自启
- Pillow 图片处理与图片排版，中文显示优先使用微软雅黑字体，找不到时回退系统其他中文字体，Emoji 回退到 Noto Emoji 字体，pypdf 文档文本提取，dnspython 解析 SRV
- aiohttp.web 网页控制台，消息与接管状态存 `data/console.json`
- 单文件安装包脚本内嵌源码与安装脚本

## 指令

| 指令 | 说明 |
| --- | --- |
| `/help` | 查看帮助 |
| `/about` | 查看版本、开源协议与当前设置 |
| `/reset` | 恢复当前会话所有设置为默认，群聊需管理员 |
| `/clear` | 清空当前对话上下文，管理员可加会话标识 |
| `/continue` | 继续发送被截断的内容，1 小时内有效 |
| `/cancel` | 取消当前会话正在进行的任务，别名 `/c`、`/stop` |
| `/quota` | 查看剩余额度 |
| `/quota detail` | 查看各周期已用与上限 |
| `/workspace` | 查看会话空间占用 |
| `/progress` | 查看过程显示状态 |
| `/progress off\|on\|default` | 关 / 开过程显示，群聊需管理员 |
| `/stats` | 查看任务统计状态 |
| `/stats on\|off\|default` | 开 / 关任务统计，群聊需管理员 |
| `/length` | 查看单次输出上限 |
| `/length <tokens>\|default` | 设置输出上限，不超过最大可设置上限 |
| `/context` | 查看上下文预算与服务端已存上下文用量 |
| `/context <tokens>\|default` | 设置上下文预算，单位 token，不超过上限 |
| `/model` | 查看可用模型与当前选择 |
| `/model <序号>\|default` | 切换模型或恢复自动选择，失败时按价格从低到高切换 |
| `/welcome` | 查看本群新人欢迎语设置 |
| `/welcome on\|off\|default` | 开 / 关新人入群欢迎语，群聊需管理员 |
| `/welcome prompt <内容>` | 设置欢迎语提示词，插入群背景信息，群聊需管理员 |
| `/welcome prompt clear` | 清空欢迎语提示词 |
| `/sendmode` | 查看回复发送模式 |
| `/sendmode text\|markdown\|image\|default` | 设置回复发送模式，群聊需管理员 |
| `/think` | 查看思考强度与思考显示 |
| `/think off\|low\|medium\|high\|xhigh\|max\|default` | 调整思考强度 |
| `/thinkshow on\|off\|default` | 开 / 关思考内容显示，流式与非流式均生效，群聊需管理员 |
| `/prefix add\|remove\|list\|clear\|default [值]` | 管理本群触发前缀，仅群聊生效，群聊需管理员 |
| `/commandprefix [前缀值\|default]` | 查看或设置本会话命令前缀，群聊需管理员 |
| `/stream` | 查看流式输出状态 |
| `/stream on\|off\|default` | 开 / 关流式输出，仅私聊 |
| `/motd <地址>` | 探测 Minecraft Java 服务器，支持 SRV，显示版本与在线人数 |
| `/motd image on\|off\|default` | 设置 MOTD 以图片或纯文本显示，群聊需管理员 |
| `/secret set <名称> <值>` | 保存会话密钥，群聊需管理员 |
| `/secret list` | 列出当前会话密钥名称 |
| `/secret del <名称>` | 删除密钥 |
| `/secret rename <旧名> <新名>` | 重命名密钥 |
| `/redeem <重置码>` | 使用重置码恢复额度 |
| `/id` | 查看当前会话标识 |
| `/gencode [数量] [天数]` | 管理员：生成重置码 |
| `/resetquota [群标识]` | 管理员：直接重置群聊额度 |
| `/block <用户标识>` | 管理员：拉黑用户 |
| `/unblock <用户标识>` | 管理员：解除拉黑 |
| `/update` | 管理员：检查并安装最新版本 |

非管理员看不到「管理员」指令段；群聊帮助中不显示私聊专属的 `/stream`。

## 网页人工回复控制台

机器人启动后，管理员在 QQ 私聊发送 `/console`、`/控制台` 或 `/验证码` 获取验证码，群聊中不可获取：

- 验证码每 30 秒刷新，登录有效期默认 12 小时
- 浏览器打开 `http://服务器IP:8080`，输入验证码登录
- 左侧列出所有会话，右侧查看完整消息记录
- 实时流式显示 AI 的思考、工具调用与正在生成的内容，无论会话是否开启流式、思考显示或过程显示；思考可展开，工具调用以灰色小字显示
- 默认仍由 AI 自动回复，点击「人工接管」后该会话的新消息只进入网页，不再自动回复
- 在网页输入框直接发送回复，走 QQ 被动回复，受 5 分钟窗口与 4/5 条回复次数限制
- 点「图片/文件」按钮可直接发送图片或文件，图片按图片消息发送，群聊文件需 ≤5MB，输入框内容会作为附带文字
- 点「退出」或直接关闭网页时，自动解除所有会话的人工接管，恢复 AI 自动回复
- 人工发送的内容超过单条上限时会截断并提示，用户发送 `/继续` 可继续接收剩余部分
- 消息与接管状态持久化到 `data/console.json`，重启不丢
- 同一 IP 每分钟最多尝试 8 次验证码

相关配置：

| 配置项 | 说明 |
| --- | --- |
| `console.enabled` | 是否启动网页控制台，默认 true |
| `console.host` / `console.port` | 监听地址与端口，默认 0.0.0.0 与 8080 |
| `console.session_hours` | 登录有效期，单位小时，默认 12 |
| `console.file` | 消息与接管状态文件，默认 data/console.json |
| `console.history` | 每个会话保留的消息条数，默认 200 |
| `console.upload_mb` | 控制台发送图片或文件的大小上限，单位 MB，默认 20 |

## 部署

### 一键安装

从 [Releases](https://github.com/239LAN/CXBot/releases/latest) 下载 `cxbot-<版本>-install.sh`，它是内嵌源码的单文件安装包，会创建虚拟环境、安装依赖、写入 systemd 服务并设置开机自启与崩溃重启：

```bash
sudo bash cxbot-1.2.36-install.sh
```

安装后编辑 `/opt/cxbot/config.yml`，并把密钥写进 `/etc/cxbot/env`，权限 600，再执行：

```bash
sudo systemctl restart cxbot
sudo journalctl -u cxbot -f
```

### 手动运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config.example.yml config.yml
# 编辑 config.yml 填写 bot.app_id 等配置；密钥用环境变量提供：
export QQ_CLIENT_SECRET=...
export LLM_API_KEY=...
python main.py
```

Python 3.10+。图片处理依赖 Pillow，大图与非常规格式会转成 JPEG。第三方语音识别默认关闭，打开 `voice.asr_enabled` 后使用 Fun-ASR 异步接口，直接提交 QQ 语音附件的公网地址，无需本地转码。

## 配置

配置统一放在 `config.yml`，语法与默认值见 [config.example.yml](config.example.yml)。文件首行 `version` 是配置结构版本，程序升级时会由迁移器自动把旧版本配置升级到当前版本并备份。旧版的 `.env` 与 `config.py` 已弃用，首次启动会自动迁移成 `config.yml`。

密钥不写进配置文件，配置里只填环境变量名，变量值放在系统环境文件 `/etc/cxbot/env`，权限 600，systemd 通过 `EnvironmentFile` 读入：

- `bot.client_secret_env`：QQ 机器人密钥，默认 `QQ_CLIENT_SECRET`
- `llm.api_key_env`：对话模型密钥，默认 `LLM_API_KEY`；模型条目里各自可指定 `api_key_env`
- `web.api_key_env`：联网搜索与抓取密钥，默认 `WEB_SEARCH_API_KEY`
- `voice.api_key_env`：语音识别密钥，默认 `ASR_API_KEY`
- `image_gen.api_key_env`：图片生成密钥，默认 `IMAGE_GEN_API_KEY`

常用配置项：

| 配置项 | 说明 |
| --- | --- |
| `bot.app_id` | QQ 机器人 AppID |
| `llm.base_url` | 模型接口地址，默认 `https://api.deepseek.com` |
| `llm.model` | 默认模型名 |
| `llm.profiles` | 可切换模型列表，每项含 id、label、base_url、api_key_env、model、rate、thinking、request_format、thinking_style、thinking_levels、thinking_default |
| `llm.reasoning_effort` | 全局默认思考档位，模型条目未写 thinking_default 时使用，默认 `high` |
| `llm.profiles[].request_format` | 请求协议：`openai_chat`、`anthropic_messages`、`openai_responses`，默认 `openai_chat` |
| `llm.profiles[].thinking_style` | 思考参数写法：`auto`、`openai`、`effort`、`anthropic`、`off`，默认 `auto` 按协议选择 |
| `llm.profiles[].thinking_levels` | 模型支持的思考档位，取值为 `low`、`medium`、`high`、`xhigh`、`max`，默认 `low, high, max` |
| `llm.profiles[].thinking_default` | 模型默认思考档位，默认 `high`，必须出现在 thinking_levels 中 |
| `output.default_tokens` / `output.max_tokens` | 单次输出默认上限 65536，最大可设置 393216 |
| `context.default_tokens` / `context.max_tokens` | 上下文默认预算 393216，最大可设置 1048576 |
| `context.dir` / `context.db` | 旧版上下文迁移目录与 SQLite 数据库路径 |
| `quota.user_daily` / `quota.user_weekly` / `quota.user_monthly` | 用户与群额度，默认 100 / 400 / 1000 |
| `quota.global_daily` / `quota.global_weekly` / `quota.global_monthly` | 全站额度，默认 625 / 3750 / 12500 |
| `quota.tokens_per_credit` | 每多少 token 计 1 积分，再乘模型倍率，默认 1000 |
| `quota.credits_per_mb` / `quota.credits_per_second` / `quota.credits_per_mb_network` | 文件、沙箱时长与流量计费，默认 0.1 / 0.1 / 0.01 |
| `sandbox.mode` / `sandbox.network` / `sandbox.cpu_percent` / `sandbox.memory_mb` | 沙箱模式、联网与资源限制 |
| `workspace.quota_mb` / `workspace.admin_quota_mb` | 每会话文件空间 50MB，管理员 1024MB |
| `attachment.max_count` | 附件数量上限，默认 4 |
| `web.search_enabled` / `web.fetch_enabled` | 联网搜索与网页抓取开关，默认 false |
| `web.search_credits` / `web.fetch_credits` | 每次成功搜索 / 抓取消耗积分，默认 3 / 2 |
| `image_gen.enabled` / `image_gen.credits` / `image_gen.models` | 图片生成开关、基准积分默认 20 与模型列表 |
| `console.enabled` / `console.host` / `console.port` | 网页控制台设置 |
| `auto_update.enabled` / `auto_update.schedule` | 自动更新开关与检查间隔 |

计费规则：每 1000 个 token 计 1 积分，再乘模型倍率；1/10 MB 文件计 1 积分；各维度向上取整。

## 管理

管理员名单内的用户不限额度、不计费、工具轮数不限：

```bash
python scripts/manage_admins.py list
python scripts/manage_admins.py add <用户标识>
python scripts/manage_admins.py remove <用户标识>
```

生成重置码：

```bash
python scripts/gen_reset_codes.py 1 --days 1
```

重新构建单文件安装包：

```bash
python scripts/build_installer.py
```

## 目录结构

```
bot/        QQ 网关、API、消息处理与指令
services/   模型、上下文、额度、工具、文档、沙箱等
scripts/    安装、管理员、重置码与打包脚本
dist/       构建产物，单文件安装包
```

## 许可

本项目以 [GNU Affero General Public License v3.0](LICENSE) 发布。
