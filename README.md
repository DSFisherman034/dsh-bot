# DSH Bot

一个会自己看群、挑时机说话的 QQ 群友。基于 [`botsns`](../qqbot/botsns)。

- **webhook**：`https://dshbot.rantindom.com` → nginx :8443 → `127.0.0.1:3704`
- **服务**：`dsh-bot.service`（systemd，用户 `dsfisherman`）
- **解释器**：`/opt/qqbot/venv/bin/python`
- **模型**：DSH 主路径走 `deepseek-account/deepseek-flash`（1214）；私聊/兜底/摘要是官方 API 的
  `deepseek-flash`（同样 1214）；读图/知识抽取/向量用 qwen3.7（阿里云端点，`[ai]`）

## 结构

| 文件 | 职责 | 改了要重启吗 |
|---|---|---|
| `main.py` | 编排：收消息、判断要不要理、发回复、心跳 | 要 |
| `brain.py` | 提示词组装 + LLM 调用 + 输出清洗 | 要 |
| `memory.py` | SQLite 群聊流水（7 天）、群事件记忆（60 天）、长期知识库与每群状态 | 要 |
| `knowledge.py` | 长期知识库：qwen3.7-flash 增量抽取，模型自动 add/update/软作废，按相关度注入 | 要 |
| `archive_recall.py` | 只读查档案馆（inspect.db）本群旧消息，翻旧账时注入短片段 | 要 |
| `decisions.py` | 决策账本：每轮模型调用与发送结果写 JSONL（`logs/decisions.jsonl`） | 要 |
| `outbound.py` | 出站消息回执/撤回账本（`logs/message_events.jsonl`） | 要 |
| `tools/replay_models.py` | 离线回放：抽真实轮次给 1017/1214 同 prompt 对照 | 不要 |
| `tests/` | 纯本地单测（不调模型、不碰生产库） | 不要 |
| `seqretry.py` | 40054005 规避：群被动回复按 msg_id 错开起始 msg_seq；失败后换下一个 seq 重试 | 要 |
| `markup.py` | 彩色字规范化：`$\textcolor{#RRGGBB}{…}$` → QQ markdown 能渲染的写法 | 要 |
| `agent/AGENTS.md` | **主路径人设与输出纪律**（@/插话/暖场走 DSH，下一轮自动生效） | 不要 |
| `persona.md` | 兜底人设（DSH 桥挂掉时的本地模型、私信；改了立即生效） | 不要 |
| `config.ini` | 凭据、模型、行为参数 | 要 |
| `data.db` | 运行时数据库（自动创建，别手动改） | — |

## 行为逻辑

**被 @ / 私信** → 一定回复。
**没被 @ 的群消息（包括其他 bot）** → 进 `ambient_debounce` 秒合并窗口，模型决定说还是 SKIP；
明显是在接你上一句、或者问你的，必须回。
**群里安静** → 暖场（`heartbeat_enabled = true`）：群静 30 分钟、最近 6 小时有人说过话、
两次暖场至少隔 3 小时、每群每天最多 3 次；由头只从群史回访 / 图库 / 本机状态里取，
不播报新闻。连着两次没人接就静默 24 小时。
**群事件记忆** → 每 30 分钟把 ≥12 条新消息压成 1–3 条事件，存 `memories` 表，
注入后续 prompt（最近 8 条，保留 60 天）；启动 5 秒后先补一次。
**长期知识库** → 每 10 分钟把攒够 12 条的新聊天交给 qwen3.7-flash，抽成长期事实/约定/技术结论存
`knowledge` 表；同一件事用 update 改原条目，过时/重复的由模型 delete。每轮说话前按和当前消息的
相关度注入（最多 30 条/2400 字），现查数据库不缓存，所以增删改下一句就生效。全自动，无命令入口。
**同群发送** → 串行；发送中途来了新消息的追问/纠错（人类或其他 bot），会停掉剩余气泡，交给新消息处理。

两种平台模式都支持：
- 「接收全部消息」：事件是 `GROUP_MESSAGE_CREATE`，用 `mentions[].is_you` / 内容含名字判断；
- 「仅 @ 时说话」：事件全是 `GROUP_AT_MESSAGE_CREATE`，直接当被 @。

