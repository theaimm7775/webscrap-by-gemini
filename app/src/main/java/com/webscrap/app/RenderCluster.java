package com.webscrap.app;

import android.app.ActivityManager;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.ServiceConnection;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Message;
import android.os.Messenger;
import android.os.RemoteException;
import android.os.SystemClock;
import android.util.Log;
import android.webkit.CookieManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.DataInputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

/** Spreads page loads over several browser processes (RenderService) and waits for their answers. */
final class RenderCluster {
    private static final Class<?>[] SERVICES = {
            RenderService.P1.class, RenderService.P2.class, RenderService.P3.class, RenderService.P4.class,
            RenderService.P5.class, RenderService.P6.class, RenderService.P7.class, RenderService.P8.class,
            RenderService.P9.class, RenderService.P10.class, RenderService.P11.class, RenderService.P12.class,
            RenderService.P13.class, RenderService.P14.class, RenderService.P15.class, RenderService.P16.class
    };

    private static final String DIED = "The browser process ended unexpectedly";

    private static final class Pending {
        final CountDownLatch done = new CountDownLatch(1);
        Bundle answer;
    }

    private final class Browser implements ServiceConnection {
        final int number;
        final Map<Integer, Pending> pending = new ConcurrentHashMap<>();
        volatile Messenger out;
        CountDownLatch connected;
        boolean bound;
        int busy; // guarded by the cluster
        int pid;
        private IBinder dying; // the process told to quit, until it is really gone

        Browser(int number) {
            this.number = number;
        }

        @Override
        public void onServiceConnected(ComponentName name, IBinder service) {
            out = new Messenger(service);
            CountDownLatch latch = connected;
            if (latch != null) latch.countDown();
        }

        @Override
        public void onServiceDisconnected(ComponentName name) {
            // The browser process died (often memory): its pages are tried again in a new one.
            shrink();
            drop(DIED);
        }

        Messenger open() throws InterruptedException {
            CountDownLatch latch;
            synchronized (this) {
                if (out != null) return out;
                // Binding while the old process is still on its way out would attach to it and die with it.
                long limit = SystemClock.uptimeMillis() + 3000;
                while (dying != null && dying.pingBinder() && SystemClock.uptimeMillis() < limit) Thread.sleep(20);
                dying = null;
                if (!bound) {
                    connected = new CountDownLatch(1);
                    bound = app.bindService(new Intent(app, SERVICES[number]), this,
                            Context.BIND_AUTO_CREATE | Context.BIND_IMPORTANT);
                    if (!bound) return null;
                }
                latch = connected;
            }
            latch.await(15, TimeUnit.SECONDS); // outside the lock: the connection arrives on the main thread
            return out;
        }

        synchronized void quit() {
            if (out != null) dying = out.getBinder();
            send(this, RenderService.QUIT, new Bundle());
            drop("Stopped");
        }

        void drop(String reason) {
            Bundle failed = new Bundle();
            failed.putString("error", reason);
            for (Pending waiting : pending.values()) {
                waiting.answer = failed;
                waiting.done.countDown();
            }
            synchronized (this) {
                out = null;
                if (bound) {
                    bound = false;
                    try {
                        app.unbindService(this);
                    } catch (IllegalArgumentException ignored) {
                        // already unbound
                    }
                }
            }
        }
    }

    private final Context app;
    private final Browser[] browsers = new Browser[SERVICES.length];
    private final AtomicInteger ids = new AtomicInteger();
    private final Map<String, Integer> aborts = new ConcurrentHashMap<>();
    private final Set<Integer> used = new HashSet<>();
    private final Messenger inbox;
    private int processes;
    private int pages;
    private int capacity; // high ceiling; real throttling comes from live RAM / process crashes
    private int allowed;  // temporarily lowered only after a process actually crashes (OOM)
    private int good;
    private int busy;
    private long checkedAt;
    private boolean low;
    private volatile String throttleReason = "";

    RenderCluster(Context context) {
        app = context;
        boolean possible = Build.VERSION.SDK_INT >= 28;
        processes = possible ? SERVICES.length : 1;
        pages = RenderService.PAGES_PER_BROWSER;
        capacity = possible ? 2048 : 256;
        allowed = capacity;
        for (int i = 0; i < browsers.length; i++) browsers[i] = new Browser(i);
        HandlerThread thread = new HandlerThread("webscrap-cluster");
        thread.start();
        inbox = new Messenger(new Handler(thread.getLooper(), this::receive));
    }

    /** For the on-device benchmark, or explicit overrides. */
    synchronized void limits(int processes, int pages, int capacity) {
        this.processes = Math.max(1, Math.min(processes, SERVICES.length));
        this.pages = Math.max(1, Math.min(pages, RenderService.PAGES_PER_BROWSER));
        this.capacity = Math.max(1, capacity);
        allowed = this.capacity;
        throttleReason = "";
    }

