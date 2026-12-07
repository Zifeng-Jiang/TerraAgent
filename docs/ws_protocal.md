# TerraAgent 上游对接协议（WebSocket + HTTP）

上游通过**一条 WebSocket** 与 TerraAgent 交互：发自然语言指令，流式收回思考、工具进度与最终答案。大文件用 HTTP 上传，结果文件用 HTTP 下载。

| 用途 | 地址 |
| --- | --- |
| WebSocket（指令 + 流式事件） | `ws://<host>:8765/?sender_id=<用户ID>` |
| 大文件上传 | `POST http://<host>:8765/api/sessions/<chat_id>/files` |
| 结果文件下载 | `GET http://<host>:8765/api/media/...` |

`<host>` 为服务地址，端口以实际部署为准（下文统一写 `8765`）。

---

## 1. 建立连接

```text
ws://<host>:8765/?sender_id=<用户ID>
```

- `sender_id`：**必填**，用户身份，绑定在连接上（之后发消息不用再带）。格式 `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`（字母或数字开头，仅含字母数字与 `_ . -`，≤128 字符）。
- 缺失或格式非法 → 握手失败（HTTP `400`，不建立连接）。
- 若该 `sender_id` 未被服务端授权 → 握手被拒（HTTP `403`，不建立连接）。

连接成功后，服务端主动推一帧 `ready`，附带一个默认会话 ID：

```json
{ "event": "ready", "chat_id": "<默认会话ID>", "sender_id": "<回显>" }
```

可直接用这个 `chat_id` 发消息，也可用 `new_chat` 另开会话。

> 建议始终使用**服务端返回**的 `chat_id`（`ready` / `new_chat` / `attach`），不要自造。

---

## 2. 上游能发的操作

每帧是带字符串 `type` 字段的 JSON 对象，共 3 种。

### `new_chat` —— 新建会话

```json
发: { "type": "new_chat" }
收: { "event": "attached", "chat_id": "<新会话ID>" }
```

### `attach` —— 切换到已有会话

用户从侧边栏点进某条历史对话、刷新页面后重连、或断线重连时，用 `attach` 把当前连接切到该 `chat_id`，之后在该会话里继续提问（与 ChatGPT 点历史会话再聊类似）。

```json
发: { "type": "attach", "chat_id": "<会话ID>" }
收: { "event": "attached", "chat_id": "<会话ID>" }
```

> attach 成功后，若该会话还有未完成的长任务或正在进行的回合，可能**紧接着**收到 `goal_state` / `goal_status:running`（用于恢复会话状态，不是新提问触发的）。

### `message` —— 发消息（核心）

```json
{
  "type": "message",
  "chat_id": "<会话ID>",
  "content": "帮我分析这张遥感影像的植被覆盖",
  "media": [
    { "data_url": "data:image/png;base64,iVBOR...", "name": "scene.png" },
    { "ref": "data/dem.tif", "name": "dem.tif" }
  ]
}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `type` | 是 | 固定 `"message"`。 |
| `chat_id` | 是 | 目标会话；首次发消息会自动 attach，无需先 `attach`。 |
| `content` | 是 | 文本；可为空字符串，但**空文本时必须带 `media`**。 |
| `media` | 否 | 附件数组，元素为内联 `data_url` 或已上传文件的 `ref`。 |

`media` 元素二选一：

- `data_url`：内联 base64，适合小图 / 短视频。
- `ref`：上传服务返回的会话内相对路径（如 `data/dem.tif`），适合大文件。
- `name` 可选。

**内联 `data_url` 限制**：单条最多 4 张图（每张 ≤8MB）+ 1 个视频（≤20MB）；图片仅 `png/jpeg/webp/gif`，视频仅 `mp4/webm/quicktime(mov)`，**不支持 SVG**；整帧 ≤ 约 36MB。GeoTIFF / SHP 等大文件请走上传服务后用 `ref`。

附件被拒时收到（连接不断开）：

```json
{ "event": "error", "detail": "image_rejected", "reason": "mime" }
```

`reason` 取值：`size`、`mime`、`too_many_images` / `too_many_videos`、`ref`（`ref` 不在会话 `data/` 下）、`malformed`、`decode`。

---

## 3. `message` 后的事件流

一次 `message` 会触发一轮处理：模型可能多次「思考 → 调工具」，最后流式产出答案。整体顺序如下（方括号项为可选，视任务而定）：

```mermaid
sequenceDiagram
    participant Client
    participant Agent as TerraAgent

    Client->>Agent: message
    Agent->>Client: goal_status running
    loop 每次"思考+调工具"迭代
        opt 有思考流
            Agent->>Client: reasoning_delta…
            Agent->>Client: reasoning_end
        end
        Agent->>Client: stream_end (空流, 无 delta)
        opt 注册了长任务
            Agent->>Client: goal_state active=true
        end
        Agent->>Client: message kind=progress (工具结果)
    end
    opt 有思考流
        Agent->>Client: reasoning_delta… → reasoning_end
    end
    Agent->>Client: delta… (最终答案流式)
    Agent->>Client: stream_end
    opt 长任务收尾
        Agent->>Client: goal_state active=false
    end
    Agent->>Client: turn_end
    Agent->>Client: goal_status idle
