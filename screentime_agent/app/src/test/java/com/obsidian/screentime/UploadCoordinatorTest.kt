package com.obsidian.screentime

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.SocketTimeoutException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

class UploadCoordinatorTest {

    private class FakeStateStore(initialLastSuccessMs: Long = 0L) : UploadStateStore {
        @Volatile
        var lastSuccessMs: Long = initialLastSuccessMs

        @Volatile
        var lastAttemptMs: Long = 0L

        @Volatile
        var lastSummary: String = ""

        @Volatile
        var lastSource: String = ""

        var recordCount = AtomicInteger(0)

        override fun getLastSuccessAtMs(): Long = lastSuccessMs

        override fun recordAttempt(attemptAtMs: Long, success: Boolean, summary: String, source: String) {
            lastAttemptMs = attemptAtMs
            lastSummary = summary
            lastSource = source
            recordCount.incrementAndGet()
            if (success) {
                lastSuccessMs = attemptAtMs
            }
        }
    }

    private val hourMs = 60L * 60L * 1000L

    @Test
    fun throttleAllowsFirstUploadWhenNeverSucceeded() {
        assertTrue(UploadThrottle.shouldAutoUpload(lastSuccessAtMs = 0L, nowMs = 1_000_000L))
    }

    @Test
    fun throttleBlocksWithin20HoursAndAllowsAfter20Hours() {
        val t0 = 1_700_000_000_000L
        val store = FakeStateStore(initialLastSuccessMs = t0)
        val coordinator = UploadCoordinator(store)
        val uploadCalls = AtomicInteger(0)

        // 19h 59m later -> skipped
        val r1 = coordinator.runAutoUpload("解锁触发", nowMs = t0 + 20 * hourMs - 60_000L) {
            uploadCalls.incrementAndGet()
            UploadAttemptOutcome(true, 200, "ok")
        }
        assertTrue(r1.skipped)
        assertEquals(0, uploadCalls.get())

        // Exactly 20h 00m later -> still skipped (strictly > 20h)
        val r2 = coordinator.runAutoUpload("6小时巡检", nowMs = t0 + 20 * hourMs) {
            uploadCalls.incrementAndGet()
            UploadAttemptOutcome(true, 200, "ok")
        }
        assertTrue(r2.skipped)
        assertEquals(0, uploadCalls.get())

        // 20h + 1s later -> executes upload and updates lastSuccessMs
        val tAllowed = t0 + 20 * hourMs + 1_000L
        val r3 = coordinator.runAutoUpload("解锁触发", nowMs = tAllowed) {
            uploadCalls.incrementAndGet()
            UploadAttemptOutcome(true, 200, "近 3 天上报成功")
        }
        assertFalse(r3.skipped)
        assertTrue(r3.success)
        assertEquals(1, uploadCalls.get())
        assertEquals(tAllowed, store.lastSuccessMs)
        assertTrue(store.lastSummary.contains("成功 (HTTP 200)"))
        assertEquals("解锁触发", store.lastSource)
    }

    @Test
    fun repeatedTriggersDoNotDoubleUpload() {
        val t0 = 1_700_000_000_000L
        val store = FakeStateStore(initialLastSuccessMs = 0L)
        val coordinator = UploadCoordinator(store)
        val uploadCalls = AtomicInteger(0)

        // Sequential triggers from different sources (boot, unlock, 6h, 12:00) within 10 minutes
        val sources = listOf("开机触发", "解锁触发", "6小时巡检", "12:00定时")
        sources.forEachIndexed { idx, src ->
            coordinator.runAutoUpload(src, nowMs = t0 + idx * 60_000L) {
                uploadCalls.incrementAndGet()
                UploadAttemptOutcome(true, 200, "ok")
            }
        }
        assertEquals(1, uploadCalls.get())
    }

    @Test
    fun concurrentTriggersOnlyUploadOnce() {
        val t0 = 1_700_000_000_000L
        val store = FakeStateStore(initialLastSuccessMs = 0L)
        val coordinator = UploadCoordinator(store)
        val uploadCalls = AtomicInteger(0)
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)

        val worker1 = Thread {
            coordinator.runAutoUpload("解锁触发", nowMs = t0) {
                uploadCalls.incrementAndGet()
                entered.countDown()
                release.await(3, TimeUnit.SECONDS)
                UploadAttemptOutcome(true, 200, "ok")
            }
        }
        worker1.start()
        assertTrue(entered.await(2, TimeUnit.SECONDS))

        // Second concurrent trigger while first is in-flight -> must skip immediately
        val r2 = coordinator.runAutoUpload("6小时巡检", nowMs = t0 + 100L) {
            uploadCalls.incrementAndGet()
            UploadAttemptOutcome(true, 200, "should-not-run")
        }
        assertTrue(r2.skipped)

        release.countDown()
        worker1.join(3_000L)
        assertEquals(1, uploadCalls.get())
    }

    @Test
    fun failedUploadRecordsHttpOrExceptionTypeAndDoesNotAdvanceLastSuccess() {
        val t0 = 1_700_000_000_000L
        val store = FakeStateStore(initialLastSuccessMs = t0)
        val coordinator = UploadCoordinator(store)

        // HTTP 502 error after 21h -> lastSuccess stays at t0 so next trigger can retry
        val rHttp = coordinator.runAutoUpload("6小时巡检", nowMs = t0 + 21 * hourMs) {
            UploadAttemptOutcome(false, 502, "Bad Gateway", errorType = "HTTP_502")
        }
        assertFalse(rHttp.success)
        assertEquals(t0, store.lastSuccessMs)
        assertTrue(store.lastSummary.contains("失败 (HTTP 502)"))

        // Uncaught network exception -> caught, records exception class name, lastSuccess still t0
        val rEx = coordinator.runAutoUpload("解锁触发", nowMs = t0 + 21 * hourMs + 60_000L) {
            throw SocketTimeoutException("connect timed out")
        }
        assertFalse(rEx.success)
        assertEquals("SocketTimeoutException", rEx.errorType)
        assertEquals(t0, store.lastSuccessMs)
        assertTrue(store.lastSummary.contains("SocketTimeoutException"))
    }

    @Test
    fun manualUploadBypasses20HourThrottle() {
        val t0 = 1_700_000_000_000L
        val store = FakeStateStore(initialLastSuccessMs = t0)
        val coordinator = UploadCoordinator(store)
        val uploadCalls = AtomicInteger(0)

        val tManual = t0 + 1 * hourMs
        val r = coordinator.runManualUpload(nowMs = tManual) {
            uploadCalls.incrementAndGet()
            UploadAttemptOutcome(true, 200, "manual ok")
        }
        assertTrue(r.success)
        assertFalse(r.skipped)
        assertEquals(1, uploadCalls.get())
        assertEquals(tManual, store.lastSuccessMs)
    }
}
