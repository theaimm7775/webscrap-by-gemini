package com.webscrap.app;

import android.app.ActivityManager;
import android.content.Context;
import android.os.Debug;
import android.webkit.CookieManager;
import android.webkit.WebSettings;

import org.json.JSONException;
import org.json.JSONObject;

/** Static functions the Python engine calls (see platform_base.AndroidPlatform). */
public final class Host {
    private static Context app;
    private static BrowserEngine browser;
    private static RenderCluster cluster;
    private static HttpEngine http;
    private static SecureStore secrets;
    private static TorController tor;
    private static String userAgent = "";

    private Host() {}

    static void init(Context context) {
        app = context.getApplicationContext();
        browser = new BrowserEngine(app);
        cluster = new RenderCluster(app);
        http = new HttpEngine();
        secrets = new SecureStore(app);
        tor = new TorController(app);
        try {
            // The phone's own browser identity, without the two markers that only say "embedded view".
            userAgent = WebSettings.getDefaultUserAgent(app).replace("; wv", "").replace(" Version/4.0", "");
        } catch (RuntimeException e) {
            userAgent = ""; // no WebView on this device; the engine keeps its own
        }
    }

    public static String userAgent() {
        return userAgent;
    }

    public static String sessionFetch(String url, String options) {
        return browser.sessionFetch(url, options);
    }

    public static String cookieHeader(String url) {
        String cookies = CookieManager.getInstance().getCookie(url);
        return cookies == null ? "" : cookies;
    }

    public static void setCookie(String url, String cookie) {
        CookieManager.getInstance().setCookie(url, cookie);
    }

    public static void clearSiteData(String origins) {
        browser.clearSiteData(origins);
    }

    static RenderCluster cluster() {
        return cluster;
    }

    static BrowserEngine browser() {
        return browser;
    }

    public static String dataDir() {
        return app.getFilesDir().getAbsolutePath();
    }

    public static String nativeLibDir() {
        return app.getApplicationInfo().nativeLibraryDir;
    }

    public static String memoryInfo() throws JSONException {
        ActivityManager.MemoryInfo info = new ActivityManager.MemoryInfo();
        ((ActivityManager) app.getSystemService(Context.ACTIVITY_SERVICE)).getMemoryInfo(info);
        Debug.MemoryInfo own = new Debug.MemoryInfo();
        Debug.getMemoryInfo(own);
        return new JSONObject()
                .put("total", info.totalMem)
                .put("avail", info.availMem)
                .put("low", info.lowMemory)
                .put("app", own.getTotalPss() * 1024L)
                .put("cores", Runtime.getRuntime().availableProcessors())
                .toString();
    }

    /** Battery / SoC temperature in Celsius and Android thermal throttling status. */
    public static String thermalInfo() {
        double batteryTempC = -1;
        double socTempC = -1;
        String statusName = "unknown";
        int level = -1;
        try {
            android.content.Intent battery = app.registerReceiver(null,
                    new android.content.IntentFilter(android.content.Intent.ACTION_BATTERY_CHANGED));
            if (battery != null) {
                int raw = battery.getIntExtra(android.os.BatteryManager.EXTRA_TEMPERATURE, -1);
                if (raw > 0) batteryTempC = raw / 10.0;
            }
        } catch (Throwable ignored) {}
        try {
            if (android.os.Build.VERSION.SDK_INT >= 29) {
                android.os.PowerManager pm = (android.os.PowerManager) app.getSystemService(Context.POWER_SERVICE);
                level = pm.getCurrentThermalStatus();
                switch (level) {
                    case 0: statusName = "none"; break;
                    case 1: statusName = "light"; break;
                    case 2: statusName = "moderate"; break;
                    case 3: statusName = "severe"; break;
                    case 4: statusName = "critical"; break;
                    case 5: statusName = "emergency"; break;
                    case 6: statusName = "shutdown"; break;
                    default: statusName = "unknown"; break;
                }
            }
        } catch (Throwable ignored) {}
        try {
            java.io.File dir = new java.io.File("/sys/class/thermal");
            java.io.File[] zones = dir.listFiles((d, name) -> name.startsWith("thermal_zone"));
            if (zones != null) {
                for (java.io.File z : zones) {
                    java.io.File tf = new java.io.File(z, "temp");
                    if (!tf.canRead()) continue;
                    String txt = readFirstLine(tf);
                    if (txt == null) continue;
                    double v = Double.parseDouble(txt.trim());
                    double c = v > 1000 ? v / 1000.0 : (v > 200 ? v / 10.0 : v);
                    if (c > 15 && c < 130 && c > socTempC) socTempC = c;
                }
            }
        } catch (Throwable ignored) {}
        try {
            double best = socTempC > 0 ? socTempC : batteryTempC;
            return new JSONObject()
                    .put("tempC", best > 0 ? Math.round(best * 10.0) / 10.0 : JSONObject.NULL)
                    .put("batteryTempC", batteryTempC > 0 ? Math.round(batteryTempC * 10.0) / 10.0 : JSONObject.NULL)
                    .put("socTempC", socTempC > 0 ? Math.round(socTempC * 10.0) / 10.0 : JSONObject.NULL)
                    .put("thermalStatus", statusName)
                    .put("thermalLevel", level)
                    .put("cores", Runtime.getRuntime().availableProcessors())
                    .toString();
        } catch (JSONException e) {
            return "{}";
        }
    }

    private static String readFirstLine(java.io.File f) {
        try (java.io.BufferedReader r = new java.io.BufferedReader(new java.io.FileReader(f))) {
            return r.readLine();
        } catch (Throwable ignored) {
            return null;
        }
    }

    public static String clusterStatus() {
        return cluster.statusJson();
    }

    /** How many pages can load at once with this many browsers. */
    public static int maxWebViews(int browsers) {
        return browsers > 1 && cluster.processes() > 1 ? cluster.capacity(browsers) : browser.maxViews();
    }

    public static int maxWebViews(int browsers, int tabs) {
        return Math.max(1, browsers * tabs);
    }

    public static int maxBrowsers() {
        return cluster.processes();
    }

    public static String browserInfo() {
        return browser.info();
    }

    public static String render(String url, String options) {
        try {
            JSONObject parsed = new JSONObject(options);
            if (cluster.handles(parsed)) {
                String result = cluster.render(url, parsed);
                if (result != null) return result; // null: no extra browser could be started
            }
        } catch (JSONException e) {
            android.util.Log.w("WebScrap", "Unreadable browser options", e); // the built-in browser reports it
        }
        return browser.render(url, options);
    }

    public static void setBrowserProxy(String server, String user, String password) {
        browser.setProxy(server, user, password);
    }

    public static void closeBrowser() {
        browser.close();
        cluster.close();
    }

    public static void abortBrowser(String tag) {
        browser.abort(tag);
        cluster.abort(tag);
    }

    public static HttpEngine.Reply httpFetch(String method, String url, String headers, int timeoutMs, int maxBytes, String proxy) {
        return http.fetch(method, url, headers, timeoutMs, maxBytes, proxy);
    }

    public static String getSecret(String name) {
        return secrets.get(name);
    }

    public static void setSecret(String name, String value) {
        secrets.put(name, value);
    }

    public static String startTor(String torrc, int timeoutMs) {
        return tor.start(torrc, timeoutMs);
    }

    public static void stopTor() {
        tor.stop();
    }

    public static boolean torRunning() {
        return tor.running();
    }

    public static String torNewCircuit() {
        return tor.newCircuit();
    }
}
