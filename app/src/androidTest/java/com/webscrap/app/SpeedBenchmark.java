package com.webscrap.app;

import android.app.ActivityManager;
import android.content.Context;
import android.os.SystemClock;
import android.util.Log;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;

import org.json.JSONObject;
import org.junit.FixMethodOrder;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.junit.runners.MethodSorters;

import java.io.File;
import java.io.FileWriter;
import java.io.PrintWriter;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;

/**
 * Long measurements of what the browser and the HTTP clients manage, alone and through the app. It reports
 * numbers rather than judging them: an emulator on a build machine is not a phone. The only failure is a
 * crash of the app itself.
 */
@RunWith(AndroidJUnit4.class)
@FixMethodOrder(MethodSorters.NAME_ASCENDING)
public class SpeedBenchmark {
    private final Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();

    private void report(String line) {
        Log.i("WebScrapSmoke", line);
        String dir = InstrumentationRegistry.getArguments().getString("additionalTestOutputDir");
        File out = dir != null ? new File(dir) : app.getExternalFilesDir("smoke");
        out.mkdirs();
        try (PrintWriter writer = new PrintWriter(new FileWriter(new File(out, "report.txt"), true))) {
            writer.println("BENCH " + line);
        } catch (Exception e) {
            Log.w("WebScrapSmoke", "report not written", e);
        }
    }

    private long freeMb() {
        ActivityManager.MemoryInfo info = new ActivityManager.MemoryInfo();
        ((ActivityManager) app.getSystemService(Context.ACTIVITY_SERVICE)).getMemoryInfo(info);
        return info.availMem / (1024 * 1024);
    }

    private interface Load {
        String of(int number);
    }

    /** Loads count pages, width at a time; returns a line with the rate and the failures. */
    private String measure(String label, int count, int width, Load load) throws Exception {
        long lowest = freeMb();
        long begin = SystemClock.uptimeMillis();
        String[] replies = LocalSite.parallel(count, width, load::of);
        double seconds = (SystemClock.uptimeMillis() - begin) / 1000.0;
        lowest = Math.min(lowest, freeMb());
        int ok = 0;
        String problem = "";
        for (String reply : replies) {
            if (reply.contains("ws-built-by-script")) ok++;
            else problem = reply.substring(0, Math.min(120, reply.length()));
        }
        String line = String.format(Locale.ROOT, "%s: %d/%d pages in %.1f s = %.1f pages/s, %d MB free%s",
                label, ok, count, seconds, ok / seconds, lowest, ok < count ? " | e.g. " + problem : "");
        report(line);
        return line;
    }

    private static String options(int browsers, int tabs) {
        try {
            return new JSONObject().put("timeoutMs", 60000).put("userAgent", Host.userAgent()).put("scroll", 0)
                    .put("browsers", browsers).put("tabs", tabs).toString();
        } catch (org.json.JSONException e) {
            throw new AssertionError(e);
        }
    }

    /**
     * The floor the app is compared with: plain WebViews, nothing but load, wait for onPageFinished, read the
     * HTML. No waiting for scripts to settle, no blocking, no safety checks.
     */
    @Test
    public void a0_plainWebViews() throws Exception {
        try (LocalSite site = new LocalSite()) {
            for (String kind : new String[]{"wait", "cpu"}) {
                for (int width : new int[]{1, 8, 24}) {
                    plain(site, kind, width, Math.max(12, width));
                }
            }
        }
    }

    private void plain(LocalSite site, String kind, int width, int count) throws Exception {
        CountDownLatch done = new CountDownLatch(count);
        AtomicInteger next = new AtomicInteger();
        AtomicInteger ok = new AtomicInteger();
        List<WebView> views = new ArrayList<>();
        long begin = SystemClock.uptimeMillis();
        InstrumentationRegistry.getInstrumentation().runOnMainSync(() -> {
            WebViewClient client = new WebViewClient() {
                @Override
                public void onPageFinished(WebView view, String url) {
                    if (!url.equals(view.getTag())) return;
                    view.setTag(null);
                    view.evaluateJavascript("document.documentElement.outerHTML", html -> {
                        if (html.contains("ws-built-by-script")) ok.incrementAndGet();
                        done.countDown();
                        open(view, site, kind, next.getAndIncrement(), count);
                    });
                }
            };
            for (int i = 0; i < width; i++) {
                WebView view = new WebView(app);
                view.getSettings().setJavaScriptEnabled(true);
                view.setWebViewClient(client);
                views.add(view);
                open(view, site, kind, next.getAndIncrement(), count);
            }
        });
        boolean finished = done.await(180, TimeUnit.SECONDS);
        double seconds = (SystemClock.uptimeMillis() - begin) / 1000.0;
        InstrumentationRegistry.getInstrumentation().runOnMainSync(() -> {
            for (WebView view : views) view.destroy();
        });
        report(String.format(Locale.ROOT, "plain WebView, %s pages, %d at once: %d/%d pages in %.1f s = %.1f pages/s%s",
                kind, width, ok.get(), count, seconds, ok.get() / seconds, finished ? "" : " (gave up waiting)"));
    }

    private static void open(WebView view, LocalSite site, String kind, int number, int count) {
        if (number >= count) return;
        String url = site.url("/" + kind + "/" + number);
        view.setTag(url);
        view.loadUrl(url);
    }

