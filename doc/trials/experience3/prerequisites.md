# 体验 3 本地前置验收

基线为 ffd91be。体验 3 的本地验收在隔离数据库和测试身份中完成。第一版任务只处理用户明确提交的论文文本。

## B7 · 已通过本地验收

Agent 工具通过其他模块的公开契约处理提醒、主动联系、桌面、手机、关系与贴纸。架构检查禁止工具层依赖其他模块的内部实现或仓储入口。工具层跨模块内部导入从 7 处降为 0，模块依赖图无新增边。相关回归 101 项及 137 个子测试通过，使用模拟存储。阶段 B 的其他依赖收敛独立跟踪。

## A-2 · 定点复验通过

隔离 PostgreSQL 18 和 pgvector 0.8.1 的定点回归 49 项及 17 个子测试通过，扩大回归 105 项及 21 个子测试通过。复验覆盖动作为已完成时不因无正文及静默偏好重跑、微信原图真实认证回查、无权限或其他账号拒绝，以及入站图片和跨渠道上下文。数据库使用 WSL 内独立目录、独立角色和仅主机可达的端口。现有数据库未参与测试。

## S3 · 文件、命令和桌面

Windows 文件与命令 Worker 使用独立 AppContainer、仅供该次分发继承的匿名管道句柄和绑定进程树的 Job Object。真实进程回归核对授权副本可读、宿主原文件无法读写或删除、子孙进程保持限制、错误授权被拒、单次命令无法在新分发中重放。

桌面端仅接受目标可验证的记事本、计算器和本机朗读，逐次提示，默认选项为拒绝。配对连接、账号和回执均绑定。旧版自动批准及远程截图、摄像头、键鼠、媒体控制、记事本输入和 DSH 已关闭。手动截图分享保留。桌面交互在普通用户会话运行，文件和命令 Worker 则使用 AppContainer。

本轮用签名 Bearer 请求贯通生产 FastAPI 路由、Broker 和真实 Windows Worker。一次获批命令只执行一次，缺失或错误凭据、根外文件、跨账号审批及重放均拒绝。指定四文件回归共 63 项通过。用同一路由读到隔离目录中的 A、B、C 三份论文，字节与试用材料一致。私有对照 X 与其他测试账号读取均返回 403。

Windows 真实 Worker 使用 Miniconda Python 3.13 验证，47 项及 9 个子测试通过。使用原生 uv CPython 3.11 和项目依赖复验，47 项通过。综合回归通过 108 项及 23 个子测试。直接使用项目的 .venv 启动器时，六项用例在创建 AppContainer profile 时收到系统错误 0x80070005。问题已缩小到该启动器的运行环境。Junction 和 Hardlink 验证通过，Win32 1314 阻止了标准文件符号链接夹具的创建。试用时还需用实际运行账户和启动方式复验。旧版桌面客户端需要更新才支持逐次确认。

在 Echo-backend 目录可用项目依赖和原生解释器复验。

```powershell
$trialPython = & ..\.venv\Scripts\python.exe -c 'import sys; print(sys._base_executable)'
$trialPackages = (Resolve-Path ..\.venv\Lib\site-packages).Path
& $trialPython -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import pytest; sys.exit(pytest.main(sys.argv[2:]))' $trialPackages -q -p no:cacheprovider tests/test_host_isolation.py tests/test_host_isolation_ops.py
```

## S4 · 本地来源、权限与确认回归通过

微信入站的 HTTP、队列、Chat 接入和 Agent 工具门禁走真实应用代码，模型和派发端使用隔离替身。覆盖外发零派发、OCR 和外部来源标记、历史与记忆来源以及外部文本无权扩大工具面。S4 定向回归通过 117 项及 50 个子测试。扩展回归有 20 项因缺少数据库或配置跳过。Flutter 确认页通过真实 HTTP 和签名身份连接本地 FastAPI，确认后仅写入一条隔离提醒，跨账号、拒绝、过期和重放均无副作用。Flutter 分析与 5 项回归通过。

从 app 目录设置 ECHO_TRIAL_PYTHON 为安装了后端依赖的 Python 可执行文件路径，再运行 flutter test --no-pub test/features/chat/presentation/confirmations_live_test.dart 可复验。Flutter 启动仅监听回环地址的后端夹具，叶子账号和提醒数据均使用隔离夹具。

## 设备与部署验收

Mate 80 已通过真实界面连接隔离后端的确认验收。一次明确批准产生一个结果，拒绝、过期、重放和跨账号不产生结果。测试后恢复了常规开发版，原应用数据保留。全套鸿蒙测试另有两项既有关系模式失败。真实微信桥仍未单独验收，当前论文任务只在 APP 中创建和投递。