```

关键规则（前端按这些处理即可）：

- **每个工具迭代都会先发一个空 `stream_end`**（带 `stream_id`），其前没有任何 `delta`。这种空流直接忽略。
- 空流后紧跟一条 `message`（`kind:"progress"`、`text:""`），`tool_events` 是该迭代工具的**结束记录**（`phase:"end"`，失败为 `"error"`）；并行调用时一条 `progress` 可含多个工具。
- **只有最后一轮**才有正文 `delta`。最终答案 = 同一 `stream_id` 的 `delta.text` 顺序拼接，其后 `stream_end` → `turn_end` → `goal_status:idle`。
- **最终答案 `delta.text` 为 Markdown**，可含内联图片（如 ESNAD 报告图文混排）；网关会把会话内 `assets/`、`data/` 引用签名成 `/api/media/...` 后再下发。客户端须按 Markdown 渲染并拉取内联图，详见 §5。
- **思考流 `reasoning_delta`/`reasoning_end` 可有可无**：取决于部署的模型是否产出思考摘要，纯工具迭代也可能没有。把它单独渲染在「思考中」区域，**不要拼进最终答案**。
- **`goal_state`**：复杂任务模型会先登记一个长任务目标，此时单独推 `goal_state{active:true}`，任务收尾再推 `{active:false}`，可用作顶部任务条。它与 `goal_status`（running/idle 墙钟提示）是两类事件。

---

## 4. 大文件上传（HTTP → `ref`）

GeoTIFF / SHP 等大文件不要走内联 `data_url`，改用上传服务，拿到 `ref` 后在 `message.media` 里引用。

```text
POST http://<host>:8765/api/sessions/<chat_id>/files
Content-Type: multipart/form-data
X-TerraAgent-Sender-Id: <用户ID>
```

- 表单字段名用 `file` 或 `files`（可重复，一次传多份）。
- 身份：请求头 `X-TerraAgent-Sender-Id` 或查询参数 `?sender_id=`（与 WS 同一用户 ID）。
- `<chat_id>` 决定文件落到哪个会话，须与后续 `message` 的 `chat_id` 一致。

成功返回：

```json
{ "files": [ { "ref": "data/dem.tif", "name": "dem.tif" } ] }
```

随后在 `message` 里用该 `ref` 引用即可。

- **白名单扩展名**：`.tif/.tiff/.shp/.gpkg/.geojson/.kml/.kmz/.zip/.nc/.hdf/.h5/.jp2/.vrt/.las/.laz`。
- **单文件上限**：5 GB。
- 失败返回 `{ "error": "...", "reason": "..." }`，`reason`：`identity`（身份缺失/非法，含非法 `chat_id`）、`extension`（无扩展名/不在白名单）、`size`（超限，HTTP 413）、`empty`、`missing_files`、`write`、`internal`。

---

## 5. 取结果文件

结果文件有两种下发路径，**不要混用**：

### 5.1 `message` 事件的 `media_urls`（主动附件）

当 `message` 事件带 `media_urls` 时，里面是结果文件的下载地址：

```json
{ "event": "message", "chat_id": "...", "text": "已生成结果",
  "media_urls": [ { "url": "/api/media/<...>", "name": "result.png" } ] }
