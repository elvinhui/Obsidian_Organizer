package com.obsidian.screentime

import android.content.Context
import androidx.work.Worker
import androidx.work.WorkerParameters
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.TimeUnit

object ConfigStore {
    private const val PREFS_NAME = "screentime_agent_prefs"
    private const val KEY_SERVER_URL = "server_url"
    private const val KEY_API_KEY = "api_key"
    private const val KEY_LAST_SUCCESS_AT_MS = "last_success_at_ms"
    private const val KEY_LAST_ATTEMPT_AT_MS = "last_attempt_at_ms"
    private const val KEY_LAST_ATTEMPT_RESULT = "last_attempt_result"
    private const val KEY_LAST_ATTEMPT_SOURCE = "last_attempt_source"

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun getServerUrl(context: Context): String =
        prefs(context).getString(KEY_SERVER_URL, "")?.trim().orEmpty()

    fun getApiKey(context: Context): String =
        prefs(context).getString(KEY_API_KEY, "")?.trim().orEmpty()

    fun save(context: Context, serverUrl: String, apiKey: String) {
        prefs(context)
            .edit()
            .putString(KEY_SERVER_URL, serverUrl.trim())
            .putString(KEY_API_KEY, apiKey.trim())
            .apply()
    }

    fun getLastSuccessAtMs(context: Context): Long =
        prefs(context).getLong(KEY_LAST_SUCCESS_AT_MS, 0L)

    fun getLastAttemptAtMs(context: Context): Long =
        prefs(context).getLong(KEY_LAST_ATTEMPT_AT_MS, 0L)

    fun getLastAttemptResult(context: Context): String =
        prefs(context).getString(KEY_LAST_ATTEMPT_RESULT, "")?.trim().orEmpty()

    fun getLastAttemptSource(context: Context): String =
        prefs(context).getString(KEY_LAST_ATTEMPT_SOURCE, "")?.trim().orEmpty()

    fun recordAttempt(
        context: Context,
        attemptAtMs: Long,
        success: Boolean,
        summary: String,
        source: String
    ) {
        val editor = prefs(context).edit()
            .putLong(KEY_LAST_ATTEMPT_AT_MS, attemptAtMs)
            .putString(KEY_LAST_ATTEMPT_RESULT, summary)
            .putString(KEY_LAST_ATTEMPT_SOURCE, source)
        if (success) {
            editor.putLong(KEY_LAST_SUCCESS_AT_MS, attemptAtMs)
        }
        editor.apply()
    }

    fun formatTimestamp(ms: Long): String {
        if (ms <= 0L) return "暂无记录"
        return SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(Date(ms))
    }
}

class PrefsUploadStateStore(private val appContext: Context) : UploadStateStore {
    override fun getLastSuccessAtMs(): Long = ConfigStore.getLastSuccessAtMs(appContext)

    override fun recordAttempt(attemptAtMs: Long, success: Boolean, summary: String, source: String) {
        ConfigStore.recordAttempt(appContext, attemptAtMs, success, summary, source)
    }
}

object ScreenTimeUploader {
    private val httpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(20, TimeUnit.SECONDS)
        .writeTimeout(20, TimeUnit.SECONDS)
        .build()

    @Volatile
    private var sharedCoordinator: UploadCoordinator? = null

    private fun getCoordinator(context: Context): UploadCoordinator {
        return sharedCoordinator ?: synchronized(this) {
            sharedCoordinator ?: UploadCoordinator(PrefsUploadStateStore(context.applicationContext)).also {
                sharedCoordinator = it
            }
        }
    }

    fun buildEndpoint(rawUrl: String): String {
        val cleaned = rawUrl.trim().trimEnd('/')
        return if (cleaned.endsWith("/screentime")) cleaned else "$cleaned/screentime"
    }

