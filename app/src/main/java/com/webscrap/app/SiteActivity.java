package com.webscrap.app;

import android.annotation.SuppressLint;
import android.graphics.Bitmap;
import android.net.Uri;
import android.os.Bundle;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.HttpAuthHandler;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

import androidx.activity.ComponentActivity;
import androidx.activity.OnBackPressedCallback;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsCompat;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.util.HashMap;
import java.util.Locale;

/**
 * A site in a visible browser. The person passes a login or an "are you human" check themselves, and the
 * cookies it sets are the ones every later download of that site uses.
 */
public class SiteActivity extends ComponentActivity {
    static final String EXTRA_URL = "url";
    static final String EXTRA_AGENT = "agent";

    WebView web; // read by the on-device tests
    private String start = "";
    private boolean closing;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        start = String.valueOf(getIntent().getStringExtra(EXTRA_URL));
        if (!start.startsWith("http://") && !start.startsWith("https://")) {
            finish();
            return;
        }
        WindowCompat.setDecorFitsSystemWindows(getWindow(), false);
        int pad = (int) (12 * getResources().getDisplayMetrics().density);

        LinearLayout column = new LinearLayout(this);
        column.setOrientation(LinearLayout.VERTICAL);
        LinearLayout bar = new LinearLayout(this);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setPadding(pad, 0, pad / 2, 0);
        TextView title = new TextView(this);
        title.setSingleLine(true);
        title.setEllipsize(TextUtils.TruncateAt.END);
        title.setText(Uri.parse(start).getHost());
        bar.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        Button done = new Button(this);
        done.setText("Done");
        done.setOnClickListener(v -> done());
        bar.addView(done, new LinearLayout.LayoutParams(-2, -2));
        column.addView(bar, new LinearLayout.LayoutParams(-1, -2));
        TextView hint = new TextView(this);
        hint.setText("Pass the check or sign in if the site asks, then tap Done.");
        hint.setTextSize(12);
        hint.setPadding(pad, 0, pad, pad / 2);
        column.addView(hint, new LinearLayout.LayoutParams(-1, -2));
        ProgressBar progress = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        column.addView(progress, new LinearLayout.LayoutParams(-1, pad / 3));
        web = new WebView(this);
        column.addView(web, new LinearLayout.LayoutParams(-1, 0, 1));
        setContentView(column);
        ViewCompat.setOnApplyWindowInsetsListener(column, (view, insets) -> {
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
        settings.setGeolocationEnabled(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setUseWideViewPort(true);
        settings.setLoadWithOverviewMode(true);
        settings.setBuiltInZoomControls(true);
        settings.setDisplayZoomControls(false);
        String agent = getIntent().getStringExtra(EXTRA_AGENT);
        if (agent != null && !agent.isEmpty()) settings.setUserAgentString(agent);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, true);
        BrowserEngine browser = Host.browser();
        browser.protect(web);

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                String scheme = String.valueOf(request.getUrl().getScheme()).toLowerCase(Locale.ROOT);
                if (!scheme.equals("http") && !scheme.equals("https")) return true;
                return Net.isObviouslyLocal(request.getUrl().getHost());
            }

            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                String scheme = String.valueOf(request.getUrl().getScheme()).toLowerCase(Locale.ROOT);
                if ((scheme.equals("http") || scheme.equals("https")) && !browser.isPublicHost(request.getUrl().getHost())) {
                    return new WebResourceResponse("text/plain", "utf-8", 403, "Blocked", new HashMap<>(),
                            new ByteArrayInputStream(new byte[0]));
                }
                return null;
            }

            @Override
            public void onPageStarted(WebView view, String url, Bitmap favicon) {
                title.setText(Uri.parse(url).getHost());
            }

            @Override
            public void onReceivedHttpAuthRequest(WebView view, HttpAuthHandler handler, String host, String realm) {
                browser.answerProxyLogin(handler);
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onProgressChanged(WebView view, int value) {
                progress.setProgress(value);
                progress.setVisibility(value < 100 ? View.VISIBLE : View.INVISIBLE);
            }
        });
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                if (web.canGoBack()) web.goBack();
                else done();
            }
        });
        web.loadUrl(start);
    }

    private void done() {
        if (closing) return;
        closing = true;
        CookieManager.getInstance().flush();
        String url = web.getUrl() == null ? start : web.getUrl();
        new Thread(() -> {
            try {
                Engine.call("POST", "/api/sites/verified", new JSONObject().put("url", url).toString());
            } catch (JSONException e) {
                throw new IllegalStateException(e);
            }
        }).start();
        finish();
    }

    @Override
    protected void onDestroy() {
        CookieManager.getInstance().flush();
        if (web != null) web.destroy();
        super.onDestroy();
    }
}
