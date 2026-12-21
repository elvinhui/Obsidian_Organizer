package com.obsidian.screentime

import java.util.concurrent.atomic.AtomicBoolean

/**
 * Pure Kotlin throttle and single-flight coordinator for automatic and manual screen-time uploads.
 * Kept free of Android framework dependencies so core throttle/dedup logic is directly JVM-testable.
 */
object UploadThrottle {
    const val AUTO_UPLOAD_MIN_INTERVAL_MS: Long = 20L * 60L * 60L * 1000L // 20 hours

    fun shouldAutoUpload(
        lastSuccessAtMs: Long,
        nowMs: Long,
        minIntervalMs: Long = AUTO_UPLOAD_MIN_INTERVAL_MS
    ): Boolean {
        if (lastSuccessAtMs <= 0L) return true
        return (nowMs - lastSuccessAtMs) > minIntervalMs
    }
}

data class UploadAttemptOutcome(
    val success: Boolean,
    val code: Int,
    val message: String,
    val skipped: Boolean = false,
    val errorType: String = ""
)

interface UploadStateStore {
    fun getLastSuccessAtMs(): Long
    fun recordAttempt(attemptAtMs: Long, success: Boolean, summary: String, source: String)
}

class UploadCoordinator(
    private val stateStore: UploadStateStore,
    private val minIntervalMs: Long = UploadThrottle.AUTO_UPLOAD_MIN_INTERVAL_MS
) {
    private val inFlight = AtomicBoolean(false)

    fun runAutoUpload(
        source: String,
        nowMs: Long = System.currentTimeMillis(),
        uploadAction: () -> UploadAttemptOutcome
    ): UploadAttemptOutcome {
        if (!UploadThrottle.shouldAutoUpload(stateStore.getLastSuccessAtMs(), nowMs, minIntervalMs)) {
            return UploadAttemptOutcome(
                success = true,
                code = 0,
                message = "距上次成功上报不足 20 小时，已跳过",
                skipped = true
            )
        }

        if (!inFlight.compareAndSet(false, true)) {
            return UploadAttemptOutcome(
                success = true,
                code = 0,
                message = "已有上报任务执行中，已跳过重复触发",
                skipped = true
            )
        }

        try {
            // Double-check after acquiring lock in case a concurrent upload just succeeded
            if (!UploadThrottle.shouldAutoUpload(stateStore.getLastSuccessAtMs(), nowMs, minIntervalMs)) {
                return UploadAttemptOutcome(
                    success = true,
                    code = 0,
                    message = "距上次成功上报不足 20 小时，已跳过",
                    skipped = true
                )
            }

            val outcome = executeSafely(uploadAction)
            stateStore.recordAttempt(nowMs, outcome.success, formatAttemptSummary(outcome), source)
            return outcome
        } finally {
            inFlight.set(false)
        }
    }

    fun runManualUpload(
        source: String = "手动",
        nowMs: Long = System.currentTimeMillis(),
        uploadAction: () -> UploadAttemptOutcome
    ): UploadAttemptOutcome {
        if (!inFlight.compareAndSet(false, true)) {
            return UploadAttemptOutcome(
                success = false,
                code = 0,
                message = "已有上报任务执行中，请稍候",
                skipped = true
            )
        }

        try {
            val outcome = executeSafely(uploadAction)
            stateStore.recordAttempt(nowMs, outcome.success, formatAttemptSummary(outcome), source)
            return outcome
        } finally {
            inFlight.set(false)
        }
    }

    private fun executeSafely(uploadAction: () -> UploadAttemptOutcome): UploadAttemptOutcome {
        return try {
            uploadAction()
        } catch (e: Exception) {
            val errName = e.javaClass.simpleName.ifBlank { "Exception" }
            UploadAttemptOutcome(
                success = false,
                code = -1,
                message = "$errName: ${e.message ?: "unknown"}",
                errorType = errName
            )
        }
    }

    companion object {
        fun formatAttemptSummary(outcome: UploadAttemptOutcome): String {
            return when {
                outcome.success -> {
                    val codeTag = if (outcome.code > 0) "HTTP ${outcome.code}" else "OK"
                    "成功 ($codeTag) · ${outcome.message}"
                }
                outcome.code > 0 -> "失败 (HTTP ${outcome.code}) · ${outcome.message}"
                outcome.errorType.isNotBlank() -> "失败 (${outcome.errorType}) · ${outcome.message}"
                else -> "失败 · ${outcome.message}"
            }
        }
    }
}
