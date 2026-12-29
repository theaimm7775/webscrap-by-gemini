package com.webscrap.app;

import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.ServiceConnection;
import android.os.IBinder;
import android.os.SystemClock;

import net.freehaven.tor.control.TorControlConnection;

import org.json.JSONObject;
import org.torproject.jni.TorService;

import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStreamWriter;
import java.io.Writer;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/**
 * Runs Tor inside the app (tor-android). Tor is started once per app process; "disconnect" switches its
 * network off instead of unloading it, because restarting the native library is fragile.
 */
final class TorController {
    private final Context app;
    private volatile TorService service;
    private volatile boolean on;
    private CountDownLatch bound;

    TorController(Context context) {
        app = context;
    }

    private final ServiceConnection connection = new ServiceConnection() {
        @Override
        public void onServiceConnected(ComponentName name, IBinder binder) {
            service = ((TorService.LocalBinder) binder).getService();
            bound.countDown();
        }

        @Override
        public void onServiceDisconnected(ComponentName name) {
            service = null;
            on = false;
        }
    };

    synchronized String start(String torrc, int timeoutMs) {
        try {
            long deadline = SystemClock.elapsedRealtime() + timeoutMs;
            String exits = "";
            for (String line : torrc.split("\n")) {
                if (line.startsWith("ExitNodes ")) exits = line.substring("ExitNodes ".length()).trim();
            }
            if (service == null) {
                try (Writer out = new OutputStreamWriter(new FileOutputStream(TorService.getTorrc(app)), StandardCharsets.UTF_8)) {
                    out.write(torrc + "\n");
                }
                bound = new CountDownLatch(1);
                if (!app.bindService(new Intent(app, TorService.class), connection, Context.BIND_AUTO_CREATE)) {
                    return error("The Tor service could not be started");
                }
                if (!bound.await(20, TimeUnit.SECONDS)) return error("The Tor service did not answer");
            }
            TorControlConnection control = null;
            while (SystemClock.elapsedRealtime() < deadline) {
                control = service == null ? null : service.getTorControlConnection();
                if (control != null) break;
                Thread.sleep(250);
            }
            if (control == null) return error("Tor did not open its control channel");
            if (exits.isEmpty()) {
                control.resetConf(Arrays.asList("ExitNodes", "StrictNodes"));
            } else {
                control.setConf("ExitNodes", exits);
                control.setConf("StrictNodes", "0");
            }
            control.setConf("DisableNetwork", "0");
            control.signal("NEWNYM");
            while (SystemClock.elapsedRealtime() < deadline) {
                String phase = control.getInfo("status/bootstrap-phase");
                if (phase != null && phase.contains("PROGRESS=100")) {
                    int port = socksPort(control);
                    if (port > 0) {
                        on = true;
                        return new JSONObject().put("socksPort", port).toString();
                    }
                }
                Thread.sleep(500);
            }
            control.setConf("DisableNetwork", "1");
            return error("Tor could not connect in time. Your network may be blocking it.");
        } catch (Exception e) {
            return error(e.getClass().getSimpleName() + ": " + e.getMessage());
        }
    }

    private int socksPort(TorControlConnection control) throws Exception {
        String listeners = control.getInfo("net/listeners/socks");
        if (listeners != null) {
            int colon = listeners.lastIndexOf(':');
            if (colon >= 0) return Integer.parseInt(listeners.substring(colon + 1).replace("\"", "").trim());
        }
        return service.getSocksPort();
    }

    private static String error(String message) {
        return "{\"error\":" + JSONObject.quote(message) + "}";
    }

    synchronized void stop() {
        on = false;
        TorControlConnection control = service == null ? null : service.getTorControlConnection();
        if (control == null) return;
        try {
            control.setConf("DisableNetwork", "1");
        } catch (Exception ignored) {
            // the service is shutting down
        }
    }

    boolean running() {
        return on && service != null;
    }

    String newCircuit() {
        TorControlConnection control = service == null ? null : service.getTorControlConnection();
        if (control == null || !on) return "Tor is not connected";
        try {
            control.signal("NEWNYM");
            return "";
        } catch (Exception e) {
            return "Tor did not accept the request: " + e.getMessage();
        }
    }
}
