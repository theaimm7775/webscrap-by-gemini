package com.webscrap.app;

import android.app.Service;
import android.content.Intent;
import android.os.Bundle;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.Message;
import android.os.Messenger;
import android.os.Process;
import android.os.RemoteException;
import android.util.Log;
import android.webkit.CookieManager;

import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * One extra browser. Android gives every app process its own WebView renderer, network stack and proxy
 * setting, so each of these services (declared with its own android:process) is a real separate browser.
 * The engine stays in the main process and sends pages here; see RenderCluster.
 */
public class RenderService extends Service {
    public static final class P1 extends RenderService {}
    public static final class P2 extends RenderService {}
    public static final class P3 extends RenderService {}
    public static final class P4 extends RenderService {}
    public static final class P5 extends RenderService {}
    public static final class P6 extends RenderService {}
    public static final class P7 extends RenderService {}
    public static final class P8 extends RenderService {}
    public static final class P9 extends RenderService {}
    public static final class P10 extends RenderService {}
    public static final class P11 extends RenderService {}
    public static final class P12 extends RenderService {}
    public static final class P13 extends RenderService {}
    public static final class P14 extends RenderService {}
    public static final class P15 extends RenderService {}
    public static final class P16 extends RenderService {}

    static final int RENDER = 1;
    static final int ABORT = 2;
    static final int QUIT = 3;
    static final int RESULT = 4;
    static final int PAGES_PER_BROWSER = 256;

    private final Handler main = new Handler(Looper.getMainLooper(), this::handle);
    private final Messenger inbox = new Messenger(main);
    private final ExecutorService workers = Executors.newCachedThreadPool();
    private BrowserEngine browser;
    private String proxy = "";

    @Override
    public void onCreate() {
        super.onCreate();
        browser = new BrowserEngine(getApplicationContext(), PAGES_PER_BROWSER);
        // The app's own cookie store is the only truth: it is handed over with every page.
        CookieManager.getInstance().removeAllCookies(null);
    }

    @Override
    public IBinder onBind(Intent intent) {
        return inbox.getBinder();
    }

    private boolean handle(Message message) {
        Bundle data = message.getData();
        if (message.what == RENDER) {
            final int id = message.arg1;
            final Messenger reply = message.replyTo;
            workers.execute(() -> render(id, data, reply));
        } else if (message.what == ABORT) {
            browser.abort(data.getString("tag", ""));
        } else if (message.what == QUIT) {
            browser.close();
            main.postDelayed(() -> Process.killProcess(Process.myPid()), 250);
        }
        return true;
    }

    private void render(int id, Bundle data, Messenger reply) {
        Message answer = Message.obtain(null, RESULT, id, Process.myPid());
        Bundle out = new Bundle();
        try {
            useProxy(data.getString("proxy", ""), data.getString("proxyUser", ""), data.getString("proxyPassword", ""));
            BrowserEngine.testHost = data.getString("testHost");
            String url = data.getString("url", "");
            CookieManager cookies = CookieManager.getInstance();
            for (String pair : data.getString("cookies", "").split(";")) {
                if (pair.indexOf('=') > 0) cookies.setCookie(url, pair.trim() + "; path=/");
            }
            String result = browser.render(url, data.getString("options", "{}"));
            String landed = new JSONObject(result).optString("url", url);
            String now = cookies.getCookie(landed);
            out.putString("cookies", now == null ? "" : now);
            out.putString("url", landed);
            // Pages can be larger than a message between processes may be, so they travel as files.
            File folder = new File(getCacheDir(), "render");
            if (!folder.isDirectory() && !folder.mkdirs() && !folder.isDirectory()) throw new java.io.IOException("no cache folder");
            File file = new File(folder, Process.myPid() + "_" + id + ".json");
            try (FileOutputStream stream = new FileOutputStream(file)) {
                stream.write(result.getBytes(StandardCharsets.UTF_8));
            }
            out.putString("file", file.getAbsolutePath());
        } catch (Exception | OutOfMemoryError e) {
            out.putString("error", e.getClass().getSimpleName() + ": " + e.getMessage());
        }
        answer.setData(out);
        try {
            reply.send(answer);
        } catch (RemoteException e) {
            Log.w("WebScrap", "The engine is gone", e);
        }
    }

    private synchronized void useProxy(String server, String user, String password) {
        String wanted = server + '\n' + user + '\n' + password;
        if (wanted.equals(proxy) || (proxy.isEmpty() && server.isEmpty())) return;
        browser.setProxy(server, user, password);
        proxy = wanted;
    }
}