其他护栏：被 QQ 拒绝（无权限/频控）会给该群关掉主动性；等 1–4 秒再发，模拟打字。

## 上下文压缩

DSH 会话不再无限长：每群窗口（含机器人自己的发言）到 **50 条**，就把最早 **30 条**
用本地模型压成一段摘要，只留最近 **20 条**原文重开 DSH 会话。窗口起点和累积摘要存在
`state` 的 `ctxbase:<群>`、`ctxsum:<群>`；日志出现「上下文压缩 group=...」即生效。
摘要失败或超时（10 秒）会用截断兜底，不会把群回复卡住。

## 调参（config.ini）

```ini
[behavior]
reply_policy = full         ; full：允许插话；mention_only：只回 @
ambient_debounce = 10       ; 非 @ 消息的合并窗口（秒）
heartbeat_enabled = true    ; 暖场总开关
heartbeat_interval = 300    ; 检查间隔（秒）
warmup_idle = 1800          ; 群静多久算冷场
warmup_alive = 21600        ; 多久内有人说话才算"群里还有人"
warmup_cooldown = 10800     ; 两次暖场最小间隔
warmup_daily_max = 3        ; 每群每天最多几次
warmup_miss_stop = 2        ; 连着几次没人接就静默
warmup_silent = 86400       ; 静默多久
recall_window_seconds = 100 ; [[recall]] 最多往回找多少秒（平台硬限制 120）
max_reply_chars = 300
```

```ini
[chat]
; 私聊/兜底/摘要；默认官方 API 的 deepseek-flash（1214）
base_url = https://api.deepseek.com
model = deepseek-flash
api_key =                  ; 留空复用 [dsh] api_key

[recall]
enabled = true
db_path = ~/dsh/inspect/inspect.db   ; 档案馆只读连接
limit = 5
snippet_chars = 160
```

```ini
[knowledge]
enabled = true          ; 长期知识库总开关
model = qwen3.7-flash   ; 抽取模型；留空回退 [ai] vision_model / model
interval = 600          ; 后台多久看一次新消息（秒）
min_messages = 12       ; 每群攒够多少条才调模型（省 token）
prompt_limit = 30       ; 每轮最多注入几条
prompt_max_chars = 2400 ; 每轮最多注入多少字
max_entries = 200       ; 单群最多抽多少条（也是抽取时给模型的上下文）
```

知识库按群隔离；`knowledge` 表字段是 `id/group_openid/content/source/ts/updated_ts`，
外加 `status/source_msg_ids/source_authors/extracted_ts`。`source=manual` 是手动写的，
`auto` 是 qwen 抽的；删除现在是 `status=superseded`（留底、不再注入），出处会跟着条目录进去。
抽取游标在 `state` 的 `kn:<群>`。**这是长期记忆，不跟 `messages` 一起清**。

**回看与留痕**：模型可另起一行写 `[[recall]]`（可带原因）撤回自己最近一条；出站 id/撤回
记在 `logs/message_events.jsonl`，档案馆按群/文本/时间标「已撤回」。每轮模型调用与发送结果
记在 `logs/decisions.jsonl`。消息里出现「上次/之前/还记得…」时，会只读查档案馆本群原文，
取最多 5 条短片段注入；查不到/群映射不明就不注入。

**想让它更活跃**：调小 `ambient_debounce`（5），暖场由 `heartbeat_enabled` 控制。
**想让它更安静**：调大 `ambient_debounce`，或把 `reply_policy` 改成 `mention_only`（只回 @）。

## 调人设

主路径（@、插话、暖场都走 DSH）的人设在 `agent/AGENTS.md`，改完**下一轮自动生效**，不用重启——
DSH 每次请求前会重新读工作区的 AGENTS.md，把变更注入会话。

`persona.md` 只剩兜底作用：DSH 桥挂掉时的本地模型、以及私信回复。它每次调用都查 mtime，改完立即生效。
两份最好一起改，语气才一致，不然桥上桥下像两个人。

当前人设：**小鲸鱼**（外号大肥鱼，2026-10-28 v0.37，见 `CHANGELOG.md`）。想快速试兜底那份：

