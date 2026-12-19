# 余额差分仪（SteamBalanceMeter）源码 · v1.1.1

本地桌面小工具：用 Python 标准库起一个只监听 `127.0.0.1` 的服务，再用 Edge/Chrome 的 `--app` 应用窗口显示一个简约的白色界面。界面分为五个页面：**筛选条件**、**库存管理**、**运行日志**、**登录助手**、**分析报告**。分析核心仍然是 `analyzer.py`（只读），库存模块是 `inventory.py`（只读），凭证加密在 `secret_store.py`，界面只是外壳。

> **全程只读**：只查询公开数据并在本地计算，不提供交易、下单、锁单或任何自动操作功能。
>
> **v1.1.0 新增**：登录凭证 DPAPI 加密 + 登录浏览器临时配置自动清理 + 「清除登录凭证」按钮；报告新增「预计售出天数」（Steam 在售挂单 ÷ 日均成交）；报告详情可「回看当前价格」，按 3 天内 / 约 7 天 / 约 14 天 / 约 30 天 / 45 天以上分档汇总推荐后的涨跌。
>
> **v1.1.1 修复**：修复点击「刷新登录状态」偶发 `failed to fetch` —— 登录检测联网时不再占住缓存锁（Steam / Buff 改为并行探测），刷新期间其它请求正常响应；本地服务看门狗不再因窗口最小化/被遮挡时浏览器降频而误退出；未预期异常改为返回可读的 JSON 错误；界面为刷新请求加了 45 秒超时和中文错误提示。

## 下载与使用（普通用户）

1. 打开本仓库的 **Releases** 页面，下载最新版的压缩包（`余额差分仪.exe`、`login_helper.py`、`secret_store.py`、`登录助手.bat`、`使用说明.txt`）。
2. 解压后双击 `余额差分仪.exe`。先去「登录助手」页登录 Steam / Buff，再回「筛选条件」点开始分析。
3. 详细操作见 Releases 里的 `使用说明.txt`；各页面说明见下方。

> 「登录浏览器」按钮依赖本机装有 Python 3 + Playwright（`pip install playwright`），需要 `login_helper.py` 与 `secret_store.py` 都和 exe 放在同一目录。没有 Python 环境时，可以用登录助手页下方的「备用登录方式」`登录助手.bat` 手动完成登录。

## 安全与隐私

- 本工具不收集、不上传任何数据；全部请求由你本机发往 Steam / Buff / SteamDT / 公开汇率接口。
- 登录凭证（Cookie）只保存在本机 `.secrets/` 下，已被 `.gitignore` 排除，**不会**进入源码仓库：
  - Windows 下用**当前 Windows 用户的 DPAPI 密钥加密**后写入（落盘格式 `DPAPI1:<base64>`），换账户或换电脑无法解密；旧版本留下的明文 Cookie 在启动时自动升级为加密格式。
  - 登录浏览器（Playwright）使用独立的临时配置目录，关闭登录浏览器后由 `login_helper.py` 自动删除，不在磁盘长期保留浏览器登录态。
  - 登录助手页提供「清除登录凭证」按钮：一键删除本机保存的 Steam / Buff 凭证、登录浏览器缓存和登录状态文件；不会删除分析报告和库存缓存。
- 请不要把 `.secrets/`、`output/`、生成的报告 HTML 或任何 Cookie / 抓包截图发给别人或提交到 Issue。
- 请遵守平台规则；使用本工具产生的账号风险由使用者自行承担。详见 [SECURITY.md](SECURITY.md)。

## 从源码运行

```bash
pip install -r requirements.txt      # 只有登录浏览器模式用到 Playwright，其余为 Python 标准库
# 可选：python -m playwright install chromium
python gui.py                        # 数据目录默认为源码所在目录，可用 SBA_APP_DIR 指定
```

需要 Python 3.10+（开发环境为 3.13）。

## 免责声明

本项目仅供学习与个人研究使用，与 Valve、Steam、网易 BUFF 无任何关联。工具仅做只读数据查询与本地计算，不提供任何交易功能。

## 目录

