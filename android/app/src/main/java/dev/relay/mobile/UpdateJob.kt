package dev.relay.mobile

import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ComponentName
import android.content.Context
import android.os.Handler
import android.os.Looper
import java.util.concurrent.TimeUnit

class UpdateJob : JobService() {
    private var worker: Thread? = null

    override fun onStartJob(params: JobParameters): Boolean {
        val task = Thread {
            val retry = runCatching { Updates.check(applicationContext) }.isFailure
            val current = Thread.currentThread()
            Handler(Looper.getMainLooper()).post {
                if (worker === current) {
                    worker = null
                    jobFinished(params, retry)
                }
            }
        }
        worker = task
        task.start()
        return true
    }

    override fun onStopJob(params: JobParameters): Boolean {
        worker?.interrupt()
        worker = null
        return true
    }

    companion object {
        private const val ID = 7801
        fun schedule(context: Context) {
            val scheduler = context.getSystemService(JobScheduler::class.java)
            if (scheduler.getPendingJob(ID) == null) {
                scheduler.schedule(JobInfo.Builder(ID, ComponentName(context, UpdateJob::class.java))
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                    .setPeriodic(TimeUnit.HOURS.toMillis(6))
                    .setPersisted(true)
                    .build())
            }
        }
    }
}
