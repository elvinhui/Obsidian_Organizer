# ScreenTime Agent (Phase 2.6 自研 APK)

极简 Android 屏幕时间上报客户端：
- 仅使用系统 `UsageStatsManager` 采集昨日 `00:00–24:00` 各 App 前台时长与解锁次数。
- 不采集通知内容、位置或任何其他隐私数据。
- 服务器地址与 `X-API-Key` 在 App 设置页手动填写并保存在本机私有存储，不硬编码、不进仓库。
- `WorkManager` 每天中午 `12:00` 定时上报 + 每 `6` 小时周期巡检（带网络约束与指数退避重试），并监听 `BOOT_COMPLETED` 与 `USER_PRESENT`（解锁静默触发）；任一触发时若距上次成功上报 `> 20` 小时即后台静默补传近 3 天数据（单飞锁 + 20 小时节流防重复上报）。
- 主界面直接展示「上次成功上报时间」与「上次尝试结果（成功 / HTTP 状态 / 异常类型）」，并保留「立即上报（含近 3 天回填）」按钮用于手动测试。

---

## 无需 Android Studio 的构建与安装步骤

### 1. 准备命令行工具（仅需 JDK 17 + Android Command-line Tools + Gradle）
1. 安装 **JDK 17**（如 Adoptium Temurin 17）并配置 `JAVA_HOME`。
2. 下载 [Android Command-line Tools](https://developer.android.com/studio#command-line-tools-only) 解压到 `ANDROID_HOME/cmdline-tools/latest`，安装最小 SDK 组件：
   ```bash
   sdkmanager --licenses
   sdkmanager "platform-tools" "platforms;android-34" "build-tools;34.0.0"
   ```
3. 安装 **Gradle 8.7+**（或任一有 Gradle 的环境执行 `gradle wrapper` 生成 `gradlew`）。

### 2. 构建 APK
在 `screentime_agent/` 目录下运行（仓库已自带 Gradle Wrapper，无需单独安装 Gradle）：

- **方式 A（推荐，最省事，自带 debug 签名直接可装）**：
  ```bash
  # Windows
  .\gradlew.bat assembleDebug
  # Linux / macOS
  ./gradlew assembleDebug
  ```
  产物路径：`screentime_agent/app/build/outputs/apk/debug/app-debug.apk`

- **方式 B（Release 签名版，用于长期自用）**：
  ```bash
  # 1. 生成一次性自签名密钥（不要提交到 git！）
  keytool -genkey -v -keystore my-release.jks -alias screentime -keyalg RSA -keysize 2048 -validity 10000
  # 2. 构建未签名 release APK
  ./gradlew assembleRelease
  # 3. 对齐并签名
  zipalign -v -p 4 app/build/outputs/apk/release/app-release-unsigned.apk app-aligned.apk
  apksigner sign --ks my-release.jks --out screentime-agent-release.apk app-aligned.apk
  ```

### 3. 安装到手机
- **USB / ADB 安装**：
  ```bash
  adb install -r app/build/outputs/apk/debug/app-debug.apk
  ```
- **或直接发文件到手机**：把 APK 通过 Telegram / 微信 / 数据线传到手机，点击安装（允许安装未知来源应用）。

### 4. 手机首次配置（Honor 手机必做）
1. 打开 App → 点 **1. 授予「使用情况访问」权限** → 允许本 App。
2. 点 **2. 设为电池不受限** → 允许忽略电池优化。
3. 在 Honor 系统「设置 → 应用 → 应用启动管理」中关闭本 App 的自动管理，手动勾选 **允许自启动 + 允许后台活动**。
4. 填入你的 HTTPS 服务端地址（如 `https://your-domain.com`）与 `.env` 中一致的 `SCREENTIME_API_KEY` → 点 **保存设置**。
5. 点 **立即上报昨日** → 看到 `✅ 上报成功` 后，在 Telegram 发 `/audit` 确认昨日汇总已入库。

---

## 服务端 HTTPS 反代示例（Caddy，不裸暴露 8080 端口）

`telegram_bot.py` 的屏幕时间 HTTP 服务默认仅监听 `127.0.0.1:8080`，配合 Caddy 自动签发 HTTPS 证书：

```caddyfile
screentime.yourdomain.com {
    reverse_proxy /screentime 127.0.0.1:8080
}
```
