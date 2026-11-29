# 智学网智能改卷

用视觉模型辅助批改智学网主观题。在线模式读取当前账号有权查看的答卷和题目，离线模式读取本地答卷图片。`grade` 和 `review` 默认只计算分数，分别加 `--submit` 和 `--commit` 才会写入平台成绩。

## 安装

需要 Windows、PowerShell 和已加入 `PATH` 的 Python 3.10 或更新版本。克隆仓库，或在 GitHub 上选择 **Code → Download ZIP** 并解压。在项目目录运行：

```powershell
git clone https://github.com/myqf/zhixue-grader.git
cd zhixue-grader
powershell -ExecutionPolicy Bypass -File .\setup.ps1
.\zx.cmd --help
```

安装脚本会建立 `.venv`，安装 Python 依赖和 Playwright 使用的 Chromium。判分还需要一个已配置的模型通道，见下文。

## 在线阅卷

1. 在有阅卷权限的智学网账号中复制个人阅卷页的完整地址。
2. 在项目目录运行 `login` 并传入该地址，在打开的浏览器中完成登录并进入阅卷页。切换试卷时重新运行 `login`，并输入新地址。
3. 查看进度，再试批一份。`grade` 的判分记录在 `logs/over_submit_log.csv`。

```powershell
.\zx.cmd login --url '<个人阅卷页的完整地址>'
.\zx.cmd status
.\zx.cmd grade --limit 1
```

登录会在本地生成 `data/state.json`、`data/config.json` 和 `data/last_url.txt`。仓库忽略 `data/`，每位使用者应在自己的电脑上登录。登录失效时重新运行 `login`。

核对一份干跑结果后，需要写入真实成绩时可运行 `.\zx.cmd grade --limit 1 --submit`，并在智学网核对结果。`review --count 8` 试算已批答卷，加 `--commit` 才会改分。`grade` 和 `review` 均为串行处理。`--topic` 的可用值由 `login` 输出，例如 `--topic 12,-1`。

`revert` 读取已有的 `logs/submit_log.csv`，加 `--confirm` 才尝试回写其中记录的原分数。当前的 `grade` 写入的是 `logs/over_submit_log.csv`，无法直接用这个 `revert` 命令回滚。

## 离线图片判分

将 `examples/exam.example.json` 复制为 `data/exam.json`，按实际试题填写 `questions` 中的 `number`、`prompt`、`standard_answer`、`max_score` 和 `scoring_points`。将待批图片放入一个本地目录，再运行：

```powershell
New-Item -ItemType Directory -Force .\data | Out-Null
Copy-Item .\examples\exam.example.json .\data\exam.json
# 编辑 data\exam.json，再运行判分
.\zx.cmd batch --dir .\答卷图片 --workers 2
```

支持 PNG、JPEG、WebP 和 BMP。分数写入 `logs/batch_log.csv`。离线模式无需智学网登录，仍会把图片和评分材料交给所选模型通道处理。请使用你获准交给该通道处理的材料。

## 模型通道

| 参数 | 准备工作 |
| --- | --- |
| `--provider antigravity` | 默认通道。安装并登录 Antigravity CLI，确保命令 `agy` 在 `PATH` 中。默认模型为 `gemini-4-hydrogen`。 |
| `--provider codex --model <模型名>` | 安装并登录 Codex CLI，确保命令 `codex` 在 `PATH` 中。指定账号可用的模型。 |
| `--provider bridge --model <模型名>` | 启动自己的多模态网桥。默认地址为 `http://127.0.0.1:8788/v1/chat/completions`，可通过 `ZHIXUE_BRIDGE` 指定其他地址。 |
| `--provider auto` | 根据模型和本机安装情况选择通道。 |

`grade`、`review`、`batch` 都支持 `--provider` 和 `--model`。每个命令的 `--help` 可列出完整参数。本地会生成答卷图片和判分日志，仓库已忽略这些运行文件。
