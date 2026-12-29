package com.webscrap.app;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import android.content.Context;
import android.graphics.Bitmap;
import android.os.SystemClock;
import android.util.Log;

import androidx.test.core.app.ActivityScenario;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;
import org.junit.runner.RunWith;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.FileWriter;
import java.io.InputStreamReader;
import java.io.PrintWriter;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Runs the real app on a device or emulator: interface, Python engine, WebView browser engine, bundled
 * binaries and real websites. Results that depend on third-party networks (WARP, Tor) are only reported.
 */
@RunWith(AndroidJUnit4.class)
public class SmokeTest {
    private static final String SITE = "https://quotes.toscrape.com";

    private final Context app = InstrumentationRegistry.getInstrumentation().getTargetContext();

    private File outputDir() {
        String dir = InstrumentationRegistry.getArguments().getString("additionalTestOutputDir");
        File out = dir != null ? new File(dir) : app.getExternalFilesDir("smoke");
        out.mkdirs();
        return out;
    }

    private void report(String line) {
        Log.i("WebScrapSmoke", line);
        try (PrintWriter out = new PrintWriter(new FileWriter(new File(outputDir(), "report.txt"), true))) {
            out.println(line);
        } catch (Exception e) {
            Log.w("WebScrapSmoke", "report not written", e);
        }
    }

    private static JSONObject call(String method, String path, JSONObject body) throws Exception {
        JSONObject reply = new JSONObject(Engine.call(method, path, body == null ? "" : body.toString()));
        if (reply.has("error")) throw new AssertionError(path + ": " + reply.getString("error"));
        return reply.getJSONObject("data");
    }

    private static JSONObject get(String path) throws Exception {
        return call("GET", path, null);
    }

    private static JSONObject body(Object... pairs) throws Exception {
        JSONObject o = new JSONObject();
        for (int i = 0; i < pairs.length; i += 2) o.put((String) pairs[i], pairs[i + 1]);
        return o;
    }

    private static String js(ActivityScenario<MainActivity> screen, String script) throws Exception {
        AtomicReference<String> value = new AtomicReference<>("");
        CountDownLatch done = new CountDownLatch(1);
        screen.onActivity(activity -> activity.web.evaluateJavascript(script, v -> {
            value.set(v);
            done.countDown();
        }));
        done.await(20, TimeUnit.SECONDS);
        return value.get();
    }

    private void shot(String name) throws Exception {
        SystemClock.sleep(1200);
        Bitmap picture = InstrumentationRegistry.getInstrumentation().getUiAutomation().takeScreenshot();
        if (picture == null) return;
        try (FileOutputStream out = new FileOutputStream(new File(outputDir(), name + ".png"))) {
            picture.compress(Bitmap.CompressFormat.PNG, 100, out);
        }
    }

    @Test
    public void interfaceTalksToTheEngine() throws Exception {
        try (ActivityScenario<MainActivity> screen = ActivityScenario.launch(MainActivity.class)) {
            String jobs = "";
            long end = SystemClock.uptimeMillis() + 90_000;
            while (SystemClock.uptimeMillis() < end) {
                jobs = js(screen, "(document.getElementById('jobs')||{}).textContent||''");
                if (jobs.length() > 4) break;
                SystemClock.sleep(1000);
            }
            report("home screen job list: " + jobs);
            assertTrue("The interface did not receive data from the engine", jobs.length() > 4);
            shot("ui-home");
            for (String tab : new String[]{"tools", "library", "network", "settings"}) {
                js(screen, "document.querySelector('.tabbar [data-arg=\"" + tab + "\"]').click()");
                shot("ui-" + tab);
            }
        }
    }

    @Test
    public void everyBundledEngineIsPresent() throws Exception {
        JSONObject engines = get("/api/diagnostics").getJSONObject("engines");
        report("engines: " + engines);
        if ("true".equals(InstrumentationRegistry.getArguments().getString("curl"))) {
            assertTrue("cURL client did not load", engines.getBoolean("curl_cffi (HTTP/2)"));
        }
        for (String name : new String[]{"Encryption (AES-256)", "trafilatura", "lxml", "Zstandard", "Brotli", "sing-box", "wireproxy", "Tor"}) {
            assertTrue(name + " is missing", engines.getBoolean(name));
        }
    }