```

`url` 是相对路径，拼到 `http://<host>:8765` 后用 `GET` 取（URL 自带签名，无需额外鉴权）。

> `media_urls` 仅当模型**主动发送附件**（如 `message` 工具带 `media`）时才出现。若模型只是在沙箱里生成了文件而没主动发送（如 §7 示例），则不会有下载地址——`tool_events` 里的 `files` 是服务端内部路径，**不能直接下载**。

### 5.2 最终答案 `delta.text` 中的内联 Markdown 图片

报告、图文混排等场景下，图片嵌在**流式最终答案**的 Markdown 正文里，而不是单独的 `media_urls`：

```markdown
![image](/api/media/<sig>/<payload>)
```

规则：

- 最终答案 = 同一 `stream_id` 的 `delta.text` 顺序拼接；内容为 **Markdown**，可含内联 `![alt](/api/media/...)`。
- 网关在下发前会把会话内相对路径（如 `assets/license_…_img1.png`、`data/…`）**签名改写**为 `/api/media/<sig>/<payload>`；上游收到的 `delta.text` 里已是签名 URL，**不要**再自行拼接裸 `assets/` 路径。
- 客户端须**渲染 Markdown**（含内联图），对相对路径 `GET http://<host>:8765` + `url` 取图（与 §5.1 相同，URL 自带签名）。
- 这与 §5.1 的 `message.media_urls` 是两条独立路径：正文走 `delta` 内联引用，工具/主动附件走 `media_urls`。

---

## 6. 会收到的事件

下行事件都带 `chat_id`（唯一例外 `runtime_model_updated` 为连接级广播，无 `chat_id`）。

| event | 关键字段 | 含义 |
| --- | --- | --- |
| `ready` | `chat_id`, `sender_id` | 连接建立，给一个默认会话。 |
| `attached` | `chat_id` | `new_chat` / `attach` 成功。 |
| `goal_status` | `status`(`running`/`idle`), `started_at?` | 本轮开始 / 结束（墙钟提示）。`started_at` 仅 `running` 时带（秒级时间戳）。 |
| `reasoning_delta` | `text` | 思考摘要流式片段，渲染在「思考中」区域。**不要混入最终答案**。 |
| `reasoning_end` | — | 当前思考流结束。 |
| `delta` | `text`, `stream_id` | 正文流式片段（**Markdown**，可含内联 `![…](/api/media/…)`）；最终答案 = 同一 `stream_id` 的 `text` 顺序拼接。见 §5.2。 |
| `stream_end` | `stream_id` | 一段文本流结束；工具迭代的空流（无前置 `delta`）直接忽略。 |
| `message` | `text`, `kind?`, `tool_events?`, `media_urls?` | 工具进度（`kind:"progress"`）或模型主动发送的附件消息。**正文不走这里**。 |
| `goal_state` | `goal_state`(`{active, ui_summary?, objective?}`) | 长任务目标快照。`active:true` 时带摘要/目标，可作顶部任务条；`active:false` 收起。 |
| `turn_end` | `latency_ms?`, `goal_state?`, `stop_reason?` | 整轮结束。 |
| `error` | `detail`, `reason?` | 上行校验失败（连接保持）。`detail` 见下。 |

`error.detail` 常见值：`invalid chat_id`、`missing content`、`image_rejected`（带 `reason`，见 §2）、`unknown type: '…'`。

`goal_state` 示例：

```json
{ "event": "goal_state", "chat_id": "...", "goal_state": {
  "active": true,
  "ui_summary": "LOC_260020 License14447510 202603：统计车辆与建筑数量",
  "objective": "在矿区数据中定位 LOC_260020/License14447510 的 202603 影像，分别用车辆/建筑模型统计数量…"
} }
```

`active:false` 时仅 `{ "active": false }`。

### `message` 的 `kind` 与 `tool_events`

| `kind` | 含义 |
| --- | --- |
| `progress` | 一次工具迭代结束；`text:""`，`tool_events[].phase` 为 `end`（失败为 `error`），并行调用时含多条。 |
| （无） | 模型主动发送的附件消息（可带 `media_urls`），**不是**最终正文。 |

