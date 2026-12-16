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
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import java.util.Calendar
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class MainActivity : AppCompatActivity() {

    private val ioExecutor = Executors.newSingleThreadExecutor()
    private lateinit var statusView: TextView
    private lateinit var permView: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 40, 48, 48)
        }

        val title = TextView(this).apply {
            text = "Obsidian 屏幕时间采集器 (v2.6)"
            textSize = 20f
        }
        permView = TextView(this).apply {
            textSize = 14f
            setPadding(0, 16, 0, 16)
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
            text = "3. Honor 手机请在「设置 → 应用 → 应用启动管理」关闭本 App 的自动管理，开启「允许自启动 + 允许后台活动」。"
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
            text = "保存设置并启用每日 12:00 自动上报"
            setOnClickListener {
                ConfigStore.save(this@MainActivity, urlInput.text.toString(), keyInput.text.toString())
                scheduleDailyNoonUpload()
                statusView.text = "✅ 设置已保存，每日 12:00 左右自动上报昨日完整数据。"
            }
        }

        val btnUploadNow = Button(this).apply {
            text = "立即上报（含近 3 天回填）"
            setOnClickListener {
                statusView.text = "⏳ 正在采集近 3 天数据并上报..."
                ioExecutor.execute {
                    val outcome = ScreenTimeUploader.uploadRecentDays(this@MainActivity, days = 3)
                    runOnUiThread {
                        statusView.text = if (outcome.success) "✅ ${outcome.message}" else "❌ ${outcome.message}"
                    }
                }
            }
        }

        statusView = TextView(this).apply {
            text = "就绪。每日中午自动上报昨日数据，也可点击上方按钮手动测试。"
            textSize = 14f
            setPadding(0, 20, 0, 0)
        }

        listOf(
            title, permView, btnUsagePerm, btnBattery, honorHint,
            urlInput, keyInput, btnSave, btnUploadNow, statusView
        ).forEach { root.addView(it) }

        val scroll = ScrollView(this).apply { addView(root) }
        setContentView(scroll)

        scheduleDailyNoonUpload()
    }

    override fun onResume() {
        super.onResume()
        refreshPermissionStatus()
    }

    private fun refreshPermissionStatus() {
        val usageOk = UsageCollector.hasUsageAccess(this)
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        val batteryOk = pm.isIgnoringBatteryOptimizations(packageName)
        permView.text = "权限状态：使用情况访问 ${if (usageOk) "✅" else "❌"}  |  电池白名单 ${if (batteryOk) "✅" else "⚠️ 未设置"}"
    }

    private fun scheduleDailyNoonUpload() {
        val now = Calendar.getInstance()
        val nextNoon = Calendar.getInstance().apply {
            set(Calendar.HOUR_OF_DAY, 12)
            set(Calendar.MINUTE, 0)
            set(Calendar.SECOND, 0)
            if (before(now)) add(Calendar.DAY_OF_YEAR, 1)
        }
        val initialDelayMs = (nextNoon.timeInMillis - now.timeInMillis).coerceAtLeast(60_000L)

        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

        val request = PeriodicWorkRequestBuilder<UploadWorker>(24, TimeUnit.HOURS)
            .setInitialDelay(initialDelayMs, TimeUnit.MILLISECONDS)
            .setConstraints(constraints)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.MINUTES)
            .build()

        WorkManager.getInstance(this).enqueueUniquePeriodicWork(
            "daily_screentime_upload",
            ExistingPeriodicWorkPolicy.KEEP,
            request
        )
    }
}
