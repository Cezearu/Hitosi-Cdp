package com.hitosi.skyleap;

import android.net.LocalSocket;
import android.net.LocalSocketAddress;
import android.os.Process;
import android.util.Base64;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * In-process Chrome DevTools Protocol client connected to SkyLeap's own
 * abstract Unix domain socket {@code webview_devtools_remote_<pid>}.
 *
 * Zero page JS injection, zero proxy, zero system CA certificate needed.
 */
public final class LocalCdpClient {
    public interface Listener {
        void onApiJson(String url, String path, String requestBody, JSONObject responseJson);
        void onWsFrame(String payload);
        void onUrlChanged(String newUrl, String newHash);
        void onStatusChanged(String status);
    }

    private static final String[] WATCH_SUBSTRINGS = new String[]{
            "/rest/",
            "/quest/quest_data",
            "/quest/content/supporter",
            "/quest/create_quest",
            "/quest/raid_deck_data_create",
            "/party/deck",
            "/party/job_equipped",
            "/party/npc/",
            "/npc/npc/",
            "/party/calculate_setting",
            "/party/save_calculate_setting",
            "/result/",
            "/resultmulti/"
    };

    private static final class PendingRequest {
        final String url;
        final String path;
        final String postData;
        final long createdMs;

        PendingRequest(String url, String path, String postData) {
            this.url = url;
            this.path = path;
            this.postData = postData;
            this.createdMs = System.currentTimeMillis();
        }
    }

    private final Listener listener;
    private final AtomicBoolean running = new AtomicBoolean(false);
    private final AtomicInteger cmdId = new AtomicInteger(10);
    private final SecureRandom random = new SecureRandom();
    private final Object sendLock = new Object();

    private final ConcurrentHashMap<String, PendingRequest> pendingRequests = new ConcurrentHashMap<>();
    private final ConcurrentHashMap<Integer, PendingRequest> pendingBodyCalls = new ConcurrentHashMap<>();

    private volatile LocalSocket wsSocket;
    private volatile OutputStream wsOut;
    private volatile String statusText = "初始化中";
    private volatile String currentUrl = "";
    private volatile String currentHash = "";
    private volatile String attachedTargetId = "";
    private Thread workerThread;

    public LocalCdpClient(Listener listener) {
        this.listener = listener;
    }

    public String getStatusText() { return statusText; }
    public String getCurrentUrl() { return currentUrl; }
    public String getCurrentHash() { return currentHash; }

    public synchronized void start() {
        if (running.getAndSet(true)) return;
        workerThread = new Thread(this::runLoop, "hitosi-cdp-local");
        workerThread.setDaemon(true);
        workerThread.start();
    }

    public synchronized void stop() {
        running.set(false);
        closeQuietly(wsSocket);
        if (workerThread != null) {
            workerThread.interrupt();
        }
    }

    public boolean sendPageReload() {
        OutputStream out = wsOut;
        if (out == null) return false;
        try {
            JSONObject msg = new JSONObject();
            msg.put("id", cmdId.incrementAndGet());
            msg.put("method", "Page.reload");
            msg.put("params", new JSONObject());
            sendWsText(out, msg.toString());
            return true;
        } catch (Throwable t) {
            return false;
        }
    }

    private void updateStatus(String s) {
        if (!s.equals(statusText)) {
            statusText = s;
            try {
                listener.onStatusChanged(s);
            } catch (Throwable ignored) {}
        }
    }

    private String socketName() {
        return "webview_devtools_remote_" + Process.myPid();
    }

    private void runLoop() {
        long backoffMs = 1200L;
        while (running.get()) {
            try {
                TargetInfo target = discoverGbfTarget();
                if (target == null) {
                    updateStatus("等待 GBF 页面");
                    Thread.sleep(1800L);
                    continue;
                }
                backoffMs = 1200L;
                attachAndRead(target);
            } catch (InterruptedException ie) {
                if (!running.get()) break;
            } catch (IOException ioe) {
                String msg = ioe.getMessage() == null ? ioe.getClass().getSimpleName() : ioe.getMessage();
                if (msg.contains("Permission denied") || msg.contains("EACCES")) {
                    updateStatus("CDP 自连受限(可用ADB连电脑): " + msg);
                    sleepQuiet(5000L);
                } else {
                    updateStatus("重连中(" + shortMsg(msg) + ")");
                    sleepQuiet(backoffMs);
                    backoffMs = Math.min(backoffMs + 1000L, 6000L);
                }
            } catch (Throwable t) {
                updateStatus("重连中(" + shortMsg(t.getMessage()) + ")");
                sleepQuiet(backoffMs);
                backoffMs = Math.min(backoffMs + 1000L, 6000L);
            }
        }
    }