`tool_events[]` 字段：`version`、`phase`(`end`/`error`)、`call_id`、`name`、`arguments`、`result`、`error`、`files`、`embeds`。
`files` 是服务端内部路径，不可直接下载（可下载地址只在 `media_urls`）；`phase:"error"` 表示该工具失败但**回合继续**，不要据此中断前端流程。

常见 `name`：

- `list_dir` / `glob` / `grep` —— 只读探索数据集（`result` 为文本）。
- `exec_python` —— 沙箱执行脚本、读写影像、产出文件（`result` 为 JSON：`output`/`exit_code`/`timed_out`）。
- `exec_shell` —— 沙箱命令（引用会话目录外路径会被拒，`phase:"error"`）。
- `mcp_*` —— MCP 遥感工具（名称随部署而定）。
- `long_task` / `complete_goal` —— 登记 / 收尾长任务，触发 `goal_state`。
- `spawn` —— 创建并行 sub-agent（子 agent 内部工具不逐帧推送，完成后以新回合汇报）。

---

## 7. 真实示例（wscat 抓包）

新会话 `310ee3e1-f296-4928-9c1e-458dacbd76a2`，`sender_id=andy`，提问：在矿区数据里对 LOC_260020 下 License 14447510 的 202603 影像统计车辆与建筑数量。本例带思考流、带长任务 `goal_state`，无 `media_urls`。

为可读性，长 `reasoning_delta`（逐 token，可达上百帧）与长 `result` 用 `…` 省略，**帧序与实包一致**。`stream_id` 前缀统一为 `websocket:310ee3e1-…:1780628264174148421`，下文只写后缀 `:N`。

### 7.1 连接与上行

```text
wscat -c "ws://<host>:8765/?sender_id=andy"
```

```json
< {"event":"ready","chat_id":"310ee3e1-f296-4928-9c1e-458dacbd76a2","sender_id":"andy"}
> {"type":"message","chat_id":"310ee3e1-f296-4928-9c1e-458dacbd76a2","content":"你去矿区数据里面看一下LOC260020下面的License14447510在202603这个时间的图，用车辆识别模型识别一下有几辆车，用建筑识别模型识别一下有几个建筑？"}
```

### 7.2 下行事件（按到达顺序）