    /** A browser process died: briefly scale back active dispatch and recover as pages succeed. */
    private synchronized void shrink() {
        allowed = Math.max(2, allowed * 3 / 4);
        good = 0;
        throttleReason = "A browser process died (likely memory pressure) — scaled back to " + allowed + " concurrent";
    }

    private synchronized void grow() {
        if (allowed < capacity && ++good >= 10) {
            allowed = Math.min(capacity, Math.max(allowed + 2, allowed * 5 / 4));
            good = 0;
            if (allowed >= capacity) throttleReason = "";
        }
    }

    int capacity(int count) {
        return Math.max(1, Math.min(capacity, Math.max(1, count) * pages));
    }

    int processes() {
        return processes;
    }

    String statusJson() {
        synchronized (this) {
            try {
                return new JSONObject()
                        .put("processes", processes)
                        .put("processesUsed", processesUsed())
                        .put("busy", busy)
                        .put("allowed", allowed)
                        .put("lowMemory", low)
                        .put("throttleReason", throttleReason)
                        .toString();
            } catch (Exception e) {
                return "{}";
            }
        }
    }

    /** Screenshots and PDFs need the whole page drawn and stay in the main process. */
    boolean handles(JSONObject options) {
        return processes > 1 && options.optInt("browsers", 1) > 1
                && !options.optBoolean("screenshot") && !options.optBoolean("pdf");
    }

    private boolean receive(Message message) {
        if (message.what == RenderService.RESULT) {
            Bundle data = message.getData();
            for (Browser browser : browsers) {
                Pending waiting = browser.pending.remove(message.arg1);
                if (waiting != null) {
                    browser.pid = message.arg2;
                    synchronized (used) {
                        used.add(message.arg2);
                    }
                    waiting.answer = data;
                    waiting.done.countDown();
                    return true;
                }
            }
            String orphan = data.getString("file"); // the task was stopped meanwhile
            if (orphan != null && !new File(orphan).delete()) Log.w("WebScrap", "Could not remove " + orphan);
        }
        return true;
    }

    /** How many different browser processes have answered since the app started (for the tests). */
    int processesUsed() {
        synchronized (used) {
            return used.size();
        }
    }

    private int stops(String tag) {
        Integer own = aborts.get(tag), all = aborts.get("");
        return (own == null ? 0 : own) + (all == null || tag.isEmpty() ? 0 : all);
    }

    /** The least busy of the active browser processes, multiplexing transparently if user asked for more than SERVICES.length. */
    private Browser take(int requestedBrowsers, int requestedTabs, String tag, int started, long limit) throws InterruptedException {
        int procCount = Math.max(1, Math.min(processes, requestedBrowsers));
        int requestedTotal = Math.max(1, requestedBrowsers * requestedTabs);
        int perProcCap = Math.max(1, (int) Math.ceil((double) requestedTotal / procCount));
        synchronized (this) {
            while (true) {
                if (stops(tag) != started) return null;
                boolean memLow = lowMemory();
                int liveCap = memLow ? Math.max(1, Math.min(procCount, 4)) : Math.min(allowed, requestedTotal);
                if (memLow) throttleReason = "System memory critically low (<250 MB free) — throttling to " + liveCap + " pages";
                else if (allowed >= capacity && !throttleReason.startsWith("A browser process")) throttleReason = "";
                Browser best = null;
                for (int i = 0; i < procCount; i++) {
                    if (browsers[i].busy < perProcCap && (best == null || browsers[i].busy < best.busy)) best = browsers[i];
                }
                if (best != null && busy < liveCap) {
                    best.busy++;
                    busy++;
                    return best;
                }
                if (SystemClock.uptimeMillis() > limit) return null;
                wait(50);
            }
        }
    }

    /** Dynamic backpressure only when Android actually reports low memory or < 250 MB free. */
    private boolean lowMemory() {
        long now = SystemClock.uptimeMillis();
        if (now - checkedAt > 500) {
            ActivityManager.MemoryInfo info = new ActivityManager.MemoryInfo();
            ((ActivityManager) app.getSystemService(Context.ACTIVITY_SERVICE)).getMemoryInfo(info);
            low = info.lowMemory || info.availMem < 250L * 1024 * 1024;
            checkedAt = now;
        }
        return low;
    }

    private synchronized void give(Browser browser) {
        browser.busy--;
        busy--;
        notifyAll();
    }

