# AGENTS.md — 智学网智能改卷

给 AI 编程助手（Antigravity / Codex / 其他 agent）的工作说明。
**先读完这份，再动手。**

## 这是什么

一个用视觉大模型批改智学网主观题的本地工具。它不操作网页，直接调智学网前端真实使用的接口：

```
取答卷（官方裁剪图） → 模型判分 → 提交分数
```

## 铁律（违反会造成真实成绩被改）

1. **默认一律干跑。** `grade` / `review` 不加 `--submit` / `--commit` 时只算分不写成绩。
2. **只有用户在当前对话里明确说「提交」时，才允许加 `--submit` / `--commit`。**
   「试试」「跑一下改卷」都**不算**授权提交。
3. **第一次提交必须先 `--limit 1`**，把结果给用户看，确认后再放开批量。
4. 不要修改、伪造 `data/state.json`（登录 cookie），不要把它贴到任何网络位置。
5. 不要为了绕过额度限制去注册账号 / 换 key / 调不公开接口。
6. 不确定时**停下来问用户**，不要自行扩大范围。

## 环境

- Windows + PowerShell
- 入口：项目根目录的 `zx.cmd`（自动用 `.venv`，没有则用系统 python）
- 首次使用若报缺依赖：`powershell -ExecutionPolicy Bypass -File .\setup.ps1`
- 默认使用 Antigravity 的 `gemini-4-hydrogen`，可通过 `--provider agy`、`--provider codex` 或 `--provider deepseek` 选择直连通道。三个通道都在一次任务中复用模型进程。安装和模型配置见 README。

## 命令速查

```powershell
.\zx.cmd --help                       # 看所有子命令
.\zx.cmd login                        # 登录并记住当前试卷（换卷子时必须重跑）
.\zx.cmd login --url "<阅卷页URL>"     # 换卷子
.\zx.cmd status                       # 进度 / 均分 / 队列状态
.\zx.cmd grade --limit 1              # 干跑一份（不提交）
.\zx.cmd grade --limit 1 --submit     # 真实提交一份（须用户明确授权）
.\zx.cmd review --count 8              # 回评已批卷，在线接口串行判分
.\zx.cmd batch --dir .\某目录          # 离线批量判分（不碰智学网）
.\zx.cmd revert --confirm             # 按已有的 logs/submit_log.csv 回滚分数（grade 会写另一份日志）
```

常用参数：`--topic 12,-1`（大题）、`--model gemini-4-hydrogen`（支持别名 `hydrogen4` / `hydrogen4-medium` 等）、`--provider antigravity`、`--reasoning-effort low`、`--session-turns 15`。

在线 `grade` / `review` 必须串行；`--workers` 只对离线 `batch` 生效。

## 标准工作流

1. `.\zx.cmd status`
   - 报「登录态已失效」→ 让用户跑 `.\zx.cmd login`（需要人工登录，你不能代劳）
2. `.\zx.cmd grade --limit 1`（干跑）
3. 把 `logs/over_submit_log.csv` 里那一行的分数给用户看
4. 用户确认后：`.\zx.cmd grade --limit 1 --submit`
5. 再让用户去页面核对，如获明确授权进行全量提交，再运行 `.\zx.cmd grade --submit`

## 目录

```
zx.py / zx.cmd      统一入口
src/api.py          智学网接口（取卷、提交、进度）
src/judge.py        通道选择、模型调用和判分结果校验
src/deepseek.py     DeepSeek Harness SDK 图片调用
src/cli.py          子命令实现
data/exam.json      题目与标准答案（离线 batch 用）
data/config.json    当前试卷 id、大题列表
data/state.json     登录态（敏感）
logs/               每次提交/判分的 CSV 记录
images/             下载的答卷图
```

## 排障

| 现象 | 原因 / 处理 |
|---|---|
| `登录态已失效（返回的不是 JSON）` | cookie 过期，让用户跑 `login` |
| `队列里没有更多卷子了` | 该大题已批完，正常 |
| `Google OAuth refresh failed (400) invalid_grant` | 请检查 Antigravity CLI 的登录状态 |
| `HTTP 403` + HTML | ChatGPT 通道被 Cloudflare 拦 / 授权失效，需要重新登录 Codex |
| 官方 CLI 额度/速率限制 | 直接报错并保留日志，不跨后端自动切换 |

## 不要做

- 不要在没有用户明确指示时提交分数
- 不要改 `data/*.json` 里的试卷 id 去批别人的卷子
