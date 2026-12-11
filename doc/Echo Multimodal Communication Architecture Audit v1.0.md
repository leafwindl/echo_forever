# Echo Multimodal Communication Architecture Audit v1.0

日期：2026-12-11
范围：`Echo-backend/`、`app/`、`harmony_app/`、`phone_agent/`、`desktop_node/`
性质：**只读架构审计**。未修改代码、未连接生产、未执行迁移。
方法：两个子 Agent 分别审计入站与出站链路，主 Agent 复核关键结论并汇总。

---

## 一、总体结论

| 能力 | 状态 | 一句话说明 |
| --- | --- | --- |
| 接收图片 | **PARTIALLY IMPLEMENTED** | 只有微信桌面桥一条路（base64），APP 完全不能 |
| 理解图片 | **PARTIALLY IMPLEMENTED** | 微信图片当轮 base64 直塞多模态模型；APP 无 |
| 发送图片 | **PARTIALLY IMPLEMENTED** | 微信只有「表情包转图片」和「B站截帧」两条业务旁路；APP 聊天不能显示图片 |
| 接收语音 | **PARTIALLY IMPLEMENTED** | 设备语音链路完整（腾讯 ASR）；微信/APP 语音消息不接收 |
| 理解语音 | **PARTIALLY IMPLEMENTED** | 只做 ASR 取文本，不理解语气/情绪；无原始音频留存 |
| 发送语音 | **PARTIALLY IMPLEMENTED** | TTS 已实现，但唯一消费者是设备语音；APP 无播放器、微信无语音消息通道 |
| 接收视频 | **NOT IMPLEMENTED** | 无任何视频二进制/URL 入站解析；B站链接只当普通文本 |
| 理解视频 | **NOT IMPLEMENTED** | 无抽帧、无字幕、无音频抽取、无视频模型 |
| 发送视频 | **NOT IMPLEMENTED** | 只能发「视频链接」（SourceReference 卡片/文本），不是视频文件 |
| 收发文件 | **NOT IMPLEMENTED** | 无通用文件上传、无解析库、无发送通道 |

**最核心的判断：Echo 目前真正端到端跑通的多模态只有两条——**

1. **微信图片 → 当轮进模型 → 过后即忘**（不落库、不进历史、不进事件流）；
2. **设备语音 → 腾讯 ASR → 文本 → TTS 音频回传设备**。

其余能力要么只有单侧（能理解不能存、能生成不能发），要么完全不存在。

**一个容易误判的点：**「媒体已存储 ≠ 模型已感知」是常见提醒，但这里更严重的是反过来——**「模型已感知 ≠ 媒体已存储」**。微信图片只活在当前请求里，下一轮模型只能看到一句「（微信）叶子 给你发来图片」。

---

## 二、平台能力矩阵

### 2.1 入站

| 平台 | 文本 | 图片 | 表情包 | 语音 | 视频 | 文件 |
| --- | --- | --- | --- | --- | --- | --- |
| APP（Flutter/鸿蒙） | 完整 | **不支持** | 完整 | **不支持** | 不支持 | 不支持 |
| 微信（桌面 bridge） | 完整 | **部分**（当轮进模型，不落库） | **不支持**（只能作 PNG 走 image） | 不支持 | 不支持 | 不支持 |
| 微信（手机 Agent OCR） | 完整（≤500 字） | 不支持 | 不支持 | 不支持 | 不支持 | 不支持 |
| 设备语音（ESP32/音箱） | 完整（ASR 文本） | 不支持 | 不支持 | **完整**（腾讯 ASR，原音频不留） | 不支持 | 不支持 |
| B站 | — | 出站分享帧图；入站不支持 | — | — | 只读标题+单帧，**非视频入站** | — |
| 抖音 | 不支持 | 不支持 | 不支持 | 不支持 | 不支持 | 不支持 |

### 2.2 出站

| 平台 | 文本 | 图片 | 表情包 | 语音 | 视频 | 文件 |
| --- | --- | --- | --- | --- | --- | --- |
| APP | 完整 | **不支持**（聊天内不能渲染图片） | 完整 | **不支持**（无播放器） | 不支持 | 不支持 |
| 微信（桌面 bridge） | 完整 | **部分**（仅表情包图片、B站截帧） | 完整 | 不支持 | 不支持 | 不支持 |
| 设备语音 | 完整 | 不支持 | 不支持 | **完整（后端链路）**，真机未验证 | 不支持 | 不支持 |
| B站 | 非独立渠道，经微信+聊天历史 | 截帧图（部分） | 可带 | 不支持 | 只发链接 | 不支持 |
| 抖音 | 不支持 | 不支持 | 不支持 | 不支持 | 不支持 | 不支持 |