    private static final class TargetInfo {
        final String id;
        final String url;
        final String wsPath;

        TargetInfo(String id, String url, String wsPath) {
            this.id = id;
            this.url = url;
            this.wsPath = wsPath;
        }
    }

    private TargetInfo discoverGbfTarget() throws Exception {
        LocalSocket sock = new LocalSocket();
        try {
            sock.connect(new LocalSocketAddress(socketName(), LocalSocketAddress.Namespace.ABSTRACT));
            sock.setSoTimeout(4000);
            OutputStream out = sock.getOutputStream();
            String req = "GET /json HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n";
            out.write(req.getBytes(StandardCharsets.US_ASCII));
            out.flush();

            String resp = readHttpResponseBody(sock.getInputStream());
            if (resp == null || resp.isEmpty()) return null;
            JSONArray arr = new JSONArray(resp);
            TargetInfo fallback = null;
            for (int i = 0; i < arr.length(); i++) {
                JSONObject item = arr.optJSONObject(i);
                if (item == null) continue;
                String type = item.optString("type", "");
                String url = item.optString("url", "");
                String wsUrl = item.optString("webSocketDebuggerUrl", "");
                String id = item.optString("id", "");
                if (wsUrl.isEmpty() && !id.isEmpty()) {
                    wsUrl = "ws://localhost/devtools/page/" + id;
                }
                if (wsUrl.isEmpty()) continue;
                String wsPath = extractWsPath(wsUrl);
                if (wsPath.isEmpty()) continue;
                TargetInfo ti = new TargetInfo(id, url, wsPath);
                if (url.contains("granbluefantasy.jp") || url.contains("mbga.jp")) {
                    return ti;
                }
                if (fallback == null && "page".equals(type) && !url.startsWith("about:")) {
                    fallback = ti;
                }
            }
            return fallback;
        } finally {
            closeQuietly(sock);
        }
    }

    private static String extractWsPath(String wsUrl) {
        try {
            int idx = wsUrl.indexOf("://");
            if (idx >= 0) {
                int slash = wsUrl.indexOf('/', idx + 3);
                if (slash >= 0) return wsUrl.substring(slash);
            }
            if (wsUrl.startsWith("/")) return wsUrl;
        } catch (Throwable ignored) {}
        return "";
    }

    private void attachAndRead(TargetInfo target) throws Exception {
        pendingRequests.clear();
        pendingBodyCalls.clear();
        LocalSocket sock = new LocalSocket();
        try {
            sock.connect(new LocalSocketAddress(socketName(), LocalSocketAddress.Namespace.ABSTRACT));
            sock.setSoTimeout(30000);
            InputStream in = sock.getInputStream();
            OutputStream out = sock.getOutputStream();

            byte[] nonce = new byte[16];
            random.nextBytes(nonce);
            String secKey = Base64.encodeToString(nonce, Base64.NO_WRAP);
            String upgrade = "GET " + target.wsPath + " HTTP/1.1\r\n"
                    + "Host: localhost\r\n"
                    + "Upgrade: websocket\r\n"
                    + "Connection: Upgrade\r\n"
                    + "Sec-WebSocket-Key: " + secKey + "\r\n"
                    + "Sec-WebSocket-Version: 13\r\n\r\n";
            out.write(upgrade.getBytes(StandardCharsets.US_ASCII));
            out.flush();

            String headers = readHttpHeaders(in);
            if (!headers.contains(" 101 ")) {
                throw new IOException("WS upgrade rejected: " + firstLine(headers));
            }

            wsSocket = sock;
            wsOut = out;
            attachedTargetId = target.id;
            updateUrl(target.url);
            updateStatus("CDP 已连接");

            // Enable Network & Page domains
            sendCommand(out, "Network.enable", new JSONObject()
                    .put("maxTotalBufferSize", 33554432)
                    .put("maxResourceBufferSize", 16777216));
            sendCommand(out, "Page.enable", new JSONObject());

            // Read loop (no read timeout for idle WS; periodically prune stale requests)
            sock.setSoTimeout(0);
            ByteArrayOutputStream fragBuf = new ByteArrayOutputStream();
            int fragOpcode = -1;
            long lastPruneMs = System.currentTimeMillis();

            while (running.get()) {
                WsFrame frame = readWsFrame(in);
                if (frame == null) break;

                if (frame.opcode == 0x8) { // CLOSE
                    break;
                } else if (frame.opcode == 0x9) { // PING
                    sendWsFrame(out, 0xA, frame.payload);
                    continue;
                } else if (frame.opcode == 0xA) { // PONG
                    continue;
                }

                if (frame.opcode == 0x1 || frame.opcode == 0x2) {
                    if (frame.fin) {
                        if (frame.opcode == 0x1) {
                            handleCdpMessage(out, new String(frame.payload, StandardCharsets.UTF_8));
                        }
                    } else {
                        fragBuf.reset();
                        fragBuf.write(frame.payload);
                        fragOpcode = frame.opcode;
                    }
                } else if (frame.opcode == 0x0 && fragOpcode != -1) {
                    fragBuf.write(frame.payload);
                    if (frame.fin) {
                        if (fragOpcode == 0x1) {
                            handleCdpMessage(out, new String(fragBuf.toByteArray(), StandardCharsets.UTF_8));
                        }
                        fragBuf.reset();
                        fragOpcode = -1;
                    }
                }

                long now = System.currentTimeMillis();
                if (now - lastPruneMs > 30000L) {
                    lastPruneMs = now;
                    pruneStaleRequests(now);
                }
            }
        } finally {
            wsOut = null;
            wsSocket = null;
            closeQuietly(sock);
        }
    }

