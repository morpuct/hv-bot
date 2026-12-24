# hv-bot — HentaiVerse 自动战斗控制面板

纯 HTTP（urllib）直连 HentaiVerse，不依赖浏览器/Playwright；单文件 `hv_panel.py`，只依赖 Python 标准库。
自带 Web 面板：启动 / 停止、日志、掉落统计、CR 实时显示，每天 08:00（北京时间）自动跑一轮主世界。

## 文件

- `hv_panel.py` — 面板 + 机器人全部逻辑
- `config.example.json` — 配置模板（复制成 `config.json` 再填）
- `items_zh.json` — 掉落物中文名对照
- `Dockerfile` / `docker-compose.yml` — 容器部署
- `.github/workflows/build.yml` — 打 tag `v*` 自动构建并推送 Docker Hub

## 配置（config.json）

```json
{
  "accounts": [
    {
      "id": "a1",
      "name": "主号",
      "cookie": "ipb_member_id=...; ipb_pass_hash=...; ipb_session_id=...; sk=...; cf_clearance=...",
      "enabled": true
    }
  ],
  "proxy": "http://127.0.0.1:8080",
  "character": "",
  "min_stamina": 70,
  "riddle": {
    "enabled": false,
    "base_url": "http://127.0.0.1:8000/v1",
    "api_key": "",
    "model": "your-vision-model"
  },
  "notify": {
    "enabled": false,
    "webhook_url": "http://127.0.0.1:9000/webhook?apikey=xxx",
    "title": "HentaiVerse 挂机"
  },
  "auto_loop": true,
  "eh_proxy": "http://127.0.0.1:8081",
  "auth": {
    "username": "admin",
    "password": ""
  }
}
```

- `min_stamina` 体力阈值。竞技场体力保底不用配：按当前等级查表自动算（可用场数×回合×0.03，取整+1；满级 14 场 890 回合约 28 点），**压榨界下限 = min_stamina + 这个保底**（阈值之上再加，保证留着打竞技场的体力）；每天 08:00 Dawn 前 2 小时起不打压榨界（也不打浴血擂台），让体力攒回下限以上再等刷新。
- `accounts`：账号列表 `[{id,name,cookie,enabled}]`，一个号一套 cookie；旧配置只有单个 `eh_cookie` 会自动迁移成 `accounts[0]`。每个账号有自己的 `drops_<id>.json` / `totals_<id>.json`。
- `cookie`：登录 e-hentai 后 F12 的整个 Cookie 串。浏览器登录 e-hentai 后 F12 → 网络 → 任意请求的 `Cookie` 整串（HttpOnly，`document.cookie` 看不到）。HV 登录只认这个。
- `proxy`：HTTP 代理；海外直连可留空。
- `min_stamina`：体力低于此值就不开新战斗（默认 70，体力 60–99 是 Great 状态有 +100% 经验，阈值设 70 能保证整场打完都不会掉到 60 以下）。
- `auto_loop`：默认 `true`。连续模式——一轮结束有 CR/EXP 收益就自动开下一轮；体力低于 `min_stamina` 时每 10 分钟看一次，等到回上来（1 点/小时）继续；连续无收益或手动停止才结束。
- `riddle`：可选。开了以后遇到 RiddleMaster 小马验证会用视觉模型（OpenAI 兼容 `/chat/completions`）自动作答；关着就空选提交。注意 EHWiki 说明谜题图可追溯到账号，是否外发自行判断。
- `eh_proxy`：可选。e-hentai.org 请求（每日 Dawn 触发、GP 行情）单独走的代理，默认同 `proxy`。E-Hentai 对出口 IP 限速严，建议单独给 e-hentai 一个出口。
- `notify`：可选。每天第一次跑完把当日战报 POST 到 webhook（当日已推过不重复；出错仍推；推送前自动脱敏）。内容：等级/难度/体力/CR、本轮与今日/累计收益、今日掉落、GP 估算（按 GP Exchange 24h 均价换算今日/持有/累计 CR 各可换多少 GP）、令牌/可用经验、难度变化、出错原因。任意 webhook 服务都行：POST JSON `{"title","text","message"}`。面板 `POST /api/notify` 可手动触发。

## 运行

```bash
# 直接跑
python3 hv_panel.py          # 监听 0.0.0.0:18085

# 或者容器（config.json 放在同目录）
docker compose up -d
```

打开 `http://<host>:18085`。镜像：`morpuct/hv-bot:latest`。

## 每轮执行逻辑