```jsonc
// 本轮开始
< {"event":"goal_status","chat_id":"310ee3e1-…","status":"running","started_at":1780628264.2761986}

// :0  reasoning → 空 stream_end → 登记长任务（goal_state + progress）
< {"event":"reasoning_delta","chat_id":"310ee3e1-…","text":"**Planning data processing**\n\nI'm"}
< {"event":"reasoning_delta","chat_id":"310ee3e1-…","text":" working"}
// …（共 95 帧 reasoning_delta）…
< {"event":"reasoning_end","chat_id":"310ee3e1-…"}
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:0"}
< {"event":"goal_state","chat_id":"310ee3e1-…","goal_state":{
    "active":true,
    "ui_summary":"LOC_260020 License14447510 202603：统计车辆与建筑数量",
    "objective":"在矿区数据中定位 LOC_260020/License14447510 的 202603 影像，分别用车辆/建筑模型统计数量…"}}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"end","name":"long_task",
    "arguments":{"goal":"…","ui_summary":"LOC_260020 License14447510 202603：统计车辆与建筑数量"},
    "result":"Goal recorded. Keep working toward the objective…","error":null,"files":[],"embeds":[]}]}

// :1  无 reasoning → list_dir 看顶层
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:1"}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"end","name":"list_dir",
    "arguments":{"path":"/workspace/public/datasets/mining","recursive":false,"depth":2,"max_entries":200},
    "result":"ESNAD/","error":null,"files":[],"embeds":[]}]}

// :2  reasoning → glob 定位 LOC_260020
< {"event":"reasoning_delta","chat_id":"310ee3e1-…","text":"**Searching for datasets**…"}
// …（共 82 帧 reasoning_delta）…
< {"event":"reasoning_end","chat_id":"310ee3e1-…"}
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:2"}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"end","name":"glob",
    "arguments":{"pattern":"**/LOC_260020/**","path":"/workspace/public/datasets","max_entries":200},
    "result":"/workspace/public/datasets/mining/ESNAD/202603/LOC_260020/\n…/License_M03/\n…","error":null,"files":[],"embeds":[]}]}

// :3  无 reasoning → list_dir 递归（result 数百行，省略）
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:3"}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"end","name":"list_dir",
    "arguments":{"path":"/workspace/public/datasets/mining/ESNAD/202603/LOC_260020","recursive":true,"depth":4,"max_entries":1000},
    "result":"Illegal_Mining/\n…\nLOC_260020_annotated/车辆.shp\n…\nLOC_260020_VER02.tif\nLicense_M03/…","error":null,"files":[],"embeds":[]}]}

// :4  reasoning → glob *.tif 找影像
< {"event":"reasoning_delta","chat_id":"310ee3e1-…","text":"**Finding license data**…"}
// …（共 195 帧 reasoning_delta）…
< {"event":"reasoning_end","chat_id":"310ee3e1-…"}
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:4"}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"end","name":"glob",
    "arguments":{"pattern":"**/*.tif","path":"/workspace/public/datasets/mining/ESNAD/202603/LOC_260020","max_entries":200},
    "result":"/workspace/public/datasets/mining/ESNAD/202603/LOC_260020/LOC_260020_VER02.tif","error":null,"files":[],"embeds":[]}]}

// :5  reasoning → glob 按 License 号（无命中）
< {"event":"reasoning_delta","chat_id":"310ee3e1-…","text":"**Searching for license information**…"}
// …（共 102 帧 reasoning_delta）…
< {"event":"reasoning_end","chat_id":"310ee3e1-…"}
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:5"}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"end","name":"glob",
    "arguments":{"pattern":"**/*14447510*","path":"/workspace/public/datasets/mining","max_entries":200},
    "result":"No matches","error":null,"files":[],"embeds":[]}]}

// :6（reasoning）、:7（无 reasoning）：exec_python 读 Licenses_M03_*.xlsx，确认 License_Nu=14447510（省略，模式同 :8 的 progress）

// :8  无 reasoning → exec_shell 失败示例（命令引用会话目录外路径被安全策略拒绝）
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:8"}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"error","name":"exec_shell",
    "arguments":{"command":"python - <<'PY'\nimport geopandas…\nPY","timeout":180},
    "result":null,"error":"Error: Command blocked by safety guard (path outside working dir)…","files":[],"embeds":[]}]}

// :9（reasoning，读 License 面，省略）

// :10  reasoning → exec_python 按 License 面裁剪影像（产出 clip.tif）
< {"event":"reasoning_delta","chat_id":"310ee3e1-…","text":"**Switching to exec_python**…"}
// …（共 99 帧 reasoning_delta）…
< {"event":"reasoning_end","chat_id":"310ee3e1-…"}
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:10"}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"end","name":"exec_python",
    "arguments":{"code":"…rasterio.mask 按 License 多边形裁剪 LOC_260020_VER02.tif…"},
    "result":"{\"output\": \"wrote …/data/LOC_260020_License14447510_202603_clip.tif …\", \"exit_code\": 0, \"timed_out\": false}",
    "error":null,"files":["/workspace/sessions/310ee3e1-…/data/LOC_260020_License14447510_202603_clip.tif"],"embeds":[]}]}

// :11  无 reasoning → 两个 MCP 模型并行（一条 progress 含两个 tool_events）
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:11"}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[
    {"version":1,"phase":"end","name":"mcp_rsmodel_detect_vehicle",
      "arguments":{"tiff_path":"…/data/LOC_260020_License14447510_202603_clip.tif"},
      "result":"{ \"loc_id\": \"LOC_260020\", \"vehicle_shapefile\": {…} }","error":null,"files":[],"embeds":[]},
    {"version":1,"phase":"end","name":"mcp_rsmodel_detect_building",
      "arguments":{"tiff_path":"…/data/LOC_260020_License14447510_202603_clip.tif"},
      "result":"{ \"loc_id\": \"LOC_260020\", \"building_shapefile\": {…} }","error":null,"files":[],"embeds":[]}
  ]}

// :12  无 reasoning → exec_python 空间统计（15 车 / 2 建筑，导出 GeoJSON）
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:12"}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"end","name":"exec_python",
    "arguments":{"code":"…车辆/房屋 与 License 面 within 统计 + 导出 GeoJSON…"},
    "result":"{\"output\": \"Vehicle … in license: 15\\nBuilding … in license: 2\\n…\", \"exit_code\": 0, \"timed_out\": false}",
    "error":null,"files":["…/assets/vehicles_in_license14447510_202603.geojson","…/assets/buildings_in_license14447510_202603.geojson"],"embeds":[]}]}

// :13～:15（均无 reasoning）：exec_python UTM 复核、可视化叠加（matplotlib 缺失→改 PIL 生成 overlay.png），模式同上，省略

// :16  无 reasoning → complete_goal → goal_state(active:false)
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:16"}
< {"event":"goal_state","chat_id":"310ee3e1-…","goal_state":{"active":false}}
< {"event":"message","chat_id":"310ee3e1-…","text":"","kind":"progress",
  "tool_events":[{"version":1,"phase":"end","name":"complete_goal",
    "arguments":{"recap":"已裁剪到 License14447510 范围，车辆 15 辆、建筑 2 个…"},
    "result":"Goal marked complete …","error":null,"files":[],"embeds":[]}]}

// :17  无 reasoning → 最终答案（唯一带 delta 的流）
< {"event":"delta","chat_id":"310ee3e1-…","text":"我在矿区数据里找到 **202603/LOC_260020**…","stream_id":"…:17"}
// …（共 66 帧 delta，拼成最终中文正文：车辆 15、建筑 2，并列出产物路径）…
< {"event":"stream_end","chat_id":"310ee3e1-…","stream_id":"…:17"}

// 整轮结束
< {"event":"turn_end","chat_id":"310ee3e1-…","latency_ms":317355,"goal_state":{"active":false},"stop_reason":"completed"}
< {"event":"goal_status","chat_id":"310ee3e1-…","status":"idle"}
```