| 文件 | 说明 |
|---|---|
| `gui.py` | 本地服务 + 界面逻辑 + 调用 `analyzer.main()` + 库存刷新 + 拉起登录助手 + 登录状态实时检测 + 历史报告管理 + 推荐后回看 + 清除凭证 + 打包入口 |
| `ui.html` | 单页界面（纯 HTML/CSS/JS，无外部 CDN，离线可用），顶部五页切换 |
| `analyzer.py` | 只读分析核心：从 SteamDT 榜单获取候选、核对 Buff 实时价与 Steam 30 天历史、计算综合评分与预计售出天数、输出 HTML 报告与 CSV |
| `inventory.py` | 只读库存模块：以简体中文读取 Steam CS2 库存、解析可交易/冷却状态、按 Steam 最低卖单估算价值 |
| `auth_check.py` | 登录状态实时检测：只用轻量 GET 请求确认 Steam / Buff 凭证是否仍有效 |
| `secret_store.py` | 本机凭证的 DPAPI 加密存取（Windows 当前用户），兼容旧明文文件并原地升级，不联网 |
| `login_helper.py` | 登录助手：独立模式（黑色窗口按回车保存）+ `--gui` 界面模式（自动检测并保存，默认同时打开 Steam 与 Buff 登录页，退出时清理浏览器临时配置） |
| `SECURITY.md` | 安全模型、凭证存放位置、漏洞反馈方式与已知限制 |
| `icon.ico` / `icon.png` | 应用图标（512px ¥ 圆角方块，Pillow 生成） |
| `LICENSE` | GPLv3（参考了同为 GPLv3 的 AetherSwap） |

## 五个页面

- **顶部右上角**常驻 **Steam / Buff 两个登录状态胶囊**，数据来自实时检测（默认缓存 45 秒，Cookie 文件变化会自动重检）；点击胶囊或登录助手页的「刷新登录状态」会立即重新验证。状态与登录助手页里的卡片来自同一份检测结果，完全联动。
1. **筛选条件**：Buff 成本区间、候选池最低成交量、三项评分权重和高级选项全部由输入框自由填写（已去掉低价/中价/自定义预设切换）。点「开始分析」后自动跳到「运行日志」页。报告表格新增「预计售出」列：**预计售出天数 ≈ Steam 当前卖单总件数 ÷（近 30 天成交笔数 ÷ 30）**，≤7 天绿色、≤30 天常规、≤90 天提醒、更久标红；不参与评分，仅用于比较卖出的等待难度。
2. **库存管理**：参考 AetherSwap 库存管理口径（只读）。进入页面后若已有登录凭证且没有缓存（或旧缓存还是英文名称）会自动刷新，也可随时点「刷新库存」：
   - 以简体中文读取 Steam CS2 库存（`l=schinese`，物品名称显示为中文名，如「AK-47 | 红线 (久经沙场)」，悬停可见英文原名）；
   - 每件饰品按 Steam 卖单墙**最低卖价**折算成人民币（自动识别返回币种并用实时/离线汇率换算）；
   - 统计**库存总数 / 库存价值 / 税后价值（÷1.15）**，标注可出售、可交易、解禁时间和状态说明；
   - 支持按中文名 / 英文名 / assetid 搜索，按全部 / 可出售 / 不可出售 / 冷却中筛选，以及跳转 Steam / Buff 对应页面；
   - 结果缓存到 `output/inventory.json`，下次打开先显示缓存；刷新在后台线程进行，界面轮询进度（读取库存 → 查询价格 x/y）。
3. **运行日志**：分析进度条、计时、实时日志、错误提示和停止按钮都在这一页；可切到其他页，分析在后台继续。完成后自动跳「分析报告」并直接打开新生成的报告详情，回到日志页仍可看到上次完整日志和「查看分析报告」按钮。
4. **登录助手**：
   - 页面里的 **Steam / Buff / 登录浏览器三张状态卡片都是可点击按钮**：点 Steam 卡片打开 Steam 登录页，点 Buff 卡片打开 Buff 登录页，点登录浏览器卡片同时打开两者；登录浏览器已经开着时点击会把对应标签页切到前台或新开标签页。
   - 点击「打开登录浏览器」或开始新登录时，由 `gui.py` 启动 `login_helper.py --gui`（无控制台窗口，Playwright 弹出独立浏览器），默认**同时打开 Steam 和 Buff 两个登录标签页**（Steam 在前台）。
   - 助手每 0.8 秒读取浏览器 Cookie，一旦检测到 Steam 登录就自动用 DPAPI 加密写入 `.secrets/steam_cookie.txt`，检测到 Buff 登录则写入 `.secrets/buff_cookie.txt`，并通过 `.secrets/login_state.json` 向界面汇报状态与已打开的标签页；界面点「完成并关闭登录窗口」时写 `login_done.flag`，助手关闭浏览器并删除 `browser_profile` 临时配置后退出。内容未变化的 Cookie 不会重复写盘。
   - 卡片上方有「↻ 刷新登录状态」按钮、上次检查时间与「清除登录凭证」按钮（红色链接，弹窗确认后调用 `POST /api/auth/clear`，删除凭证、浏览器临时配置和登录状态文件，保留报告与库存缓存）；页面下方保留“备用登录方式”（原来的 `登录助手.bat`）。