---

## 三、架构图

### 3.1 入站媒体

```text
微信桌面桥（VM，源码不在仓库）
  └─ POST /desktop/wechat/events {chat, content, local_id, images[], created_at}
        ├─ images 为空 → 统一异步队列 accept_chat_message(channel=wechat)
        └─ images 非空 → 同步链路（绕开队列，全局锁串行）
              └─ generate_chat_reply(user_images=images)
                    └─ build_chat_context(images=...)
                          └─ _turn_input_message: base64 → image_url
                                └─ 多模态模型（当轮可见）
              ✗ 不写 chat_message_attachments
              ✗ 不进 get_history 渲染
              ✗ 不进 conversation_events payload

APP
  └─ POST /chat/messages {message_type: text|sticker}
        └─ 统一队列 → worker → load_batch（只有文本+贴纸）

设备语音
  └─ WS /devices/ws（Opus 16k）
        └─ 端点检测 → 声纹 → 腾讯 ASR → 文本
              └─ send_chat_message(call 模式) → chat_messages(voice_asr)
              └─ 回复 → TTS（CosyVoice）→ Opus 回传设备
```

### 3.2 出站媒体

```text
Agent 产出 ContentPart(type=text|sticker|image)
  ↓
build_chat_delivery_items
  ├─ sticker → DeliveryItem
  └─ image   →（被三处过滤丢弃）
  ↓
complete_turn（落库）→ outbound_deliveries（非 app_chat，pending）
  ↓
投递 worker
  ├─ APP → SSE（content_parts 已滤掉 image）
  └─ 微信 → send_wechat_delivery
        ├─ text   → /send_sequence {type:text}
        └─ sticker→ 下载图片到 VM → /send_sequence {type:image, path}

业务旁路（不走 ContentPart 常规链路）
  B站分享 → /send_image（bridge）→ 截帧图 + COS
```

### 3.3 存储与 Agent 感知

```text
chat_messages（conversation_channel / producer / in_reply_to_message_id）
  └─ chat_message_attachments（image / sticker / source / context_note）
        ├─ 出站 sticker：写入 + 历史渲染描述
        ├─ B站截帧 image：写入（但历史默认不返回）
        └─ 微信入站 image：**从不写入**

Agent 感知
  ├─ 当前轮：user_images（仅微信同步链路）→ base64 → 模型
  └─ 历史：_render_message_content 只渲染 sticker 描述与 source 链接
        ✗ 历史图片不渲染、不描述、不回传
```

---

## 四、关键代码位置

| 结论 | 文件:行 | 关键代码 |
| --- | --- | --- |
| APP 入站只支持 text/sticker | `features/chat/interface/schemas.py:10` | `message_type: Literal["text","sticker"]` |
| 微信入站只认 5 个字段 | `features/desktop/interface/router.py:199-215` | `chat/content/local_id/images/created_at` |
| 微信图片 base64 直塞模型 | `features/chat/infrastructure/context_builder.py:191-208` | `{"type":"image_url","image_url":{"url":f"data:image/png;base64,{image}"}}` |
| 微信图片不落库 | `features/chat/infrastructure/postgres_repositories.py:442-500` | `add_chat_turn(user_content_parts=())` |
| 历史不渲染图片 | `features/chat/infrastructure/postgres_repositories.py:1226-1249` | `_render_message_content` 只处理 sticker |
| 附件表默认不返回 image | `features/chat/infrastructure/postgres_repositories.py:1132-1165` | `include_images=False` |
| 队列不接受图片 | `features/chat/application/accept_message.py:46-63` | `message_type` 只允许 text/sticker |
| 图片被投递层过滤 | `features/chat/public.py:106-116` | `build_chat_delivery_items` 只过滤 sticker |
| 微信发送只认 text/sticker | `features/desktop/application/wechat_events.py:162-217` | `send_wechat_delivery` |
| 设备 ASR（腾讯） | `providers/asr_provider.py:20-52` | `SentenceRecognitionRequest`，`VoiceFormat="pcm"` |
| 设备 TTS（CosyVoice） | `providers/tts_provider.py:147-359` | `CosyVoiceTTSProvider` |
| TTS 唯一调用方是设备 | `features/devices/infrastructure/adapters.py:59` | `send_chat_message(..., synthesize_voice=True)` |
| 图片生成（来信配图） | `providers/minimax_image_provider.py:18-50` | `MiniMaxImageGenerationProvider.generate` |
| 图片生成消费者 | `features/letters/application/generate_image.py:44-139` | 生成 → COS → `image_url` |
| 表情包生成 | `features/stickers/application/generate_stickers.py:28-54` | 写 `static/stickers/*.png` |
| B站截帧发送 | `features/agent/infrastructure/tools/bili_tools.py:141-199` | `/send_image` + `ContentPart(type="image")` |
| 投递表 | `db/postgres_schema.py:653-675` | `outbound_deliveries` |
| 投递领取 | `features/chat/infrastructure/async_postgres_repository.py:477-534` | `claim_delivery` / `mark_delivery_*` |

