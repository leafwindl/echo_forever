# 体验 2 与体验 3 试用单

想法预览先行发布在 eeed3e2。体验 3 的论文长任务随 1.1.13 交付，包含前置的工具依赖、文件隔离、不可信内容处理和手动截图协作。

## 体验 2 · 工程已交，待试用

- 微信到 APP。子 Agent 使用 SQLite 回放同身份讨论实验图、APP 接续与历史查询。来源和已讨论的蓝线峰值 73 可用，其他账号不能取原图，删除源消息后摘要失效。识图结果与回复为夹具。未验证仅发图片后自动识别、真实微信和 PostgreSQL 回读。
- 记忆。隔离替身模拟广州实习偏好、更正为广深、新会话、跨用户隔离与删除。应用服务和提示渲染走真实代码。真实模型抽取与向量存储仍待验。
- 截图协作通过本地分段测试。运行 desktop_node/start-client.cmd，配对运行本工作区代码的个人试用后端，选择「分享截图」，选图并输入问题，确认才发送。每次只问一张图。桌面请求到 FastAPI 使用模拟配对和视觉响应。另用真实视觉 API 验证合成图例与切窗追问。未验证真实配对和完整界面操作，不含持续观察与控制。旧服务端没有此接口。
- 复验时从根目录运行 python -B scripts/check_architecture.py。在 Echo-backend 下运行 python -B -m pytest -q tests/test_experience2_channels.py tests/test_memory_session_continuity.py tests/test_memory_extractor.py tests/test_shared_screenshot.py。桌面测试在 desktop_node 下运行 python -B -m pytest -q。

## 体验 3 · 论文长任务与想法预览

打开[线上想法预览](https://echoaiforever.cn/experience3/)或双击[本地想法预览](experience3/preview.html)，展开下方问题，对比两种时机。Edge 窄屏及鼠标键盘交互已验证。页面采用固定样例，不发送消息、不启动任务，也不写入数据。见[本轮试用单](experience3/trial-results.md)。

通过了 B7、S3、S4 的本地验收。鸿蒙和 Flutter 提供「长期任务」工作台。用户可在工作台提交材料，也可把[试用消息](experience3/submit-message.txt)一次发进聊天。首次交付只处理用户明确提交的论文原文，任务步骤只读。

独立 PostgreSQL 与真实模型验收通过了插话、暂停后排除 B、重启前后保留任务、只引用 A/C、一次聊天提醒与取消后保持取消。完成提醒关闭时，结果仍可在任务详情查看。详见[前置验收记录](experience3/prerequisites.md)和[逐步体验表](experience3/trial-results.md)。