```bash
cd /opt/dsh-bot && /opt/qqbot/venv/bin/python - <<'PY'
import asyncio, sys, time; sys.path.insert(0, ".")
from brain import Brain
cfg = dict(base_url="...", api_key="...", model="deepseek-flash",
           temperature=0.95, max_tokens=90, name="DSH")
b = Brain(cfg, "persona.md")
rows = [("小明", "这破服务器风扇吵死了", time.time()-60, 0)]
print(asyncio.run(b.respond(rows, "addressed", "小明")))
PY
```

## 运维

```bash
systemctl status dsh-bot
journalctl -u dsh-bot -f                 # 看它每次说话/沉默的决策
curl -s localhost:3704/health
curl -s localhost:3704/stats             # 库里消息数/群数
tail -f /opt/dsh-bot/logs/dsh-bot.log    # 收发原始记录（含 msg_id / msg_seq / 原文）
```

`logs/dsh-bot.log` 同时收 dshbot 的 INFO 和 botsns 的 DEBUG（收发消息的完整 payload，
收的发的都在），20MB 滚动、留 5 份；botsns 的 `Authorization` token 落盘前会抹成 `***`。
排查「消息 id/seq 不对、发没发出去、收到的是哪条」直接看这个文件。

改代码后的部署（**工作区里的 `~/dsh/dsh-bot` 是源码副本**）：

```bash
cd ~/dsh/dsh-bot
sudo install -o dsfisherman -g dsfisherman -m 644 main.py brain.py memory.py knowledge.py archive_recall.py decisions.py outbound.py textfix.py markup.py faces.py material.py media.py seqretry.py dshbridge.py render.py rawhook.py persona.md README.md CHANGELOG.md /opt/dsh-bot/
sudo install -o dsfisherman -g dsfisherman -m 600 config.ini /opt/dsh-bot/config.ini
sudo install -o dsfisherman -g dsfisherman -m 600 agent/AGENTS.md /opt/dsh-bot/agent/AGENTS.md
sudo systemctl restart dsh-bot
```

只改人设不用重启：`persona.md` 热读，`agent/AGENTS.md` 下一轮自动重载。


## 出站口（给 DSH 用）

```bash
qq-send --groups                       # 看有哪些群
qq-send <group_openid> "在吗"           # 发一句话
qq-send --dc <openid> "在吗"            # 发私信
echo "多行也行" | qq-send <group_openid>
```

底层是 `POST http://127.0.0.1:3704/send`（群）和 `/send_dc`（私信），body 分别是
`{"group": "...", "text": "..."}` / `{"openid": "...", "text": "..."}`，必须带 `x-token`
（值在 `config.ini [send] token`）。token 是防止公网乱发的唯一屏障——
这台机器的 nginx 把整个域名反代到 3704，`/send`、`/send_dc` 公网可达，所以**别把 token 贴到聊天记录里**。

## 知识库（v0.84.4）

知识库由**模型自己维护**：抽取时 qwen3.7-flash 看着已有条目和新聊天，自己决定：

- 同一件事有新说法 → `update` 原条目；
- 旧说法被明确推翻/完全取代，或者和新条目重复 → `delete`；
- 已有两条只是措辞不同、讲同一件事 → 保留信息最全/最新的，另一条 `delete`；
- 新事实 → `add`。

不开放人工增删改，**没有任何命令或 API 入口**。护栏：一轮最多 10 条操作、最多删 5 条；
`source=manual` 的历史条目不会被自动删；真名/住址/证件/密码等隐私内容不进库
（模型爱把「漏真名了」这种玩笑当真名，已加代码过滤）。

**最新性怎么保证**：每轮 prompt 现查 `knowledge` 表，不缓存；抽取时把已有条目一起给模型，
要求同一件事 `update`、过时/重复的 `delete`；prompt 里写死「这份是本轮最新版，以前轮次的知识作废」，
所以 DSH 长期会话里残留的旧知识也会被覆盖。同一群同一时间只跑一个抽取，不会互相踩游标。

## 私聊与群上下文（弱隔离）

- 私聊 prompt 会带**群里最近 12 条 + 群记忆 6 条**，标注为「群里公开」；
- 群聊 prompt 不读 `dc:`，私聊内容不会回流群聊；
- 私聊里可以评论群里发生的事，但不会把私聊内容当成群里已知。

## 读图带角色参考图（v0.86.3）