5. **分析报告**：
   - **一级页面（历史列表）**：每次分析成功都会自动归档一份带时间戳的报告（`output/reports/<id>/`，含 `report.html`、`top_items.csv`、`meta.json`），按生成时间倒序以卡片列出名称、时间、成本区间、校验/评分件数、平均分与最高分评级。首次启动会把旧版 `output/report.html` 自动导入为一份历史报告（只导入一次）。有回看记录时，列表顶部显示「推荐后回看」汇总条（按 3 天内 / 约 7 天 / 约 14 天 / 约 30 天 / 45 天以上分档的样本加权平均涨跌），卡片上也会追加一行「回看 · 第 N 天：均价 ±x% · n 件」。
   - **二级页面（报告详情）**：点击任意报告卡片进入，顶部显示「← 全部报告」、报告名称、摘要、浏览器打开 / 打开 CSV / 输出文件夹以及「⋯」菜单，正文用同源 `<iframe src="/report/<id>">` 嵌入并注入浅色主题；分析完成后会自动进入新报告的详情。若本次全部“数据不足”，详情顶部显示提示条和「去登录助手页」按钮。
   - **推荐后回看（本地回测）**：详情页顶部有「推荐后价格回看」面板，点「回看当前价格」后，取这份报告 `top_items.csv` 里前 10 件有 Steam 价格的饰品，重新查询当前 Steam 最低价，计算每件涨跌幅并显示平均涨跌、上涨/下跌件数、失败件数与逐件明细；结果写入 `meta.json["backtest"]` 并缓存 6 小时（再次点击可强制重查）。它只做价格前后对比，不含手续费、成交概率和资金时间成本，不构成收益承诺。
   - **「⋯」菜单**：每张卡片和详情页右上角都有「⋯」，点击后显示 **重命名 / 分享 / 删除**（删除为红色）。重命名弹出输入框（最多 60 字，写回 `meta.json`）；分享会把该报告导出为可单独打开的 HTML 文件到 `output/分享/<报告名>.html`，弹窗里可打开文件或所在文件夹；删除前有确认弹窗，确认后永久删除该报告目录。

## 已知限制（如实说明）

- **评分是人工设定的加权规则，不是机器学习模型**：默认 利润率 40% + 价格稳定性(CV) 35% + 月成交量 25%，可在界面自由改权重；分项阈值见报告内说明。
- **「利润」指 Steam 钱包余额增值**，Steam 余额不能提现；报告中的预计利润率 = 税后 Steam 余额相对 Buff 实时最低价的增幅，未计 Buff 提现/手续费与资金时间成本。
- **预计售出天数**是按当前 Steam 卖单总量与近 30 天成交笔数做的静态估算，假设按最低价成交、成交速度不变；遇到价格波动、活动或大量抛售会明显偏离实际。
- **回看样本有限**：只回看每份报告前 10 件有价的饰品，只对比 Steam 最低价，不等同于真实成交；样本少时统计意义有限，需要多份报告跨时间积累才有参考价值。
- 需要登录 Steam 才能读到 30 天历史；凭证过期时会显示“登录已过期/数据不足”，属于预期行为。

## 运行方式

```bash
# 开发模式：直接用解释器运行，数据目录用环境变量指定
SBA_APP_DIR="path/to/data" python gui.py
# 可选环境变量：
#   SBA_NO_OPEN=1            不弹出窗口（调试）
#   SBA_PORT=8765            固定端口（调试）
#   SBA_PYTHON=...           指定运行登录助手的 Python
#   SBA_HELPER_HEADLESS=1    登录助手无头模式（仅自动化测试）
```