---

## 五、已有能力清单（可直接复用）

| 能力 | 位置 | 复用价值 |
| --- | --- | --- |
| `ContentPart` 抽象 | `features/agent/domain/entities.py:42-50` | 需扩 audio/video/file 字段与 mime/size |
| 附件表 | `chat_message_attachments` | 类型无 CHECK，可加 audio/video/file |
| 媒体存储 | COS（B站帧、来信图）+ `static/voices` | 可统一为媒体资产服务 |
| ASR | `providers/asr_provider.py` | 设备语音已用，微信语音可直接复用 |
| TTS | `providers/tts_provider.py` | 已有流式 PCM |
| 图片生成 | `providers/minimax_image_provider.py` | 已用于来信与表情包 |
| 视觉模型 | `providers/vision_provider.py` | 桌面截图转述，可复用于图片理解兜底 |
| 投递表与状态机 | `outbound_deliveries` | 媒体投递可复用同一套重试 |
| 微信发送 | `/send_sequence`、`/send_image` | 已支持图片，缺语音/文件 |
| APP 渲染 | sticker 的 `CachedNetworkImage` | 图片渲染可复用同一组件 |

---

## 六、架构缺口

### 6.1 只理解不存储

- **微信入站图片**：当轮进模型，不落 `chat_message_attachments`、不进历史、不进事件流。
- 后果：下一轮模型只能看到「（微信）叶子 给你发来图片」这句话。

### 6.2 只实现不触达

- **TTS**：完整实现（含流式），但唯一消费者是设备语音；APP 无播放器，微信无语音消息通道。
- **图片生成**：只用于每日来信和表情包生成，聊天回复链路没有图像生成工具。

### 6.3 只有特定 Worker 支持

- **图片发送**：只有 B站分享（`bili_share` 工具、`presence/bili_share_worker`）能发图片，走 bridge `/send_image` 旁路。
- 常规回复链路的 `ContentPart(type="image")` 被三处过滤（`chat/public.py`、`complete_turn`、`proactive worker`）。

### 6.4 渠道重复实现

| 重复项 | 两套实现 |
| --- | --- |
| 微信入站 | 桌面桥（带图片）vs 手机 Agent OCR（纯文本） |
| 图片理解 | 主模型 base64（微信）vs `vision_provider` 转述（桌面截图）vs B站判图 prompt（两处几乎复制） |
| B站分享 | `desktop/infrastructure/bili_scan_worker.py` vs `presence/infrastructure/bili_share_worker.py` |

### 6.5 无对应能力

- 微信语音/视频入站（后端 payload 无字段）
- 任何文件入站（无上传接口、无解析库）
- 视频理解（抽帧/字幕/音频抽取/视频模型全无）
- 抖音入站（仅 DB 枚举 + 手机控制工具）
- APP 图片/语音消息（四层一致不支持）
- 微信语音/文件发送

### 6.6 可靠性与一致性

- 媒体失败静默降级（表情包下载失败只发文字），不重试媒体；
- 同步微信路径无持久重试（只有日志），队列路径有 `outbound_deliveries`；
- 非 `wechat` 渠道的投递记录会空转 5 次后 `failed`；
- bridge 出站幂等未知（源码不在仓库）。