    private String run(String... command) throws Exception {
        Process process = new ProcessBuilder(command).redirectErrorStream(true).start();
        StringBuilder text = new StringBuilder();
        try (BufferedReader in = new BufferedReader(new InputStreamReader(process.getInputStream()))) {
            String line;
            while ((line = in.readLine()) != null) text.append(line).append('\n');
        }
        process.waitFor(30, TimeUnit.SECONDS);
        report(new File(command[0]).getName() + ": " + text.toString().trim());
        assertEquals(text.toString(), 0, process.exitValue());
        return text.toString();
    }

    @Test
    public void proxyBinariesRunOnAndroid() throws Exception {
        String dir = app.getApplicationInfo().nativeLibraryDir;
        assertTrue(run(dir + "/libsingbox.so", "version").contains("sing-box"));
        run(dir + "/libwireproxy.so", "--version");
    }

    @Test
    public void secretsAreEncryptedAndReadBack() {
        Host.setSecret("smoke", "value-123");
        assertEquals("value-123", Host.getSecret("smoke"));
        String stored = app.getSharedPreferences("secrets", Context.MODE_PRIVATE).getString("smoke", "");
        assertTrue(!stored.isEmpty() && !stored.contains("value-123"));
        Host.setSecret("smoke", "");
    }

    @Test
    public void readsAPageOverHttp() throws Exception {
        boolean curl = "true".equals(InstrumentationRegistry.getArguments().getString("curl"));
        for (String client : curl ? new String[]{"okhttp", "requests", "curl"} : new String[]{"okhttp", "requests"}) {
            call("POST", "/api/settings", body("http_client", client));
            JSONObject page = call("POST", "/api/inspect", body("url", SITE + "/", "render", "off"));
            report(client + ": ok=" + page.optBoolean("ok") + " error=" + page.optString("error"));
            assertTrue(page.toString(), page.getBoolean("ok"));
            assertTrue(page.getString("markdown").contains("Einstein"));
        }
        call("POST", "/api/settings", body("http_client", "auto"));
    }

    @Test
    public void rendersJavaScriptPagesWithTheWebView() throws Exception {
        JSONObject page = call("POST", "/api/inspect", body("url", SITE + "/js/", "render", "always"));
        report("browser render: ok=" + page.optBoolean("ok") + " error=" + page.optString("error"));
        assertTrue(page.toString(), page.getBoolean("ok"));
        assertTrue(page.getString("markdown"), page.getString("markdown").contains("Einstein"));
        for (String kind : new String[]{"png", "pdf"}) {
            JSONObject file = call("POST", "/api/capture", body("url", SITE + "/", "kind", kind));
            report("capture " + kind + ": " + file.optInt("bytes") + " bytes");
            assertTrue(file.getInt("bytes") > 2000);
        }
    }

    @Test
    public void crawlsASiteAndSavesFiles() throws Exception {
        String id = call("POST", "/api/new", body("sites", SITE, "limit", 8, "render", "off")).getJSONArray("ids").getString(0);
        String status = "";
        long end = SystemClock.uptimeMillis() + 180_000;
        while (SystemClock.uptimeMillis() < end) {
            JSONArray jobs = get("/api/state").getJSONArray("jobs");
            for (int i = 0; i < jobs.length(); i++) {
                JSONObject job = jobs.getJSONObject(i);
                if (id.equals(job.optString("id"))) status = job.optString("status") + " pages=" + job.optInt("done");
            }
            if (!status.isEmpty() && !status.startsWith("running") && !status.startsWith("queued")) break;
            SystemClock.sleep(2000);
        }
        report("crawl: " + status);
        // Stopping at the page limit leaves the job "paused" so that it can be resumed.
        assertTrue(status, status.startsWith("completed") || status.equals("paused pages=8"));
        assertTrue(get("/api/tree?force=1").getJSONArray("files").length() > 3);
    }

