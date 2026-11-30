package dev.relay.mobile

import android.app.job.JobInfo
import android.app.job.JobScheduler
import android.content.Context
import androidx.test.core.app.ApplicationProvider
import androidx.test.ext.junit.runners.AndroidJUnit4
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.annotation.Config
import java.util.concurrent.TimeUnit

@RunWith(AndroidJUnit4::class)
@Config(sdk = [34])
class UpdateJobTest {
    @Test fun updaterSurvivesRebootAndIsScheduledOnlyOnce() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        repeat(2) { UpdateJob.schedule(context) }
        val job = context.getSystemService(JobScheduler::class.java).allPendingJobs
            .single { it.service.className == UpdateJob::class.java.name }
        assertTrue(job.isPersisted)
        assertTrue(job.isPeriodic)
        assertEquals(TimeUnit.HOURS.toMillis(6), job.intervalMillis)
        assertEquals(JobInfo.NETWORK_TYPE_ANY, job.networkType)
    }
}
