package com.obsidian.screentime

import android.content.Context
import androidx.work.Worker
import androidx.work.WorkerParameters
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.util.concurrent.TimeUnit

object ConfigStore {
    private const val PREFS_NAME = "screentime_agent_prefs"
    private const val KEY_SERVER_URL = "server_url"
    private const val KEY_API_KEY = "api_key"

    fun getServerUrl(context: Context): String =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .getString(KEY_SERVER_URL, "")?.trim().orEmpty()

    fun getApiKey(context: Context): String =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .getString(KEY_API_KEY, "")?.trim().orEmpty()

    fun save(context: Context, serverUrl: String, apiKey: String) {
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_SERVER_URL, serverUrl.trim())
            .putString(KEY_API_KEY, apiKey.trim())
            .apply()
    }
}

object ScreenTimeUploader {
    private val httpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(20, TimeUnit.SECONDS)
        .writeTimeout(20, TimeUnit.SECONDS)
        .build()

    data class UploadOutcome(val success: Boolean, val code: Int, val message: String)

    fun buildEndpoint(rawUrl: String): String {
        val cleaned = rawUrl.trim().trimEnd('/')
        return if (cleaned.endsWith("/screentime")) cleaned else "$cleaned/screentime"
    }

    fun uploadYesterday(context: Context): UploadOutcome {
        if (!UsageCollector.hasUsageAccess(context)) {
            return UploadOutcome(false, 0, "未授予「使用情况访问」权限")
        }
        val serverUrl = ConfigStore.getServerUrl(context)
        val apiKey = ConfigStore.getApiKey(context)
        if (serverUrl.isBlank() || apiKey.isBlank()) {
            return UploadOutcome(false, 0, "请先在设置中填写服务器地址和 API Key")
        }

        val payload = UsageCollector.collectYesterdayPayload(context)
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
                    UploadOutcome(
                        true,
                        resp.code,
                        "上报成功 (${payload.optString("date")}, ${payload.optJSONArray("apps")?.length() ?: 0} Apps)"
                    )
                } else {
                    UploadOutcome(false, resp.code, "HTTP ${resp.code}: ${respBody.take(120)}")
                }
            }
        } catch (e: Exception) {
            UploadOutcome(false, -1, "网络错误: ${e.message}")
        }
    }
}

class UploadWorker(
    appContext: Context,
    params: WorkerParameters
) : Worker(appContext, params) {

    override fun doWork(): Result {
        val outcome = ScreenTimeUploader.uploadYesterday(applicationContext)
        return when {
            outcome.success -> Result.success()
            outcome.code == 401 -> Result.failure() // Wrong API key; don't spin retries
            else -> Result.retry()
        }
    }
}