    @Test
    public void a_oneBrowserWithMorePagesAtOnce() throws Exception {
        ActivityManager.MemoryInfo info = new ActivityManager.MemoryInfo();
        ((ActivityManager) app.getSystemService(Context.ACTIVITY_SERVICE)).getMemoryInfo(info);
        report("device: " + Runtime.getRuntime().availableProcessors() + " cores, " + info.totalMem / (1024 * 1024) + " MB, "
                + Host.browserInfo());
        Host.closeBrowser();
        BrowserEngine one = new BrowserEngine(app, 24);
        String options = options(1, 24);
        try (LocalSite site = new LocalSite()) {
            for (String kind : new String[]{"wait", "cpu"}) {
                for (int width : new int[]{1, 4, 8, 16, 24}) {
                    measure("one browser, " + kind + " pages, " + width + " at once", Math.max(12, width), width,
                            n -> one.render(site.url("/" + kind + "/" + n), options));
                }
            }
        } finally {
            one.close();
        }
    }

    @Test
    public void b_severalBrowsers() throws Exception {
        Host.cluster().limits(5, 12, 60);
        try (LocalSite site = new LocalSite()) {
            for (String kind : new String[]{"wait", "cpu"}) {
                for (int browsers : new int[]{2, 3, 4, 5}) {
                    int tabs = 24 / browsers;
                    String options = options(browsers, tabs);
                    Host.closeBrowser();
                    SystemClock.sleep(1000);
                    measure(browsers + " browsers x " + tabs + ", " + kind + " pages", 48, browsers * tabs,
                            n -> Host.render(site.url("/" + kind + "/" + n), options));
                }
            }
        } finally {
            Host.closeBrowser();
        }
    }

    /** Long runs with 48 (an 8 GB phone's limit) and 60 pages open at once: does anything crash or get lost? */
    @Test
    public void c_stress() throws Exception {
        try (LocalSite site = new LocalSite()) {
            String options = options(5, 12);
            for (int width : new int[]{48, 60}) {
                Host.cluster().limits(5, 12, width);
                Host.closeBrowser(); // the next run starts straight away, as a second Fast Grab would
                measure("stress, 5 browsers, " + width + " at once", 600, width,
                        n -> Host.render(site.url("/wait/" + n), options));
            }
        } finally {
            Host.closeBrowser();
        }
    }

    private static final String SHOP = "https://books.toscrape.com/catalogue/page-";

    /** The same 100 real pages: the bare HTTP library against the app's whole path, at rising parallelism. */
    @Test
    public void d_httpRawAgainstTheApp() throws Exception {
        for (int width : new int[]{8, 32, 60}) {
            OkHttpClient client = new OkHttpClient.Builder().callTimeout(60, TimeUnit.SECONDS).build();
            long begin = SystemClock.uptimeMillis();
            String[] replies = LocalSite.parallel(100, width, n -> {
                try (Response response = client.newCall(new Request.Builder().url(SHOP + (n % 50 + 1) + ".html").build()).execute()) {
                    return response.code() + " " + response.body().string().length();
                } catch (Exception e) {
                    return "error " + e.getMessage();
                }
            });
            double seconds = (SystemClock.uptimeMillis() - begin) / 1000.0;
            int ok = 0;
            for (String reply : replies) if (reply.startsWith("200")) ok++;
            report(String.format(Locale.ROOT, "raw OkHttp, %d at once: %d/100 in %.1f s = %.1f pages/s", width, ok, seconds, ok / seconds));
            client.connectionPool().evictAll();
        }
        StringBuilder urls = new StringBuilder();
        for (int i = 0; i < 100; i++) urls.append(SHOP).append(i % 50 + 1).append(".html?n=").append(i).append('\n');
        for (String engine : new String[]{"okhttp", "requests"}) {
            call("/api/settings", new JSONObject().put("http_client", engine));
            for (int[] size : new int[][]{{2, 4}, {4, 8}, {5, 12}}) {
                call("/api/grab/start", new JSONObject().put("urls", urls.toString()).put("mode", "fast")
                        .put("browsers", size[0]).put("tabs", size[1]));
                JSONObject status = get("/api/grab/status");
                long end = SystemClock.uptimeMillis() + 300_000;
                while ("running".equals(status.optString("state")) && SystemClock.uptimeMillis() < end) {
                    SystemClock.sleep(250);
                    status = get("/api/grab/status");
                }
                report(String.format(Locale.ROOT, "app (%s), %d at once: %d/100 in %.1f s = %.1f pages/s", engine,
                        size[0] * size[1], status.optInt("ok"), status.optDouble("seconds"),
                        status.optInt("ok") / Math.max(0.1, status.optDouble("seconds"))));
            }
        }
        call("/api/settings", new JSONObject().put("http_client", "auto"));
    }

    private static JSONObject call(String path, JSONObject body) throws Exception {
        JSONObject reply = new JSONObject(Engine.call("POST", path, body.toString()));
        if (reply.has("error")) throw new AssertionError(path + ": " + reply.getString("error"));
        return reply.getJSONObject("data");
    }

    private static JSONObject get(String path) throws Exception {
        return new JSONObject(Engine.call("GET", path, "")).getJSONObject("data");
    }
}