### 6.7 文档漂移

- `features/chat/README.md`、`features/voice/README.md` 描述的 `POST /chat/send` **不存在**；
- `docs/project-overview.html` 声称 Flutter 有「语音」feature，实际 `app/lib` 无；
- `doc/入站异步窗口架构统一性报告.md` 称「迁移前没有微信批次」，实际 `gateway-v2` 回填时存在一条（后来被测试清表）。

---

## 七、下一步建议

### 7.1 已经做好，不要重复开发

| 能力 | 说明 |
| --- | --- |
| 设备语音全链路 | ASR + 声纹 + TTS + Opus 流式，真机验收前不要重写 |
| 腾讯 ASR | 微信语音接入时直接复用 |
| TTS | 只需补 APP 播放器和微信语音发送 |
| 图片生成 provider | 只需在聊天链路注册工具 |
| `outbound_deliveries` 状态机 | 媒体投递复用 |
| 微信 `/send_sequence` 图片 | 表情包链路可扩展为通用图片 |

### 7.2 只需补接口

1. **微信图片落库**：入站时把 base64 写 COS，生成 `ContentPart(type="image", url=...)` 与附件记录。
2. **历史图片回传模型**：`_render_message_content` 增加图片描述或回传缩略图。
3. **APP 图片渲染**：后端契约扩 `image`，客户端 `ChatContentPartType` 加 `image` + `CachedNetworkImage`。
4. **微信语音入站**：ASR 后按文本入队，同时存原音频引用。

### 7.3 需要新建统一组件

1. **媒体资产服务**：统一上传、归属校验、签名 URL、清理（现在 COS 与 `static` 两套并存）。
2. **`ContentPart` 扩展**：`audio`/`video`/`file` 类型 + `media_ref`/`mime`/`size`/`duration`。
3. **媒体理解管线**：图片 → 视觉模型；语音 → ASR；视频 → 抽帧+字幕；统一入口。
4. **微信 bridge 能力补齐**：语音消息、文件发送、出站幂等。

### 7.4 暂不值得开发

- 视频生成（无业务场景）
- 视频理解（成本高、链路长，等图片/语音稳定）
- 抖音接入（渠道未定）
- 文件解析（PDF/DOCX，等有明确使用场景）

### 7.5 对现有 Gateway 的影响

| 影响 | 说明 |
| --- | --- |
| 入站队列 | 需要支持 `ContentPart` 携带媒体引用，`accept_message` 校验放开 |
| 投递表 | 需要支持媒体投递（当前只有 text/sticker 的 `DeliveryItem`） |
| 渠道能力 | Channel Registry（设计中的阶段 4）需要声明媒体能力矩阵 |
| 历史上下文 | `get_history` 需要能取回媒体引用（已部分具备 `include_images`） |

### 7.6 优先级建议

| 优先级 | 事项 | 理由 |
| --- | --- | --- |
| P0 | 微信图片落库 + 进历史 | 当前最大的「感知但不记忆」缺陷 |
| P1 | APP 图片渲染 | 契约层四处一致不支持的根因是产品决策，需先确认是否要做 |
| P1 | 微信语音入站（复用 ASR） | 成本低，链路已有 |
| P2 | 媒体资产服务统一 | 避免每接一个渠道重复一套存储 |
| P3 | 视频理解、文件 | 等前两项稳定 |

---

## 八、审计边界与未验证项

| 项 | 状态 |
| --- | --- |
| `wechat_bridge.py` 真实 payload | **UNKNOWN**，源码不在仓库，VM 端未检查 |
| 生产 `LLM_MODEL` 是否多模态 | **UNKNOWN**，配置在服务器 `.env`，本轮未读 |
| 微信图片实际被模型正确理解 | **未验证**，无集成测试、无验收记录 |
| 声纹服务（CAM++）生产部署 | **UNKNOWN**，依赖 `ECHO_SPEAKER_SERVICE_URL` |
| 设备语音真机 | **未验证**，代码路径完整、有单测 |
| `outbound_deliveries` 真实并发 | **未验证**，无集成测试 |
| 鸿蒙客户端媒体能力 | 未检查，本轮只看了 Flutter |

---

*审计结论以代码为准；标 UNKNOWN 的项需要独立验证后再纳入规划。*
