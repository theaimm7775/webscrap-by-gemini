package com.webscrap.app;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

/** The only door into the Python engine. Never call it on the main thread. */
final class Engine {
    private Engine() {}

    private static PyObject api() {
        return Python.getInstance().getModule("webscrap.api");
    }

    static String call(String method, String path, String body) {
        return api().callAttr("call", method, path, body == null ? "" : body).toString();
    }

    static String busyInfo() {
        return api().callAttr("busy_info").toString();
    }

    static void stopAll() {
        api().callAttr("stop_all");
    }
}
