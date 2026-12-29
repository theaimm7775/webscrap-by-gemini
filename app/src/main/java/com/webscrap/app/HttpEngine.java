package com.webscrap.app;

import android.webkit.CookieManager;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Proxy;
import java.net.URI;
import java.net.UnknownHostException;
import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.TimeUnit;

import javax.net.ssl.SSLException;

import okhttp3.Cookie;
import okhttp3.CookieJar;
import okhttp3.Dns;
import okhttp3.Headers;
import okhttp3.HttpUrl;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okhttp3.brotli.BrotliInterceptor;

/** HTTP/1.1 and HTTP/2 through OkHttp. Redirects are left to the engine, which checks every hop. */
public final class HttpEngine {
    public static final class Reply {
        public int status;
        public String url = "";
        public String headers = "{}";
        public byte[] body = new byte[0];
        public String error = "";
        public String kind = "";
    }

    /** The same on-disk cookie store the browser uses, so both are one visitor, also after a restart. */
    private final CookieJar jar = new CookieJar() {
        @Override
        public void saveFromResponse(HttpUrl url, List<Cookie> incoming) {
            CookieManager store = CookieManager.getInstance();
            for (Cookie c : incoming) store.setCookie(url.toString(), c.toString());
        }

        @Override
        public List<Cookie> loadForRequest(HttpUrl url) {
            List<Cookie> out = new ArrayList<>();
            String header = CookieManager.getInstance().getCookie(url.toString());
            if (header == null) return out;
            for (String part : header.split(";")) {
                int eq = part.indexOf('=');
                if (eq <= 0) continue;
                try {
                    out.add(new Cookie.Builder().name(part.substring(0, eq).trim()).value(part.substring(eq + 1).trim())
                            .hostOnlyDomain(url.host()).path("/").build());
                } catch (IllegalArgumentException ignored) {
                    // a value OkHttp will not send; the others still go
                }
            }
            return out;
        }
    };

    /** Refuses names that resolve to the phone or the local network, with a 5-minute TTL cache to avoid DNS stalls. */
    private static final long DNS_TTL_MS = 5 * 60 * 1000L;
    private static final int DNS_CACHE_MAX = 8192;
    private static final class DnsEntry {
        final List<InetAddress> addresses;
        final long expiresAt;
        DnsEntry(List<InetAddress> addresses, long expiresAt) {
            this.addresses = addresses;
            this.expiresAt = expiresAt;
        }
    }
    private static final java.util.concurrent.ConcurrentHashMap<String, DnsEntry> DNS_CACHE =
            new java.util.concurrent.ConcurrentHashMap<>();

    private static final Dns PUBLIC_ONLY = host -> {
        String key = host.toLowerCase(Locale.ROOT);
        long now = android.os.SystemClock.elapsedRealtime();
        DnsEntry hit = DNS_CACHE.get(key);
        if (hit != null && hit.expiresAt > now) return hit.addresses;
        List<InetAddress> found = Dns.SYSTEM.lookup(host);
        for (InetAddress address : found) {
            if (!Net.isPublic(address)) throw new UnknownHostException("address not allowed: " + host);
        }
        if (DNS_CACHE.size() > DNS_CACHE_MAX) DNS_CACHE.clear();
        DNS_CACHE.put(key, new DnsEntry(found, now + DNS_TTL_MS));
        return found;
    };

    private static okhttp3.Dispatcher highDispatcher() {
        okhttp3.Dispatcher d = new okhttp3.Dispatcher();
        d.setMaxRequests(2048);
        d.setMaxRequestsPerHost(1024);
        return d;
    }

    private final OkHttpClient base = new OkHttpClient.Builder()
            .followRedirects(false)
            .followSslRedirects(false)
            .cookieJar(jar)
            .dispatcher(highDispatcher())
            .connectionPool(new okhttp3.ConnectionPool(256, 5, TimeUnit.MINUTES))
            .addInterceptor(BrotliInterceptor.INSTANCE)
            .build();

