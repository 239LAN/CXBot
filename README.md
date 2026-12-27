# CXBot

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.2.10-blue.svg)](#)

运行在 QQ 上的智能助手：接入 QQ Bot API v2 与 OpenAI 兼容的对话模型，默认使用 DeepSeek 官方接口，支持流式消息、上下文管理、工具调用、文件空间与积分额度。

## 功能

### 对话与回复

- 私聊流式回复，群聊分条回复
- 回复以 QQ Markdown 渲染，发送失败自动回退纯文本，`/markdown off` 关闭渲染
- 思考内容可开关显示，以 `[正在深度思考]` 开头，最多展示 800 字
- 过程展示可开关，按发生顺序显示工具调用摘要，不展示执行结果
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
- Pillow 图片处理，pypdf 文档文本提取，dnspython 解析 SRV
- aiohttp.web 网页控制台，消息与接管状态存 `data/console.json`
- 单文件安装包脚本内嵌源码与安装脚本

## 指令

| 指令 | 说明 |
| --- | --- |
| `/help` | 查看帮助 |
| `/about` | 查看版本、开源协议与当前设置 |
| `/reset` | 清空当前对话上下文，管理员可加会话标识 |
| `/continue` | 继续发送被截断的内容，1 小时内有效 |
| `/cancel` | 取消当前会话正在进行的任务，别名 `/c`、`/stop` |
| `/quota` | 查看剩余额度 |
| `/quota detail` | 查看各周期已用与上限 |
| `/workspace` | 查看会话空间占用 |
| `/progress` | 查看过程显示状态 |
| `/progress off\|on\|default` | 关 / 开过程显示，群聊需管理员 |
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
| `/markdown` | 查看 Markdown 渲染状态 |
| `/markdown on\|off\|default` | 开 / 关 Markdown 渲染 |
| `/thinking` | 查看思考强度与思考显示 |
| `/thinking off\|low\|medium\|high\|max\|default` | 调整思考强度 |
| `/thinking show on\|off\|default` | 开 / 关思考内容显示，流式与非流式均生效，群聊需管理员 |
| `/stream` | 查看流式输出状态 |
| `/stream on\|off\|default` | 开 / 关流式输出，仅私聊 |
| `/motd <地址>` | 探测 Minecraft Java 服务器，支持 SRV，显示版本与在线人数 |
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
- 实时显示 AI 的思考、工具调用与正在生成的内容
- 默认仍由 AI 自动回复，点击「人工接管」后该会话的新消息只进入网页，不再自动回复
- 在网页输入框直接发送回复，走 QQ 被动回复，受 5 分钟窗口与 4/5 条回复次数限制
- 点「图片/文件」按钮可直接发送图片或文件，图片按图片消息发送，群聊文件需 ≤5MB，输入框内容会作为附带文字
- 点「退出」或直接关闭网页时，自动解除所有会话的人工接管，恢复 AI 自动回复
- 人工发送的内容超过单条上限时会截断并提示，用户发送 `/继续` 可继续接收剩余部分
- 消息与接管状态持久化到 `data/console.json`，重启不丢
- 同一 IP 每分钟最多尝试 8 次验证码

相关配置：

| 配置 | 说明 |
| --- | --- |
| `CONSOLE_ENABLED` | 是否启动网页控制台，默认 `on` |
| `CONSOLE_HOST` / `CONSOLE_PORT` | 监听地址与端口，默认 `0.0.0.0:8080` |
| `CONSOLE_SESSION_HOURS` | 登录有效期，单位小时，默认 12 |
| `CONSOLE_FILE` | 消息与接管状态文件，默认 `data/console.json` |
| `CONSOLE_HISTORY` | 每个会话保留的消息条数，默认 200 |
| `CONSOLE_UPLOAD_MB` | 控制台发送图片或文件的大小上限，单位 MB，默认 20 |

## 部署

### 一键安装

从 [Releases](https://github.com/239LAN/CXBot/releases/latest) 下载 `cxbot-<版本>-install.sh`，它是内嵌源码的单文件安装包，会创建虚拟环境、安装依赖、写入 systemd 服务并设置开机自启与崩溃重启：

```bash
sudo bash cxbot-1.2.10-install.sh
```

安装后编辑 `/opt/cxbot/.env` 填写配置，再执行：

```bash
sudo systemctl restart cxbot
sudo journalctl -u cxbot -f
```

### 手动运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env，至少填写 QQ_APP_ID、QQ_CLIENT_SECRET、LLM_API_KEY
python main.py
```

Python 3.10+。图片处理依赖 Pillow，大图与非常规格式会转成 JPEG。第三方语音识别默认关闭，设置 `ASR_ENABLED=on` 后使用 Fun-ASR 异步接口，直接提交 QQ 语音附件的公网地址，无需本地转码。

## 配置

配置集中在 `.env`，完整说明见 [.env.example](.env.example)。模型变量 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_THINKING`、`LLM_REASONING_EFFORT`、`LLM_TEMPERATURE`、`LLM_TOOL_MAX_TOKENS` 的旧名 `DEEPSEEK_*` 仍兼容，但启动时会打废弃告警。常用项：

| 变量 | 说明 |
| --- | --- |
| `QQ_APP_ID` / `QQ_CLIENT_SECRET` | QQ 机器人凭据 |
| `QQ_INTENTS` | 事件订阅位，默认 `50331648`，含群@消息与单聊消息和群成员事件；入群与新人欢迎需要群成员事件权限 |
| `GROUP_WELCOME_ENABLED` | 新人入群欢迎语默认开关，默认 `on`；群内可用 `/welcome off` 单独关闭 |
| `GROUP_WELCOME_PROMPT` | 欢迎语默认提示词，用于写入群背景信息，最多 500 字；群内可用 `/welcome prompt` 覆盖 |
| `LLM_API_KEY` | 对话模型 API 密钥，OpenAI 兼容接口 |
| `LLM_BASE_URL` | 模型接口地址，默认 `https://api.deepseek.com` |
| `LLM_PROFILE_ROWS` | 可切换模型列表，在 config.py 里维护，默认只有 DeepSeek-Flash 一个模型，倍率 1 |
| `LLM_MODEL` | 模型名，默认 `deepseek-flash` |
| `LLM_THINKING` | 默认是否开启思考模式 |
| `LLM_REASONING_EFFORT` | 默认思考强度，默认 `low` |
| `LLM_TEMPERATURE` | 采样温度，默认 0.8，思考模式下不生效 |
| `LLM_TOOL_MAX_TOKENS` | 工具调用时的输出上限，默认 4096 |
| `WEB_SEARCH_ENABLED` / `WEB_FETCH_ENABLED` | 联网搜索 / 网页抓取开关，默认关闭 |
| `WEB_SEARCH_API_KEY` | 联网搜索与抓取密钥，DeepSeek 官方 API 密钥；留空时两个工具不下发 |
| `WEB_SEARCH_BASE_URL` | 联网工具接口地址，默认 `https://api.deepseek.com` |
| `WEB_SEARCH_COUNT` | 搜索默认返回条数，1-20，默认 5 |
| `WEB_SEARCH_CREDITS` / `WEB_FETCH_CREDITS` | 每次成功搜索 / 抓取消耗的积分，默认 300 / 200，管理员免费 |
| `WEB_SEARCH_MAX_CHARS` / `WEB_FETCH_MAX_CHARS` | 返回给模型的字数上限，默认 4000 / 6000 |
| `WEB_TOOL_TIMEOUT` | 联网工具单次请求超时秒数，默认 20 |
| `ASR_ENABLED` | 是否启用第三方 Fun-ASR，默认关闭；开启后需配置 `ASR_API_KEY` |
| `ASR_BASE_URL` / `ASR_API_KEY` / `ASR_MODEL` | Fun-ASR 录音文件转写接口，`ASR_API_KEY` 留空时只使用 QQ 自带识别文本 |
| `USE_QQ_ASR_REFER` | 是否优先使用 QQ 语音参考文本，默认开启 |
| `VOICE_MAX_COUNT` / `VOICE_MAX_MB` | 每条消息最多处理的语音数量与单条大小上限 |
| `ATTACHMENT_MAX_COUNT` | 附件数量上限，图片与文件合计，不含语音，默认 4；单条消息与已暂存附件合计超限即整条拒收并清空已暂存附件 |
| `WORKSPACE_QUOTA_MB` | 每个会话的文件空间上限，私聊按用户、群聊按群，默认 50 |
| `WORKSPACE_ADMIN_QUOTA_MB` | 管理员文件空间上限，默认 1024，即 1GB |
| `SANDBOX_MODE` | `bwrap` 默认不可用时直接报错，`auto` 可退化为无隔离，`plain` 纯执行 |
| `SANDBOX_NETWORK` | 沙箱命令是否允许联网，默认开启；开启时安装脚本会拦截回环、内网、链路本地与云元数据地址，只放行公网 |
| `SANDBOX_CPU_PERCENT` | 单任务 CPU 上限，百分比，默认 10，即 0.1 核 |
| `SANDBOX_MEMORY_MB` | 单任务内存上限，默认 256 |
| `SANDBOX_TOTAL_CPU_PERCENT` | 全局 CPU 上限，默认 50，即 0.5 核 |
| `SANDBOX_TOTAL_MEMORY_MB` | 全局内存上限，默认 512 |
| `SANDBOX_MAX_PARALLEL` | 并发上限，默认 0 表示自动推导，运行中按并发数均分资源 |
| `WORKSPACE_CLEANUP_DAYS` | 未访问文件自动清理天数，默认 30 |
| `QUOTA_CREDITS_PER_SECOND` | 沙箱每秒积分，默认 100 |
| `QUOTA_CREDITS_PER_MB_NET` | 沙箱每 MB 流量积分，双向计费，默认 1 |
| `QUOTA_USER_DAILY/WEEKLY/MONTHLY` | 用户与群额度，默认 80000 / 320000 / 800000 |
| `QUOTA_GLOBAL_DAILY/WEEKLY/MONTHLY` | 全站额度，默认 500000 / 3000000 / 10000000 |
| `ADMIN_FILE` | 管理员名单文件，默认 `data/admins.json` |
| `BLOCK_FILE` | 黑名单文件，默认 `data/blocked.json` |
| `OUTPUT_DEFAULT_TOKENS` | 默认单次输出上限，单位 token，默认 65536，会话里可用 `/length` 调整 |
| `OUTPUT_MAX_TOKENS` | 单次输出最大可设置上限，默认 393216，也是 `/length` 的上限 |
| `CONTEXT_DEFAULT_TOKENS` | 默认上下文预算，单位 token，默认 393216，会话里可用 `/context` 调整 |
| `CONTEXT_MAX_TOKENS` | 上下文最大可设置上限，默认 1048576，也是 `/context` 的上限 |
| `CONTEXT_DB` | 上下文数据库路径，SQLite，默认 `data/cxbot.db` |
| `CONTEXT_DIR` | 旧版上下文 JSON 目录，默认 `data/contexts`，仅用于启动时迁移 |
| `AUTO_UPDATE_ENABLED` | 是否开启自动更新，默认 `off` |
| `AUTO_UPDATE_SCHEDULE` | 检查间隔，默认 `1h`；也可写 5 段 cron，如 `0 */6 * * *` |

计费规则：1 积分 = 1 输出 token = 4 输入 token = 1/10 MB 文件，各维度向上取整。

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
