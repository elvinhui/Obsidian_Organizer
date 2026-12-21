package com.obsidian.screentime

import android.app.Application
import android.content.Intent
import android.content.IntentFilter
import androidx.core.content.ContextCompat

/**
 * Registers dynamic ACTION_USER_PRESENT receiver (required on Android 8+ because manifest-declared
 * implicit broadcasts for USER_PRESENT are restricted) and ensures periodic workers stay scheduled.
 */
class ScreenTimeApp : Application() {
    private val userPresentReceiver = TriggerReceiver()

    override fun onCreate() {
        super.onCreate()
        val filter = IntentFilter(Intent.ACTION_USER_PRESENT)
        ContextCompat.registerReceiver(
            this,
            userPresentReceiver,
            filter,
            ContextCompat.RECEIVER_EXPORTED
        )
        WorkScheduler.scheduleAll(this)
    }
}