    @Test
    public void downloadsInParallelInsideOneBrowserSession() throws Exception {
        String options = body("timeoutMs", 30000, "userAgent", Host.userAgent(), "referer", SITE + "/").toString();
        String[] replies = new String[12];
        Thread[] threads = new Thread[replies.length];
        long begin = SystemClock.uptimeMillis();
        for (int i = 0; i < replies.length; i++) {
            final int n = i;
            threads[i] = new Thread(() -> replies[n] = Host.sessionFetch(SITE + "/page/" + (n + 1) + "/", options));
            threads[i].start();
        }
        for (Thread thread : threads) thread.join(120_000);
        report("session fetch: " + replies.length + " pages in " + (SystemClock.uptimeMillis() - begin) + " ms");
        for (String reply : replies) {
            JSONObject page = new JSONObject(reply);
            assertEquals(reply.substring(0, Math.min(300, reply.length())), 200, page.optInt("status"));
            byte[] html = android.util.Base64.decode(page.getString("body"), android.util.Base64.DEFAULT);
            assertTrue(new String(html, "UTF-8").contains("Quotes to Scrape"));
        }
        report("phone user agent: " + Host.userAgent());
        assertTrue(Host.userAgent(), Host.userAgent().contains("Android") && !Host.userAgent().contains("; wv"));
    }

    @Test
    public void cookiesAreOneStoreForTheBrowserAndTheHttpClients() throws Exception {
        Host.setCookie("https://httpbin.org/", "ws_shared=yes; path=/; max-age=600");
        assertTrue(Host.cookieHeader("https://httpbin.org/").contains("ws_shared=yes"));
        HttpEngine.Reply reply = Host.httpFetch("GET", "https://httpbin.org/cookies", "{}", 20000, 100_000, "");
        String text = new String(reply.body, "UTF-8");
        report("shared cookie over OkHttp: " + reply.status + " " + text.replaceAll("\\s+", ""));
        if (reply.status == 200) assertTrue(text, text.contains("ws_shared"));
    }

    @Test
    public void rendersManyPagesAtOnce() throws Exception {
        String options = body("timeoutMs", 30000, "userAgent", Host.userAgent(), "scroll", 1).toString();
        String[] replies = new String[Host.maxWebViews(1) * 2];
        Thread[] threads = new Thread[replies.length];
        java.util.concurrent.Semaphore gate = new java.util.concurrent.Semaphore(Host.maxWebViews(1));
        long begin = SystemClock.uptimeMillis();
        for (int i = 0; i < replies.length; i++) {
            final int n = i;
            threads[i] = new Thread(() -> {
                gate.acquireUninterruptibly();
                try {
                    replies[n] = Host.render(SITE + "/page/" + (n % 10 + 1) + "/", options);
                } finally {
                    gate.release();
                }
            });
            threads[i].start();
        }
        for (Thread thread : threads) thread.join(180_000);
        report("browser pages: " + replies.length + " rendered, " + Host.maxWebViews(1) + " at a time, in "
                + (SystemClock.uptimeMillis() - begin) + " ms");
        for (String reply : replies) {
            JSONObject page = new JSONObject(reply);
            assertTrue(page.optString("error"), page.optString("html").contains("Quotes to Scrape"));
        }
    }

    private int renderProcesses() {
        int count = 0;
        android.app.ActivityManager manager = (android.app.ActivityManager) app.getSystemService(Context.ACTIVITY_SERVICE);
        for (android.app.ActivityManager.RunningAppProcessInfo process : manager.getRunningAppProcesses()) {
            if (process.processName.contains(":render")) count++;
        }
        return count;
    }