> 上面是**真实抓包**，`stream_id` 后缀（`:0`～`:17`）与到达顺序均为实包原值；仅省略了 `:6`/`:7`（读 xlsx）、`:9`（读 License 面）、`:13`～`:15`（UTM 复核 / 可视化）这些与 `:10`/`:12` 同模式的 `exec_python` 迭代，以及各 `reasoning_delta`/长 `result` 的中间帧。规律：
> - **每个工具迭代** = `(可选 reasoning_delta…reasoning_end)` → **空 `stream_end`** → `(可选 goal_state)` → **`message kind:"progress"`**。三段里只有 `reasoning` 和 `goal_state` 可选，空 `stream_end` 和 `progress` **每轮必有**。
> - `reasoning` 本例 **7/18** 轮出现（`:0`/`:2`/`:4`/`:5`/`:6`/`:9`/`:10`），其余 11 轮直接 `stream_end`。
> - `goal_state` 仅 `long_task`（`:0`）和 `complete_goal`（`:16`）两轮插在 `stream_end` 与 `progress` 之间。
> - **只有最后一轮 `:17`** 有正文 `delta`（且本例 `:17` 前无 reasoning），其后直接 `turn_end`、不再有 `progress`。

### 7.3 前端渲染建议

- `reasoning_delta` 累加到「思考中」区域，`reasoning_end` 收起；**与正文气泡分离**，不要混入答案。
- 工具迭代前的空 `stream_end`（无配对 `delta`）直接忽略。
- `message` + `kind:"progress"`：渲染工具卡片为「已完成」，展示 `name` / `arguments` / `result`（失败时 `phase:"error"` + `error`）；一条 `progress` 可能含多个工具。
- `goal_state`：`active:true` 时用 `ui_summary` 渲染顶部任务条，`active:false` 时收起。
- `delta` + `stream_end`：最终答案气泡流式累加（只有最后一轮出现）；**按 Markdown 渲染**，内联 `![…](/api/media/…)` 用 `GET http://<host>:8765` + `url` 拉图（见 §5.2）。
- `message` 带 `media_urls`：渲染下载/预览（`GET http://<host>:8765` + `url`）。