程序目录约定：`.secrets/steam_cookie.txt`、`.secrets/buff_cookie.txt`（Windows 下为 DPAPI 密文）、`output/` 都在 exe/脚本所在目录。旧版明文 Cookie 在启动时自动加密迁移。

## 打包 exe

```bash
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name SteamBalanceMeter --icon icon.ico ^
  --add-data "ui.html;." --add-data "icon.ico;." ^
  --hidden-import analyzer --hidden-import inventory --hidden-import secret_store gui.py
```

产物是 `dist/SteamBalanceMeter.exe`，改名为 `余额差分仪.exe` 放进程序目录即可（约 9.8 MB，只用 Python 标准库）。注意：`login_helper.py`（以及它依赖的 `secret_store.py`、`登录助手.bat`）不打进 exe，需与 exe 放在同一目录；它依赖本机 Python + Playwright（查找顺序：`SBA_PYTHON` 环境变量 → `../AetherSwap/.venv` → `../.venv` → `.venv` → `python` → `py -3`）。

Release 附件同时提供 `SHA256SUMS.txt`，下载后可核对压缩包与 exe 的哈希。

## 本地接口

- `GET /api/status`：实时登录状态（`auth`，含 Steam / Buff）、版本号 `app_version`、报告数量、是否有报告在跑。
- `GET /api/auth/status?force=1`：强制重新检测登录状态（不带 `force` 时使用缓存）；Steam 用 `steamcommunity.com/chat/clientjstoken` 判断凭证是否有效并返回账号名，Buff 用 `/account/api/user/info/v2` 判断 `user_info` 是否非空。
- `POST /api/auth/clear`：删除本机凭证（`.secrets/` 下 Cookie、登录状态文件、`browser_profile`），保留报告与库存缓存；返回被删除项和新的登录状态。
- `POST /api/run` / `POST /api/stop`、`GET /api/job?after=N`：启动、停止、轮询日志与进度（完成后 `job.report_id` 指向新归档的报告）。
- `GET /api/reports`、`POST /api/reports/rename`、`POST /api/reports/share`、`POST /api/reports/delete`：历史报告列表（含摘要与已缓存的 `backtest`）与重命名 / 导出分享 HTML / 删除；响应附带 `backtest_stats`（各时间档的汇总涨跌）。
- `POST /api/reports/backtest`（`{id, force?}`）：回看该报告前 10 件推荐饰品，调用 Steam 卖单接口取当前最低价，与 `top_items.csv` 的报告时价格对比，结果写入 `meta.json["backtest"]`；6 小时内默认用缓存，`force: true` 强制重查。
- `GET /api/result`、`GET /report`、`GET /report/<id>`：报告摘要与报告 HTML（旧 `/report` 返回最新一份）。
- `GET /api/inventory`：返回库存快照（中文字段 `name`、英文原名 `name_en`、是否已中文化 `names_localized`、计数、总价值、税后价值、刷新进度/错误、上次更新时间）。
- `POST /api/inventory/refresh`：后台线程刷新库存（Steam 未登录或凭证过期时返回错误提示）。
- `POST /api/open`：打开 CSV / 报告文件夹 / 浏览器报告 / 分享文件或文件夹（均限制在输出目录内）/ 备用登录助手。
- `GET /api/login/status`、`POST /api/login/start`、`POST /api/login/finish`、`POST /api/login/open`：登录助手状态查询（含实时登录状态与已打开标签页）、启动、完成、打开指定登录页（`target` 为 `steam` / `buff` / `both`；已运行时通过 `.secrets/login_cmd.json` 通知助手切换或新开标签页）。
- `POST /api/heartbeat`、`POST /api/close`：心跳与退出。关闭窗口时 `pagehide` 调用 `/api/close` 立即退出；任何请求都会刷新“最近活跃时间”，连续 10 分钟完全无心跳也无请求才兜底退出（避免浏览器最小化后计时器降频导致误杀本地服务）。

## 实现要点