    private void pruneStaleRequests(long now) {
        for (Map.Entry<String, PendingRequest> e : pendingRequests.entrySet()) {
            if (now - e.getValue().createdMs > 120000L) {
                pendingRequests.remove(e.getKey());
            }
        }
        for (Map.Entry<Integer, PendingRequest> e : pendingBodyCalls.entrySet()) {
            if (now - e.getValue().createdMs > 120000L) {
                pendingBodyCalls.remove(e.getKey());
            }
        }
    }

    private void handleCdpMessage(OutputStream out, String text) {
        try {
            JSONObject msg = new JSONObject(text);
            if (msg.has("id") && !msg.has("method")) {
                int id = msg.optInt("id", -1);
                PendingRequest pr = pendingBodyCalls.remove(id);
                if (pr != null) {
                    JSONObject result = msg.optJSONObject("result");
                    if (result != null) {
                        String body = result.optString("body", "");
                        if (result.optBoolean("base64Encoded", false)) {
                            body = new String(Base64.decode(body, Base64.DEFAULT), StandardCharsets.UTF_8);
                        }
                        if (!body.isEmpty()) {
                            String trimmed = body.trim();
                            if (trimmed.startsWith("{")) {
                                JSONObject json = new JSONObject(trimmed);
                                listener.onApiJson(pr.url, pr.path, pr.postData, json);
                            }
                        }
                    }
                }
                return;
            }

            String method = msg.optString("method", "");
            JSONObject params = msg.optJSONObject("params");
            if (params == null || method.isEmpty()) return;

            if ("Network.requestWillBeSent".equals(method)) {
                String reqId = params.optString("requestId", "");
                JSONObject req = params.optJSONObject("request");
                if (reqId.isEmpty() || req == null) return;
                String url = req.optString("url", "");
                if (!shouldWatchUrl(url)) return;
                String path = extractPath(url);
                String postData = req.has("postData") ? req.optString("postData", null) : null;
                pendingRequests.put(reqId, new PendingRequest(url, path, postData));
            } else if ("Network.loadingFinished".equals(method)) {
                String reqId = params.optString("requestId", "");
                PendingRequest pr = pendingRequests.remove(reqId);
                if (pr != null) {
                    int callId = sendCommand(out, "Network.getResponseBody", new JSONObject().put("requestId", reqId));
                    pendingBodyCalls.put(callId, pr);
                }
            } else if ("Network.loadingFailed".equals(method)) {
                String reqId = params.optString("requestId", "");
                pendingRequests.remove(reqId);
            } else if ("Network.webSocketFrameReceived".equals(method)) {
                JSONObject resp = params.optJSONObject("response");
                if (resp != null) {
                    String payload = resp.optString("payloadData", "");
                    if (!payload.isEmpty()) {
                        listener.onWsFrame(payload);
                    }
                }
            } else if ("Page.navigatedWithinDocument".equals(method)) {
                String url = params.optString("url", "");
                if (!url.isEmpty()) updateUrl(url);
            } else if ("Page.frameNavigated".equals(method)) {
                JSONObject frame = params.optJSONObject("frame");
                if (frame != null && frame.optString("parentId", "").isEmpty()) {
                    String url = frame.optString("url", "");
                    if (!url.isEmpty()) updateUrl(url);
                }
            }
        } catch (Throwable ignored) {}
    }