    private final java.util.concurrent.ConcurrentHashMap<String, OkHttpClient> clientCache =
            new java.util.concurrent.ConcurrentHashMap<>();

    private OkHttpClient client(String proxy, int timeoutMs) {
        String cacheKey = (proxy == null ? "" : proxy) + "|" + timeoutMs;
        OkHttpClient cached = clientCache.get(cacheKey);
        if (cached != null) return cached;
        OkHttpClient.Builder builder = base.newBuilder()
                .connectTimeout(timeoutMs, TimeUnit.MILLISECONDS)
                .readTimeout(timeoutMs, TimeUnit.MILLISECONDS)
                .writeTimeout(timeoutMs, TimeUnit.MILLISECONDS)
                .callTimeout(timeoutMs * 4L, TimeUnit.MILLISECONDS);
        OkHttpClient built;
        if (proxy == null || proxy.isEmpty()) {
            built = builder.dns(PUBLIC_ONLY).build();
        } else {
            URI uri = URI.create(proxy);
            Proxy.Type type = uri.getScheme().toLowerCase(Locale.ROOT).startsWith("socks") ? Proxy.Type.SOCKS : Proxy.Type.HTTP;
            int port = uri.getPort() > 0 ? uri.getPort() : (type == Proxy.Type.SOCKS ? 1080 : 80);
            built = builder.proxy(new Proxy(type, InetSocketAddress.createUnresolved(uri.getHost(), port))).build();
        }
        if (clientCache.size() > 64) clientCache.clear();
        clientCache.put(cacheKey, built);
        return built;
    }

    Reply fetch(String method, String url, String headersJson, int timeoutMs, int maxBytes, String proxy) {
        Reply reply = new Reply();
        try {
            Request.Builder request = new Request.Builder().url(url);
            JSONObject headers = new JSONObject(headersJson);
            for (Iterator<String> it = headers.keys(); it.hasNext(); ) {
                String name = it.next();
                request.header(name, headers.getString(name));
            }
            boolean needsBody = method.equals("POST") || method.equals("PUT") || method.equals("PATCH");
            request.method(method, needsBody ? RequestBody.create(new byte[0], null) : null);
            try (Response response = client(proxy, timeoutMs).newCall(request.build()).execute()) {
                reply.status = response.code();
                reply.url = response.request().url().toString();
                JSONObject out = new JSONObject();
                Headers received = response.headers();
                for (String name : received.names()) {
                    out.put(name.toLowerCase(Locale.ROOT), String.join(", ", received.values(name)));
                }
                reply.headers = out.toString();
                if (!method.equals("HEAD") && response.body() != null) {
                    reply.body = readCapped(response.body().byteStream(), maxBytes);
                }
            }
        } catch (SSLException e) {
            fail(reply, "ssl", e);
        } catch (InterruptedIOException e) {
            fail(reply, "timeout", e);
        } catch (IOException e) {
            String text = String.valueOf(e.getMessage()).toLowerCase(Locale.ROOT);
            fail(reply, !proxy.isEmpty() && (text.contains("proxy") || text.contains("socks") || text.contains("127.0.0.1")) ? "proxy" : "connection", e);
        } catch (Exception e) {
            fail(reply, "connection", e);
        }
        return reply;
    }

    private static void fail(Reply reply, String kind, Exception e) {
        reply.kind = kind;
        reply.error = e.getClass().getSimpleName() + ": " + e.getMessage();
    }

    /** Reads at most one byte past the cap, so the engine can report "file too large". */
    private static byte[] readCapped(InputStream in, int maxBytes) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream(65536);
        byte[] chunk = new byte[65536];
        int n;
        while ((n = in.read(chunk)) != -1) {
            out.write(chunk, 0, n);
            if (out.size() > maxBytes) break;
        }
        return out.toByteArray();
    }
}
