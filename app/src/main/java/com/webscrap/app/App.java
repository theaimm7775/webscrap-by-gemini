package com.webscrap.app;

import android.app.Application;
import android.os.Build;
import android.webkit.WebView;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

public class App extends Application {
    @Override
    public void onCreate() {
        super.onCreate();
        String process = Build.VERSION.SDK_INT >= 28 ? Application.getProcessName() : "";
        int colon = process.indexOf(':');
        if (colon > 0 && process.startsWith("render", colon + 1)) {
            // An extra browser (RenderService): its own data folder, and no engine.
            WebView.setDataDirectorySuffix(process.substring(colon + 1));
            return;
        }
        // Must be set before the first WebView exists, or full-page screenshots come out blank below the fold.
        WebView.enableSlowWholeDocumentDraw();
        Host.init(this);
        if (!Python.isStarted()) Python.start(new AndroidPlatform(this));
    }
}