    private void updateUrl(String url) {
        if (url == null || url.isEmpty()) return;
        currentUrl = url;
        int hashIdx = url.indexOf('#');
        String h = hashIdx >= 0 ? url.substring(hashIdx) : "";
        if (!h.equals(currentHash)) {
            currentHash = h;
            try {
                listener.onUrlChanged(url, h);
            } catch (Throwable ignored) {}
        }
    }

    private static boolean shouldWatchUrl(String url) {
        if (url == null || url.isEmpty()) return false;
        if (!url.contains("granbluefantasy.jp") && !url.contains("mbga.jp")) return false;
        for (String sub : WATCH_SUBSTRINGS) {
            if (url.contains(sub)) return true;
        }
        return false;
    }

    private static String extractPath(String url) {
        try {
            URI u = URI.create(url);
            return u.getPath() == null ? "" : u.getPath();
        } catch (Throwable t) {
            int q = url.indexOf('?');
            String s = q >= 0 ? url.substring(0, q) : url;
            int idx = s.indexOf("://");
            if (idx >= 0) {
                int slash = s.indexOf('/', idx + 3);
                if (slash >= 0) return s.substring(slash);
            }
            return s;
        }
    }

    private int sendCommand(OutputStream out, String method, JSONObject params) throws Exception {
        int id = cmdId.incrementAndGet();
        JSONObject msg = new JSONObject();
        msg.put("id", id);
        msg.put("method", method);
        msg.put("params", params);
        sendWsText(out, msg.toString());
        return id;
    }

    private void sendWsText(OutputStream out, String text) throws IOException {
        sendWsFrame(out, 0x1, text.getBytes(StandardCharsets.UTF_8));
    }

    private void sendWsFrame(OutputStream out, int opcode, byte[] payload) throws IOException {
        synchronized (sendLock) {
            int len = payload.length;
            ByteArrayOutputStream buf = new ByteArrayOutputStream(len + 16);
            buf.write(0x80 | (opcode & 0x0F));
            if (len < 126) {
                buf.write(0x80 | len);
            } else if (len <= 65535) {
                buf.write(0x80 | 126);
                buf.write((len >> 8) & 0xFF);
                buf.write(len & 0xFF);
            } else {
                buf.write(0x80 | 127);
                for (int i = 7; i >= 0; i--) {
                    buf.write((int) (((long) len >> (i * 8)) & 0xFF));
                }
            }
            byte[] mask = new byte[4];
            random.nextBytes(mask);
            buf.write(mask);
            for (int i = 0; i < len; i++) {
                buf.write(payload[i] ^ mask[i & 3]);
            }
            out.write(buf.toByteArray());
            out.flush();
        }
    }

    private static final class WsFrame {
        final boolean fin;
        final int opcode;
        final byte[] payload;

        WsFrame(boolean fin, int opcode, byte[] payload) {
            this.fin = fin;
            this.opcode = opcode;
            this.payload = payload;
        }
    }

    private static WsFrame readWsFrame(InputStream in) throws IOException {
        int b0 = in.read();
        if (b0 < 0) return null;
        int b1 = in.read();
        if (b1 < 0) return null;
        boolean fin = (b0 & 0x80) != 0;
        int opcode = b0 & 0x0F;
        boolean masked = (b1 & 0x80) != 0;
        long len = b1 & 0x7F;
        if (len == 126) {
            int hi = readByteOrEof(in);
            int lo = readByteOrEof(in);
            len = ((hi & 0xFF) << 8) | (lo & 0xFF);
        } else if (len == 127) {
            len = 0;
            for (int i = 0; i < 8; i++) {
                len = (len << 8) | (readByteOrEof(in) & 0xFFL);
            }
        }
        if (len < 0 || len > 32L * 1024L * 1024L) {
            throw new IOException("WS frame too large: " + len);
        }
        byte[] mask = null;
        if (masked) {
            mask = new byte[4];
            readFully(in, mask, 0, 4);
        }
        byte[] payload = new byte[(int) len];
        if (len > 0) {
            readFully(in, payload, 0, (int) len);
            if (mask != null) {
                for (int i = 0; i < payload.length; i++) {
                    payload[i] ^= mask[i & 3];
                }
            }
        }
        return new WsFrame(fin, opcode, payload);
    }

