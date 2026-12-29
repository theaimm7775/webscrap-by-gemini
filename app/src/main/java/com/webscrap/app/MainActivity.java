package com.webscrap.app;

import android.Manifest;
import android.annotation.SuppressLint;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.util.Log;
import android.view.View;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.Toast;

import androidx.activity.ComponentActivity;
import androidx.activity.OnBackPressedCallback;
import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.core.content.ContextCompat;
import androidx.core.content.FileProvider;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowInsetsControllerCompat;
import androidx.webkit.WebViewAssetLoader;

import org.json.JSONObject;

import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * The screen of the app: one WebView showing the bundled interface from the APK's own assets.
 * The interface talks to the Python engine through {@link Bridge}; there is no server.
 */
public class MainActivity extends ComponentActivity {
    private static final String HOME = "https://appassets.androidplatform.net/assets/ui/index.html";

    private final ExecutorService engine = Executors.newCachedThreadPool();
    private final ExecutorService pollEngine = Executors.newFixedThreadPool(4);
    private FrameLayout root;
    WebView web; // read by the on-device tests
    private boolean pageReady;
    private String sharedText;
    private File pendingSave;
    private ValueCallback<Uri[]> fileCallback;

    private final ActivityResultLauncher<Intent> saveLauncher =
            registerForActivityResult(new ActivityResultContracts.StartActivityForResult(), result -> {
                File source = pendingSave;
                pendingSave = null;
                Intent data = result.getData();
                if (result.getResultCode() == RESULT_OK && data != null && data.getData() != null && source != null) {
                    copyOut(source, data.getData());
                }
            });

    private final ActivityResultLauncher<Intent> pickLauncher =
            registerForActivityResult(new ActivityResultContracts.StartActivityForResult(), result -> {
                if (fileCallback == null) return;
                Intent data = result.getData();
                Uri picked = result.getResultCode() == RESULT_OK && data != null ? data.getData() : null;
                fileCallback.onReceiveValue(picked == null ? null : new Uri[]{picked});
                fileCallback = null;
            });

