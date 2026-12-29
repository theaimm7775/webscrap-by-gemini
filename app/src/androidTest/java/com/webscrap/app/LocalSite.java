package com.webscrap.app;

import android.util.Log;

import java.io.BufferedReader;
import java.io.Closeable;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.function.IntFunction;

/**
 * A web server on the device itself, so that measurements show the browser and not the network.
 * /cpu/n builds its text with a script that keeps the processor busy; /wait/n answers slowly.
 */
final class LocalSite implements Closeable {
    static final int CPU_MS = 200;
    static final int WAIT_MS = 1000;
    private final ServerSocket server;
    private final ExecutorService workers = Executors.newCachedThreadPool();

    LocalSite() throws IOException {
        server = new ServerSocket(0, 256, InetAddress.getByName("127.0.0.1"));
        BrowserEngine.testHost = "127.0.0.1";
        workers.execute(() -> {
            while (!server.isClosed()) {
                try {
                    Socket socket = server.accept();
                    workers.execute(() -> serve(socket));
                } catch (IOException e) {
                    Log.i("WebScrapSmoke", "local site closed");
                }
            }
        });
    }

    String url(String path) {
        return "http://127.0.0.1:" + server.getLocalPort() + path;
    }

    private void serve(Socket socket) {
        try (Socket s = socket) {
            s.setSoTimeout(30000);
            BufferedReader in = new BufferedReader(new InputStreamReader(s.getInputStream()));
            String first = in.readLine();
            if (first == null) return;
            String line;
            while ((line = in.readLine()) != null && !line.isEmpty()) {
                // headers are not needed
            }
            String path = first.split(" ")[1];
            if (path.startsWith("/hang")) Thread.sleep(25000);
            if (path.startsWith("/wait")) Thread.sleep(WAIT_MS);
            StringBuilder filler = new StringBuilder();
            for (int i = 0; i < 200; i++) filler.append("<p>A line of ordinary text on the page, number ").append(i).append(".</p>");
            String busy = path.startsWith("/cpu")
                    ? "var end=Date.now()+" + CPU_MS + ",x=0;while(Date.now()<end){x+=Math.sqrt(x+1)}" : "";
            String html = "<!doctype html><html><head><title>Local page</title></head><body><div id=\"out\"></div>" + filler
                    + "<script>" + busy + "document.getElementById('out').textContent='ws-built-'+'by-script';</script></body></html>";
            byte[] body = html.getBytes(StandardCharsets.UTF_8);
            OutputStream out = s.getOutputStream();
            out.write(("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nSet-Cookie: ws_seen=1; Path=/\r\n"
                    + "Cache-Control: no-store\r\nConnection: close\r\nContent-Length: " + body.length + "\r\n\r\n")
                    .getBytes(StandardCharsets.UTF_8));
            out.write(body);
            out.flush();
        } catch (Exception e) {
            Log.i("WebScrapSmoke", "local site: " + e.getMessage());
        }
    }

    /** Runs count jobs, width at a time, and returns their results in order. */
    static String[] parallel(int count, int width, IntFunction<String> job) throws Exception {
        ExecutorService pool = Executors.newFixedThreadPool(width);
        try {
            Future<?>[] running = new Future<?>[count];
            String[] out = new String[count];
            for (int i = 0; i < count; i++) {
                final int n = i;
                running[i] = pool.submit(() -> {
                    out[n] = job.apply(n);
                });
            }
            for (Future<?> future : running) future.get();
            return out;
        } finally {
            pool.shutdownNow();
        }
    }

    @Override
    public void close() throws IOException {
        BrowserEngine.testHost = null;
        server.close();
        workers.shutdownNow();
    }
}