    fun uploadPayload(context: Context, payload: org.json.JSONObject): UploadAttemptOutcome {
        val serverUrl = ConfigStore.getServerUrl(context)
        val apiKey = ConfigStore.getApiKey(context)
        if (serverUrl.isBlank() || apiKey.isBlank()) {
            return UploadAttemptOutcome(false, 0, "请先在设置中填写服务器地址和 API Key", errorType = "ConfigMissing")
        }

        val endpoint = buildEndpoint(serverUrl)
        val body = payload.toString().toRequestBody("application/json; charset=utf-8".toMediaType())

        val req = Request.Builder()
            .url(endpoint)
            .addHeader("X-API-Key", apiKey)
            .post(body)
            .build()

        return try {
            httpClient.newCall(req).execute().use { resp ->
                val respBody = resp.body?.string().orEmpty()
                if (resp.isSuccessful) {
                    UploadAttemptOutcome(
                        success = true,
                        code = resp.code,
                        message = "${payload.optString("date")}(${payload.optJSONArray("apps")?.length() ?: 0} Apps)"
                    )
                } else {
                    UploadAttemptOutcome(
                        success = false,
                        code = resp.code,
                        message = "HTTP ${resp.code}: ${respBody.take(120)}",
                        errorType = "HTTP_${resp.code}"
                    )
                }
            }
        } catch (e: Exception) {
            val errType = e.javaClass.simpleName.ifBlank { "Exception" }
            UploadAttemptOutcome(
                success = false,
                code = -1,
                message = "$errType: ${e.message ?: "网络异常"}",
                errorType = errType
            )
        }
    }

    /**
     * Upload the last `days` completed calendar days (default 3-day idempotent backfill).
     * Server upserts by (date, device, package), so repeated uploads never double-count.
     */
    fun uploadRecentDays(context: Context, days: Int = 3): UploadAttemptOutcome {
        if (!UsageCollector.hasUsageAccess(context)) {
            return UploadAttemptOutcome(false, 0, "未授予「使用情况访问」权限", errorType = "PermissionDenied")
        }
        val serverUrl = ConfigStore.getServerUrl(context)
        val apiKey = ConfigStore.getApiKey(context)
        if (serverUrl.isBlank() || apiKey.isBlank()) {
            return UploadAttemptOutcome(false, 0, "请先在设置中填写服务器地址和 API Key", errorType = "ConfigMissing")
        }

        val payloads = UsageCollector.collectRecentDaysPayloads(context, days)
        val okParts = mutableListOf<String>()
        var lastError: UploadAttemptOutcome? = null

        for (payload in payloads) {
            val res = uploadPayload(context, payload)
            if (res.success) {
                okParts.add(res.message)
            } else {
                lastError = res
                if (res.code == 401) {
                    return res
                }
            }
        }

        return if (lastError == null) {
            UploadAttemptOutcome(true, 200, "近 ${days} 天上报成功：${okParts.joinToString(" / ")}")
        } else {
            UploadAttemptOutcome(
                success = false,
                code = lastError.code,
                message = "部分失败（已成功 ${okParts.size}/${payloads.size}）：${lastError.message}",
                errorType = lastError.errorType
            )
        }
    }

    /**
     * Auto-upload entry point shared by 12:00 daily WorkManager, 6h periodic check,
     * BOOT_COMPLETED, and USER_PRESENT. Enforces 20-hour throttle & single-flight lock.
     */
    fun autoUploadIfDue(context: Context, source: String, days: Int = 3): UploadAttemptOutcome {
        val appCtx = context.applicationContext
        return getCoordinator(appCtx).runAutoUpload(source = source) {
            uploadRecentDays(appCtx, days = days)
        }
    }

    /**
     * Manual upload from MainActivity button: bypasses 20h throttle, updates UI status & last success.
     */
    fun manualUploadRecentDays(context: Context, days: Int = 3): UploadAttemptOutcome {
        val appCtx = context.applicationContext
        return getCoordinator(appCtx).runManualUpload(source = "手动") {
            uploadRecentDays(appCtx, days = days)
        }
    }

    fun uploadYesterday(context: Context): UploadAttemptOutcome = uploadRecentDays(context, 1)
}

class UploadWorker(
    appContext: Context,
    params: WorkerParameters
) : Worker(appContext, params) {

    override fun doWork(): Result {
        val source = inputData.getString(KEY_TRIGGER_SOURCE) ?: "定时检查"
        val outcome = ScreenTimeUploader.autoUploadIfDue(applicationContext, source = source, days = 3)
        return when {
            outcome.skipped || outcome.success -> Result.success()
            outcome.code == 401 -> Result.failure() // Wrong API key; don't spin retries
            else -> Result.retry()
        }
    }

    companion object {
        const val KEY_TRIGGER_SOURCE = "trigger_source"
    }
}