    /** Each extra browser is its own process with its own renderer; closing frees them all again. */
    @Test
    public void severalBrowsersRunAsSeparateProcesses() throws Exception {
        Host.cluster().limits(3, 4, 12);
        try (LocalSite site = new LocalSite()) {
            String options = body("timeoutMs", 40000, "userAgent", Host.userAgent(), "scroll", 1, "browsers", 3, "tabs", 3).toString();
            long begin = SystemClock.uptimeMillis();
            String[] replies = LocalSite.parallel(9, 9, n -> Host.render(site.url("/cpu/" + n), options));
            int running = renderProcesses();
            report("3 browsers: 9 pages in " + (SystemClock.uptimeMillis() - begin) + " ms, " + running + " browser processes");
            for (String reply : replies) {
                JSONObject page = new JSONObject(reply);
                assertTrue(page.optString("error") + " " + reply.length(), page.optString("html").contains("ws-built-by-script"));
            }
            assertTrue("browser processes: " + running, running >= 2);
            assertTrue(Host.cluster().processesUsed() >= 2);
            // a cookie set inside one of them reaches the app's own store
            assertTrue(Host.cookieHeader(site.url("/cpu/1")).contains("ws_seen=1"));

            // Stop answers at once, also while another process is still loading
            AtomicReference<String> reply = new AtomicReference<>("");
            String hang = body("timeoutMs", 40000, "browsers", 3, "tabs", 3, "tag", "smoke").toString();
            Thread loading = new Thread(() -> reply.set(Host.render(site.url("/hang"), hang)));
            loading.start();
            SystemClock.sleep(3000);
            begin = SystemClock.uptimeMillis();
            Host.abortBrowser("smoke");
            loading.join(20_000);
            long took = SystemClock.uptimeMillis() - begin;
            report("stop in another process: " + took + " ms, " + reply.get());
            assertTrue(reply.get(), reply.get().contains("Stopped") && took < 3000);

            Host.closeBrowser();
            long end = SystemClock.uptimeMillis() + 15_000;
            while (renderProcesses() > 0 && SystemClock.uptimeMillis() < end) SystemClock.sleep(300);
            report("browser processes after closing: " + renderProcesses());
            assertEquals(0, renderProcesses());
        }
    }

    private static void allLoaded(String[] replies) throws Exception {
        for (String reply : replies) {
            JSONObject page = new JSONObject(reply);
            assertTrue(page.optString("error"), page.optString("html").contains("ws-built-by-script"));
        }
    }

    /** New work straight after closing, and a browser process killed in mid-load: no page may be lost. */
    @Test
    public void browsersRecoverWithoutLosingPages() throws Exception {
        Host.cluster().limits(3, 4, 12);
        try (LocalSite site = new LocalSite()) {
            String options = body("timeoutMs", 40000, "userAgent", Host.userAgent(), "scroll", 0, "browsers", 3, "tabs", 3).toString();
            for (int round = 0; round < 3; round++) {
                allLoaded(LocalSite.parallel(9, 9, n -> Host.render(site.url("/cpu/" + n), options)));
                Host.closeBrowser(); // and at once the next round
            }
            report("3 rounds of 9 pages with closing in between: all loaded");

            AtomicReference<String[]> replies = new AtomicReference<>();
            AtomicReference<Exception> problem = new AtomicReference<>();
            Thread loading = new Thread(() -> {
                try {
                    replies.set(LocalSite.parallel(18, 9, n -> Host.render(site.url("/wait/" + n), options)));
                } catch (Exception e) {
                    problem.set(e);
                }
            });
            loading.start();
            android.app.ActivityManager manager = (android.app.ActivityManager) app.getSystemService(Context.ACTIVITY_SERVICE);
            int killed = 0;
            long end = SystemClock.uptimeMillis() + 15_000;
            while (killed == 0 && SystemClock.uptimeMillis() < end) {
                SystemClock.sleep(200);
                for (android.app.ActivityManager.RunningAppProcessInfo process : manager.getRunningAppProcesses()) {
                    if (killed == 0 && process.processName.contains(":render")) {
                        SystemClock.sleep(600); // while its pages are on their way
                        android.os.Process.killProcess(process.pid);
                        killed = process.pid;
                    }
                }
            }
            loading.join(120_000);
            assertTrue("no browser process found", killed != 0);
            assertTrue(String.valueOf(problem.get()), replies.get() != null);
            allLoaded(replies.get());
            report("a browser process killed in mid-load: all 18 pages still loaded");
        } finally {
            Host.closeBrowser();
        }
    }