    private final ActivityResultLauncher<String> notificationPermission =
            registerForActivityResult(new ActivityResultContracts.RequestPermission(), granted -> { });

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        WindowCompat.setDecorFitsSystemWindows(getWindow(), false);
        root = new FrameLayout(this);
        web = new WebView(this);
        root.addView(web, new FrameLayout.LayoutParams(-1, -1));
        setContentView(root);
        ViewCompat.setOnApplyWindowInsetsListener(root, (view, insets) -> {
            Insets bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout()
                    | WindowInsetsCompat.Type.ime());
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom);
            return WindowInsetsCompat.CONSUMED;
        });

        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setSupportZoom(false);
        settings.setTextZoom(100);

        final WebViewAssetLoader assets = new WebViewAssetLoader.Builder()
                .addPathHandler("/assets/", new WebViewAssetLoader.AssetsPathHandler(this))
                .build();
        web.setWebViewClient(new WebViewClient() {
            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                return assets.shouldInterceptRequest(request.getUrl());
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                if ("appassets.androidplatform.net".equals(request.getUrl().getHost())) return false;
                openExternal(request.getUrl().toString());
                return true;
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                pageReady = true;
                deliverShared();
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (fileCallback != null) fileCallback.onReceiveValue(null);
                fileCallback = callback;
                Intent pick = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*");
                pickLauncher.launch(pick);
                return true;
            }
        });
        web.addJavascriptInterface(new Bridge(), "Android");
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                web.evaluateJavascript("window.__back ? window.__back() : false", handled -> {
                    if (!"true".equals(handled)) moveTaskToBack(true);
                });
            }
        });
        readShare(getIntent());
        web.loadUrl(HOME);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        readShare(intent);
        deliverShared();
    }

    @Override
    public void onConfigurationChanged(android.content.res.Configuration config) {
        super.onConfigurationChanged(config);
        boolean dark = (config.uiMode & android.content.res.Configuration.UI_MODE_NIGHT_MASK)
                == android.content.res.Configuration.UI_MODE_NIGHT_YES;
        web.evaluateJavascript("window.__systemTheme && window.__systemTheme(" + dark + ")", null);
    }

    @Override
    protected void onDestroy() {
        web.destroy();
        engine.shutdown();
        pollEngine.shutdown();
        super.onDestroy();
    }

    private void readShare(Intent intent) {
        if (intent != null && Intent.ACTION_SEND.equals(intent.getAction())) {
            sharedText = intent.getStringExtra(Intent.EXTRA_TEXT);
        }
    }

    private void deliverShared() {
        if (!pageReady || sharedText == null) return;
        web.evaluateJavascript("window.__shared && window.__shared(" + JSONObject.quote(sharedText) + ")", null);
        sharedText = null;
    }

    private void toast(String message) {
        runOnUiThread(() -> Toast.makeText(this, message, Toast.LENGTH_SHORT).show());
    }

    private void openExternal(String url) {
        if (!url.startsWith("http://") && !url.startsWith("https://")) return;
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
        } catch (ActivityNotFoundException e) {
            toast("No app can open this link");
        }
    }

    /** Only files the engine produced for the user may leave the app. */
    private File exportable(String path) throws IOException {
        File file = new File(path).getCanonicalFile();
        String base = getFilesDir().getCanonicalPath();
        String full = file.getPath();
        boolean allowed = full.startsWith(base + "/library/") || full.startsWith(base + "/exports/");
        if (!allowed || !file.isFile()) throw new IOException("This file cannot be shared");
        return file;
    }

    private void copyOut(File source, Uri target) {
        engine.execute(() -> {
            try (InputStream in = new FileInputStream(source); OutputStream out = getContentResolver().openOutputStream(target, "w")) {
                if (out == null) throw new IOException("Cannot write there");
                byte[] chunk = new byte[65536];
                int n;
                while ((n = in.read(chunk)) != -1) out.write(chunk, 0, n);
                toast("Saved");
            } catch (IOException e) {
                toast("Save failed: " + e.getMessage());
            }
        });
    }

    private volatile boolean serviceChecked;

    private void startEngineServiceIfBusy() {
        try {
            JSONObject info = new JSONObject(Engine.busyInfo());
            if (info.optBoolean("busy") || info.optBoolean("tunnel")) {
                ContextCompat.startForegroundService(this, new Intent(this, EngineService.class));
            }
        } catch (Exception e) {
            Log.w("WebScrap", "Could not start the background service", e);
        }
    }

    private final class Bridge {
        @JavascriptInterface
        public void call(String id, String method, String path, String body) {
            boolean isPoll = "GET".equals(method) && (
                    path.startsWith("/api/state") || path.startsWith("/api/grab/status")
                    || path.startsWith("/api/grab/speed") || path.startsWith("/api/bulk/status")
                    || path.startsWith("/api/backup/status"));
            (isPoll ? pollEngine : engine).execute(() -> {
                String reply;
                try {
                    reply = Engine.call(method, path, body);
                    // The first call also restores the VPN or proxy of last time, which needs the service.
                    if ("POST".equals(method) || !serviceChecked) {
                        serviceChecked = true;
                        startEngineServiceIfBusy();
                    }
                } catch (Throwable e) {
                    Log.e("WebScrap", "Engine call failed", e);
                    reply = "{\"error\":" + JSONObject.quote(String.valueOf(e.getMessage())) + "}";
                }
                final String script = "window.__resolve(" + JSONObject.quote(id) + "," + JSONObject.quote(reply) + ")";
                runOnUiThread(() -> {
                    if (!isDestroyed()) web.evaluateJavascript(script, null);
                });
            });
        }

        @JavascriptInterface
        public void save(String path, String name, String mime) {
            runOnUiThread(() -> {
                try {
                    pendingSave = exportable(path);
                    saveLauncher.launch(new Intent(Intent.ACTION_CREATE_DOCUMENT)
                            .addCategory(Intent.CATEGORY_OPENABLE).setType(mime).putExtra(Intent.EXTRA_TITLE, name));
                } catch (IOException | ActivityNotFoundException e) {
                    toast(e.getMessage());
                }
            });
        }

        @JavascriptInterface
        public void share(String path, String mime) {
            sendFile(path, mime, Intent.ACTION_SEND);
        }

        @JavascriptInterface
        public void open(String path, String mime) {
            sendFile(path, mime, Intent.ACTION_VIEW);
        }

        private void sendFile(String path, String mime, String action) {
            runOnUiThread(() -> {
                try {
                    Uri uri = FileProvider.getUriForFile(MainActivity.this, getPackageName() + ".files", exportable(path));
                    Intent intent = new Intent(action).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                    if (Intent.ACTION_SEND.equals(action)) intent.setType(mime).putExtra(Intent.EXTRA_STREAM, uri);
                    else intent.setDataAndType(uri, mime);
                    intent.setClipData(ClipData.newRawUri("", uri));
                    startActivity(Intent.createChooser(intent, null));
                } catch (IOException | IllegalArgumentException | ActivityNotFoundException e) {
                    toast("No app can open this file. Use Save instead.");
                }
            });
        }

        @JavascriptInterface
        public void openSite(String url, String agent) {
            runOnUiThread(() -> startActivity(new Intent(MainActivity.this, SiteActivity.class)
                    .putExtra(SiteActivity.EXTRA_URL, url).putExtra(SiteActivity.EXTRA_AGENT, agent)));
        }

        /** Settings: ends every task, browser page and tunnel, then the app process itself. */
        @JavascriptInterface
        public void forceQuit() {
            toast("Closing Web Scrap…");
            // The engine gets a moment to close its browsers and tunnel processes; a stuck one is not waited for.
            Thread closer = new Thread(() -> {
                try {
                    Engine.call("POST", "/api/shutdown", "{}");
                } catch (Throwable e) {
                    Log.w("WebScrap", "Engine did not shut down cleanly", e);
                }
            });
            closer.start();
            try {
                closer.join(3000);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
            runOnUiThread(() -> {
                stopService(new Intent(MainActivity.this, EngineService.class));
                finishAndRemoveTask();
                new Handler(Looper.getMainLooper()).postDelayed(() -> android.os.Process.killProcess(android.os.Process.myPid()), 500);
            });
        }

        @JavascriptInterface
        public void openUrl(String url) {
            runOnUiThread(() -> openExternal(url));
        }

        @JavascriptInterface
        public void copy(String text) {
            runOnUiThread(() -> {
                ClipboardManager clipboard = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                clipboard.setPrimaryClip(ClipData.newPlainText("Web Scrap", text));
                if (Build.VERSION.SDK_INT < 33) toast("Copied");
            });
        }

        @JavascriptInterface
        public void setChrome(String background, boolean dark) {
            runOnUiThread(() -> {
                int color = Color.parseColor(background);
                root.setBackgroundColor(color);
                web.setBackgroundColor(color);
                getWindow().setStatusBarColor(color);
                getWindow().setNavigationBarColor(color);
                WindowInsetsControllerCompat bars = WindowCompat.getInsetsController(getWindow(), root);
                bars.setAppearanceLightStatusBars(!dark);
                bars.setAppearanceLightNavigationBars(!dark);
            });
        }

        @JavascriptInterface
        public boolean systemDark() {
            int night = getResources().getConfiguration().uiMode & android.content.res.Configuration.UI_MODE_NIGHT_MASK;
            return night == android.content.res.Configuration.UI_MODE_NIGHT_YES;
        }

        @JavascriptInterface
        public String deviceStatus() {
            PowerManager power = (PowerManager) getSystemService(Context.POWER_SERVICE);
            boolean notifications = Build.VERSION.SDK_INT < 33
                    || ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED;
            return "{\"batteryUnrestricted\":" + power.isIgnoringBatteryOptimizations(getPackageName())
                    + ",\"notifications\":" + notifications
                    + ",\"model\":" + JSONObject.quote(Build.MANUFACTURER + " " + Build.MODEL)
                    + ",\"android\":" + JSONObject.quote(Build.VERSION.RELEASE) + "}";
        }

        @JavascriptInterface
        public void requestNotifications() {
            if (Build.VERSION.SDK_INT >= 33) {
                runOnUiThread(() -> notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS));
            }
        }

        @SuppressLint("BatteryLife")
        @JavascriptInterface
        public void requestBattery() {
            runOnUiThread(() -> {
                try {
                    startActivity(new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                            Uri.parse("package:" + getPackageName())));
                } catch (ActivityNotFoundException e) {
                    openAppSettings();
                }
            });
        }

        @JavascriptInterface
        public void openAppSettings() {
            runOnUiThread(() -> startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.parse("package:" + getPackageName()))));
        }

        @JavascriptInterface
        public void keepScreenOn(boolean on) {
            runOnUiThread(() -> {
                if (on) getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
                else getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
            });
        }
    }
}
