package com.obsidian.screentime

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/**
 * Listens for device boot, package upgrade, and screen unlock (USER_PRESENT) to silently
 * trigger a background upload whenever > 20 hours have elapsed since the last successful upload.
 * Never launches any UI or Activity.
 */
class TriggerReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        when (action) {
            Intent.ACTION_BOOT_COMPLETED,
            Intent.ACTION_MY_PACKAGE_REPLACED -> {
                WorkScheduler.scheduleAll(context)
                WorkScheduler.enqueueSilentAutoUpload(context, "开机触发")
            }
            Intent.ACTION_USER_PRESENT -> {
                WorkScheduler.enqueueSilentAutoUpload(context, "解锁触发")
            }
        }
    }
}