- 点“开始分析”后，`/api/run` 校验参数并在后台线程里调用 `analyzer.main(argv)`，用 `redirect_stdout` 把 print 输出转成日志行并解析 `[i/N]` 进度；停止按钮通过一次性的 `KeyboardInterrupt` 让分析器保存已完成部分；成功后把 `output/report.html`、`top_items.csv`、`latest.json` 摘要归档为 `output/reports/r-YYYYMMDD-HHMMSS/`。
- 登录状态实时检测：Steam 请求 `chat/clientjstoken`（已登录返回 `logged_in: true` 和账号名，过期返回 `logged_in: false`），Buff 请求 `account/api/user/info/v2`（`code: OK` 且 `user_info` 非空才算有效）；检测结果带 45 秒缓存，并用 Cookie 文件的 `mtime/size` 做签名，登录助手保存新凭证后自动重检。
- 库存刷新：`inventory.py` 用 `analyzer.http_request` 只读 GET `steamcommunity.com/inventory/{steamid}/730/2|16?l=schinese`，用 `steamLoginSecure` Cookie 中 `steamid||token` 的前半段作为 Steam ID；描述里的 `market_name` 即中文名称（含磨损），`market_hash_name` 保留英文用于查价与链接；随后对可上架物品用 `analyzer.fetch_steam_orderbook` 多线程取最低卖价并统一换算成人民币。全程只读，不修改库存、不下单。
- 登录助手命令通道：`gui.py` 写 `.secrets/login_cmd.json`（`{seq, target}`），助手主循环每 0.8 秒检查一次，发现新 `seq` 就按 `target` 在同一个浏览器上下文里复用/新建标签页。
- 界面启动后每 2 秒给 `/api/heartbeat` 发心跳，窗口重新可见 / 获得焦点时立即补发；关闭窗口触发的 `pagehide` 会调用 `/api/close`。
- 登录状态检测（`_auth_status`）联网探测时**不持有缓存锁**，Steam 与 Buff 并行探测，同一时间只跑一轮；强制刷新接口在前端有 45 秒超时，失败时给出中文提示而不是英文 `Failed to fetch`。
- 登录助手子进程用 `CREATE_NO_WINDOW` 启动，不弹黑色控制台；日志写到 `.secrets/login_helper.log`，状态写到 `.secrets/login_state.json`。
- 凭证加密：`secret_store.py` 用 `ctypes` 调用 Windows DPAPI（`CryptProtectData` / `CryptUnprotectData`，`CRYPTPROTECT_UI_FORBIDDEN`，仅当前用户密钥）；`analyzer._load_cookie`、`gui._load_cookie_text`、`gui._cookie_names` 与 `login_helper._save` 全部经它读写；读旧明文兼容、`gui` 启动时 `migrate_plaintext` 原地升级。`login_helper` 退出时 `_cleanup_profile` 重试删除 `browser_profile`。
- 预计售出天数：`verify_item` 末尾用 `estimate_sell_days(steam_total_volume, monthly_trades)` 计算并写入 `sell_days`；同时在 `CSV_FIELDS` / `CSV_HEADERS_CN` / `flatten_row` / `write_html` 表格（第 17 列「预计售出」）输出。
- 推荐后回看：`gui._backtest_report` 读取 `top_items.csv`（用 `CSV_HEADERS_CN` 反查中文表头 → 内部字段），用 `ThreadPoolExecutor(3)` 调用 `analyzer.fetch_steam_orderbook` 取当前最低价（自动换算人民币），把逐件结果、均值、涨跌家数、失败项、`days_elapsed` 与时间档写入 `meta.json["backtest"]`；`_backtest_stats` 按 `b0/b7/b14/b30/b45` 合并各报告的样本加权平均。
- 界面上的参数直接对应 `analyzer.py` 的命令行参数：`--min-price/--max-price/--min-volume/--weight-profit/--weight-cv/--weight-volume/--verify-top/--top`。

## 想改界面 / 增加参数

- 改样式或文案：编辑 `ui.html`；改参数校验或新接口：编辑 `gui.py`；改库存读取/估价逻辑：编辑 `inventory.py`。
- 新增筛选参数时：在 `ui.html` 增加输入框并在 `collect()` 里校验，在 `gui.py` 的 `_validate()` 与 `_build_argv()` 里映射到 `analyzer.py` 的对应参数，重新打包即可。
