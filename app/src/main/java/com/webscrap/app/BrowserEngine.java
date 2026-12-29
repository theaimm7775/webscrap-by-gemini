package com.webscrap.app;

import android.annotation.SuppressLint;
import android.app.ActivityManager;
import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Rect;
import android.graphics.pdf.PdfDocument;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Handler;
import android.os.Looper;
import android.os.Message;
import android.os.SystemClock;
import android.util.Base64;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.HttpAuthHandler;
import android.webkit.JsPromptResult;
import android.webkit.JsResult;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.SslErrorHandler;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebStorage;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import androidx.webkit.ProxyConfig;
import androidx.webkit.ProxyController;
import androidx.webkit.ScriptHandler;
import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.json.JSONTokener;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.net.InetAddress;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.FutureTask;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;

/**
 * A small pool of offscreen Android System WebViews (Chromium). render() blocks the calling engine thread
 * while the page loads on the main thread.
 *
 * sessionFetch() keeps one page open per site, on its homepage, and downloads further addresses with fetch()
 * from inside it: the same browser, cookies and site data for every request, several of them in parallel.
 */
final class BrowserEngine {
    private static final int WIDTH = 1080;
    private static final int HEIGHT = 2200;
    private static final int MAX_CAPTURE_HEIGHT = 16000;
    private static final int USES_BEFORE_RECYCLE = 40;
    private static final int MAX_SESSIONS = 6;
    private static final int CHALLENGE_WAIT_MS = 10000;

    /** Captures JSON responses of fetch/XHR, and blocks WebRTC (it can reveal the real IP behind a proxy). */
    private static final String HOOK_JSON =
            "(function(){if(window.__wsJson)return;var s=window.__wsJson=[],max=40;"
            + "function keep(u,t){if(s.length<max&&t&&t.length<400000&&/^\\s*[\\[{]/.test(t))s.push({url:String(u),body:t});}"
            + "var f=window.fetch;if(f)window.fetch=function(){return f.apply(this,arguments).then(function(r){try{"
            + "if((r.headers.get('content-type')||'').indexOf('json')>=0)r.clone().text().then(function(t){keep(r.url,t)});}catch(e){}return r;});};"
            + "var o=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){this.addEventListener('load',function(){try{"
            + "if((this.getResponseHeader('content-type')||'').indexOf('json')>=0)keep(this.responseURL||u,this.responseText);}catch(e){}});"
            + "return o.apply(this,arguments);};})();";
    private static final String HOOK_NO_WEBRTC =
            "(function(){['RTCPeerConnection','webkitRTCPeerConnection','RTCDataChannel'].forEach(function(n){"
            + "try{Object.defineProperty(window,n,{value:undefined,configurable:false});}catch(e){}});})();";

    /** Only the on-device tests set this, to reach their own server on the phone. */
    static volatile String testHost;

    private final Context app;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ArrayDeque<Page> idle = new ArrayDeque<>();
    private final Semaphore slots;
    private final int maxViews;
    private final Map<String, Boolean> publicHosts = new ConcurrentHashMap<>();
    private volatile String proxyUser = "";
    private volatile String proxyPassword = "";
    private volatile boolean proxied;
    private volatile int generation;
    private final LinkedHashMap<String, Session> sessions = new LinkedHashMap<>(8, 0.75f, true);
    private final Semaphore fetchSlots = new Semaphore(2048, true);
    private final AtomicInteger fetchIds = new AtomicInteger();
    private final Set<Page> working = new HashSet<>(); // pages loading for a task; main thread only
    private final Map<String, Integer> aborts = new ConcurrentHashMap<>();

    BrowserEngine(Context context) {
        this(context, 0);
    }

    /** views: explicit max concurrent pages, or 0 to allow high concurrency (256) with a RAM-aware default recommendation. */
    BrowserEngine(Context context, int views) {
        app = context;
        if (views > 0) {
            maxViews = views;
            slots = new Semaphore(views, true);
        } else {
            ActivityManager.MemoryInfo info = new ActivityManager.MemoryInfo();
            ((ActivityManager) context.getSystemService(Context.ACTIVITY_SERVICE)).getMemoryInfo(info);
            long gb = Math.round(info.totalMem / (1024.0 * 1024 * 1024));
            maxViews = gb >= 7 ? 12 : gb >= 5 ? 8 : 3;
            slots = new Semaphore(256, true);
        }
    }

    int maxViews() {
        return maxViews;
    }

