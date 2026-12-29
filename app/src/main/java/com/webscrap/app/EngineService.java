package com.webscrap.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Log;

import androidx.core.app.NotificationCompat;
import androidx.core.app.ServiceCompat;

import org.json.JSONObject;

import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

/** Keeps crawls, scans and extractions running while the app is in the background. */
public class EngineService extends Service {
    private static final String STOP = "com.webscrap.app.STOP";
    private static final String WORKING = "working";
    private static final String DONE = "done";
    private static final int ONGOING = 1;
    private static final int FINISHED = 2;

    private ScheduledExecutorService poller;
    private PowerManager.WakeLock wakeLock;
    private WifiManager.WifiLock wifiLock;
    private int idleTicks;
    private boolean worked; // something ran since the last "finished" message

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onCreate() {
        super.onCreate();
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationManager manager = getSystemService(NotificationManager.class);
            manager.createNotificationChannel(new NotificationChannel(WORKING, "Running tasks", NotificationManager.IMPORTANCE_LOW));
            manager.createNotificationChannel(new NotificationChannel(DONE, "Finished tasks", NotificationManager.IMPORTANCE_DEFAULT));
        }
        wakeLock = ((PowerManager) getSystemService(Context.POWER_SERVICE)).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "webscrap:engine");
        wakeLock.setReferenceCounted(false);
        wakeLock.acquire(12 * 60 * 60 * 1000L);
        wifiLock = ((WifiManager) getApplicationContext().getSystemService(Context.WIFI_SERVICE))
                .createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "webscrap:engine");
        wifiLock.acquire();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        int type = Build.VERSION.SDK_INT >= 34 ? ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE : 0;
        ServiceCompat.startForeground(this, ONGOING, ongoing("Working…", true), type);
        idleTicks = 0;
        if (poller == null) {
            poller = Executors.newSingleThreadScheduledExecutor();
            poller.scheduleWithFixedDelay(this::poll, 2, 2, TimeUnit.SECONDS);
        }
        if (intent != null && STOP.equals(intent.getAction())) {
            poller.execute(Engine::stopAll);
        }
        return START_NOT_STICKY;
    }

    private void poll() {
        try {
            JSONObject info = new JSONObject(Engine.busyInfo());
            NotificationManager manager = getSystemService(NotificationManager.class);
            boolean busy = info.optBoolean("busy");
            // A VPN or proxy the user switched on keeps the app alive; Android would otherwise end it, and
            // the tunnel with it, soon after the screen is left.
            boolean tunnel = info.optBoolean("tunnel");
            if (busy) {
                idleTicks = 0;
                worked = true;
                if (!wakeLock.isHeld()) wakeLock.acquire(12 * 60 * 60 * 1000L);
                manager.notify(ONGOING, ongoing(info.optString("text", "Working…"), true));
                return;
            }
            if (++idleTicks < 3) return;
            if (worked && info.optBoolean("notify", true)) {
                manager.notify(FINISHED, base(DONE).setContentTitle("Web Scrap finished")
                        .setContentText("Tap to see the results").setAutoCancel(true).build());
            }
            worked = false;
            if (tunnel) {
                if (wakeLock.isHeld()) wakeLock.release();
                manager.notify(ONGOING, ongoing(info.optString("text", "VPN/Proxy on"), false));
            } else {
                stopSelf();
            }
        } catch (Exception e) {
            Log.w("WebScrap", "Status check failed", e);
        }
    }

    private NotificationCompat.Builder base(String channel) {
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        return new NotificationCompat.Builder(this, channel).setSmallIcon(R.drawable.ic_stat).setContentIntent(open);
    }

    private Notification ongoing(String text, boolean busy) {
        PendingIntent stop = PendingIntent.getService(this, 1, new Intent(this, EngineService.class).setAction(STOP),
                PendingIntent.FLAG_IMMUTABLE);
        NotificationCompat.Builder builder = base(WORKING).setContentText(text).setOngoing(true).setOnlyAlertOnce(true)
                .setContentTitle(busy ? "Web Scrap is working" : "Web Scrap is connected");
        if (busy) builder.addAction(0, "Stop all", stop);
        return builder.build();
    }

    @Override
    public void onDestroy() {
        if (poller != null) poller.shutdownNow();
        if (wakeLock.isHeld()) wakeLock.release();
        if (wifiLock.isHeld()) wifiLock.release();
        super.onDestroy();
    }
}