    @Test
    public void fastGrabZipsFiftyPages() throws Exception {
        StringBuilder urls = new StringBuilder();
        for (int i = 1; i <= 50; i++) urls.append("https://books.toscrape.com/catalogue/page-").append(i).append(".html\n");
        for (String mode : new String[]{"fast", "auto", "browser"}) {
            call("POST", "/api/grab/start", body("urls", urls.toString(), "browsers", 5, "tabs", 10, "mode", mode));
            JSONObject status = get("/api/grab/status");
            long end = SystemClock.uptimeMillis() + 420_000;
            while ("running".equals(status.optString("state")) && SystemClock.uptimeMillis() < end) {
                SystemClock.sleep(500);
                status = get("/api/grab/status");
            }
            report("fast grab, 50 real pages, mode " + mode + ": " + status.optInt("ok") + " saved, " + status.optInt("failed")
                    + " failed in " + status.optDouble("seconds") + " s");
            assertEquals(status.toString(), "done", status.getString("state"));
            assertTrue(status.toString(), status.getInt("ok") >= 45);
            assertTrue(get("/api/grab/export").getInt("size") > 20_000);
        }
    }

    @Test
    public void stopEndsAPageThatIsStillLoading() throws Exception {
        try (ServerSocket server = new ServerSocket(0, 5, InetAddress.getByName("127.0.0.1"))) {
            BrowserEngine.testHost = "127.0.0.1";
            String url = "http://127.0.0.1:" + server.getLocalPort() + "/never-answers";
            String options = body("timeoutMs", 30000, "userAgent", Host.userAgent(), "tag", "smoke").toString();
            AtomicReference<String> reply = new AtomicReference<>("");
            Thread loading = new Thread(() -> reply.set(Host.render(url, options)));
            loading.start();
            SystemClock.sleep(3000);
            long begin = SystemClock.uptimeMillis();
            Host.abortBrowser("smoke");
            loading.join(20_000);
            long took = SystemClock.uptimeMillis() - begin;
            report("stop of a loading page: " + took + " ms, " + reply.get());
            assertTrue(reply.get(), reply.get().contains("Stopped") && took < 3000);
        } finally {
            BrowserEngine.testHost = null;
        }
    }

    /** Fifty list pages of a practice shop, links only: what the story extractor does with a long list. */
    @Test
    public void collectsTheLinksOfALongListQuickly() throws Exception {
        long begin = SystemClock.uptimeMillis();
        call("POST", "/api/bulk/start", body("urls", "https://books.toscrape.com/catalogue/page-1.html", "kind", "list",
                "render", "off", "follow", true, "links_only", true, "workers", 12, "delay", 0.1, "save_hf", false));
        JSONObject status = get("/api/bulk/status");
        while ("running".equals(status.optString("state")) && SystemClock.uptimeMillis() - begin < 240_000) {
            SystemClock.sleep(500);
            status = get("/api/bulk/status");
        }
        report("story extractor: " + status.optInt("pages_done") + " list pages, " + status.optInt("found") + " links in "
                + (SystemClock.uptimeMillis() - begin) + " ms, failed pages " + status.optInt("pages_failed"));
        assertEquals(status.toString(), "done", status.getString("state"));
        assertTrue(status.toString(), status.getInt("found") >= 900);
    }