    String info() {
        return onMain(() -> {
            android.content.pm.PackageInfo pkg = WebViewCompat.getCurrentWebViewPackage(app);
            return pkg == null ? "Android System WebView" : "Chromium " + pkg.versionName + " (System WebView)";
        });
    }

    private <T> T onMain(java.util.concurrent.Callable<T> work) {
        if (Looper.myLooper() == Looper.getMainLooper()) throw new IllegalStateException("engine thread expected");
        FutureTask<T> task = new FutureTask<>(work);
        main.post(task);
        try {
            return task.get(30, TimeUnit.SECONDS);
        } catch (ExecutionException e) {
            throw new IllegalStateException(String.valueOf(e.getCause()), e);
        } catch (Exception e) {
            throw new IllegalStateException("The browser engine did not respond", e);
        }
    }

    void setProxy(String server, String user, String password) {
        proxyUser = user;
        proxyPassword = password;
        proxied = !server.isEmpty();
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.PROXY_OVERRIDE)) {
            if (proxied) throw new IllegalStateException("This phone's WebView cannot use a proxy. Update Android System WebView.");
            return;
        }
        CountDownLatch done = new CountDownLatch(1);
        if (proxied) {
            // Chromium reads "socks://" as SOCKS5 and resolves names through the proxy.
            String rule = server.replaceFirst("^socks5h?://", "socks://");
            ProxyConfig config = new ProxyConfig.Builder()
                    .addProxyRule(rule)
                    .addBypassRule("*.huggingface.co")
                    .addBypassRule("huggingface.co")
                    .build();
            ProxyController.getInstance().setProxyOverride(config, Runnable::run, done::countDown);
        } else {
            ProxyController.getInstance().clearProxyOverride(Runnable::run, done::countDown);
        }
        try {
            if (!done.await(10, TimeUnit.SECONDS)) throw new IllegalStateException("The browser did not accept the proxy setting");
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        generation++; // pooled views keep old connections and scripts, so build new ones
    }

    /** Stop: ends the page loads of one task, or of every task for an empty tag. */
    void abort(String tag) {
        aborts.merge(tag, 1, Integer::sum);
        main.post(() -> {
            for (Page page : new ArrayList<>(working)) {
                if (tag.isEmpty() || tag.equals(page.tag)) page.abort();
            }
        });
    }

    /** Changes whenever the task with this tag is told to stop. */
    private int stops(String tag) {
        Integer own = aborts.get(tag), all = aborts.get("");
        return (own == null ? 0 : own) + (all == null || tag.isEmpty() ? 0 : all);
    }

    void close() {
        abort("");
        dropSessions();
        main.post(() -> {
            synchronized (idle) {
                while (!idle.isEmpty()) idle.pop().destroy();
            }
            CookieManager.getInstance().flush(); // sessions stay signed in for the next start
        });
    }

    /** The person asked to forget every site: cookies and stored site data go. */
    void clearSiteData(String originsJson) {
        dropSessions();
        main.post(() -> {
            CookieManager.getInstance().removeAllCookies(null);
            CookieManager.getInstance().flush();
            try {
                JSONArray origins = new JSONArray(originsJson);
                for (int i = 0; i < origins.length(); i++) WebStorage.getInstance().deleteOrigin(origins.optString(i));
            } catch (JSONException ignored) {
                // cookies, which carry the session, are already gone
            }
        });
    }

    private void dropSessions() {
        List<Page> pages = new ArrayList<>();
        synchronized (sessions) {
            for (Session session : sessions.values()) {
                if (session.page != null) pages.add(session.page);
                session.page = null;
            }
            sessions.clear();
        }
        main.post(() -> {
            for (Page page : pages) page.destroy();
        });
    }

    /** One open site. Uses single-flight latch so concurrent callers never block Stop on a monitor lock. */
    private static final class Session {
        volatile Page page;
        volatile String origin = "";
        volatile String openError;
        volatile CountDownLatch opening;
        int active;
    }

    String sessionFetch(String url, String optionsJson) {
        try {
            JSONObject options = new JSONObject(optionsJson);
            int timeout = options.optInt("timeoutMs", 30000);
            String tag = options.optString("tag");
            int started = stops(tag);
            String origin = originOf(url);
            if (!fetchSlots.tryAcquire(timeout * 2L, TimeUnit.MILLISECONDS)) return failure("The browser is busy, try again");
            Session session = null;
            try {
                session = session(origin);
                // A page that reloaded by itself loses the pending request: open the site again, once.
                for (int attempt = 0; attempt < 2; attempt++) {
                    if (stops(tag) != started) return failure("Stopped");
                    String problem = ensureOpen(session, origin, options, timeout, tag, started);
                    if (problem != null) return problem;
                    Page page = session.page;
                    String pageOrigin = session.origin;
                    if (page == null || page.broken || page.destroyed) continue;
                    String target = url;
                    if (!pageOrigin.equals(origin)) {
                        if (!sameSite(pageOrigin, origin)) return failure("The homepage moved to another site");
                        target = pageOrigin + url.substring(origin.length());
                    }
                    String reply = fetchInPage(page, target, options, timeout, tag, started);
                    if (reply != null) return reply;
                    synchronized (session) {
                        if (session.page == page) {
                            session.page = null;
                            main.post(page::destroy);
                        }
                    }
                }
                return failure("The site page keeps reloading");
            } finally {
                if (session != null) {
                    synchronized (sessions) {
                        session.active--;
                    }
                }
                fetchSlots.release();
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return failure("Stopped");
        } catch (Exception e) {
            return failure(e.getClass().getSimpleName() + ": " + e.getMessage());
        }
    }

    private String ensureOpen(Session session, String origin, JSONObject options, int timeout, String tag, int started)
            throws InterruptedException, JSONException {
        while (true) {
            if (stops(tag) != started) return failure("Stopped");
            CountDownLatch waitLatch;
            boolean leader = false;
            synchronized (session) {
                Page page = session.page;
                if (page != null && page.generation == generation && !page.broken && !page.destroyed) return null;
                if (session.opening != null) {
                    waitLatch = session.opening;
                } else {
                    if (page != null) {
                        session.page = null;
                        main.post(page::destroy);
                    }
                    session.openError = null;
                    session.opening = waitLatch = new CountDownLatch(1);
                    leader = true;
                }
            }
            if (!leader) {
                long limit = SystemClock.uptimeMillis() + timeout + 20000L;
                while (!waitLatch.await(150, TimeUnit.MILLISECONDS)) {
                    if (stops(tag) != started) return failure("Stopped");
                    if (SystemClock.uptimeMillis() > limit) return failure("Page load timed out");
                }
                String err = session.openError;
                if (err != null) return err;
                continue;
            }
            String err = null;
            try {
                err = open(session, origin, options, timeout);
            } finally {
                synchronized (session) {
                    session.openError = err;
                    session.opening = null;
                    waitLatch.countDown();
                }
            }
            return err;
        }
    }

    private Session session(String origin) {
        List<Page> evicted = new ArrayList<>();
        Session session;
        synchronized (sessions) {
            session = sessions.get(origin);
            if (session == null) {
                Iterator<Session> oldest = sessions.values().iterator();
                while (sessions.size() >= MAX_SESSIONS && oldest.hasNext()) {
                    Session candidate = oldest.next();
                    if (candidate.active > 0) continue;
                    if (candidate.page != null) evicted.add(candidate.page);
                    oldest.remove();
                }
                session = new Session();
                sessions.put(origin, session);
            }
            session.active++;
        }
        if (!evicted.isEmpty()) {
            main.post(() -> {
                for (Page page : evicted) page.destroy();
            });
        }
        return session;
    }

    /** Puts the session's page on the site's homepage. Returns null when ready, else the reply to give. */
    private String open(Session session, String origin, JSONObject options, int timeout)
            throws InterruptedException, JSONException {
        JSONObject home = new JSONObject(options.toString()).put("scroll", 1).put("blockImages", true);
        final Page fresh = onMain(() -> {
            Page created = new Page(generation);
            created.prepare(home);
            working.add(created);
            return created;
        });
        main.post(() -> fresh.load(origin + "/"));
        boolean loaded = fresh.done.await(timeout + 20000L, TimeUnit.MILLISECONDS);
        main.post(() -> working.remove(fresh));
        JSONObject result = loaded ? new JSONObject(fresh.result) : new JSONObject().put("error", "Page load timed out");
        if (result.has("error") || result.optBoolean("challenge")) {
            main.post(fresh::destroy);
            return result.has("error") ? failure(result.optString("error")) : "{\"challenge\":true}";
        }
        session.origin = originOf(result.optString("url", origin + "/"));
        session.page = fresh;
        return null;
    }

    /** Runs fetch() inside the page. Returns null if the page lost the request. */
    private String fetchInPage(Page page, String url, JSONObject options, int timeout, String tag, int started)
            throws InterruptedException, JSONException {
        String id = JSONObject.quote("r" + fetchIds.incrementAndGet());
        String start = "(function(id,url,ref,max,wait){var s=window.__wsf||(window.__wsf={});s[id]='';"
                + "var c=new AbortController();setTimeout(function(){c.abort()},wait);"
                + "var o={credentials:'include',redirect:'follow',signal:c.signal};"
                + "if(ref&&ref.indexOf(location.origin+'/')===0)o.referrer=ref;"
                + "fetch(url,o).then(function(r){var h={};r.headers.forEach(function(v,k){h[k]=v});"
                + "return r.arrayBuffer().then(function(b){if(b.byteLength>max)throw new Error('too large');"
                + "var a=new Uint8Array(b),t=[];for(var i=0;i<a.length;i+=32768)"
                + "t.push(String.fromCharCode.apply(null,a.subarray(i,i+32768)));"
                + "s[id]=JSON.stringify({status:r.status,url:r.url,headers:h,body:btoa(t.join(''))});});})"
                + ".catch(function(e){s[id]=JSON.stringify({error:String(e)})});})("
                + id + "," + JSONObject.quote(url) + "," + JSONObject.quote(options.optString("referer")) + ","
                + options.optInt("maxBytes", 12_000_000) + "," + timeout + ")";
        String poll = "(function(id){var s=window.__wsf;if(!s||s[id]===undefined)return 'gone';"
                + "var v=s[id];if(v!=='')delete s[id];return v;})(" + id + ")";
        main.post(() -> page.run(start));
        long limit = SystemClock.uptimeMillis() + timeout + 5000L;
        long pause = 30;
        while (SystemClock.uptimeMillis() < limit) {
            Thread.sleep(pause);
            if (stops(tag) != started) return failure("Stopped");
            pause = Math.min(150, pause + 15);
            String value = evaluate(page, poll);
            if (value == null) return null;
            Object decoded = new JSONTokener(value).nextValue();
            if (!(decoded instanceof String)) return null;
            String text = (String) decoded;
            if (text.equals("gone")) return null;
            if (!text.isEmpty()) return text;
        }
        return failure("The site did not answer in time");
    }

    private String evaluate(Page page, String script) throws InterruptedException {
        CountDownLatch latch = new CountDownLatch(1);
        AtomicReference<String> out = new AtomicReference<>();
        main.post(() -> {
            if (page.destroyed) {
                latch.countDown();
                return;
            }
            page.view.evaluateJavascript(script, value -> {
                out.set(value);
                latch.countDown();
            });
        });
        return latch.await(15, TimeUnit.SECONDS) ? out.get() : null;
    }

    private static String originOf(String url) {
        Uri uri = Uri.parse(url);
        return (uri.getScheme() + "://" + uri.getEncodedAuthority()).toLowerCase(Locale.ROOT);
    }

    /** http to https, or with and without "www." */
    private static boolean sameSite(String a, String b) {
        return bare(a).equals(bare(b));
    }

    private static String bare(String origin) {
        return origin.substring(origin.indexOf("//") + 2).replaceFirst("^www\\.", "");
    }

    String render(String url, String optionsJson) {
        try {
            JSONObject options = new JSONObject(optionsJson);
            int timeout = options.optInt("timeoutMs", 30000);
            if (!slots.tryAcquire(timeout * 2L, TimeUnit.MILLISECONDS)) return failure("The browser is busy, try again");
            Page page = null;
            try {
                page = onMain(() -> {
                    Page taken = takePage(options);
                    working.add(taken);
                    return taken;
                });
                final Page p = page;
                main.post(() -> p.load(url));
                if (!p.done.await(timeout + 20000L, TimeUnit.MILLISECONDS)) {
                    p.broken = true;
                    return failure("Page load timed out");
                }
                return p.result;
            } finally {
                if (page != null) {
                    final Page p = page;
                    main.post(() -> release(p));
                }
                slots.release();
            }
        } catch (Exception e) {
            return failure(e.getClass().getSimpleName() + ": " + e.getMessage());
        }
    }

    private Page takePage(JSONObject options) {
        Page page = null;
        synchronized (idle) {
            while (!idle.isEmpty() && page == null) {
                Page candidate = idle.pop();
                if (candidate.generation == generation) page = candidate;
                else candidate.destroy();
            }
        }
        if (page == null) page = new Page(generation);
        page.prepare(options);
        return page;
    }

    private void release(Page page) {
        working.remove(page);
        page.finished = true;
        if (page.broken || page.uses >= USES_BEFORE_RECYCLE || page.generation != generation) {
            page.destroy();
            return;
        }
        page.view.stopLoading();
        page.view.loadUrl("about:blank");
        synchronized (idle) {
            idle.push(page);
        }
    }

    private static String failure(String message) {
        return "{\"error\":" + JSONObject.quote(message) + "}";
    }

    /** For a browser shown on screen: the same WebRTC protection the offscreen pages get behind a proxy. */
    void protect(WebView view) {
        if (proxied && WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            WebViewCompat.addDocumentStartJavaScript(view, HOOK_NO_WEBRTC, Collections.singleton("*"));
        }
    }

    void answerProxyLogin(HttpAuthHandler handler) {
        if (proxied && !proxyUser.isEmpty() && handler.useHttpAuthUsernamePassword()) {
            handler.proceed(proxyUser, proxyPassword);
        } else {
            handler.cancel();
        }
    }

    boolean isPublicHost(String host) {
        if (host != null && host.equals(testHost)) return true;
        if (Net.isObviouslyLocal(host)) return false;
        // Behind a proxy the proxy resolves names; looking them up here would leak them to the local network.
        if (proxied) return true;
        Boolean known = publicHosts.get(host);
        if (known != null) return known;
        boolean ok = true;
        try {
            for (InetAddress address : InetAddress.getAllByName(host)) ok &= Net.isPublic(address);
        } catch (Exception e) {
            ok = false;
        }
        if (publicHosts.size() > 4000) publicHosts.clear();
        publicHosts.put(host, ok);
        return ok;
    }

    private static final class Settings {
        boolean blockImages;
        boolean captureJson;
        boolean screenshot;
        boolean pdf;
        int timeout;
        int scrolls;
        int challenge;
        JSONArray trackers;
    }

    /** One WebView and the state of the page it is loading. All methods run on the main thread. */
    private final class Page {
        final int generation;
        final WebView view;
        int uses;
        boolean broken;
        boolean finished;
        private int load;
        CountDownLatch done;
        String result;
        private Settings settings;
        private volatile int status;
        private String loadError;
        private long challengeLimit;
        boolean destroyed;
        private ScriptHandler jsonHook;
        private boolean collecting;
        private volatile int blocked;
        private volatile long lastRequest;
        String tag = "";
        private boolean started;
        private boolean settling;
        private boolean sawCheck;
        private long parsedAt;
        private int textLength;

        @SuppressLint("SetJavaScriptEnabled")
        Page(int generation) {
            this.generation = generation;
            view = new WebView(app);
            WebSettings s = view.getSettings();
            s.setJavaScriptEnabled(true);
            s.setDomStorageEnabled(true);
            s.setAllowFileAccess(false);
            s.setAllowContentAccess(false);
            s.setGeolocationEnabled(false);
            s.setMediaPlaybackRequiresUserGesture(true);
            s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
            s.setUseWideViewPort(true);
            s.setLoadWithOverviewMode(true);
            view.setLayerType(View.LAYER_TYPE_SOFTWARE, null);
            CookieManager.getInstance().setAcceptThirdPartyCookies(view, true); // human checks run in a frame
            layout(HEIGHT);
            view.setWebViewClient(new Client());
            view.setWebChromeClient(new Chrome());
            view.setDownloadListener((u, agent, disposition, mime, length) -> {
                loadError = "The address is a file download, not a web page";
                finish();
            });
            // The view is never attached to a window; without this, pages see themselves as a hidden tab.
            view.dispatchWindowVisibilityChanged(View.VISIBLE);
            if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
                if (proxied) WebViewCompat.addDocumentStartJavaScript(view, HOOK_NO_WEBRTC, Collections.singleton("*"));
            }
        }

        private void layout(int height) {
            view.measure(View.MeasureSpec.makeMeasureSpec(WIDTH, View.MeasureSpec.EXACTLY),
                    View.MeasureSpec.makeMeasureSpec(height, View.MeasureSpec.EXACTLY));
            view.layout(0, 0, WIDTH, height);
        }

        void prepare(JSONObject options) {
            settings = new Settings();
            settings.blockImages = options.optBoolean("blockImages", true);
            settings.captureJson = options.optBoolean("captureJson");
            settings.screenshot = options.optBoolean("screenshot");
            settings.pdf = options.optBoolean("pdf");
            settings.timeout = options.optInt("timeoutMs", 30000);
            settings.scrolls = options.optInt("scroll", 2);
            settings.trackers = options.optJSONArray("trackers");
            settings.challenge = options.optInt("challengeMs", CHALLENGE_WAIT_MS);
            tag = options.optString("tag");
            String agent = options.optString("userAgent");
            view.getSettings().setUserAgentString(agent.isEmpty() ? null : agent);
            view.getSettings().setBlockNetworkImage(settings.blockImages);
            if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
                if (settings.captureJson && jsonHook == null) {
                    jsonHook = WebViewCompat.addDocumentStartJavaScript(view, HOOK_JSON, Collections.singleton("*"));
                } else if (!settings.captureJson && jsonHook != null) {
                    jsonHook.remove();
                    jsonHook = null;
                }
            }
            layout(HEIGHT);
            uses++;
            load++;
            finished = false;
            collecting = false;
            started = false;
            settling = false;
            sawCheck = false;
            parsedAt = 0;
            textLength = -1;
            status = 200;
            loadError = null;
            result = null;
            blocked = 0;
            done = new CountDownLatch(1);
        }

        void load(String url) {
            final int current = load;
            lastRequest = SystemClock.uptimeMillis();
            challengeLimit = lastRequest + Math.min(settings.timeout, settings.challenge);
            view.onResume();
            view.loadUrl(url);
            main.postDelayed(() -> early(current), 500);
            // Pages that never finish loading (long polling, stuck ads) are read as they are.
            main.postDelayed(() -> {
                if (current == load && !finished) collect();
            }, settings.timeout);
        }

        /**
         * onPageFinished waits for every last advert and counter, and busy sites never stop asking for more.
         * A parsed page is read as soon as its text has stopped growing, or after a few seconds regardless.
         */
        private void early(int current) {
            if (current != load || finished || collecting || settling) return;
            if (!started) {
                main.postDelayed(() -> early(current), 200);
                return;
            }
            view.evaluateJavascript("document.readyState!=='loading'&&!!document.body?document.body.innerText.length:-1", value -> {
                if (current != load || finished || settling) return;
                int length = -1;
                try {
                    length = Integer.parseInt(value);
                } catch (NumberFormatException ignored) {
                    // no document yet
                }
                long now = SystemClock.uptimeMillis();
                if (length >= 0 && parsedAt == 0) parsedAt = now;
                long age = parsedAt == 0 ? 0 : now - parsedAt;
                boolean text = length > 400;
                boolean steady = text && length == textLength && age >= 700;
                boolean quiet = text && now - lastRequest >= 500;
                textLength = length;
                if (length >= 0 && (quiet || steady || (text && age >= 2500) || (age >= 5000 && now - lastRequest >= 1000))) {
                    begin(current);
                } else {
                    main.postDelayed(() -> early(current), 250);
                }
            });
        }

        private void begin(int current) {
            if (current != load || finished || settling) return;
            settling = true;
            settle(current, 0);
        }

        private void settle(int current, int step) {
            if (current != load || finished || collecting) return;
            if (step < settings.scrolls) {
                view.evaluateJavascript("window.scrollTo(0,document.body?document.body.scrollHeight*" + (step + 1)
                        + "/" + settings.scrolls + ":0)", null);
                main.postDelayed(() -> settle(current, step + 1), 200);
                return;
            }
            waitForQuiet(current, SystemClock.uptimeMillis() + 800);
        }

        private void waitForQuiet(int current, long limit) {
            if (current != load || finished || collecting) return;
            long now = SystemClock.uptimeMillis();
            if (now - lastRequest >= 250 || now >= limit) {
                collect();
            } else {
                main.postDelayed(() -> waitForQuiet(current, limit), 100);
            }
        }

        private void collect() {
            if (finished || collecting) return;
            collecting = true;
            final int current = load;
            view.evaluateJavascript("(function(){var d=document.documentElement;return JSON.stringify({html:d?d.outerHTML:'',"
                    + "json:window.__wsJson||[],url:location.href,title:document.title,"
                    + "check:!!(window._cf_chl_opt||document.querySelector('#challenge-form,#challenge-running,.cf-turnstile,"
                    + "#cf-challenge-running'))});})()", value -> {
                if (current != load || finished) return;
                try {
                    Object decoded = new JSONTokener(value).nextValue();
                    JSONObject data = new JSONObject(decoded instanceof String ? (String) decoded : "{}");
                    String html = data.optString("html");
                    if (html.length() < 40 && loadError != null) {
                        finish();
                        return;
                    }
                    // "Just a moment..." pages finish by themselves in a real browser: give them time.
                    boolean challenge = isChallenge(data.optString("title"), data.optBoolean("check"));
                    if (challenge && SystemClock.uptimeMillis() < challengeLimit) {
                        sawCheck = true;
                        collecting = false;
                        main.postDelayed(() -> {
                            if (current == load) collect();
                        }, 1000);
                        return;
                    }
                    if (!challenge && sawCheck) {
                        // The check let us through: give the page behind it the same time as any other.
                        sawCheck = false;
                        collecting = false;
                        settling = true;
                        main.postDelayed(() -> settle(current, 0), 800);
                        return;
                    }
                    JSONObject out = new JSONObject()
                            .put("html", html.isEmpty() ? "" : "<!DOCTYPE html>" + html)
                            .put("url", data.optString("url", view.getUrl()))
                            .put("status", challenge && status < 400 ? 403 : status)
                            .put("challenge", challenge)
                            .put("blocked", blocked);
                    if (settings.captureJson) out.put("json", data.optJSONArray("json"));
                    if (settings.screenshot || settings.pdf) capture(out);
                    result = out.toString();
                    done.countDown();
                    finished = true;
                } catch (JSONException | RuntimeException | OutOfMemoryError e) {
                    loadError = "Could not read the page: " + e.getMessage();
                    finish();
                }
            });
        }

        private boolean isChallenge(String title, boolean widget) {
            String t = title.toLowerCase(Locale.ROOT);
            if (t.startsWith("just a moment") || t.startsWith("attention required")
                    || t.startsWith("checking your browser") || t.startsWith("ddos-guard")) return true;
            // A login form may carry the same widget on a normal page; only a refused page counts.
            return widget && (status == 403 || status == 429 || status == 503);
        }

        void run(String script) {
            if (!destroyed) view.evaluateJavascript(script, null);
        }

        private void capture(JSONObject out) throws JSONException {
            @SuppressWarnings("deprecation")
            float scale = view.getScale();
            int height = (int) Math.max(HEIGHT / 2, Math.min(MAX_CAPTURE_HEIGHT, view.getContentHeight() * scale));
            layout(height);
            view.scrollTo(0, 0);
            Bitmap bitmap = Bitmap.createBitmap(WIDTH, height, Bitmap.Config.ARGB_8888);
            Canvas canvas = new Canvas(bitmap);
            canvas.drawColor(Color.WHITE);
            view.draw(canvas);
            try {
                if (settings.screenshot) {
                    ByteArrayOutputStream png = new ByteArrayOutputStream();
                    bitmap.compress(Bitmap.CompressFormat.PNG, 100, png);
                    out.put("screenshot", Base64.encodeToString(png.toByteArray(), Base64.NO_WRAP));
                }
                if (settings.pdf) out.put("pdf", Base64.encodeToString(toPdf(bitmap), Base64.NO_WRAP));
            } finally {
                bitmap.recycle();
            }
        }

        /** Pages of A4 proportion cut from the full-page picture. */
        private byte[] toPdf(Bitmap bitmap) throws JSONException {
            PdfDocument pdf = new PdfDocument();
            try {
                int slice = WIDTH * 842 / 595;
                Paint paint = new Paint(Paint.FILTER_BITMAP_FLAG);
                for (int top = 0, number = 1; top < bitmap.getHeight(); top += slice, number++) {
                    PdfDocument.Page sheet = pdf.startPage(new PdfDocument.PageInfo.Builder(595, 842, number).create());
                    int rows = Math.min(slice, bitmap.getHeight() - top);
                    sheet.getCanvas().drawBitmap(bitmap, new Rect(0, top, WIDTH, top + rows),
                            new Rect(0, 0, 595, rows * 595 / WIDTH), paint);
                    pdf.finishPage(sheet);
                }
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                pdf.writeTo(out);
                return out.toByteArray();
            } catch (java.io.IOException e) {
                throw new JSONException("PDF failed: " + e.getMessage());
            } finally {
                pdf.close();
            }
        }

        private void finish() {
            if (finished) return;
            finished = true;
            result = failure(loadError == null ? "The page could not be loaded" : loadError);
            done.countDown();
        }

        void abort() {
            broken = true;
            if (finished) return;
            loadError = "Stopped";
            view.stopLoading();
            finish();
        }

        void destroy() {
            if (destroyed) return;
            destroyed = true;
            finished = true;
            view.stopLoading();
            view.destroy();
        }

        private final class Client extends WebViewClient {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest request) {
                String scheme = String.valueOf(request.getUrl().getScheme()).toLowerCase(Locale.ROOT);
                if (!scheme.equals("http") && !scheme.equals("https")) return true;
                String host = request.getUrl().getHost();
                return (host == null || !host.equals(testHost)) && Net.isObviouslyLocal(host);
            }

            @Override
            public WebResourceResponse shouldInterceptRequest(WebView v, WebResourceRequest request) {
                Settings current = settings;
                android.net.Uri uri = request.getUrl();
                String scheme = String.valueOf(uri.getScheme()).toLowerCase(Locale.ROOT);
                if (!scheme.equals("http") && !scheme.equals("https")) return null;
                lastRequest = SystemClock.uptimeMillis();
                if (!isPublicHost(uri.getHost())) return empty(403);
                if (request.isForMainFrame()) status = 200; // a passed check reloads the page
                if (request.isForMainFrame() || current == null) return null;
                String path = String.valueOf(uri.getPath()).toLowerCase(Locale.ROOT);
                if (current.blockImages && path.matches(".*\\.(png|jpe?g|gif|webp|avif|bmp|svg|ico|woff2?|ttf|otf|mp4|webm|mp3|m4a)$")) {
                    blocked++;
                    return empty(204);
                }
                if (current.trackers != null) {
                    String target = (uri.getHost() + uri.getPath()).toLowerCase(Locale.ROOT);
                    for (int i = 0; i < current.trackers.length(); i++) {
                        if (target.contains(current.trackers.optString(i))) {
                            blocked++;
                            return empty(204);
                        }
                    }
                }
                return null;
            }

            private WebResourceResponse empty(int code) {
                return new WebResourceResponse("text/plain", "utf-8", code, code == 204 ? "No Content" : "Blocked",
                        new HashMap<>(), new ByteArrayInputStream(new byte[0]));
            }

            @Override
            public void onPageStarted(WebView v, String url, Bitmap favicon) {
                lastRequest = SystemClock.uptimeMillis();
                if (!"about:blank".equals(url)) started = true;
                if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
                    Settings current = settings;
                    v.evaluateJavascript((current != null && current.captureJson ? HOOK_JSON : "")
                            + (proxied ? HOOK_NO_WEBRTC : ""), null);
                }
            }

            @Override
            public void onPageFinished(WebView v, String url) {
                if (finished || "about:blank".equals(url)) return;
                final int current = load;
                main.postDelayed(() -> begin(current), 100);
            }

            @Override
            public void onReceivedHttpError(WebView v, WebResourceRequest request, WebResourceResponse response) {
                if (request.isForMainFrame()) status = response.getStatusCode();
            }

            @Override
            public void onReceivedError(WebView v, WebResourceRequest request, WebResourceError error) {
                if (!request.isForMainFrame()) return;
                loadError = "Browser error: " + error.getDescription();
                finish();
            }

            @Override
            public void onReceivedSslError(WebView v, SslErrorHandler handler, SslError error) {
                handler.cancel();
                if (error.getUrl() != null && error.getUrl().equals(v.getUrl())) {
                    loadError = "The site's security certificate is not valid";
                    finish();
                }
            }

            @Override
            public void onReceivedHttpAuthRequest(WebView v, HttpAuthHandler handler, String host, String realm) {
                answerProxyLogin(handler);
            }

            @Override
            public void onFormResubmission(WebView v, Message dontResend, Message resend) {
                dontResend.sendToTarget();
            }

            @Override
            public boolean onRenderProcessGone(WebView v, RenderProcessGoneDetail detail) {
                broken = true;
                loadError = "The browser process ran out of memory on this page";
                finish();
                return true;
            }
        }

        private final class Chrome extends WebChromeClient {
            @Override
            public boolean onJsAlert(WebView v, String url, String message, JsResult result) {
                result.cancel();
                return true;
            }

            @Override
            public boolean onJsConfirm(WebView v, String url, String message, JsResult result) {
                result.cancel();
                return true;
            }

            @Override
            public boolean onJsPrompt(WebView v, String url, String message, String value, JsPromptResult result) {
                result.cancel();
                return true;
            }

            @Override
            public boolean onJsBeforeUnload(WebView v, String url, String message, JsResult result) {
                result.confirm();
                return true;
            }
        }
    }
}
