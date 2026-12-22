# 智学网智能改卷

用视觉模型辅助批改智学网主观题。在线模式读取当前账号有权查看的答卷和题目，离线模式读取本地答卷图片。`grade` 和 `review` 默认只计算分数，分别加 `--submit` 和 `--commit` 才会写入平台成绩。

## Web 工作台（演示版）

新增 [Astra 阅卷工作台](web/README.md)，包括多账号档案、本地登录状态上报、任务队列、一次性卡密、积分账本、CSV 导出和运营后台。第一版为本地演示，不会在线取卷或写分。

## 安装

需要 Windows、PowerShell 和已加入 `PATH` 的 Python 3.10 或更新版本。克隆仓库，或在 GitHub 上选择 **Code → Download ZIP** 并解压。在项目目录运行：

```powershell
git clone https://github.com/myqf/zhixue-grader.git
cd zhixue-grader
powershell -ExecutionPolicy Bypass -File .\setup.ps1
.\zx.cmd --help
```

安装脚本会建立 `.venv`，安装 Python 依赖和 Playwright 使用的 Chromium。判分时任选下文一个模型通道即可。

## 多平台、多账号（第一阶段）

原来的命令仍然使用智学网默认账号，不需要迁移旧数据。新增全局参数须放在子命令之前：

```powershell
.\zx.cmd platforms
.\zx.cmd accounts
.\zx.cmd accounts --check
.\zx.cmd --platform zhixue --account teacher-a login --url '<个人阅卷页HTTPS地址>'
.\zx.cmd --platform zhixue --account teacher-a check-login
.\zx.cmd --platform zhixue --account teacher-a status
.\zx.cmd --platform zhixue --account teacher-a grade --limit 1
```

账号别名不是登录用户名，不保存密码；每次首次登录由获授权的操作者在独立浏览器窗口完成。不同账号的会话、试卷、答卷图、判分日志均在各自目录下，同一账号不可同时运行多个任务。其他平台不会调用智学网接口。

| 平台参数 | 平台 | 当前完成度 |
| --- | --- | --- |
| zhixue | 智学网 | 保留既有在线适配；新增账号隔离和只读登录检测 |
| qitian | 七天网络 | 通用浏览器会话验证、离线判分 |
| haofenshu | 好分数 | 同上 |
| wuyue | 五岳阅卷 | 同上 |
| yuexiaoer | 阅小二 | 同上 |
| huahan | 华翰云 | 同上 |
| guangda | 光大阅卷 | 同上 |

其他平台仍需真实授权教师账号验证，**尚不支持在线取卷、自动录分或在线进度接口**。平台域名是参考项目中的候选域名，若实际学校入口不匹配请核实后调整注册表，而非忽略安全检查。通用登录示例：

```powershell
.\zx.cmd --platform qitian --account teacher-a login --url '<登录后教师工作台HTTPS地址>' --success-selector '<登录后才出现的唯一CSS元素>'
.\zx.cmd --platform qitian --account teacher-a check-login
```

唯一 CSS 标记须经操作者在已登录和未登录页面分别确认，不能使用公共导航或任意文本。登录后若跨域跳转，请使用最终受保护页面的地址。检测结果可能为有效、需要登录或无法确认：网络异常或元素变化不会被视作登录成功。退出码 0=有效、2=未登录/失效、3=无法确认；其他平台未通过适配验证的在线命令也返回 3。`accounts` 仅列本地保存状态，`accounts --check` 才逐个实时检测。

非默认账号的目录示例：

- `data/profiles/zhixue/teacher-a/`：独立登录状态和试卷配置
- `logs/profiles/zhixue/teacher-a/`：独立判分日志
- `images/profiles/zhixue/teacher-a/`：独立答卷图片

离线判分将示例 exam.json 复制到相应账号的 data 目录，运行 `--platform qitian --account teacher-a batch --dir <授权脱敏图片目录>`。不要共享会话文件、上传学生隐私或未经授权使用他人账号；外部模型处理必须符合学校及平台的数据规则。默认只生成判分建议，核对后再决定是否在授权范围内录分。

架构参考（仅参考功能和设计，不复制第三方代码）：[AI-Marker-Suite](https://github.com/five-plus-one/AI-Marker-Suite)、[zhixue-math-grader](https://github.com/yiyfy12138-lab/zhixue-math-grader)、[MagicMirror](https://github.com/Xuuyuan/MagicMirror)。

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

三个通道都通过复用进程连续判分，无需启动本地网桥。它们只负责读取答卷图片并返回分数，智学网账号和成绩提交由同一套脚本处理。

| 参数 | 准备工作 | 默认模型 |
| --- | --- | --- |
| `--provider agy`（或 `antigravity`） | 安装并登录支持 `stream-json` 的 Antigravity CLI，确保 `agy` 在 `PATH` 中。省略 `--provider` 时使用此通道。 | `gemini-4-hydrogen` |
| `--provider codex` | 安装并登录支持 App Server 的 Codex CLI，确保 `codex` 在 `PATH` 中。脚本会复用 CLI 进程，每份卷单独判分。 | Codex CLI 当前配置的模型 |
| `--provider deepseek`（或 `dsh`） | 在 Windows x64 上运行下方安装命令，在当前 PowerShell 设置 `DEEPSEEK_API_KEY`。官方 SDK 复用同一个 Harness 进程，每份答卷开启独立会话。 | `deepseek-flash` |

首次使用 DeepSeek Harness 通道时安装 SDK。在 PowerShell 中设置你自己的 DeepSeek API Key。该通道使用独立的临时 Harness 目录，凭据由当前终端传给 SDK。

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -WithDeepSeek
$secureKey = Read-Host '请输入 DeepSeek API Key' -AsSecureString
$env:DEEPSEEK_API_KEY = [pscredential]::new('deepseek', $secureKey).GetNetworkCredential().Password
Remove-Variable secureKey
```

脚本从当前终端读取密钥。请在同一个 PowerShell 窗口里运行判分命令。模型和 SDK 细节见 [DeepSeek 视觉文档](https://api-docs.deepseek.com/guides/vision/) 和 [Harness Python SDK 文档](https://github.com/deepseek-ai/deepseek-harness/blob/master/python/sdk/README.md)。

选择其中一条试批命令。`--model` 可指定当前通道支持的视觉模型。

```powershell
.\zx.cmd grade --provider agy --model gemini-4-hydrogen --limit 1
.\zx.cmd grade --provider codex --limit 1
.\zx.cmd grade --provider deepseek --model deepseek-flash --limit 1
```

核对试批结果后，给所选命令加 `--submit` 即可提交一份初评分数。回评使用 `review --provider <通道> --count 1`，确认后加 `--commit`。离线 `batch` 同样支持这三个通道。

`--provider auto` 会优先按明确的模型系列选择通道，否则选择已配置的通道。判分调用出错时会保留当前通道。模型必须返回每道题的有效分数，该份结果才会进入提交环节。本地运行产生的答卷图片和判分日志已被 Git 忽略。

AGY 和 DeepSeek 默认每 15 份轮换一次进程，可用 `--session-turns` 调整轮换间隔，最小为 2。Codex 在本次任务中复用同一个进程，每份答卷单独开启判分会话。
