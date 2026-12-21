package com.obsidian.screentime

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private val ioExecutor = Executors.newSingleThreadExecutor()
    private lateinit var statusView: TextView
    private lateinit var uploadRecordView: TextView
    private lateinit var permView: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 40, 48, 48)
        }

        val title = TextView(this).apply {
            text = "Obsidian 屏幕时间采集器 (v2.6.1)"
            textSize = 20f
        }
        permView = TextView(this).apply {
            textSize = 14f
            setPadding(0, 16, 0, 12)
        }

        uploadRecordView = TextView(this).apply {
            textSize = 14f
            setPadding(0, 8, 0, 16)
        }

        val btnUsagePerm = Button(this).apply {
            text = "1. 授予「使用情况访问」权限"
            setOnClickListener {
                startActivity(Intent(Settings.ACTION_USAGE_ACCESS_SETTINGS))
            }
        }

        val btnBattery = Button(this).apply {
            text = "2. 设为电池不受限（防止 Honor 杀后台）"
            setOnClickListener {
                val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
                    data = Uri.parse("package:$packageName")
                }
                try {
                    startActivity(intent)
                } catch (_: Exception) {
                    startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
                }
            }
        }

        val honorHint = TextView(this).apply {
            text = "3. Honor 手机请在「设置 → 应用 → 应用启动管理」关闭本 App 的自动管理，开启「允许自启动 + 允许关联启动 + 允许后台活动」。"
            textSize = 13f
            setPadding(0, 12, 0, 24)
        }

        val urlInput = EditText(this).apply {
            hint = "服务器地址（如 https://bot.example.com）"
            inputType = InputType.TYPE_TEXT_VARIATION_URI
            setText(ConfigStore.getServerUrl(this@MainActivity))
        }

        val keyInput = EditText(this).apply {
            hint = "X-API-Key（手动填入，仅存本机）"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            setText(ConfigStore.getApiKey(this@MainActivity))
        }

        val btnSave = Button(this).apply {
            text = "保存设置并启用自动上报（12:00 + 6h + 解锁补传）"
            setOnClickListener {
                ConfigStore.save(this@MainActivity, urlInput.text.toString(), keyInput.text.toString())
                WorkScheduler.scheduleAll(this@MainActivity)
                statusView.text = "✅ 设置已保存，已启用每日 12:00 + 每 6 小时 + 解锁/开机静默检查（>20 小时自动补传近 3 天）。"
                refreshUploadRecordStatus()
            }
        }

        val btnUploadNow = Button(this).apply {
            text = "立即上报（含近 3 天回填）"
            setOnClickListener {
                statusView.text = "⏳ 正在采集近 3 天数据并上报..."
                ioExecutor.execute {
                    val outcome = ScreenTimeUploader.manualUploadRecentDays(this@MainActivity, days = 3)
                    runOnUiThread {
                        statusView.text = if (outcome.success) "✅ ${outcome.message}" else "❌ ${outcome.message}"
                        refreshUploadRecordStatus()
                    }
                }
            }
        }

        statusView = TextView(this).apply {
            text = "就绪。每日 12:00 / 每 6 小时 / 解锁开机距上次成功 >20 小时自动静默上报近 3 天。"
            textSize = 14f
            setPadding(0, 20, 0, 0)
        }

        listOf(
            title, permView, uploadRecordView, btnUsagePerm, btnBattery, honorHint,
            urlInput, keyInput, btnSave, btnUploadNow, statusView
        ).forEach { root.addView(it) }

        val scroll = ScrollView(this).apply { addView(root) }
        setContentView(scroll)

        WorkScheduler.scheduleAll(this)
        refreshUploadRecordStatus()
    }

    override fun onResume() {
        super.onResume()
        refreshPermissionStatus()
        refreshUploadRecordStatus()
    }

    private fun refreshPermissionStatus() {
        val usageOk = UsageCollector.hasUsageAccess(this)
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        val batteryOk = pm.isIgnoringBatteryOptimizations(packageName)
        permView.text = "权限状态：使用情况访问 ${if (usageOk) "✅" else "❌"}  |  电池白名单 ${if (batteryOk) "✅" else "⚠️ 未设置"}"
    }

    private fun refreshUploadRecordStatus() {
        val lastSuccessStr = ConfigStore.formatTimestamp(ConfigStore.getLastSuccessAtMs(this))
        val lastAttemptMs = ConfigStore.getLastAttemptAtMs(this)
        val lastResult = ConfigStore.getLastAttemptResult(this)
        val lastSource = ConfigStore.getLastAttemptSource(this)

        val attemptLine = if (lastAttemptMs > 0L && lastResult.isNotBlank()) {
            val timeStr = ConfigStore.formatTimestamp(lastAttemptMs)
            val srcPrefix = if (lastSource.isNotBlank()) "[$lastSource $timeStr] " else "[$timeStr] "
            "$srcPrefix$lastResult"
        } else {
            "暂无记录"
        }

        uploadRecordView.text = "上次成功上报：$lastSuccessStr\n上次尝试结果：$attemptLine"
    }
}