1. 读状态（体力 / 等级 / 难度 / CR / 令牌 / 可用经验）
2. 体力 < `min_stamina` → 跳过
3. 战前：自动加点（`auto_attr`，默认开）、修装备（缺 scrap 会先去 Item Shop 按 100 CR/个 买）、检查回复药数量、换装
4. 竞技场（`?s=Battle&ss=ar`）从低到高逐个打，打到失败或体力不足
5. 有鲜血令牌且体力 >70 → 浴血擂台（`ss=rb`）
6. 体力还有 → 压榨界（`ss=gr`）反复打，直到体力到阈值；战斗中弹 RiddleMaster 小马验证会自动处理并续打
7. 战后：修理（缺 scrap 自动去 Item Shop 买）、换装、Salvage（拆解）Crude/Fair 低品质装备换 scrap（`auto_clean`）
8. 结算解析（`gain N Credits` / `gain N EXP` / 掉落）写进当日统计，面板实时显示 CR

### 难度策略

- 竞技场整场打赢 → 难度升一档（封顶为当前等级在设置页已解锁的最高档）
- 任何一场输（竞技场 / 压榨界 / 续打）→ 难度降一档；压榨界里输了降档后继续刷（已是最低档也继续刷）
- 本版本难度：normal x1、hard x2、nightmare x3、hell x5、nintendo x10；iwbth x15（100 级解锁）、pfudor x20（200 级解锁）

### 换装策略

- 护甲槽（11 身体 / 12 腿 / 13 头 / 14 手 / 15 脚）：重甲（Plate / Chain / Reactive / Power）> 轻甲 > 布甲，同类型挑品质高
- 主手（槽 1）：单手武器（Shortsword / Dagger / Axe / Wakizashi / Rapier / Club）优先
- 副手（槽 2）：盾（Buckler / Kite Shield / Tower Shield / Force Shield）优先
- 当前装备耐久 ≤20% 且槽里有别的 → 换另一件
- 只跑主世界（Persistent），不做异世界

## 面板 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 控制面板页面 |
| GET | `/api/state` | 状态：worlds / options / stats / logs |
| GET | `/api/drops` | 今日掉落 + credits + exp |
| GET | `/api/drops/export` | 导出 CSV |
| POST | `/api/start` | body `{"world":"main"}` 启动一轮 |
| POST | `/api/stop` | body `{"world":"main"}` |
| POST | `/api/options` | body `{"auto_clean":true,"auto_attr":true,...}` |
| POST | `/api/drops/clear` | 清空今日统计 |
| GET | `/api/reload` | 重启进程 |

## HV 协议要点

- 文本/数字是 CSS 雪碧图字体（`<div class="c5s"></div>`），先解码：`c3x`/`c5x`→字母，`c4[0-9]`→数字，`c59`→空格，`c4a`→`.`，`c4m`→`:`；见 `text_of()`
- 开局：GET `?s=Battle&ss=ar|rb|gr` → 读 `#initform` 隐藏字段 `initid` + `postoken` + `init_battle(id)` → POST 原 URL
- 战斗回合：POST `/json`，`{"type":"battle","method":"action","token":...,"mode":"attack","target":N,"skill":0}`；`battle_token` 在战斗页 HTML 里 `var battle_token = "..."`，页面重载失效要重读
- 战斗中任何 URL 都返回战斗页（只有 `battle_token`，没有 `#initform`）：此时不要走开局表单
- 前先检查 scrap，缺了自动去 Item Shop 买（100 CR/个）再修；修理：POST `/?s=Bazaar&ss=am&screen=repair&filter=equipped`（`postoken` + `eqids[]`）
- 卖装备：POST `/?s=Bazaar&ss=am&screen=sell`（`postoken` + `eqids[]`）
- 难度：POST `/?s=Character&ss=se` with `difflevel=N`（先序列化页面其余表单字段）
- 换装：POST `/?s=Character&ss=eq` with `postoken` + `equip_slot` + `action=equip` + `eqids[]`
- 节流：请求间隔 ≥0.35s；返回 `state lock limiter in effect` 等 5s
- RiddleMaster：页面含 `id="riddleform"`，图在 `/riddlemaster?uid=...`，答完 POST `riddleanswer[]=ts|ra|fs|rd|pp|aj` + `riddlesubmit=Submit Answer`

## 已知

- 浴血擂台代码照文档写的，令牌为 0 时未实测
- 不回改 HV 设置页的 Auto-Sell，靠战后自己卖
- 只按品质/类型偏好换装，不逐条比属性