    /** Returns null when no extra browser could be started, so that the caller uses the built-in one. */
    String render(String url, JSONObject options) {
        String tag = options.optString("tag");
        int started = stops(tag);
        int timeout = options.optInt("timeoutMs", 30000);
        int count = Math.max(1, options.optInt("browsers", 1));
        int each = Math.max(1, options.optInt("tabs", 4));
        try {
            for (int attempt = 1; ; attempt++) {
                Browser browser = take(count, each, tag, started, SystemClock.uptimeMillis() + timeout * 2L);
                if (browser == null) return failure(stops(tag) != started ? "Stopped" : "The browser is busy, try again");
                int id = ids.incrementAndGet();
                try {
                    Messenger out = browser.open();
                    if (out == null) return null;
                    Message message = Message.obtain(null, RenderService.RENDER, id, 0);
                    message.setData(request(url, options, browser.number));
                    message.replyTo = inbox;
                    Pending waiting = new Pending();
                    browser.pending.put(id, waiting);
                    try {
                        out.send(message);
                    } catch (RemoteException e) {
                        browser.drop(DIED); // gone before Android told us
                        if (attempt < 3) continue;
                        return null;
                    }
                    long limit = SystemClock.uptimeMillis() + timeout + 30000L;
                    while (!waiting.done.await(100, TimeUnit.MILLISECONDS)) {
                        if (stops(tag) != started) return failure("Stopped");
                        if (SystemClock.uptimeMillis() > limit) return failure("Page load timed out");
                    }
                    if (attempt < 3 && DIED.equals(waiting.answer.getString("error")) && stops(tag) == started) continue;
                    if (waiting.answer.getString("error") == null) grow();
                    return read(waiting.answer);
                } finally {
                    browser.pending.remove(id);
                    give(browser);
                }
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return failure("Stopped");
        } catch (Exception e) {
            return failure(e.getClass().getSimpleName() + ": " + e.getMessage());
        }
    }

    private Bundle request(String url, JSONObject options, int number) {
        Bundle data = new Bundle();
        data.putString("url", url);
        data.putString("options", options.toString());
        String cookies = CookieManager.getInstance().getCookie(url);
        data.putString("cookies", cookies == null ? "" : cookies);
        // One proxy per browser when the engine offers several; otherwise the connection everything else uses.
        JSONArray several = options.optJSONArray("proxies");
        JSONObject proxy = several != null && several.length() > 0
                ? several.optJSONObject(number % several.length()) : options.optJSONObject("proxy");
        if (proxy != null) {
            data.putString("proxy", proxy.optString("server"));
            data.putString("proxyUser", proxy.optString("username"));
            data.putString("proxyPassword", proxy.optString("password"));
        }
        if (BrowserEngine.testHost != null) data.putString("testHost", BrowserEngine.testHost);
        return data;
    }

    private String read(Bundle answer) throws IOException {
        String error = answer.getString("error");
        if (error != null) return failure(error);
        String landed = answer.getString("url", "");
        keepCookies(landed, answer.getString("cookies", ""));
        File file = new File(answer.getString("file", ""));
        byte[] bytes = new byte[(int) file.length()];
        try (DataInputStream in = new DataInputStream(new FileInputStream(file))) {
            in.readFully(bytes);
        } finally {
            if (!file.delete()) Log.w("WebScrap", "Could not remove " + file);
        }
        return new String(bytes, StandardCharsets.UTF_8);
    }

    /** Cookies a site set in another browser join the app's store; ones already there are left alone. */
    private static void keepCookies(String url, String header) {
        if (url.isEmpty() || header.isEmpty()) return;
        CookieManager store = CookieManager.getInstance();
        String mine = store.getCookie(url);
        Map<String, Boolean> known = new HashMap<>();
        if (mine != null) {
            for (String pair : mine.split(";")) {
                int eq = pair.indexOf('=');
                if (eq > 0) known.put(pair.substring(0, eq).trim(), true);
            }
        }
        for (String pair : header.split(";")) {
            int eq = pair.indexOf('=');
            if (eq > 0 && !known.containsKey(pair.substring(0, eq).trim())) store.setCookie(url, pair.trim() + "; path=/");
        }
    }

    void abort(String tag) {
        aborts.merge(tag, 1, Integer::sum);
        synchronized (this) {
            notifyAll();
        }
        Bundle data = new Bundle();
        data.putString("tag", tag);
        for (Browser browser : browsers) send(browser, RenderService.ABORT, data);
    }

    /** Ends the extra browser processes and gives their memory back. */
    void close() {
        abort("");
        for (Browser browser : browsers) browser.quit();
    }

    private static void send(Browser browser, int what, Bundle data) {
        Messenger out = browser.out;
        if (out == null) return;
        Message message = Message.obtain(null, what);
        message.setData(data);
        try {
            out.send(message);
        } catch (RemoteException e) {
            Log.w("WebScrap", "Browser process already gone", e);
        }
    }

    private static String failure(String message) {
        return "{\"error\":" + JSONObject.quote(message) + "}";
    }
}
