# hv-bot — HentaiVerse 自动战斗控制面板

纯 HTTP（urllib）直连 HentaiVerse，不依赖浏览器/Playwright；单文件 `hv_panel.py`，只依赖 Python 标准库。
自带 Web 面板：启动 / 停止、日志、掉落统计、CR 实时显示，默认每天 08:00（北京时间）启动主世界，可用 `run_at` 修改；只跑一轮请关闭 `auto_loop`。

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
- `options.grind_follow_arena`：压榨界难度是否跟随竞技场档（默认 `true`，与分享版一致）；`false` 时压榨界每场用本等级最高可选档。面板「主世界战斗」卡片里有同名开关。
- `accounts`：账号列表 `[{id,name,cookie,enabled}]`，一个号一套 cookie；旧配置只有单个 `eh_cookie` 会自动迁移成 `accounts[0]`。每个账号有自己的 `drops_<id>.json` / `totals_<id>.json`。
- `cookie`：登录 e-hentai 后 F12 的整个 Cookie 串。浏览器登录 e-hentai 后 F12 → 网络 → 任意请求的 `Cookie` 整串（HttpOnly，`document.cookie` 看不到）。HV 登录只认这个。
- `proxy`：HTTP 代理；海外直连可留空。
- `min_stamina`：体力低于此值就不开新战斗（默认 70，体力 60–99 是 Great 状态有 +100% 经验，阈值设 70 能保证整场打完都不会掉到 60 以下）。
- `auto_loop`：默认 `true`。连续模式——一轮结束有 CR/EXP 收益就自动开下一轮；体力低于 `min_stamina` 时按 `poll_sec` 设定的间隔检查，等到回上来（1 点/小时）继续；连续无收益或手动停止才结束。
- `riddle`：可选。开了以后遇到 RiddleMaster 小马验证会用视觉模型（OpenAI 兼容 `/chat/completions`）自动作答；关着就空选提交。注意 EHWiki 说明谜题图可追溯到账号，是否外发自行判断。
- `eh_proxy`：可选。e-hentai.org 请求（每日 Dawn 触发、GP 行情）单独走的代理，默认同 `proxy`。E-Hentai 对出口 IP 限速严，建议单独给 e-hentai 一个出口。
- `notify`：可选。停机时把战报 POST 到 webhook，升级、难度变化或竞技场结算可另发事件。内容：等级/难度/体力/CR、本轮与今日/累计收益、今日掉落、GP 估算（按 GP Exchange 24h 均价换算今日/持有/累计 CR 各可换多少 GP）、令牌/可用经验、难度变化、出错原因。任意 webhook 服务都行：POST JSON `{"title","text","message"}`。面板 `POST /api/notify` 可手动触发。

## 运行

```bash
# 直接跑
python3 hv_panel.py          # 监听 0.0.0.0:18085

# 或者容器（config.json 放在同目录）
docker compose up -d
```

打开 `http://<host>:18085`。镜像：`morpuct/hv-bot:latest`。

## 0.4.0 运行与升级

升级前备份脚本、配置、掉落和累计统计。示例 Compose 将 `./hv-bot` 整目录挂到 `/app`，所以请将对应版本的 `hv_panel.py` 和 `items_zh.json` 放到挂载目录，保留原 `config.json`，不要用示例覆盖它。仅拉取镜像不会更新挂载中的代码。首次使用请先配置登录密码并限制面板访问范围。