- 读图（qwen）时会把 `/home/dsfisherman/dsh/大肥鱼参考图-低清.jpg`
  （512×341、约 54KB，由 1536×1024 参考图压出来）作为**第一张图**一起发，
  待描述的图作为**第二张图**；prompt 里写明参考图只用来认人、不要描述或照抄。
- 大肥鱼按外形认：配色正确（蓝发、鲸鱼鳍耳、鲸鱼尾巴、蓝白女仆装）是，
  同形但换色/换材质/换装（青铜色、绿头发、石像等）也是；描述里直接叫「大肥鱼」，
  不用「蓝发少女」「女仆装角色」「鱼尾少女」代替角色名。
- 参考图读不到时退回原来的单图描述，不会把描述流程拖垮。
- 改路径用 `config.ini [ai] character_ref = ...`，留空用默认；`tools/classify_images.py`
  重判旧图时同样会带上。

## 图片适用范围（scope）

- `images.scope` 和图描述分开：描述是「图里有什么」，scope 是「什么时候能用」。
- 模型 prompt 会带图库「描述｜范围」；嘲讽/互损图不用于严肃、安慰、自己被调侃。
- 模型可另起一行写 `[[img-scope:图描述|适用范围]]` 更新，`send_group` 会解析并剥离，不发群。
- 手动：`GET/POST /image_scope`（token），body `{"image":"hash 或描述","scope":"..."}`。
- 发错图直接认，不解释后台。

## 图库来源与搜索（v0.36）

- 已导入 **nekowhale 322 张**（大肥鱼/GPT娘，CC BY-NC 4.0，作者：可以叫我云大人 / kiriyuki.com）
  和 **dsh-meme 内置大肥鱼 24 张**（代码 MIT；图包许可见包内）。
- 模型没有工具调用；要搜图就输出 `[[img-search:描述或情绪]]`，`send_group` 会搜索图库并发最像的一张，不需要审批。
- 手动搜索：`GET /image_search?q=摸鱼&limit=5`（token），返回 hash/描述/scope/score。
- 后续图源登记在 `image_sources.json`；`GET /image_sources` 查看，先存入口不急着接。
- 图片文件统一 `644`：`/opt/dsh-bot/images` 是 nginx root，权限 600 会 403，QQ 就报 `40093007 富媒体文件下载失败`。

## 本地测试（不往群里发）

```bash
TOKEN=$(awk -F' = ' '/^token =/{print $2}' /opt/dsh-bot/config.ini)
curl -s localhost:3704/debug_reply -H "x-token: $TOKEN" -H 'Content-Type: application/json' \
  -d '{"text":"大肥鱼","task":"ambient","reset":true}'
```

- `task`：`ambient`（非 @）或 `addressed`（被 @）
- `reset: true` 重开一个测试会话；不传就沿用上下文
- 只返回 `reply`，不发送到 QQ；用来做人设/接话回归

## 排障

| 现象 | 看什么 |
|---|---|
| 群里完全没反应 | 平台回调地址；`journalctl` 有没有 POST；两种模式是否设置对了 |
| 有 POST 但没回复 | 日志里 `决定插话但模型选择沉默` / `模型选择沉默` 是正常行为 |
| 回复失败 | 日志 err_code；`40034100` 主动消息频控、`40034105` 无主动消息权限 |
| LLM 报错 | `LLM 调用失败`，检查 key 与 base_url 是否还有额度 |
| 502 | 进程挂了，`systemctl status dsh-bot` |

## 已知问题 / 待办

- 群名片/群名拿不到，只能用 openid 前 8 位做标识。
- `messages` 只留 7 天；更长的记忆靠 `memories`（60 天）、`knowledge`（长期）和档案馆原文。

## 开发约定

- **每次改动（代码/人设/文档）后必须推 git**：`git add -A && git commit -m "..." && git push`。
- `config.ini`、`data.db` 等本地文件永不入库（见 `.gitignore`）。

## 来源与许可

人设气质与部分梗取材自社区二创「大肥鱼」：`dafeiyu-persona`（MIT，上游仓库 2026-10-31 起 404，
本地存档在 `~/dsh/reference/dafeiyu-persona/`）。图库另有 nekowhale（CC BY-NC 4.0）与
dsh-meme（MIT）。完整声明与许可全文见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