    private static String readHttpHeaders(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream(512);
        int state = 0;
        while (true) {
            int b = in.read();
            if (b < 0) throw new EOFException("EOF in HTTP headers");
            buf.write(b);
            if (state == 0 && b == '\r') state = 1;
            else if (state == 1 && b == '\n') state = 2;
            else if (state == 2 && b == '\r') state = 3;
            else if (state == 3 && b == '\n') break;
            else state = (b == '\r') ? 1 : 0;
            if (buf.size() > 32768) throw new IOException("HTTP headers too large");
        }
        return new String(buf.toByteArray(), StandardCharsets.US_ASCII);
    }

    private static String readHttpResponseBody(InputStream in) throws IOException {
        String headers = readHttpHeaders(in);
        int contentLength = -1;
        boolean chunked = false;
        for (String line : headers.split("\r\n")) {
            String low = line.toLowerCase();
            if (low.startsWith("content-length:")) {
                try {
                    contentLength = Integer.parseInt(line.substring(15).trim());
                } catch (NumberFormatException ignored) {}
            } else if (low.startsWith("transfer-encoding:") && low.contains("chunked")) {
                chunked = true;
            }
        }
        if (contentLength >= 0) {
            byte[] data = new byte[contentLength];
            readFully(in, data, 0, contentLength);
            return new String(data, StandardCharsets.UTF_8);
        }
        if (chunked) {
            return readChunkedBody(in);
        }
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] tmp = new byte[4096];
        int n;
        while ((n = in.read(tmp)) != -1) {
            out.write(tmp, 0, n);
        }
        return new String(out.toByteArray(), StandardCharsets.UTF_8);
    }

    private static String readChunkedBody(InputStream in) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        while (true) {
            String sizeLine = readLine(in);
            if (sizeLine == null) break;
            int semi = sizeLine.indexOf(';');
            if (semi >= 0) sizeLine = sizeLine.substring(0, semi);
            int size = Integer.parseInt(sizeLine.trim(), 16);
            if (size == 0) break;
            byte[] chunk = new byte[size];
            readFully(in, chunk, 0, size);
            out.write(chunk);
            readLine(in); // trailing CRLF
        }
        return new String(out.toByteArray(), StandardCharsets.UTF_8);
    }

    private static String readLine(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream(64);
        int prev = -1;
        while (true) {
            int b = in.read();
            if (b < 0) return buf.size() == 0 ? null : new String(buf.toByteArray(), StandardCharsets.US_ASCII);
            if (b == '\n') {
                byte[] arr = buf.toByteArray();
                int len = arr.length;
                if (len > 0 && arr[len - 1] == '\r') len--;
                return new String(arr, 0, len, StandardCharsets.US_ASCII);
            }
            buf.write(b);
            prev = b;
        }
    }

    private static int readByteOrEof(InputStream in) throws IOException {
        int b = in.read();
        if (b < 0) throw new EOFException("Unexpected EOF");
        return b;
    }

    private static void readFully(InputStream in, byte[] dst, int off, int len) throws IOException {
        int read = 0;
        while (read < len) {
            int n = in.read(dst, off + read, len - read);
            if (n < 0) throw new EOFException("Unexpected EOF after " + read + "/" + len);
            read += n;
        }
    }

    private static String firstLine(String s) {
        int idx = s.indexOf('\r');
        return idx > 0 ? s.substring(0, idx) : s;
    }

    private static String shortMsg(String s) {
        if (s == null || s.isEmpty()) return "err";
        return s.length() > 28 ? s.substring(0, 28) : s;
    }

    private static void sleepQuiet(long ms) {
        try { Thread.sleep(ms); } catch (InterruptedException ignored) {}
    }

    private static void closeQuietly(LocalSocket sock) {
        if (sock != null) {
            try { sock.close(); } catch (Throwable ignored) {}
        }
    }
}