    /**
     * A stand-in for a "Just a moment..." gate: the first visit is refused with a script that sets a cookie
     * and reloads after a few seconds; with the cookie the real page is served.
     */
    @Test
    public void waitsForASelfSolvingCheckAndKeepsItsCookie() throws Exception {
        StringBuffer seen = new StringBuffer();
        try (ServerSocket server = new ServerSocket(0, 20, InetAddress.getByName("127.0.0.1"))) {
            Thread serving = new Thread(() -> serveGate(server, seen));
            serving.setDaemon(true);
            serving.start();
            BrowserEngine.testHost = "127.0.0.1";
            String url = "http://127.0.0.1:" + server.getLocalPort() + "/page/22";
            String options = body("timeoutMs", 30000, "userAgent", Host.userAgent(), "scroll", 0).toString();

            JSONObject page = new JSONObject(Host.render(url, options));
            report("gate: status=" + page.optInt("status") + " challenge=" + page.optBoolean("challenge")
                    + " error=" + page.optString("error"));
            report("headers a site receives: " + seen.substring(0, seen.indexOf("\n\n") + 1).replace("\n", " | "));
            assertTrue(page.toString(), page.optString("html").contains("ws-real-page"));
            assertEquals(200, page.getInt("status"));
            assertTrue(!page.getBoolean("challenge"));
            assertTrue(Host.cookieHeader(url).contains("ws_pass=1"));
        } finally {
            BrowserEngine.testHost = null;
        }
    }

    private static void serveGate(ServerSocket server, StringBuffer seen) {
        while (!server.isClosed()) {
            try (Socket socket = server.accept()) {
                socket.setSoTimeout(5000);
                BufferedReader in = new BufferedReader(new InputStreamReader(socket.getInputStream()));
                StringBuilder request = new StringBuilder();
                String line;
                while ((line = in.readLine()) != null && !line.isEmpty()) request.append(line).append('\n');
                seen.append(request).append('\n');
                boolean passed = request.toString().contains("ws_pass=1");
                String html = passed
                        ? "<html><head><title>Page 22</title></head><body><p>ws-real-page</p></body></html>"
                        : "<html><head><title>Just a moment...</title></head><body>Checking<script>setTimeout(function(){"
                        + "document.cookie='ws_pass=1; path=/; max-age=600';location.reload()},4000)</script></body></html>";
                byte[] data = html.getBytes("UTF-8");
                socket.getOutputStream().write(("HTTP/1.1 " + (passed ? "200 OK" : "403 Forbidden")
                        + "\r\nContent-Type: text/html\r\nCache-Control: no-store\r\nConnection: close\r\nContent-Length: "
                        + data.length + "\r\n\r\n").getBytes("UTF-8"));
                socket.getOutputStream().write(data);
                socket.getOutputStream().flush();
            } catch (Exception e) {
                Log.w("WebScrapSmoke", "gate server", e);
            }
        }
    }

    @Test
    public void opensASiteOnScreenForTheHumanCheck() throws Exception {
        android.content.Intent intent = new android.content.Intent(app, SiteActivity.class)
                .putExtra(SiteActivity.EXTRA_URL, SITE + "/").putExtra(SiteActivity.EXTRA_AGENT, Host.userAgent());
        try (ActivityScenario<SiteActivity> screen = ActivityScenario.launch(intent)) {
            SystemClock.sleep(6000);
            AtomicReference<String> title = new AtomicReference<>("");
            screen.onActivity(activity -> title.set(String.valueOf(activity.web.getTitle())));
            report("site screen title: " + title.get());
            shot("ui-open-site");
            assertTrue(title.get(), title.get().contains("Quotes"));
        }
    }

    /** Depends on Cloudflare and the Tor network being reachable from the machine, so it only reports. */
    @Test
    public void tunnelsAreReported() throws Exception {
        for (String provider : new String[]{"warp", "tor"}) {
            try {
                JSONObject result = new JSONObject(Engine.call("POST", "/api/egress/connect",
                        body("provider", provider, "server_id", provider + "-auto").toString()));
                JSONObject data = result.optJSONObject("data");
                String text = data == null ? result.toString()
                        : "ok=" + data.optBoolean("ok") + " error=" + data.optString("error") + " telemetry=" + data.optJSONObject("status");
                report(provider + ": " + text.substring(0, Math.min(700, text.length())));
            } finally {
                Engine.call("POST", "/api/egress/disconnect", "{}");
            }
        }
    }
}
