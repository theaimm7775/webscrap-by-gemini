package com.webscrap.app;

import java.net.InetAddress;

final class Net {
    private Net() {}

    static boolean isPublic(InetAddress address) {
        if (address.isLoopbackAddress() || address.isAnyLocalAddress() || address.isLinkLocalAddress()
                || address.isSiteLocalAddress() || address.isMulticastAddress()) {
            return false;
        }
        byte[] b = address.getAddress();
        if (b.length == 4) {
            int first = b[0] & 255, second = b[1] & 255;
            if (first == 0 || first >= 224) return false;
            if (first == 100 && second >= 64 && second <= 127) return false; // carrier-grade NAT
            if (first == 198 && (second == 18 || second == 19)) return false;
            return !(first == 192 && second == 0 && (b[2] & 255) == 0);
        }
        return (b[0] & 0xfe) != 0xfc; // unique local IPv6
    }

    /** True for "localhost" and literal private addresses. Does not look names up. */
    static boolean isObviouslyLocal(String host) {
        if (host == null) return true;
        String h = host.toLowerCase(java.util.Locale.ROOT).replace("[", "").replace("]", "");
        if (h.equals("localhost") || h.endsWith(".localhost") || h.endsWith(".local")) return true;
        if (!h.matches("[0-9.]+") && h.indexOf(':') < 0) return false;
        try {
            return !isPublic(InetAddress.getByName(h));
        } catch (Exception e) {
            return true;
        }
    }
}
