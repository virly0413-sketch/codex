# 多人远程授权：只分享授权链接

此版分为两端：

- **授权服务**部署在有 HTTPS 域名的服务器上，只保存加密的频道 OAuth 凭据，不接收或保存收益表格。
- **管理员程序**仍在你自己的电脑上读取最新版 Excel。管理员选择一个或多个频道生成一条授权链接，只把链接发给对应负责人。对方在浏览器逐个完成 Google 授权，页面不展示收益或表格；管理员再从服务读取收益并写入本地 Excel。

## 需要准备

1. 一个稳定的公网 **HTTPS** 地址，例如 `https://auth.example.com`；服务器还需要持久化存储（SQLite 文件及其 WAL 文件），不能每次重启就清空。
2. Google Cloud 项目启用 **YouTube Data API v3** 和 **YouTube Analytics API**。配置 OAuth 同意屏幕，授权者若在测试模式下须加入“测试用户”。
3. 创建 OAuth 客户端，类型必须选 **Web 应用**（远程版不能用旧版桌面客户端）。把授权重定向 URI 精确设为 `https://auth.example.com/oauth/callback`。下载 JSON，命名为 `web_client_secret.json`，只放服务器，不发给频道负责人。
4. 为服务器设置两个不同的私密值：`ADMIN_API_KEY`（至少 32 字符）和 `FERNET_KEY`。可分别运行：

   ```sh
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

   请妥善备份 `FERNET_KEY`；丢失后已授权的令牌无法解密。不要把这些值发给授权人。

## 部署授权服务

可以使用支持 HTTPS、持久磁盘和私密环境变量的平台。包内提供 `Dockerfile`，服务默认监听容器的 3000 端口。将 `remote.env.example` 中的示例改为真实值，作为平台私密环境变量设置；**不要将真实密钥写进公开仓库**。`GOOGLE_WEB_CLIENT_JSON` 指向服务器上挂载的 Web OAuth JSON。

若使用自己的 Linux 服务器和 Docker，可在本目录构建，然后在 HTTPS 反向代理后面启动：

```sh
docker build -t youtube-revenue-auth .
docker run -d --name youtube-revenue-auth --restart unless-stopped \
  --env-file /secure/remote.env \
  -v /secure/auth_data:/data \
  -v /secure/web_client_secret.json:/run/secrets/web_client_secret.json:ro \
  -p 127.0.0.1:3000:3000 youtube-revenue-auth
```

把 `https://auth.example.com` 的 HTTPS 请求反向代理到 `127.0.0.1:3000`。上述目录和域名是示例，需换成自己的。部署后访问 `https://auth.example.com/health`，应返回 `{"ok":true}`。**不要直接把无 HTTPS 的 3000 端口公开给授权人**。

## 管理员操作

1. 在自己的 Windows 电脑解压程序包，双击 `start_windows.bat`，选择最新版《YouTube排期表 - 杭州.xlsx》。不需要把 Excel 上传到授权服务。
2. 在列表中选中要由**同一人**授权的多个频道，点击“生成选中频道的远程授权链接”。第一次输入授权服务 HTTPS 根地址和 `ADMIN_API_KEY`。复制生成的链接，只发给该负责人。链接默认 72 小时有效。
3. 对方打开链接，点击“前往 Google 授权”，在 Google 页面选择对应频道账号或品牌账号。每授权完一个频道，页面会提示下一个；全部完成后只显示“授权完成”。
4. 点击“刷新远程授权状态”检查进度，再点击“从远程授权更新收益”。未选择频道时处理全表，有选择时只处理选中频道。程序只把频道 ID 对得上、API 实际返回的 2026 年 11 月每日 USD 预估收益写入本地新 Excel。

新版表里 `Story Theater` 和 `Supreme Hero Flicks` 的排期表 C 列缺少频道链接。**先在 C 列填入准确的 `https://www.youtube.com/channel/UC...` 地址**，才能为这两个频道生成远程授权链接。不能靠名称猜测频道 ID。

## 权限与数据

- 邀请页面只包含本次要授权的频道名称和进度，不提供下载表格、查看收益或调用管理员接口的入口。
- 授权服务用频道 ID 核验 Google 返回的实际频道；选错频道不会保存凭据。服务只为收到有效邀请的频道保存加密令牌。
- 收益接口必须提供 `ADMIN_API_KEY`；管理员程序只在内存中保留此密钥，不写入配置文件。管理员电脑上的原表不被覆盖。
- 收益为 YouTube Analytics 的 `estimatedRevenue`，可能受报表延迟或后续修正影响。API 未返回的日期保持原样；失败频道不写入。
- OAuth 同意屏幕若处于 Google 的测试模式，授权可能需要重新进行；生产使用时按 Google 的应用发布与验证要求配置。
