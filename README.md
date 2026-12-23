# OCS AI 答题分发版（自用 fork）

OCS 网课助手 + 军事理论自动答题工具（题库分离版）v1.1.0。

## 包内容
- `OCS+军事理论-整合版.user.js` —— 主脚本（OCS 5.6.6-yt-exam-patch3 + 军事理论 mil-1.3.4-split-bank）
- `OCS-纯净版.user.js` —— 纯净 OCS 版（无军事理论扩展，5.6.6-yt-exam-patch3）
- `answer_service.py` —— 本地答题服务（纯 Python 标准库，需 Python 3.8+）
- `config.json` —— 服务配置（API key / model / base_url）
- `题库.json` —— 军事理论题库（1157 题，格式 `{"题干":"答案"}`，UTF-8）
- `题库配置-复制这段.json` —— 题库配置样例
- `start-answer-service.bat` —— 一键启动答题服务
- `使用说明-先看我.txt` —— 使用说明

## 使用方法
1. 安装油猴脚本管理器（Tampermonkey / Violentmonkey）。
2. 导入 `OCS+军事理论-整合版.user.js`（若已装旧合并版请先禁用）。
3. 双击 `start-answer-service.bat` 启动本地答题服务（需 Python 3.8+，依赖仅标准库）。
4. 打开 OCS 网课页面，答题自动进行；服务启动后自动 `GET /bank` 加载 `题库.json`，刷一题爬一题（`POST /collect` 写 `crawl_raw.jsonl` 并回写 `题库.json`），`/search` 先查题库，未命中走 AI 兜底。

## 可选：打包为自包含 exe
```
F:\devenv\Python313\python.exe -m PyInstaller --noconfirm --clean --onefile --name "1-启动答题服务" answer_service.py
```

## 配置（config.json）
- `api_key`：OpenAI 兼容 API key（默认已内置，零配置即可用）
- `model`：默认 `deepseek-v4.1-flash-1214`
- `base_url`：默认 `https://discovery-api.intern-ai.org.cn/v1`

## 链路
OCS → `127.0.0.1:38987/search` → OpenAI 兼容 AI 服务

## License
MIT © enncy（OCS 原项目作者）