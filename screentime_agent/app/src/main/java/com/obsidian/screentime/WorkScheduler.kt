package com.obsidian.screentime

import android.content.Context
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.Data
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import java.util.Calendar
import java.util.concurrent.TimeUnit

object WorkScheduler {
    const val UNIQUE_DAILY_NOON_WORK = "daily_screentime_upload"
    const val UNIQUE_PERIODIC_6H_WORK = "periodic_screentime_check_6h"
    const val UNIQUE_SILENT_ONCE_WORK = "screentime_auto_upload_once"

    private fun connectedConstraints(): Constraints =
        Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

    fun scheduleAll(context: Context) {
        scheduleDailyNoonUpload(context)
        schedulePeriodic6hCheck(context)
    }

    fun scheduleDailyNoonUpload(context: Context) {
        val now = Calendar.getInstance()
        val nextNoon = Calendar.getInstance().apply {
            set(Calendar.HOUR_OF_DAY, 12)
            set(Calendar.MINUTE, 0)
            set(Calendar.SECOND, 0)
            set(Calendar.MILLISECOND, 0)
            if (before(now)) add(Calendar.DAY_OF_YEAR, 1)
        }
        val initialDelayMs = (nextNoon.timeInMillis - now.timeInMillis).coerceAtLeast(60_000L)

        val request = PeriodicWorkRequestBuilder<UploadWorker>(24, TimeUnit.HOURS)
            .setInitialDelay(initialDelayMs, TimeUnit.MILLISECONDS)
            .setConstraints(connectedConstraints())
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.MINUTES)
            .setInputData(Data.Builder().putString(UploadWorker.KEY_TRIGGER_SOURCE, "12:00定时").build())
            .build()

        WorkManager.getInstance(context.applicationContext).enqueueUniquePeriodicWork(
            UNIQUE_DAILY_NOON_WORK,
            ExistingPeriodicWorkPolicy.KEEP,
            request
        )
    }

    fun schedulePeriodic6hCheck(context: Context) {
        val request = PeriodicWorkRequestBuilder<UploadWorker>(6, TimeUnit.HOURS)
            .setConstraints(connectedConstraints())
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.MINUTES)
            .setInputData(Data.Builder().putString(UploadWorker.KEY_TRIGGER_SOURCE, "6小时巡检").build())
            .build()

        WorkManager.getInstance(context.applicationContext).enqueueUniquePeriodicWork(
            UNIQUE_PERIODIC_6H_WORK,
            ExistingPeriodicWorkPolicy.KEEP,
            request
        )
    }

    /**
     * Silently enqueue a background one-time upload if > 20 hours have elapsed since the last
     * successful upload. Never opens any Activity or UI.
     */
    fun enqueueSilentAutoUpload(context: Context, source: String) {
        val appCtx = context.applicationContext
        val nowMs = System.currentTimeMillis()
        val lastSuccessMs = ConfigStore.getLastSuccessAtMs(appCtx)
        if (!UploadThrottle.shouldAutoUpload(lastSuccessMs, nowMs)) {
            return
        }
        if (ConfigStore.getServerUrl(appCtx).isBlank() || ConfigStore.getApiKey(appCtx).isBlank()) {
            return
        }

        val request = OneTimeWorkRequestBuilder<UploadWorker>()
            .setConstraints(connectedConstraints())
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 15, TimeUnit.MINUTES)
            .setInputData(Data.Builder().putString(UploadWorker.KEY_TRIGGER_SOURCE, source).build())
            .build()

        WorkManager.getInstance(appCtx).enqueueUniqueWork(
            UNIQUE_SILENT_ONCE_WORK,
            ExistingWorkPolicy.KEEP,
            request
        )
    }
}