- **竞技场**：按记忆档开打，当天首次明确失败后降一档继续，全部打完且全胜才升档。浴血擂台沿用当时的游戏难度，有令牌且有可打挑战才进场。
- **压榨界**：每场开打前确认难度后开新场，读回确认失败则停止。默认 `options.grind_follow_arena=true` 跟随竞技场记忆档（`arena_diff`，即分享版行为）；面板开关可关闭，改成每场用本等级最高可选难度。胜负不影响竞技场档。预留竞技场所需体力，刷新前两小时不新开擂台或压榨界。
- **手动单场**：按竞技场、浴血擂台、压榨界顺序选择第一个可打项。不会连打、卖装或改变竞技场记忆档。它是实战，仍会消耗体力、挑战次数或令牌，压榨界按当前难度设置执行。
- **换装与加点**：每场前和整轮结束检查。主手只换西洋剑、副手只换盾，穿重甲后不换回轻甲或布甲；同分保留当前装备。按力量、耐力、灵巧、敏捷、智慧、智力顺序选第一个能加的属性，每加一点重新判断，最多 40 点/次。
- **生命药水**：与饮剂分开统计，少于 3 瓶时按预算补至 5 瓶；有库存时设置到战斗第 1 槽并复核，可能替换原槽物品。
- **清理与维修**：`options.auto_clean` 开启后，整轮结束直接卖店，默认只卖损坏的闲置装备。若同时打开 `options.sell_all_spare`，**全部可售闲置装备（包括完好备件）也会卖掉，无法撤销**。`options.auto_repair` 默认关闭，开启后只修完全损坏的在用主副手、重甲。另开 `options.repair_buy_extra` 才允许在预算内购买缺少的废料并每种多买 5 个。

离线测试（在源码目录）：`python3 -B -m unittest -q test_hv040`。测试不会连接游戏或加载部署中的配置。

## 面板 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 控制面板页面 |
| GET | `/api/state` | 状态：worlds / options / stats / logs |
| GET | `/api/drops` | 今日掉落 + credits + exp |
| GET | `/api/drops/export` | 导出 CSV |
| POST | `/api/start` | 按 `acct` 和 `world` 启动；可附加 `"single":true` 只打一场 |
| POST | `/api/stop` | 按 `acct` 和 `world` 停止 |
| POST | `/api/options` | body `{"auto_clean":true,"auto_attr":true,...}` |
| POST | `/api/drops/clear` | 清空今日统计 |
| GET | `/api/reload` | 重启进程 |

## HV 协议要点

- 文本/数字是 CSS 雪碧图字体（`<div class="c5s"></div>`），先解码：`c3x`/`c5x`→字母，`c4[0-9]`→数字，`c59`→空格，`c4a`→`.`，`c4m`→`:`；见 `text_of()`
- 开局：GET `?s=Battle&ss=ar|rb|gr` → 读 `#initform` 隐藏字段 `initid` + `postoken` + `init_battle(id)` → POST 原 URL
- 战斗回合：POST `/json`，`{"type":"battle","method":"action","token":...,"mode":"attack","target":N,"skill":0}`；`battle_token` 在战斗页 HTML 里 `var battle_token = "..."`，页面重载失效要重读
- 战斗中任何 URL 都返回战斗页（只有 `battle_token`，没有 `#initform`）：此时不要走开局表单
- 补购废料需独立开启并核对预算；修理：POST `/?s=Bazaar&ss=am&screen=repair&filter=equipped`（`postoken` + `eqids[]`）
- 卖装备：POST `/?s=Bazaar&ss=am&screen=sell`（`postoken` + `eqids[]`）
- 难度：POST `/?s=Character&ss=se` with `difflevel=N`（先序列化页面其余表单字段）
- 换装：POST `/?s=Character&ss=eq` with `postoken` + `equip_slot` + `action=equip` + `eqids[]`
- 节流：请求间隔 ≥0.35s；返回 `state lock limiter in effect` 等 5s
- RiddleMaster：页面含 `id="riddleform"`，图在 `/riddlemaster?uid=...`，答完 POST `riddleanswer[]=ts|ra|fs|rd|pp|aj` + `riddlesubmit=Submit Answer`

## 已知

- 浴血擂台代码照文档写的，令牌为 0 时未实测
- 不回改 HV 设置页的 Auto-Sell，靠战后自己卖
- 只按品质/类型偏好换装，不逐条比属性
