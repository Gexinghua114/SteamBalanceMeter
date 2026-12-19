# 安全说明（Security Policy）

## 这个工具会接触什么数据

| 数据 | 是否读取 | 存放位置 | 是否离开本机 |
|---|---|---|---|
| Steam / Buff 登录 Cookie | 仅在你主动登录后读取 | 本机程序目录 `.secrets/*.txt`，Windows 下 DPAPI 加密 | 否（仅作为 `Cookie` 头发给 Steam / Buff 自家接口） |
| Steam 库存 / 市场卖单 / 30 天历史 | 是（只读 GET） | `output/` 下的报告与 `inventory.json` | 否 |
| Buff 卖单页最低价、SteamDT 公共榜单、公开汇率 | 是（只读 GET） | `output/` 下的报告 | 否 |
| 你的账号密码 | **不读取、不保存** | — | — |

- 程序只监听 `127.0.0.1`，不开放局域网/外网端口；仅调用本机浏览器打开界面。
- 没有任何交易、下单、锁单、修改库存的请求；没有统计/遥测/自动更新。
- 全部外部请求目标可在源码中搜索：`steamcommunity.com`、`steamcommunity.com/market`、`buff.163.com`、`steamdt.com`、`open.er-api.com`。

## 凭证如何保护

1. **加密落盘（Windows）**：`secret_store.py` 通过 `CryptProtectData`（DPAPI，当前用户密钥）加密 Cookie，文件内容形如 `DPAPI1:<base64>`；换一个 Windows 账户或换一台电脑无法解密。旧版本留下的明文 Cookie 在 `余额差分仪.exe` 启动时自动升级加密。
2. **登录浏览器不留存**：登录助手（Playwright）使用 `.secrets/browser_profile` 临时配置目录，关闭登录浏览器后自动删除（会重试几次等待文件解锁）。
3. **一键清除**：登录助手页「清除登录凭证」调用 `POST /api/auth/clear`，删除 `steam_cookie.txt`、`buff_cookie.txt`、`login_state.json`、`login_cmd.json`、`login_done.flag` 与 `browser_profile`；保留分析报告与库存缓存。
4. **不入库**：`.gitignore` 排除了 `.secrets/`、`output/`、`*.exe`、打包产物；提交历史中不含任何凭证。

### 仍需要注意的边界

- DPAPI 能防止文件被直接复制/同步/误上传后泄露，但**不能防御以你的 Windows 账户运行的恶意程序**（例如木马读取内存或同用户解密）。
- 登录助手会把 Cookie 作为请求头发送给 Steam / Buff 的公开接口——这是“读取 30 天历史”的必要条件，也是使用任何第三方 Steam 工具都无法避免的。
- 建议：不要在公用电脑上登录；测完可随时点「清除登录凭证」；如果怀疑凭证泄露，在 Steam「设置 → 安全」和 Buff 上退出所有登录即可让旧 Cookie 失效。日常使用建议用不存放大量余额的小号。
- 发布包未做代码签名（个人项目无付费证书）。请只从本仓库 Releases 下载，并用 `SHA256SUMS.txt` 校验；也可以按 README 的打包命令从源码自行构建。

## 报告与分享文件

- `output/reports/<id>/` 与 `output/分享/*.html` 可能包含你的账号名/登录状态文案、库存与推荐列表，**分享给他人前请确认内容**；`.secrets/` 里的凭证不会写入报告或分享文件。

## 运行环境与依赖

- 运行界面与分析只依赖 Python 标准库；登录浏览器模式依赖本机 Python + Playwright（`pip install playwright`）。
- 没有任何 `pip install` 之外的自动下载、自动更新行为。

## 反馈安全问题

请**不要**在公开 Issue 里贴出 Cookie、`.secrets` 文件、报告里的账号信息或抓包原文。请通过 GitHub 的私密漏洞报告（Security → Report a vulnerability）或仓库作者公布的联系方式反馈，并说明版本号、复现步骤与影响范围。
