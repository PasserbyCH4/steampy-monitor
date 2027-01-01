# SteamPY CDKey 价格监控

盯住 steampy.com 上指定游戏的 **CDKey 最低到手价**，跌到你设的目标价时弹窗/发邮件/发 webhook 提醒。
零依赖（Python 标准库）、**不需要登录、不需要 cookie/token**，只读取公开的分享行情接口，不涉及下单和支付。

## 快速开始

```bash
cd steampy-monitor

# 1) 添加要盯的游戏（把 steampy 游戏 CDKey 页面的地址栏链接整个粘进来）
python steampy_monitor.py add "https://steampy.com/cdkDetail?name=cn&gameId=258347392921767937" --target 20

# 2) 先查一次看看效果（会弹一条桌面通知）
python steampy_monitor.py once

# 3) 常驻监控（Ctrl+C 停止）
python steampy_monitor.py run
```

Windows 下也可以直接双击 `start.bat` 启动常驻监控。

### gameId 怎么来？

登录 steampy.com → 搜索游戏 → 点进它的 CDKey 页面 → 复制浏览器地址栏：
`https://steampy.com/cdkDetail?name=cn&gameId=258347392921767937`，整条粘给 `add` 命令即可。
（免登录接口只能按 gameId 查，没法按游戏名搜索，所以这一步需要你从网页上 copy 一下。）

## 命令

| 命令 | 作用 |
|---|---|
| `python steampy_monitor.py add "<链接或gameId>" [--name 别名] [--target 100]` | 添加/更新监控项；不写 `--target` 时默认按当前价 95% 设目标价 |
| `list` | 看监控列表、目标价、最新价、历史最低 |
| `remove <gameId 或名称关键字>` | 移除监控项 |
| `once [--dry-run]` | 检查一次（适合计划任务） |
| `run [--interval 秒] [--cycles N]` | 常驻轮询，默认 300 秒一轮，带随机抖动 |
| `history [N]` | 每个游戏的价格采样与历史低点 |
| `test-notify` | 测试已启用的通知通道 |
| `set-push <地址>` / `set-push --off` | 一键配置/关闭手机推送（Bark、PushPlus、企业微信、钉钉、飞书、Server酱、ntfy），配好会自动发一条测试推送 |

## 手机端

三种玩法，按需选：

**A. 手机收提醒，电脑继续跑（最快）** —— 装个能收推送的 App，把它的 webhook 地址交给工具：

| 手机 | 推荐 | 地址长相 |
|---|---|---|
| iPhone | Bark（App Store 装 Bark） | `https://api.day.app/你的key` |
| 微信（安卓/苹果） | PushPlus（pushplus.plus 微信扫码登录拿 token） | `https://www.pushplus.plus/send?token=你的token` |
| 任意 | 企业微信 / 钉钉 / 飞书 自建群机器人 | 群机器人给的 webhook 地址 |

```bash
python steampy_monitor.py set-push "https://api.day.app/你的key"   # 配好并自动测试
python steampy_monitor.py test-notify                              # 以后可随时复测
```

**B. 搬到云端，电脑关机也能盯（GitHub Actions）** —— 把 `steampy-monitor/` 推到一个私有仓库即可：

1. 建一个 GitHub 私有仓库，把整个 `steampy-monitor/` 目录推上去（`.github/workflows/monitor.yml` 已在里面）；
2. 仓库 Settings → Secrets and variables → Actions → 新建 `STEAMPY_WEBHOOK_URL`，值填 A 里那种手机推送地址；
3. Actions 页启用 `steampy-monitor` 工作流（默认每 10 分钟跑一次 `once`，并把采样提交回仓库）。
   注意：GitHub 定时任务在仓库 60 天无提交时会自动停用，收到提醒邮件后去 Actions 点一下 Enable 即可。

**C. 直接在安卓手机上跑（Termux，手机常驻）**：

```bash
pkg install python
# 把 steampy-monitor 目录传到手机（如 Termux 里 cd 到目录）
termux-wake-lock
python steampy_monitor.py run
```

需要把 Termux 加进电池优化白名单，否则息屏后可能被系统杀掉；iOS 上无法直接常驻跑 Python，建议走 A 或 B。

## 提醒规则

- 价格 ≤ 目标价：提醒一次；之后只有**更低价**才再提醒；回到目标价以上后重置。
- 取价连续失败超过 `failure_alert_minutes`（默认 30 分钟）推一次异常，恢复后再推一次。
- 每次检查都写进 `data/prices.db`（SQLite），默认保留 180 天。

## 通知通道（`config.json` → `notify`）

默认开启 Windows 桌面通知（右下角弹窗带「打开 steampy 查看」按钮）+ 提示音。
还可以叠加：

```jsonc
"notify": {
  "desktop": true,
  "sound": true,
  "email": {
    "enabled": true, "smtp_host": "smtp.qq.com", "smtp_port": 465,
    "user": "you@qq.com", "password": "QQ邮箱授权码（不是登录密码）", "to": "you@qq.com"
  },
  "webhook": { "enabled": true, "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx" }
}
```

webhook 按 URL 自动识别格式，支持：企业微信机器人、钉钉机器人、飞书机器人、Bark（`api.day.app`）、Server酱 / PushPlus（`sctapi.ftqq.com`）、ntfy（`https://ntfy.sh/主题`）、以及通用 JSON Webhook。
改完跑 `python steampy_monitor.py test-notify` 验证。

## 几个要点

- 监控的是页面显示的**最低到手价**（接口里的 `keyTxAmt`，也就是最低价挂单的展示价），`history` 里没单独记裸价。
- `add` 时打印的「最低价库存」是最低价那条挂单的库存，库存变 0 后最低价会自动跳到下一条挂单。
- 全程只读公开分享接口 `GET https://steampy.com/xboot/steamCommon/gameShare?gameId=<id>&area=cn`，不带任何账号凭据；站点改版导致字段变化时会明确报「取价失败」而不是给出错误价格。
- 想开机自启：把 `start.bat` 的快捷方式放进 `shell:startup`；或者用计划任务定时跑 `once`。
