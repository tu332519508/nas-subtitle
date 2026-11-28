# 贡献指南

欢迎提 Issue 和 PR。这个项目是个人项目精简而来，代码不多，改起来不难。

## 开发环境

需要 Apple Silicon Mac（MLX 框架的限制）：

```bash
git clone <this-repo> && cd nas-subtitle
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # 只跑 Mac 端的话可跳过 NAS 部署
python3 app.py                # 浏览器打开 http://127.0.0.1:8787
```

`./启动.command` 会用 pywebview 打开原生窗口；前端是 `web/index.html` 单文件，
改完刷新页面即可，不需要前端构建工具。

## 项目约定

- **Python**：4 空格缩进，类型注解可选但欢迎；改动后先 `python3 -m py_compile <file>`
- **前端**：原生 JS，无框架无构建；CSS 变量集中在 `:root`，手机适配写在 `@media (max-width: 720px)`
- **不要提交**：真实 NAS 地址、访问令牌、下载的模型（`models/`）、`.env`、`config` 私有改动
- **配置模板**：`config.yaml` 是公开模板，私有配置请勿直接写进它再提交

## 提交流程

1. Fork 仓库，从 `main` 建分支：`git checkout -b feat/你的改动`
2. 改动 + 自测。涉及界面的，桌面和手机视口（390×844）都看一下
3. 提交信息用动词开头，如 `fix: 修复 Qwen3 思考标签泄漏`、`docs: 补充 API 文档`
4. Push 后开 PR，说明改了什么、怎么验证的

## 改动不同部分时

| 改了什么 | 需要额外做 |
|---|---|
| `nas-server/server.py` | 重新部署容器：`docker compose up -d --build` |
| `app.py` / `transcriber.py` / `translator.py` / `subtitle.py` | 重启 Mac 端进程 |
| `web/index.html` | 刷新页面即可；如要更新 `.app` 里的界面，重新 `./build-app.sh` |
| 任一 Python 或前端文件 | 发版前重新 `./build-app.sh` 并验证产物 |

## 测试建议

项目没有自动化测试套件，改动后请至少手动验证：

- 连接 NAS → 选目录 → 跑一部短片 → 字幕正确写回 NAS 同目录
- 手机视口下操作按钮不溢出，能指定语种、播放、删除
- 指定冷门语种（如 `ja`）后，日志显示「指定语种 ja」且转录结果语言一致

欢迎补充自动化测试，这是很受欢迎的贡献方向。

## 报告问题

提 Issue 时请附上：

- macOS 版本、Mac 芯片型号、内存大小
- NAS 型号 / Docker 部署方式
- 相关日志（应用设置面板「日志」，或 `docker logs --tail 50 subtitle-hub`）
- 复现步骤和期望行为

安全相关问题请不要公开 Issue，私下联系维护者。
