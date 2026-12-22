# Astra 阅卷工作台 – 本地测试版

## 安装和运行

在仓库根目录（Python 3.11+）。Windows 可运行 `powershell -ExecutionPolicy Bypass -File .\web\start.ps1 -Install`；之后不加 `-Install` 即可。也可手工启动：

```powershell
python -m pip install -r web/requirements.txt
$env:ADMIN_PASSWORD = Read-Host '设置至少12位的本地测试密码'
$env:COOKIE_SECURE = '0'
$env:GRADING_MODE = 'demo'
python -m uvicorn web.app:app --host 127.0.0.1 --port 8000 --workers 1
```

打开 http://127.0.0.1:8000，默认管理员用户名 admin。首次启动初始化管理员；后续改变环境密码不会覆盖已有账户。仅在可信本机 HTTP 测试使用 COOKIE_SECURE=0。

操作：后台生成卡密 → 充值 → 添加平台账号 → 新建任务 → 等待后台判分 → 查看模拟分数和复核记录。后台允许创建教师账号。卡密明文只返回一次，数据库仅保存哈希，兑换和积分流水使用同一事务。每份任务预扣1积分、失败自动返还，任务中断重启后恢复。取消任务退回尚未处理的积分，当前正在处理的答卷完成后结算；支持 CSV 导出建议分。模拟模式拒绝上传真实答卷。

## 本地登录检查

本地原脚本仍由获授权教师自行登录并保持独立会话。网页仅存平台及别名。点击“检测登录”生成5分钟有效的一次性配对码，执行网页提供命令。只发送检测状态，不发送密码、Cookie 或答卷。状态是本地客户端报告，不是服务器独立验证，1小时后标为过期；不能作为授予额外权限的依据。其他平台候选入口与检测标记仍需逐一核实。

## 真实判分模式（未实机测试）

仅在获得学校、数据处理及模型供应商授权后设置 GRADING_MODE=api、VISION_ENDPOINT（固定的 HTTPS OpenAI-compatible Chat Completions 地址）、VISION_API_KEY、VISION_MODEL。用户确认匿名化后导入授权导出的答卷图片。服务自动重新编码图片去除元数据，并将结果作为建议分；终结后删除数据库中的活动图像字段及评分标准。SQLite 文件及 WAL 可能保留历史数据，不能将此视作安全擦除。当前无正式成绩写入或在线抓卷功能。模型 JSON 结果验证失败会退款。禁止使用个人订阅共享算力。

## Docker 部署准备（尚未部署）

先复制 web/.env.example 为 web/.env 并填写独立随机密码。执行：

```bash
docker compose -f web/compose.yaml up -d --build
curl http://127.0.0.1:8000/health
```

Compose 绑定本机回环地址，公网启用前使用受控 HTTPS 反向代理、设置 COOKIE_SECURE=1、限流、请求体上限、备份、日志留存和安全审计，确认备案及数据规则。不要把真实凭据/学生信息写进 Git。当前仅支持单服务进程，不可启动多个 worker；正式上线前需进行压力测试、访问控制/安全审计、灾难恢复、账务退款及异常订单流程验证。

## 暂未实现

正式平台在线取卷、在线写分、淘宝/闲鱼自动发货直连、自动付款、商业模型成本实测；需获得相应的授权和官方接口后逐步接入。卡密可手工发放用于小范围验证。

## 自动化测试

安装测试依赖 `python -m pip install httpx` 后，运行 `python -m unittest web.test_web -v`。使用隔离临时数据库及模拟评分，不调用任何真实平台或模型。
