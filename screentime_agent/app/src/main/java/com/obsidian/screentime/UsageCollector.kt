package com.obsidian.screentime

import android.app.AppOpsManager
import android.app.usage.UsageEvents
import android.app.usage.UsageStatsManager
import android.content.Context
import android.os.Build
import android.os.Process
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Locale
import kotlin.math.round

object UsageCollector {

    fun hasUsageAccess(context: Context): Boolean {
        val appOps = context.getSystemService(Context.APP_OPS_SERVICE) as AppOpsManager
        val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            appOps.unsafeCheckOpNoThrow(
                AppOpsManager.OPSTR_GET_USAGE_STATS,
                Process.myUid(),
                context.packageName
            )
        } else {
            @Suppress("DEPRECATION")
            appOps.checkOpNoThrow(
                AppOpsManager.OPSTR_GET_USAGE_STATS,
                Process.myUid(),
                context.packageName
            )
        }
        return mode == AppOpsManager.MODE_ALLOWED
    }

    /**
     * Collect full 00:00..24:00 per-app foreground minutes and unlock count for `daysAgo` days before today
     * (1 = yesterday, 2 = 2 days ago, 3 = 3 days ago).
     * Collects ONLY package name, app label, and minutes — no notifications, location, or content.
     */
    fun collectPayloadForDaysAgo(context: Context, daysAgo: Int): JSONObject {
        val endDayStart = Calendar.getInstance().apply {
            set(Calendar.HOUR_OF_DAY, 0)
            set(Calendar.MINUTE, 0)
            set(Calendar.SECOND, 0)
            set(Calendar.MILLISECOND, 0)
            add(Calendar.DAY_OF_YEAR, -(daysAgo - 1))
        }
        val targetStart = (endDayStart.clone() as Calendar).apply {
            add(Calendar.DAY_OF_YEAR, -1)
        }

        val startMs = targetStart.timeInMillis
        val endMs = endDayStart.timeInMillis
        val dateStr = SimpleDateFormat("yyyy-MM-dd", Locale.US).format(targetStart.time)

        val usm = context.getSystemService(Context.USAGE_STATS_SERVICE) as UsageStatsManager
        val stats = usm.queryUsageStats(UsageStatsManager.INTERVAL_DAILY, startMs, endMs)
            ?: emptyList()

        // Aggregate foreground milliseconds per package
        val msByPkg = linkedMapOf<String, Long>()
        for (item in stats) {
            val fg = item.totalTimeInForeground
            if (fg <= 0L || item.packageName.isNullOrBlank()) continue
            msByPkg[item.packageName] = (msByPkg[item.packageName] ?: 0L) + fg
        }

        val pm = context.packageManager
        val appsArray = JSONArray()
        var totalMinutes = 0.0

        msByPkg.entries
            .sortedByDescending { it.value }
            .forEach { (pkg, fgMs) ->
                val minutes = round((fgMs / 60000.0) * 10.0) / 10.0
                if (minutes < 0.5) return@forEach
                val appName = try {
                    val info = pm.getApplicationInfo(pkg, 0)
                    pm.getApplicationLabel(info).toString()
                } catch (_: Exception) {
                    pkg
                }
                totalMinutes += minutes
                appsArray.put(
                    JSONObject().apply {
                        put("package", pkg)
                        put("name", appName)
                        put("minutes", minutes)
                    }
                )
            }

        val unlocks = countUnlocks(usm, startMs, endMs)
        val deviceName = "${Build.MANUFACTURER}-${Build.MODEL}".replace(" ", "-")

        return JSONObject().apply {
            put("date", dateStr)
            put("device", deviceName)
            put("total_minutes", round(totalMinutes * 10.0) / 10.0)
            put("unlocks", unlocks)
            put("apps", appsArray)
        }
    }

    fun collectYesterdayPayload(context: Context): JSONObject =
        collectPayloadForDaysAgo(context, 1)

    /** Collect the last `days` completed calendar days (default 3: yesterday..3 days ago) for idempotent backfill. */
    fun collectRecentDaysPayloads(context: Context, days: Int = 3): List<JSONObject> =
        (1..days.coerceAtLeast(1)).map { d -> collectPayloadForDaysAgo(context, d) }

    private fun countUnlocks(usm: UsageStatsManager, startMs: Long, endMs: Long): Int {
        return try {
            val events = usm.queryEvents(startMs, endMs)
            val event = UsageEvents.Event()
            var count = 0
            while (events.hasNextEvent()) {
                events.getNextEvent(event)
                if (event.eventType == UsageEvents.Event.KEYGUARD_HIDDEN) {
                    count++
                }
            }
            count
        } catch (_: Exception) {
            0
        }
    }
}
